"""Pure domain rules: edge confidence gating, time ordering, and M1-11 fallback assessment."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from ruamel.yaml import YAML

from jvs.domain.models import (
    CausalEdge,
    DegradationAssessment,
    DegradationClass,
    DegradationMetrics,
    EdgeStrength,
    Event,
    FallbackPolicy,
    QuestionIntent,
    SourceChunk,
    StateResolution,
    StateStatus,
    TraversalResult,
    TraversedEdge,
)


def parse_confidence(value: Any) -> float | None:
    """Parse confidence into a finite float in [0.0, 1.0]; return None if invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0 or parsed > 1.0:
        return None
    return parsed


def normalize_edge_strength(
    edge: CausalEdge,
    conf_gate: float = 0.6,
) -> tuple[EdgeStrength, dict[str, int], str | None]:
    """Normalize an edge's strength against the confidence gate.

    Low-confidence or unparseable edges are relabeled to `pending` (kept as 1-hop clues,
    excluded from multi-hop traversal) rather than dropped.
    """
    counters = {
        "relabeled_pending": 0,
        "gated_conf_none": 0,
        "gated_strength_conflict": 0,
        "gated_strength_missing": 0,
    }
    conf = parse_confidence(edge.confidence)
    cur = str(edge.strength).lower() if edge.strength is not None else None
    warning: str | None = None

    if conf is None:
        new = EdgeStrength.PENDING
        counters["gated_conf_none"] += 1
    elif conf <= conf_gate:
        new = EdgeStrength.PENDING
    else:
        if cur == EdgeStrength.WEAK.value:
            new = EdgeStrength.WEAK
        elif cur == EdgeStrength.PENDING.value:
            new = EdgeStrength.PENDING
        else:
            new = EdgeStrength.STRONG
        if cur is None:
            counters["gated_strength_missing"] += 1

    if new == EdgeStrength.PENDING and cur != EdgeStrength.PENDING.value:
        counters["relabeled_pending"] += 1
        if cur not in (None, EdgeStrength.WEAK.value):
            counters["gated_strength_conflict"] += 1
            warning = (
                f"WARN: edge {edge.id} has strength={cur} with confidence={conf}; "
                "relabeled to pending"
            )
    return new, counters, warning


def is_edge_expandable(
    edge: CausalEdge,
    conf_gate: float = 0.6,
    allow_weak_expand: bool = False,
) -> bool:
    """Two-gate conjunction deciding whether multi-hop BFS may continue through `edge`."""
    strength = str(edge.strength).lower() if edge.strength is not None else None
    if strength == EdgeStrength.PENDING.value:
        return False
    if strength == EdgeStrength.WEAK.value and not allow_weak_expand:
        return False
    conf = parse_confidence(edge.confidence)
    if conf is None:
        return False
    return conf > conf_gate


def is_valid_time_order(from_ts: str | None, to_ts: str | None) -> bool:
    """Verify `from_ts <= to_ts` when both timestamps contain parseable YYYY-MM-DD prefixes."""
    if not from_ts or not to_ts or from_ts == "unknown" or to_ts == "unknown":
        return True
    try:
        d1 = datetime.strptime(from_ts[:10], "%Y-%m-%d").date()
        d2 = datetime.strptime(to_ts[:10], "%Y-%m-%d").date()
        return d1 <= d2
    except ValueError:
        return True


def load_fallback_policy(path: Path) -> FallbackPolicy:
    """Load and validate M1-11 fallback policy YAML cleanly."""
    if not path.is_file():
        raise FileNotFoundError(f"Fallback policy not found: {path}")
    yaml = YAML(typ="safe")
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"Fallback policy root must be a mapping: {path}")
    policy = FallbackPolicy.model_validate(raw)
    if set(policy.precedence) != {"no_chain", "low_confidence", "weak_only"}:
        raise ValueError("Fallback policy precedence must cover all three degradation classes")
    return policy


def measure_traversal(result: TraversalResult) -> DegradationMetrics:
    """Extract raw numeric measures from a TraversalResult."""
    if not result.ok:
        raise ValueError(f"Cannot assess failed traversal: {result.error}")

    edges = result.edges
    confs = [parse_confidence(e.confidence) for e in edges]
    known = [c for c in confs if c is not None]
    strengths = [e.strength for e in edges]
    max_hops_reached = max((e.hop_depth for e in edges if e.expandable), default=0)
    return DegradationMetrics(
        n_edges=len(edges),
        n_events=len(result.events),
        n_expandable=sum(1 for e in edges if e.expandable),
        max_confidence=max(known) if known else None,
        min_confidence=min(known) if known else None,
        n_unknown_confidence=len(confs) - len(known),
        all_weak=bool(edges) and all(s in ("weak", "pending") for s in strengths),
        hops=max_hops_reached,
    )


def assess_degradation(
    result: TraversalResult,
    policy: FallbackPolicy,
) -> DegradationAssessment:
    """Classify causal chain quality into M1-11 degradation classes with actionable text."""
    metrics = measure_traversal(result)
    matched: list[DegradationClass] = []
    warnings: list[str] = []

    no_chain_spec = policy.classes["no_chain"]
    if no_chain_spec.enabled and metrics.n_edges == 0:
        matched.append(DegradationClass.NO_CHAIN)

    low_conf_spec = policy.classes["low_confidence"]
    threshold = low_conf_spec.threshold if low_conf_spec.threshold is not None else 0.6
    if low_conf_spec.enabled and metrics.n_edges > 0:
        val = (
            metrics.min_confidence
            if low_conf_spec.metric == "min_confidence"
            else metrics.max_confidence
        )
        if val is None or val < threshold:
            matched.append(DegradationClass.LOW_CONFIDENCE)
            if val is None:
                warnings.append("All visited edges lack valid numeric confidence")

    weak_spec = policy.classes["weak_only"]
    if (
        weak_spec.enabled
        and metrics.n_edges > 0
        and metrics.all_weak
        and metrics.hops >= weak_spec.min_hops
    ):
        matched.append(DegradationClass.WEAK_ONLY)

    winner = DegradationClass.NONE
    for cls_name in policy.precedence:
        candidate = DegradationClass(cls_name)
        if candidate in matched:
            winner = candidate
            break

    statement = ""
    if winner != DegradationClass.NONE:
        spec = policy.classes[winner.value]  # type: ignore[index]
        tpl = spec.statement
        if winner == DegradationClass.LOW_CONFIDENCE and metrics.max_confidence is None:
            tpl = spec.statement_unknown or spec.statement
        statement = tpl.format(
            n_edges=metrics.n_edges,
            n_events=metrics.n_events,
            max_confidence=metrics.max_confidence,
            min_confidence=metrics.min_confidence,
            threshold=threshold,
            hops=metrics.hops,
        )

    return DegradationAssessment(
        degraded=winner != DegradationClass.NONE,
        degradation_class=winner,
        matched_classes=matched,
        statement=statement,
        metrics=metrics,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 阶段 1C：M1-11 QA 降级语义守卫（严格保护 why() 契约不变）
# ---------------------------------------------------------------------------

_CAUSAL_DIRECT_EDGE_TYPES = frozenset(("cause", "trigger"))


def is_valid_causal_edge(
    edge: CausalEdge | TraversedEdge,
    *,
    conf_gate: float = 0.6,
) -> bool:
    """判定单条边是否构成 QA 层的有效强因果/覆盖证据。

    严格口径：
    - 仅 `cause / trigger`（非 weak/pending 且 confidence > conf_gate）
      或显式 `strong supersede`（strength == "strong" 且 confidence > conf_gate）计为有效；
    - 单跳 `weak/evolve`、`pending` 及非因果边绝不计为有效因果证据。
    """
    edge_type = str(edge.type or "").strip().lower()
    strength = str(edge.strength or "").strip().lower()
    conf = parse_confidence(edge.confidence)
    if conf is None or conf <= conf_gate:
        return False
    if strength in (EdgeStrength.WEAK.value, EdgeStrength.PENDING.value):
        return False
    if edge_type in _CAUSAL_DIRECT_EDGE_TYPES:
        return True
    if edge_type == "supersede":
        return strength == EdgeStrength.STRONG.value
    return False


def has_valid_causal_evidence(
    edges: Sequence[CausalEdge | TraversedEdge],
    *,
    conf_gate: float = 0.6,
) -> bool:
    """检查边集合中是否至少存在一条有效强因果（cause/trigger）或强 supersede 边。"""
    return any(is_valid_causal_edge(e, conf_gate=conf_gate) for e in edges)


def assess_qa_degradation(
    primary_traversal: TraversalResult | None,
    all_edges: Sequence[TraversedEdge],
    policy: FallbackPolicy,
    *,
    conf_gate: float = 0.6,
    total_events: int | None = None,
) -> tuple[DegradationAssessment, bool]:
    """QA 层专用 M1-11 降级评估守卫。

    与 `assess_degradation()`（供 `why()` 使用，保持 100% 不变）分离：
    1. 聚合全锚点边集评估整题因果证据充分度，不再机械只看 anchors[0]；
    2. 严守降级语义：单跳 `weak/evolve`、`pending` 或纯 `evolve/resolve` 边
       绝不解除降级状态，必须仍判为降级（`weak_only` / `low_confidence` / `no_chain`）。
    """
    edges_pool: list[TraversedEdge] = list(all_edges)
    if not edges_pool and primary_traversal is not None and primary_traversal.ok:
        edges_pool = list(primary_traversal.edges)

    n_events = (
        total_events
        if total_events is not None
        else (len(primary_traversal.events) if primary_traversal and primary_traversal.ok else 0)
    )
    confs = [parse_confidence(e.confidence) for e in edges_pool]
    known = [c for c in confs if c is not None]
    strengths = [str(e.strength or "").strip().lower() for e in edges_pool]
    max_hops_reached = max((e.hop_depth for e in edges_pool if e.expandable), default=0)
    all_weak = bool(edges_pool) and all(
        s in (EdgeStrength.WEAK.value, EdgeStrength.PENDING.value) for s in strengths
    )

    metrics = DegradationMetrics(
        n_edges=len(edges_pool),
        n_events=n_events,
        n_expandable=sum(1 for e in edges_pool if e.expandable),
        max_confidence=max(known) if known else None,
        min_confidence=min(known) if known else None,
        n_unknown_confidence=len(confs) - len(known),
        all_weak=all_weak,
        hops=max_hops_reached,
    )

    sufficient = has_valid_causal_evidence(edges_pool, conf_gate=conf_gate)
    if sufficient:
        return (
            DegradationAssessment(
                degraded=False,
                degradation_class=DegradationClass.NONE,
                matched_classes=[],
                statement="",
                metrics=metrics,
                warnings=[],
            ),
            True,
        )

    matched: list[DegradationClass] = []
    warnings: list[str] = []

    no_chain_spec = policy.classes["no_chain"]
    low_conf_spec = policy.classes["low_confidence"]
    weak_spec = policy.classes["weak_only"]
    threshold = low_conf_spec.threshold if low_conf_spec.threshold is not None else conf_gate

    if not edges_pool:
        if no_chain_spec.enabled:
            matched.append(DegradationClass.NO_CHAIN)
    else:
        val = (
            metrics.min_confidence
            if low_conf_spec.metric == "min_confidence"
            else metrics.max_confidence
        )
        if low_conf_spec.enabled and (val is None or val < threshold):
            matched.append(DegradationClass.LOW_CONFIDENCE)
            if val is None:
                warnings.append("All visited edges lack valid numeric confidence")

        if weak_spec.enabled and metrics.all_weak:
            matched.append(DegradationClass.WEAK_ONLY)
            if metrics.hops < weak_spec.min_hops:
                warnings.append(
                    "QA M1-11 守卫：仅存在单跳/未展开弱关联边"
                    "（无强 cause/trigger/supersede 边），保持降级"
                )

        # 若存在强边但全部属于非因果类型（如 evolve/resolve）或置信度恰好压线 conf_gate，
        # 绝不允许逃逸为 NONE，强制归入 no_chain / low_confidence / weak_only
        if not matched:
            if metrics.max_confidence is not None and metrics.max_confidence <= conf_gate:
                matched.append(DegradationClass.LOW_CONFIDENCE)
            elif all_weak:
                matched.append(DegradationClass.WEAK_ONLY)
            else:
                matched.append(DegradationClass.NO_CHAIN)
                warnings.append(
                    "QA M1-11 守卫：图谱仅发现非因果关联边，未找到有效强 cause/trigger/supersede 链"
                )

    winner = DegradationClass.NO_CHAIN
    for cls_name in policy.precedence:
        candidate = DegradationClass(cls_name)
        if candidate in matched:
            winner = candidate
            break

    spec = policy.classes[winner.value]  # type: ignore[index]
    tpl = spec.statement
    if winner == DegradationClass.LOW_CONFIDENCE and metrics.max_confidence is None:
        tpl = spec.statement_unknown or spec.statement
    statement = tpl.format(
        n_edges=metrics.n_edges,
        n_events=metrics.n_events,
        max_confidence=metrics.max_confidence,
        min_confidence=metrics.min_confidence,
        threshold=threshold,
        hops=metrics.hops,
    )

    return (
        DegradationAssessment(
            degraded=True,
            degradation_class=winner,
            matched_classes=matched,
            statement=statement,
            metrics=metrics,
            warnings=warnings,
        ),
        False,
    )


# ---------------------------------------------------------------------------
# 阶段 1C：《时序覆盖消歧决策真值表》纯领域实现 (T1 - T7)
# ---------------------------------------------------------------------------

StateBasis = Literal[
    "explicit_edge",
    "value_chain",
    "temporal_override",
    "same_day_order",
    "conflict",
    "unknown_ref",
    "standalone",
]

_ISO_YMD_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_CN_YMD_RE = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"
)
_CN_MD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_SHORT_MD_RE = re.compile(
    r"(?<![A-Za-z0-9-])(0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])(?![A-Za-z0-9-])"
)
_EXACT_DOT_MD_RE = re.compile(r"^(0?[1-9]|1[0-2])\.(0?[1-9]|[12]\d|3[01])$")
_WEEKDAY_TOKEN_RE = re.compile(r"(?:星期|周)([一二三四五六日天])")
_VALUE_PERIOD_MARKERS: tuple[str, ...] = (
    "凌晨",
    "早上",
    "上午",
    "中午",
    "下午",
    "傍晚",
    "晚上",
    "今晚",
)
_SUBDAY_TIME_RE = re.compile(r"(?:T|\s)(\d{1,2}):(\d{2})(?::(\d{2}))?")
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")
_VALUE_NORM_RE = re.compile(r"[\s，。！？、；：（）()【】「」『』.,;:!?\"'`~·—\-_]+")
_SUBJECT_PREFIX_RE = re.compile(
    r"^(?:本周|本次|本期|今天|今晚|明天|原定|当前|目前|最新|这次|上次|下次|这周|下周|该)"
)

_EMPTY_VALUE_TOKENS = frozenset(
    ("无", "空", "未知", "未定", "暂无", "待定", "none", "null", "unknown", "na", "n/a")
)
_GENERIC_SUBJECTS = frozenset(("团队", "项目组", "大家", "系统", "会议", "周会", "群聊"))

_REVISION_MARKERS: tuple[str, ...] = (
    "改为",
    "改到",
    "改期",
    "改成",
    "修改",
    "变更",
    "取消",
    "撤销",
    "推迟",
    "延期",
    "提前",
    "调整",
    "切换",
    "替换",
    "替代",
    "升级",
    "降级",
    "回滚",
    "废除",
    "弃用",
    "回收",
    "失效",
    "停止",
    "终止",
    "暂停",
    "下线",
    "纠正",
    "更正",
    "改用",
    "重设",
    "更新",
    "重新安排",
    "改由",
    "换人",
    "顶替",
    "replaced",
    "changed",
    "cancelled",
    "canceled",
    "postponed",
    "rescheduled",
    "updated",
    "switched",
    "superseded",
)

_TERMINAL_MARKERS: tuple[str, ...] = (
    "取消",
    "撤销",
    "废除",
    "弃用",
    "回收",
    "失效",
    "停止",
    "终止",
    "暂停",
    "下线",
    "不再",
    "作废",
    "cancelled",
    "canceled",
    "revoked",
    "expired",
    "deprecated",
)

_SCHEDULE_OBJECT_MARKERS: tuple[str, ...] = (
    "时间",
    "日期",
    "日程",
    "排期",
    "时间窗口",
    "发版窗口",
    "会议时间",
    "例会时间",
    "评审时间",
    "值班",
    "周会",
    "例会",
)

_SCHEDULE_ACTION_MARKERS: tuple[str, ...] = (
    "改期",
    "推迟",
    "延期",
    "提前",
    "定在",
    "改到",
    "暂定",
    "重新安排",
)

# 通用汉语/英文时段顺序线索（仅用于事件来源/语料元数据中的发言时段，严禁读目标日程内容）
_SUBDAY_PERIOD_RANKS: tuple[tuple[str, int], ...] = (
    ("凌晨", 0),
    ("清晨", 1),
    ("早晨", 1),
    ("早上", 1),
    ("早间", 1),
    ("晨会", 1),
    ("上午", 2),
    ("会前", 2),
    ("中午", 3),
    ("午间", 3),
    ("下午", 4),
    ("会后", 5),
    ("傍晚", 5),
    ("晚上", 6),
    ("晚间", 6),
    ("夜间", 6),
    ("morning", 1),
    ("afternoon", 4),
    ("evening", 6),
)


def _norm_value(text: str | None) -> str:
    if not text:
        return ""
    return _VALUE_NORM_RE.sub("", text).casefold()


def _is_meaningful_value(text: str | None) -> bool:
    nv = _norm_value(text)
    return len(nv) >= 1 and nv not in _EMPTY_VALUE_TOKENS


def _char_bigrams(norm_text: str) -> set[str]:
    if len(norm_text) < 2:
        return {norm_text} if norm_text else set()
    return {norm_text[i : i + 2] for i in range(len(norm_text) - 1)}


def _bigram_dice(a: str, b: str) -> float:
    """对称 Dice 2-gram 相似度（自带长度惩罚，防止短泛词误匹配长专名）。"""
    na, nb = _norm_value(a), _norm_value(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ga, gb = _char_bigrams(na), _char_bigrams(nb)
    total = len(ga) + len(gb)
    return (2.0 * len(ga & gb) / total) if total > 0 else 0.0


def _valid_iso_ymd(year: int, month: int, day: int) -> str | None:
    try:
        datetime(year, month, day)
    except ValueError:
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def _extract_year_from_str(text: str | None) -> int | None:
    if not text:
        return None
    m = _ISO_YMD_RE.search(text)
    if m and _valid_iso_ymd(int(m.group(1)), int(m.group(2)), int(m.group(3))):
        return int(m.group(1))
    m = _CN_YMD_RE.search(text)
    if m and _valid_iso_ymd(int(m.group(1)), int(m.group(2)), int(m.group(3))):
        return int(m.group(1))
    return None


def _parse_date_to_iso(
    raw: str | None,
    *,
    fallback_year: int | None = None,
    allow_short_md: bool = True,
) -> tuple[str | None, int | None]:
    """解析日期字符串为 (YYYY-MM-DD, 分钟级时刻或None)，支持相对月日 + 参数化年份。

    自由正文请传 `allow_short_md=False`，防小数/版本号/比值（如 1.5秒、3.11、3/5）误判日期。
    """
    if not raw:
        return None, None
    s = str(raw).strip()
    if not s or s.lower() == "unknown":
        return None, None

    subday_min: int | None = None
    tm = _SUBDAY_TIME_RE.search(s)
    if tm:
        hh, mm = int(tm.group(1)), int(tm.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            subday_min = hh * 60 + mm

    m = _ISO_YMD_RE.search(s)
    if m:
        iso = _valid_iso_ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            return iso, subday_min

    m = _CN_YMD_RE.search(s)
    if m:
        iso = _valid_iso_ymd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            return iso, subday_min

    if fallback_year is not None:
        m = _CN_MD_RE.search(s)
        if m:
            iso = _valid_iso_ymd(fallback_year, int(m.group(1)), int(m.group(2)))
            if iso:
                return iso, subday_min
        if allow_short_md:
            m = _SHORT_MD_RE.search(s)
            if m:
                iso = _valid_iso_ymd(fallback_year, int(m.group(1)), int(m.group(2)))
                if iso:
                    return iso, subday_min
            m = _EXACT_DOT_MD_RE.match(s)
            if m:
                iso = _valid_iso_ymd(fallback_year, int(m.group(1)), int(m.group(2)))
                if iso:
                    return iso, subday_min

    return None, None


def _has_revision_semantics(ev: Event) -> bool:
    ev_type = str(ev.type or "").strip().lower()
    if ev_type in ("change", "bugfix"):
        return True
    if _is_meaningful_value(ev.before):
        return True
    combined = " ".join(
        str(x) for x in (ev.action, ev.object, ev.after, ev.reason) if x
    ).casefold()
    return any(mk in combined for mk in _REVISION_MARKERS)


def _has_terminal_semantics(ev: Event) -> bool:
    combined = " ".join(str(x) for x in (ev.action, ev.object, ev.after) if x).casefold()
    return any(mk in combined for mk in _TERMINAL_MARKERS)


def _detect_subday_period(ev: Event) -> int | None:
    """仅从事件来源元数据（corpus / evidence_ref）提取发言时段序号，绝不误读目标日程内容。"""
    probe = " ".join(str(x) for x in (ev.corpus, ev.evidence_ref) if x).casefold()
    if not probe:
        return None
    ranks = [rank for kw, rank in _SUBDAY_PERIOD_RANKS if kw in probe]
    if not ranks:
        return None
    # 若同一来源标签同时含多个冲突时段则不强判
    if max(ranks) - min(ranks) >= 3:
        return None
    return max(ranks)


def _is_schedule_event(ev: Event) -> bool:
    ev_type = str(ev.type or "").strip().lower()
    if ev_type == "schedule":
        return True
    obj_text = ev.object or ""
    act_text = ev.action or ""
    if any(mk in obj_text for mk in _SCHEDULE_OBJECT_MARKERS):
        return True
    if any(mk in act_text for mk in _SCHEDULE_ACTION_MARKERS):
        return True
    if ev_type == "meeting":
        # 仅携带明确排期值或修订/终结语义的会议记录才视作日程状态槽位，排除空洞的“会议结束”
        return (
            _is_meaningful_value(ev.after)
            or _has_revision_semantics(ev)
            or _has_terminal_semantics(ev)
        )
    return False


def _values_match(old_val: str | None, new_before: str | None) -> bool:
    """规范化值域匹配（带数字、星期与时段边界保护，避免 100ms≈1000ms 或周三≈周四误匹配）。"""
    if not _is_meaningful_value(old_val) or not _is_meaningful_value(new_before):
        return False
    na = _norm_value(old_val)
    nb = _norm_value(new_before)
    if not na or not nb:
        return False
    if na == nb:
        return True

    # 1) 数字严格一致性校验：防止 "100ms" 匹配 "1000ms" / "200ms(原100ms)" 或 "方案1" 匹配 "方案"
    nums_a = set(_NUMBER_TOKEN_RE.findall(old_val or ""))
    nums_b = set(_NUMBER_TOKEN_RE.findall(new_before or ""))
    if bool(nums_a) != bool(nums_b):
        return False
    if nums_a and nums_b and nums_a != nums_b:
        return False

    # 2) 星期与粗时段一致性校验：防止 "本周三下午3点30分" 误匹配 "本周四下午3点30分"
    wd_a = {"日" if m == "天" else m for m in _WEEKDAY_TOKEN_RE.findall(old_val or "")}
    wd_b = {"日" if m == "天" else m for m in _WEEKDAY_TOKEN_RE.findall(new_before or "")}
    if wd_a and wd_b and wd_a != wd_b:
        return False

    per_a = {p for p in _VALUE_PERIOD_MARKERS if p in (old_val or "")}
    per_b = {p for p in _VALUE_PERIOD_MARKERS if p in (new_before or "")}
    if per_a and per_b and per_a != per_b:
        return False

    shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
    len_ratio = len(shorter) / len(longer)
    if (
        len(shorter) >= 2
        and shorter in longer
        and (len_ratio >= 0.50 or (bool(nums_a) and len_ratio >= 0.35))
    ):
        return True

    return len(shorter) >= 3 and _bigram_dice(old_val or "", new_before or "") >= 0.75


def _strip_subject_prefix(norm_subj: str) -> str:
    stripped = _SUBJECT_PREFIX_RE.sub("", norm_subj)
    return stripped if len(stripped) >= 2 else norm_subj


def is_same_topic_event(e1: Event, e2: Event) -> bool:
    """纯领域公共判定：两事件是否属于同一主题/状态槽位（供状态消歧与同源过滤共用）。"""
    return _events_same_topic(e1, e2)[0]


def _events_same_topic(e1: Event, e2: Event) -> tuple[bool, bool]:
    """判定两事件是否属于同一主题/槽位，返回 (is_same_topic, is_strict_same_slot)。"""
    s1 = _strip_subject_prefix(_norm_value(e1.subject))
    s2 = _strip_subject_prefix(_norm_value(e2.subject))
    o1, o2 = _norm_value(e1.object), _norm_value(e2.object)

    same_subj = bool(s1 and s2 and s1 == s2)
    min_s, max_s = (len(s1), len(s2)) if len(s1) <= len(s2) else (len(s2), len(s1))
    sim_subj = bool(
        s1
        and s2
        and (
            same_subj
            or (min_s >= 2 and (min_s / max_s) >= 0.60 and (s1 in s2 or s2 in s1))
            or _bigram_dice(s1, s2) >= 0.72
        )
    )
    same_obj = bool(o1 and o2 and o1 == o2)
    min_o, max_o = (len(o1), len(o2)) if len(o1) <= len(o2) else (len(o2), len(o1))
    sim_obj = bool(
        o1
        and o2
        and (
            same_obj
            or (min_o >= 2 and (min_o / max_o) >= 0.50 and (o1 in o2 or o2 in o1))
            or _bigram_dice(o1, o2) >= 0.55
        )
    )

    if same_subj and (same_obj or (not o1 and not o2)):
        return True, True
    if same_subj and sim_obj:
        return True, True
    if same_subj and (not o1 or not o2):
        return True, False
    if sim_subj and _is_schedule_event(e1) and _is_schedule_event(e2):
        return True, True
    if sim_subj and same_obj and len(o1) >= 2:
        return True, True
    if same_obj and len(o1) >= 2 and (
        not s1 or not s2 or s1 in _GENERIC_SUBJECTS or s2 in _GENERIC_SUBJECTS
    ):
        return True, True
    if sim_subj and sim_obj and min_s >= 2 and min_o >= 2:
        return True, False
    return False, False


def _is_value_chain_override(
    e1: Event,
    e2: Event,
    *,
    has_link_between: bool = False,
) -> bool:
    """T2：规范化值域闭环判定（E1.after ≈ E2.before 且 E2 引入新值或终结状态）。"""
    if not _is_meaningful_value(e2.before):
        return False
    # 要求 E2 确实给出不同新值或显式终结语义
    if _is_meaningful_value(e2.after):
        if _norm_value(e2.after) == _norm_value(e2.before) and not _has_terminal_semantics(e2):
            return False
    elif not _has_terminal_semantics(e2):
        return False

    old_candidates: list[str] = []
    if _is_meaningful_value(e1.after):
        old_candidates.append(e1.after or "")
    elif _is_meaningful_value(e1.object) and len(_norm_value(e1.object)) >= 2:
        old_candidates.append(e1.object or "")

    if not any(_values_match(cand, e2.before) for cand in old_candidates):
        return False

    # 主题防串台：若双方都无连接且主题完全不相关，仅当旧值高度特异（len>=4）才放行
    same_topic, _ = _events_same_topic(e1, e2)
    if same_topic or has_link_between:
        return True
    s1, s2 = _norm_value(e1.subject), _norm_value(e2.subject)
    if not s1 or not s2:
        return True
    return len(_norm_value(e2.before)) >= 4 and (
        _bigram_dice(e1.subject or "", e2.subject or "") >= 0.40
        or _bigram_dice(e1.object or "", e2.object or "") >= 0.40
    )


def _event_state_differs(e1: Event, e2: Event) -> bool:
    """判断两个同主题事件是否表达了实质不同的状态值。"""
    if _has_terminal_semantics(e2) != _has_terminal_semantics(e1):
        return True
    a1, a2 = _norm_value(e1.after), _norm_value(e2.after)
    if a1 and a2:
        return a1 != a2
    if a2 and not a1:
        o1 = _norm_value(e1.object)
        return not o1 or a2 != o1
    o1, o2 = _norm_value(e1.object), _norm_value(e2.object)
    if o1 and o2 and o1 != o2:
        return True
    return _has_revision_semantics(e2)


def _detect_cycle_nodes(nodes: Sequence[str], adj: Mapping[str, set[str]]) -> set[str]:
    """检测有向覆盖图中的所有环路节点（用于 T7 环路冲突保护）。"""
    in_cycle: set[str] = set()
    node_set = set(nodes)
    for start in nodes:
        visited: set[str] = set()
        stack = list(adj.get(start, ()))
        while stack:
            cur = stack.pop()
            if cur == start:
                in_cycle.add(start)
                break
            if cur in visited or cur not in node_set:
                continue
            visited.add(cur)
            stack.extend(adj.get(cur, ()))
    return in_cycle


def resolve_temporal_states(
    events: Sequence[Event],
    edges: Sequence[CausalEdge | TraversedEdge] = (),
    *,
    source_ts_map: Mapping[str, str] | None = None,
    chunk_order_map: Mapping[str, tuple[int, int]] | None = None,
    default_year: int | None = 2026,
    conf_gate: float = 0.6,
) -> list[StateResolution]:
    """实现《时序覆盖消歧决策真值表》(T1–T7)，返回每个事件的确定性状态裁决。

    优先级体系：
    - P1 (T1): 显式 `strong supersede` 边（校验 effective_ts 非逆序，支持传递链）
    - P2 (T2): 隐式规范化值域闭环（`E1.after ≈ E2.before` 且 `E2` 产生新值/终结状态）
    - P3 (T3/T5): 发言日 `source_ts` 优先于日程日 `event.ts`，并支持参数化 `default_year`
    - P4 (T6): 同日并发按 `(effective_ts, subday, chunk_index, char_start, event_id)` 有序覆盖
    - T4: `ts == "unknown"` 无闭环/显式边时不得覆盖已知日期事件，标为 `PARALLEL_REF`
    - T7: 环路或同日不同源等权互斥冲突不强判单胜者，标为 `CONFLICT_UNRESOLVED`
    """
    unique_events: list[Event] = []
    events_by_id: dict[str, Event] = {}
    for ev in events:
        if ev.id not in events_by_id:
            events_by_id[ev.id] = ev
            unique_events.append(ev)

    if not unique_events:
        return []

    src_map = source_ts_map or {}
    ord_map = chunk_order_map or {}

    # T5：优先使用上下文已知年份推算相对月日，无上下文年份时再回退参数化 default_year
    year_counter: Counter[int] = Counter()
    for ev in unique_events:
        y = _extract_year_from_str(ev.ts)
        if y is not None:
            year_counter[y] += 1
    for raw_ts in src_map.values():
        y = _extract_year_from_str(raw_ts)
        if y is not None:
            year_counter[y] += 1
    inferred_year: int | None = None
    if year_counter:
        inferred_year = max(year_counter.items(), key=lambda item: (item[1], item[0]))[0]
    fallback_year = inferred_year if inferred_year is not None else default_year

    # 计算每个事件的 effective_ts、原始 ev_ts、子日时刻与文档顺序
    eff_ts: dict[str, str] = {}
    ev_own_ts: dict[str, str | None] = {}
    src_ts_resolved: dict[str, str | None] = {}
    subday_min_map: dict[str, int | None] = {}
    subday_period_map: dict[str, int | None] = {}
    order_tuple: dict[str, tuple[int, int]] = {}
    has_explicit_order: dict[str, bool] = {}

    for ev in unique_events:
        own_iso, own_min = _parse_date_to_iso(
            ev.ts, fallback_year=fallback_year, allow_short_md=True
        )
        raw_src = src_map.get(ev.id)
        if raw_src is None and ev.source_hash:
            raw_src = src_map.get(ev.source_hash)
        src_iso, src_min = _parse_date_to_iso(
            raw_src, fallback_year=fallback_year, allow_short_md=True
        )

        ev_own_ts[ev.id] = own_iso
        src_ts_resolved[ev.id] = src_iso

        if src_iso is not None:
            # T3 / T4：明确发言日 source_ts 优先于日程日 event.ts，亦优先恢复 unknown
            eff_ts[ev.id] = src_iso
            subday_min_map[ev.id] = src_min if src_min is not None else own_min
        elif own_iso is not None:
            eff_ts[ev.id] = own_iso
            subday_min_map[ev.id] = own_min
        else:
            # T4 次级回退：仅从自由文本解析完整年月日或中文月日（禁用裸小数/分数误解析）
            text_iso, text_min = _parse_date_to_iso(
                ev.search_text(), fallback_year=fallback_year, allow_short_md=False
            )
            if text_iso is not None:
                eff_ts[ev.id] = text_iso
                subday_min_map[ev.id] = text_min
            else:
                eff_ts[ev.id] = "unknown"
                subday_min_map[ev.id] = None

        subday_period_map[ev.id] = _detect_subday_period(ev)

        if ev.id in ord_map:
            order_tuple[ev.id] = (int(ord_map[ev.id][0]), int(ord_map[ev.id][1]))
            has_explicit_order[ev.id] = True
        elif ev.source_hash and ev.source_hash in ord_map:
            order_tuple[ev.id] = (
                int(ord_map[ev.source_hash][0]),
                int(ord_map[ev.source_hash][1]),
            )
            has_explicit_order[ev.id] = True
        else:
            order_tuple[ev.id] = (0, 0)
            has_explicit_order[ev.id] = False

    def _can_order_same_day_by_chunk(e1: Event, e2: Event) -> bool:
        """仅同源文档或双方均无 source_hash 且显式给出不同序时，才允许比较 chunk_order_map。"""
        if e1.source_hash and e2.source_hash:
            return e1.source_hash == e2.source_hash
        if not e1.source_hash and not e2.source_hash:
            return (
                has_explicit_order[e1.id]
                and has_explicit_order[e2.id]
                and order_tuple[e1.id] != order_tuple[e2.id]
            )
        return False

    def _is_strictly_after(later_id: str, earlier_id: str) -> bool:
        """判定 later_id 在确定性有效时间/同源文档序上严格晚于 earlier_id。"""
        t_lat, t_ear = eff_ts[later_id], eff_ts[earlier_id]
        if t_lat == "unknown" or t_ear == "unknown":
            return False
        if t_lat != t_ear:
            return t_lat > t_ear
        m_lat, m_ear = subday_min_map[later_id], subday_min_map[earlier_id]
        if m_lat is not None and m_ear is not None and m_lat != m_ear:
            return m_lat > m_ear
        e_lat, e_ear = events_by_id[later_id], events_by_id[earlier_id]
        if _can_order_same_day_by_chunk(e_lat, e_ear):
            o_lat, o_ear = order_tuple[later_id], order_tuple[earlier_id]
            if o_lat != o_ear:
                return o_lat > o_ear
        return False

    # 记录任意两事件间是否存在已知图边（含 weak/pending，供 T2 主题校验辅助）
    linked_pairs: set[tuple[str, str]] = set()
    for edge in edges:
        if edge.from_event in events_by_id and edge.to_event in events_by_id:
            linked_pairs.add((edge.from_event, edge.to_event))
            linked_pairs.add((edge.to_event, edge.from_event))

    # 覆盖边字典：(old_id, new_id) -> (priority, basis, note)
    override_edges: dict[tuple[str, str], tuple[int, StateBasis, str]] = {}

    def _register_override(
        old_id: str,
        new_id: str,
        priority: int,
        basis: StateBasis,
        note: str,
    ) -> None:
        if old_id == new_id:
            return
        existing = override_edges.get((old_id, new_id))
        if existing is None or priority < existing[0]:
            override_edges[(old_id, new_id)] = (priority, basis, note)

    # ---- P1 (T1)：显式 strong supersede 边（校验 effective_ts 与同源序非逆序）----
    for edge in edges:
        u, v = edge.from_event, edge.to_event
        if u not in events_by_id or v not in events_by_id or u == v:
            continue
        if str(edge.type or "").strip().lower() != "supersede":
            continue
        if not is_valid_causal_edge(edge, conf_gate=conf_gate):
            continue
        # 校验时间与同源文档序非逆序（拦截因日程日倒置产生的反边，交由 T3 纠正）
        if _is_strictly_after(u, v):
            continue
        _register_override(u, v, 1, "explicit_edge", f"显式强覆盖边 {u} → {v}")

    # ---- P2 (T2)：隐式规范化值域闭环（E1.after ≈ E2.before）----
    for i, e1 in enumerate(unique_events):
        for j, e2 in enumerate(unique_events):
            if i == j:
                continue
            if (e1.id, e2.id) in override_edges:
                continue
            has_link = (e1.id, e2.id) in linked_pairs
            if not _is_value_chain_override(e1, e2, has_link_between=has_link):
                continue
            # T4 允许 unknown 通过 T2 值域闭环覆盖已知日期，但不允许已知时间或同日文档序严格倒流
            if _is_strictly_after(e1.id, e2.id):
                continue
            _register_override(
                e1.id,
                e2.id,
                2,
                "value_chain",
                f"值域闭环（{e1.id}.after 承接至 {e2.id}.before）",
            )

    # ---- P3 (T3) 与 P4 (T6) 与 T7（同日等权冲突）----
    equal_conflict_pairs: set[tuple[str, str]] = set()
    n_ev = len(unique_events)
    for i in range(n_ev):
        for j in range(i + 1, n_ev):
            e1, e2 = unique_events[i], unique_events[j]
            if (e1.id, e2.id) in override_edges or (e2.id, e1.id) in override_edges:
                continue

            ts1, ts2 = eff_ts[e1.id], eff_ts[e2.id]
            # T4：若任一事件 effective_ts 仍为 unknown，且未命中 P1/P2，绝不允许凭空覆盖已知日期
            if ts1 == "unknown" or ts2 == "unknown":
                continue

            same_topic, strict_slot = _events_same_topic(e1, e2)
            if not same_topic:
                continue

            # 跨日期场景（T3）
            if ts1 != ts2:
                older, newer = (e1, e2) if ts1 < ts2 else (e2, e1)
                if not _event_state_differs(older, newer):
                    continue
                # 后序事件必须具备明确的新状态值或修订/终结语义（排除空洞的“会议结束”误覆盖）
                if not (
                    _is_meaningful_value(newer.after)
                    or _has_revision_semantics(newer)
                    or _has_terminal_semantics(newer)
                ):
                    continue
                # 常规历史会议召开记录（无状态值且新事件无修订/改期语义）不视为被后续例会覆盖
                if (
                    str(older.type or "").strip().lower() == "meeting"
                    and not _is_meaningful_value(older.after)
                    and not _has_revision_semantics(newer)
                ):
                    continue
                # 检查是否发生发言日 vs 日程日反转
                own_old, own_new = ev_own_ts[older.id], ev_own_ts[newer.id]
                ts_reversed = bool(own_old and own_new and own_old > own_new)
                if ts_reversed or _has_revision_semantics(newer) or strict_slot:
                    note = (
                        f"发言日 {eff_ts[newer.id]} 晚于 {eff_ts[older.id]}（修正日程日倒置）"
                        if ts_reversed
                        else f"时序更新（{eff_ts[older.id]} → {eff_ts[newer.id]}）"
                    )
                    _register_override(older.id, newer.id, 3, "temporal_override", note)
                continue

            # 同日场景（T6 vs T7）
            if not _event_state_differs(e1, e2):
                continue

            # 1) 精确子日时刻（HH:MM）
            m1, m2 = subday_min_map[e1.id], subday_min_map[e2.id]
            if m1 is not None and m2 is not None and m1 != m2:
                older, newer = (e1, e2) if m1 < m2 else (e2, e1)
                if _has_revision_semantics(newer) or (
                    strict_slot and _is_meaningful_value(newer.after)
                ):
                    _register_override(
                        older.id,
                        newer.id,
                        4,
                        "same_day_order",
                        f"同日时刻先后覆盖（{older.id} → {newer.id}）",
                    )
                    continue

            # 2) 同源或双方无 source_hash 且有显式 chunk_order_map 的确定性序
            if _can_order_same_day_by_chunk(e1, e2):
                ord1, ord2 = order_tuple[e1.id], order_tuple[e2.id]
                key1 = (ts1, ord1[0], ord1[1], e1.id)
                key2 = (ts2, ord2[0], ord2[1], e2.id)
                older, newer = (e1, e2) if key1 < key2 else (e2, e1)
                if _has_revision_semantics(newer) or (
                    strict_slot and _is_meaningful_value(newer.after)
                ):
                    _register_override(
                        older.id,
                        newer.id,
                        4,
                        "same_day_order",
                        f"同日文档序覆盖（{older.id} → {newer.id}）",
                    )
                    continue

            # 3) 不同源但来源标签（corpus/evidence_ref）有明确早晚时段先后且后序含修订语义
            p1, p2 = subday_period_map[e1.id], subday_period_map[e2.id]
            if p1 is not None and p2 is not None and p1 != p2:
                older, newer = (e1, e2) if p1 < p2 else (e2, e1)
                if _has_revision_semantics(newer):
                    _register_override(
                        older.id,
                        newer.id,
                        4,
                        "same_day_order",
                        f"同日时段先后覆盖（{older.id} → {newer.id}）",
                    )
                    continue

            # 4) T7：同日不同源、无 before 值域承接、无明确先后依据 -> 等权冲突，绝不静默裁决单胜者
            equal_conflict_pairs.add((min(e1.id, e2.id), max(e1.id, e2.id)))

    # 解决双向优先级不等的成对边（高优先级胜出；同优先级留给环路检测判冲突）
    cleaned_edges: dict[tuple[str, str], tuple[int, StateBasis, str]] = {}
    for (u, v), info in override_edges.items():
        rev = override_edges.get((v, u))
        if rev is not None and info[0] > rev[0]:
            continue
        cleaned_edges[(u, v)] = info

    # ---- T7：环路检测 ----
    adj: dict[str, set[str]] = {ev.id: set() for ev in unique_events}
    rev_adj: dict[str, set[str]] = {ev.id: set() for ev in unique_events}
    for u, v in cleaned_edges:
        adj[u].add(v)
        rev_adj[v].add(u)
    cycle_nodes = _detect_cycle_nodes([ev.id for ev in unique_events], adj)

    # 从有向图中剔除环路内部边，避免传递收敛死循环
    dag_edges: dict[tuple[str, str], tuple[int, StateBasis, str]] = {
        (u, v): info
        for (u, v), info in cleaned_edges.items()
        if not (u in cycle_nodes and v in cycle_nodes)
    }
    dag_adj: dict[str, list[str]] = {ev.id: [] for ev in unique_events}
    dag_in: dict[str, list[str]] = {ev.id: [] for ev in unique_events}
    for u, v in dag_edges:
        dag_adj[u].append(v)
        dag_in[v].append(u)

    def _event_rank_key(eid: str) -> tuple[int, str, int, int, str]:
        ts = eff_ts[eid]
        c_idx, c_start = order_tuple[eid]
        return (0 if ts == "unknown" else 1, ts, c_idx, c_start, eid)

    # 计算每个环路节点所属的完整环分量（便于 ρ 型环向父节点完整报告所有环路候选）
    def _cycle_component(start: str) -> set[str]:
        if start not in cycle_nodes:
            return {start}
        comp: set[str] = {start}
        stack = [start]
        while stack:
            cur = stack.pop()
            for nxt in adj[cur]:
                if nxt in cycle_nodes and nxt not in comp:
                    comp.add(nxt)
                    stack.append(nxt)
            for prv in rev_adj[cur]:
                if prv in cycle_nodes and prv not in comp:
                    comp.add(prv)
                    stack.append(prv)
        return comp

    # 计算传递可达终态集合（用于确定最终 ACTIVE 覆盖者与冲突终态传播）
    def _reachable_terminals(start: str) -> list[str]:
        visited: set[str] = set()
        terms: list[str] = []
        stack = list(dag_adj[start])
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            if not dag_adj[cur]:
                terms.append(cur)
            else:
                stack.extend(dag_adj[cur])
        terms.sort(key=_event_rank_key, reverse=True)
        return terms

    def _ancestors_ordered(target: str) -> list[str]:
        # 沿完整 cleaned_edges 反向遍历（带 visited 集合），避免 (E1<->E2)->E3 丢掉上游祖先
        visited: set[str] = set()
        stack = list(rev_adj[target])
        while stack:
            cur = stack.pop()
            if cur == target or cur in visited:
                continue
            visited.add(cur)
            stack.extend(rev_adj[cur])
        return sorted(visited, key=_event_rank_key)

    # 识别未被更高序事件覆盖的活跃等权冲突节点
    unresolved_conflict_peers: dict[str, list[str]] = {}
    for a, b in sorted(equal_conflict_pairs):
        if not dag_adj[a] and not dag_adj[b]:
            unresolved_conflict_peers.setdefault(a, []).append(b)
            unresolved_conflict_peers.setdefault(b, []).append(a)

    # 补充检查：同主题事件在显式/值域覆盖后分叉出多个互不覆盖的互斥终态（含 unknown 终态分叉）
    for ev in unique_events:
        if not dag_adj[ev.id]:
            continue
        terms = [t for t in _reachable_terminals(ev.id) if t not in cycle_nodes]
        if len(terms) >= 2:
            for ti in range(len(terms)):
                for tj in range(ti + 1, len(terms)):
                    ta, tb = terms[ti], terms[tj]
                    ea, eb = events_by_id[ta], events_by_id[tb]
                    if _events_same_topic(ea, eb)[0] and _event_state_differs(ea, eb):
                        unresolved_conflict_peers.setdefault(ta, []).append(tb)
                        unresolved_conflict_peers.setdefault(tb, []).append(ta)

    conflict_node_set: set[str] = cycle_nodes | set(unresolved_conflict_peers.keys())

    # T4 检查：收集已知日期且非 SUPERSEDED 的事件（含冲突节点），判断 unknown 是否应标 PARALLEL_REF
    known_dated_peers = [
        ev
        for ev in unique_events
        if eff_ts[ev.id] != "unknown" and not dag_adj[ev.id]
    ]

    resolutions: list[StateResolution] = []
    for ev in unique_events:
        eid = ev.id
        ts_val = eff_ts[eid]
        anc = _ancestors_ordered(eid)

        # 1) 环路节点 -> CONFLICT_UNRESOLVED
        if eid in cycle_nodes:
            non_cycle_anc = [a for a in anc if a not in cycle_nodes]
            resolutions.append(
                StateResolution(
                    event_id=eid,
                    status=StateStatus.CONFLICT_UNRESOLVED,
                    effective_ts=ts_val,
                    superseded_by=None,
                    supersedes=non_cycle_anc,
                    basis="conflict",
                    note="检测到状态覆盖环路，无法自动裁决单一最新状态，请并列核对原文",
                )
            )
            continue

        # 2) 等权互斥冲突节点 -> CONFLICT_UNRESOLVED
        if eid in unresolved_conflict_peers:
            peers = "、".join(sorted(set(unresolved_conflict_peers[eid])))
            resolutions.append(
                StateResolution(
                    event_id=eid,
                    status=StateStatus.CONFLICT_UNRESOLVED,
                    effective_ts=ts_val,
                    superseded_by=None,
                    supersedes=anc,
                    basis="conflict",
                    note=f"同日不同源事件与 {peers} 互斥且无 before 承接，保留冲突待核对",
                )
            )
            continue

        # 3) 已被后续事件覆盖 -> SUPERSEDED（严守 T7：若终态均为冲突则绝不伪造单一覆盖者）
        if dag_adj[eid]:
            direct_targets = sorted(
                dag_adj[eid],
                key=lambda t: (dag_edges[(eid, t)][0], _event_rank_key(t)),
            )
            primary_direct = direct_targets[0]
            _, out_basis, out_note = dag_edges[(eid, primary_direct)]
            terminals = _reachable_terminals(eid)
            active_terminals = [t for t in terminals if t not in conflict_node_set]
            conflict_terminals: set[str] = set()
            for t in terminals:
                if t in cycle_nodes:
                    conflict_terminals.update(_cycle_component(t))
                elif t in unresolved_conflict_peers:
                    conflict_terminals.add(t)
                    conflict_terminals.update(unresolved_conflict_peers[t])

            if conflict_terminals and not active_terminals:
                ordered_conflicts = sorted(conflict_terminals, key=_event_rank_key)
                c_str = "、".join(ordered_conflicts)
                resolutions.append(
                    StateResolution(
                        event_id=eid,
                        status=StateStatus.SUPERSEDED,
                        effective_ts=ts_val,
                        superseded_by=None,
                        supersedes=anc,
                        basis=out_basis,
                        note=(
                            f"{out_note}；后续存在未解冲突候选（{c_str}），"
                            "无法裁决单一胜者，请并列核对原文"
                        ),
                    )
                )
                continue

            final_winner = active_terminals[0] if active_terminals else primary_direct
            if final_winner != primary_direct:
                note = f"{out_note}；沿链经 {primary_direct} 最终被 {final_winner} 覆盖"
            else:
                note = out_note
            resolutions.append(
                StateResolution(
                    event_id=eid,
                    status=StateStatus.SUPERSEDED,
                    effective_ts=ts_val,
                    superseded_by=final_winner,
                    supersedes=anc,
                    basis=out_basis,
                    note=note,
                )
            )
            continue

        # 4) 覆盖了其他旧事件的最新有效状态 -> ACTIVE
        if anc:
            best_in_edge = min(
                (dag_edges[(src, eid)] for src in dag_in[eid]),
                key=lambda item: item[0],
            )
            in_basis = best_in_edge[1]
            resolutions.append(
                StateResolution(
                    event_id=eid,
                    status=StateStatus.ACTIVE,
                    effective_ts=ts_val,
                    superseded_by=None,
                    supersedes=anc,
                    basis=in_basis,
                    note=f"最新有效状态（覆盖 {', '.join(anc)}）",
                )
            )
            continue

        # 5) T4：日期仍为 unknown 且无显式边/值域闭环，且存在同主题已知日期事件 -> PARALLEL_REF
        if ts_val == "unknown":
            has_known_peer = any(
                peer.id != eid and _events_same_topic(ev, peer)[0]
                for peer in known_dated_peers
            )
            if has_known_peer:
                resolutions.append(
                    StateResolution(
                        event_id=eid,
                        status=StateStatus.PARALLEL_REF,
                        effective_ts="unknown",
                        superseded_by=None,
                        supersedes=[],
                        basis="unknown_ref",
                        note="事件缺少有效日期且无显式覆盖边或值域闭环，仅作并行参考，不覆盖已知日期状态",
                    )
                )
                continue

        # 6) 独立有效状态 -> ACTIVE (standalone)
        note = ""
        if src_ts_resolved[eid] and ev_own_ts[eid] and src_ts_resolved[eid] != ev_own_ts[eid]:
            note = f"采用发言日 {src_ts_resolved[eid]}（原记录日程日 {ev_own_ts[eid]}）"
        resolutions.append(
            StateResolution(
                event_id=eid,
                status=StateStatus.ACTIVE,
                effective_ts=ts_val,
                superseded_by=None,
                supersedes=[],
                basis="standalone",
                note=note,
            )
        )

    return resolutions


# ---------------------------------------------------------------------------
# 阶段 1D：零标签泄漏纯问句意图分类器（严禁依赖 Question.type）
# ---------------------------------------------------------------------------

_STRONG_EVIDENCE_LOCATE_RE = re.compile(
    r"(?:出处|出自哪|哪个文件|哪份文件|哪份文档|哪个文档|哪条记录|哪条消息|"
    r"哪次会议|哪个群聊|哪个群|哪段对话|原文在哪|证据在哪|出处在哪|证据定位|"
    r"(?:请|帮我)?定位(?:到|一下|该|这|那)?(?:原文|证据|出处|来源|记录|消息|文档|文件|变更|审批)|"
    r"where\s+is\s+the\s+source|which\s+(?:document|file|record|meeting)|"
    r"locate\s+(?:the\s+)?evidence|source\s+citation)",
    re.IGNORECASE,
)

_SOFT_EVIDENCE_LOCATE_RE = re.compile(
    r"(?:(?:该|这|那)?(?:变更|调整|决定|结论|消息|记录)的?来源(?:是哪|在哪|出自|是哪个|是什么))",
    re.IGNORECASE,
)

_STRONG_CORRECTION_RE = re.compile(
    r"(?:误记|记错|记成|记反|记混|记岔|搞错|搞混|弄错|最初以为|一开始以为|误以为|一直以为|我以为|"
    r"有人以为|曾以为|说错|写错|口误|传错|是不是记|其实不是|并非如此|勘误|辟谣|"
    r"misremember|mistakenly|thought\s+it\s+was|wrongly|is\s+that\s+right)",
    re.IGNORECASE,
)

_SOFT_CORRECTION_RE = re.compile(
    r"(?:是不是|对不对|对吗(?:\s|[？?]|$)|是真的吗|不是.{1,16}(?:吗|吧)|"
    r"实际(?:上)?是.{0,12}(?:还是|而非|而不是)|"
    r"(?:需要|如何|怎么)?(?:纠正|更正|澄清)|correction)",
    re.IGNORECASE,
)

_EXPLICIT_CAUSAL_RE = re.compile(
    r"(?:为什么|为何|什么原因|什么缘故|原因是什么|原因是|缘故|怎么会|何以|"
    r"什么导致|由什么引起|触发因素|出于什么考虑|因何|为了什么|怎么改的|"
    r"\bwhy\b|what\s+caused|reason\s+for|due\s+to\s+what)",
    re.IGNORECASE,
)

_TEMPORAL_STATE_RE = re.compile(
    r"(?:何时失效|什么时候失效|何时到期|什么时候到期|失效了吗|过期了吗|截止时间|截止日期|"
    r"时间窗口|有效期|最终定在|最后定在|定在什么时候|定在哪天|定在几点|"
    r"取消了吗|改期了吗|还开吗|还举行吗|照常吗|值班|排班|"
    r"(?:今天|今晚|明天|昨晚|本周|下周|这周).{0,6}(?:例会|评审|会议|发版|上线|排期|安排|取消|还开|定在)|"
    r"最终怎么样|最后怎么样|现在怎么样|目前状态|最新状态|当前状态|"
    r"when\s+does\b.*\bexpire|expired|deadline|still\s+on|cancell?ed|"
    r"on-call|final\s+schedule)",
    re.IGNORECASE,
)

_CAUSAL_UPDATE_RE = re.compile(
    r"(?:后来改|改了吗|改了|变化了吗|有变化|变了吗|怎么改|改成|改为|换成了|换成什么|换成|"
    r"切换|切到|切为|替换|替代|推迟|延期|提前了吗|改期|调整为|调整成|调大|调小|升级为|升级成|"
    r"降级|回滚|废弃|弃用|不再使用|改用|变更|从.{1,16}改|由.{1,16}变|最终改|最新方案|"
    r"changed\s+to|switched\s+to|replaced\s+by|migrated\s+to|updated\s+to|postponed)",
    re.IGNORECASE,
)


def infer_question_intent(question: str) -> QuestionIntent:
    """仅依据纯问句文本的通用中英文语言学特征识别意图（严禁读取 Question.type）。"""
    q = (question or "").strip()
    if not q:
        return QuestionIntent.FACT_LOOKUP

    has_explicit_causal = bool(_EXPLICIT_CAUSAL_RE.search(q))
    has_causal_update = bool(_CAUSAL_UPDATE_RE.search(q))

    # 1) 明确出处定位（避免技术术语“故障定位/消息来源为什么换了”被误劫持）
    if _STRONG_EVIDENCE_LOCATE_RE.search(q):
        return QuestionIntent.EVIDENCE_LOCATE
    if _SOFT_EVIDENCE_LOCATE_RE.search(q) and not has_explicit_causal and not has_causal_update:
        return QuestionIntent.EVIDENCE_LOCATE

    # 2) 强纠错优先；软纠错（如“为什么需要纠正…”）在显式因果主导时让位于因果更新
    if _STRONG_CORRECTION_RE.search(q):
        return QuestionIntent.CORRECTION
    if _SOFT_CORRECTION_RE.search(q) and not has_explicit_causal:
        return QuestionIntent.CORRECTION

    # 3) 显式因果问句（为什么/原因/为了什么/why）
    if has_explicit_causal:
        return QuestionIntent.CAUSAL_UPDATE

    # 4) 时序状态问句（失效/到期/最终定在/取消了吗/改期了吗/值班/最新状态）
    if _TEMPORAL_STATE_RE.search(q):
        return QuestionIntent.TEMPORAL_STATE

    # 5) 隐式变更演进问句（后来改了吗/换成什么/从A改到B/切换/推迟）
    if has_causal_update:
        return QuestionIntent.CAUSAL_UPDATE

    return QuestionIntent.FACT_LOOKUP


_MD_HEADING_RE = re.compile(r"^\s*(#{1,3})\s+(.+?)\s*$")
_DATE_IN_TEXT_PATTERNS = (
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)"),
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"),
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])|(?<=\.)(?=\s)")


def _extract_iso_date_str(text: str | None) -> str | None:
    """从标题或文件名提取合法日期并归一为 YYYY-MM-DD（兼容 - / . 与中文年月日）。"""
    if not text:
        return None
    best: tuple[int, str] | None = None
    for pattern in _DATE_IN_TEXT_PATTERNS:
        for match in pattern.finditer(text):
            year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
            try:
                datetime(year, month, day)
            except ValueError:
                continue
            iso = f"{year:04d}-{month:02d}-{day:02d}"
            if best is None or match.start() < best[0]:
                best = (match.start(), iso)
                break
    return best[1] if best is not None else None


def _hard_split_with_word_boundary(
    cleaned: str,
    p_start: int,
    budget: int,
) -> list[tuple[str, int, int]]:
    """对无句末标点的超长段按预算切分，优先在空白词边界回溯以避免腰斩英文单词与版本号。"""
    out: list[tuple[str, int, int]] = []
    n = len(cleaned)
    offset = 0
    while offset < n:
        end = min(n, offset + budget)
        if end < n and not cleaned[end].isspace():
            # 在后半段预算窗口内寻找最后一个空白边界，避免把英文单词/版本号从中间截断
            ws_pos = cleaned.rfind(" ", offset + max(1, budget // 2), end)
            if ws_pos > offset:
                end = ws_pos
        raw_piece = cleaned[offset:end]
        stripped = raw_piece.strip()
        if stripped:
            lead = len(raw_piece) - len(raw_piece.lstrip())
            s_idx = p_start + offset + lead
            out.append((stripped, s_idx, s_idx + len(stripped)))
        offset = end
        while offset < n and cleaned[offset].isspace():
            offset += 1
    return out


def _split_oversized_unit(
    unit_text: str,
    unit_start: int,
    budget: int,
) -> list[tuple[str, int, int]]:
    """将超长文本单元按行、句末标点与词边界上限拆分为有序子段，保留精确原文字符偏移。"""
    if len(unit_text) <= budget:
        return [(unit_text, unit_start, unit_start + len(unit_text))]

    # 先按换行拆分
    line_units: list[tuple[str, int, int]] = []
    pos = 0
    for raw_line in unit_text.splitlines(keepends=True):
        stripped = raw_line.strip()
        if stripped:
            lead = len(raw_line) - len(raw_line.lstrip())
            seg_start = unit_start + pos + lead
            seg_end = seg_start + len(stripped)
            line_units.append((stripped, seg_start, seg_end))
        pos += len(raw_line)

    if not line_units:
        return []

    # 对仍超长的单行按中英文句末标点再切分，必要时按词边界切分
    fine_units: list[tuple[str, int, int]] = []
    for seg_txt, seg_start, seg_end in line_units:
        if len(seg_txt) <= budget:
            fine_units.append((seg_txt, seg_start, seg_end))
            continue

        parts = _SENTENCE_SPLIT_RE.split(seg_txt)
        local_cursor = 0
        for part in parts:
            if not part:
                continue
            part_pos = seg_txt.find(part, local_cursor)
            if part_pos < 0:
                part_pos = local_cursor
            local_cursor = part_pos + len(part)
            cleaned = part.strip()
            if not cleaned:
                continue
            inner_lead = len(part) - len(part.lstrip())
            p_start = seg_start + part_pos + inner_lead
            if len(cleaned) <= budget:
                fine_units.append((cleaned, p_start, p_start + len(cleaned)))
            else:
                fine_units.extend(_hard_split_with_word_boundary(cleaned, p_start, budget))
    return fine_units


def _group_lines_to_paragraphs(
    sec_lines: list[tuple[str, int, int]],
) -> list[tuple[str, int, int]]:
    """将场景内的行序列按空行合并为自然段，保留精确字符起止区间。"""
    paragraphs: list[tuple[str, int, int]] = []
    para_parts: list[str] = []
    para_start: int | None = None

    for raw_line, l_start, _ in sec_lines:
        if not raw_line.strip():
            if para_parts and para_start is not None:
                raw_para = "".join(para_parts)
                cleaned_para = raw_para.strip()
                if cleaned_para:
                    lead = len(raw_para) - len(raw_para.lstrip())
                    p_start = para_start + lead
                    paragraphs.append((cleaned_para, p_start, p_start + len(cleaned_para)))
                para_parts = []
                para_start = None
            continue
        if para_start is None:
            para_start = l_start
        para_parts.append(raw_line)

    if para_parts and para_start is not None:
        raw_para = "".join(para_parts)
        cleaned_para = raw_para.strip()
        if cleaned_para:
            lead = len(raw_para) - len(raw_para.lstrip())
            p_start = para_start + lead
            paragraphs.append((cleaned_para, p_start, p_start + len(cleaned_para)))

    return paragraphs


def chunk_source_text(
    text: str,
    *,
    source_hash: str,
    corpus: str | None = None,
    path: str | None = None,
    max_chunk_chars: int = 420,
) -> list[SourceChunk]:
    """合批感知的原文切片器：按 Markdown 层级标题继承日期与上下文，再按对话段高内聚切分。"""
    if not text or not text.strip():
        return []

    limit = max(80, int(max_chunk_chars))
    fallback_ts = _extract_iso_date_str(path) or "unknown"

    # 第一步：按 Markdown 层级标题拆分为逻辑场景，维护父级标题栈以继承场景日期与主题头
    sections: list[dict[str, Any]] = []
    current_section: dict[str, Any] | None = None
    heading_stack: list[tuple[int, str, str | None]] = []

    cursor = 0
    for raw_line in text.splitlines(keepends=True):
        line_start = cursor
        line_end = cursor + len(raw_line)
        cursor = line_end
        line_stripped = raw_line.strip()

        hdr_match = _MD_HEADING_RE.match(line_stripped)
        if hdr_match:
            level = len(hdr_match.group(1))
            lead = len(raw_line) - len(raw_line.lstrip())
            hdr_start = line_start + lead
            hdr_end = hdr_start + len(line_stripped)
            own_ts = _extract_iso_date_str(line_stripped)

            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()

            inherited_ts: str | None = None
            for _, _, anc_ts in reversed(heading_stack):
                if anc_ts:
                    inherited_ts = anc_ts
                    break
            sec_ts = own_ts or inherited_ts or fallback_ts

            # 子标题继承父级场景头上下文（若存在更高层级父标题）
            ancestor_headers = [anc_hdr for _, anc_hdr, _ in heading_stack]
            display_header = (
                " / ".join([*ancestor_headers, line_stripped])
                if ancestor_headers
                else line_stripped
            )
            if current_section is not None and current_section["level"] < level:
                current_section["has_child"] = True

            heading_stack.append((level, line_stripped, own_ts or inherited_ts))
            current_section = {
                "level": level,
                "header": display_header,
                "header_start": hdr_start,
                "header_end": hdr_end,
                "ts": sec_ts,
                "has_child": False,
                "lines": [],
            }
            sections.append(current_section)
        else:
            if current_section is None:
                if not line_stripped:
                    continue
                current_section = {
                    "level": 0,
                    "header": "",
                    "header_start": line_start,
                    "header_end": line_start,
                    "ts": fallback_ts,
                    "has_child": False,
                    "lines": [],
                }
                sections.append(current_section)
            current_section["lines"].append((raw_line, line_start, line_end))

    if not sections:
        return []

    chunks: list[SourceChunk] = []
    hash_prefix = source_hash[:12]

    for sec in sections:
        header: str = sec["header"]
        header_start: int = sec["header_start"]
        header_end: int = sec["header_end"]
        sec_ts: str = sec["ts"]
        sec_lines: list[tuple[str, int, int]] = sec["lines"]

        paragraphs = _group_lines_to_paragraphs(sec_lines)

        # 仅有标题、无正文的场景：若已有子标题继承该父标题上下文则跳过空壳切片，否则保留单切片
        if not paragraphs:
            if header and not sec["has_child"]:
                idx = len(chunks)
                chunks.append(
                    SourceChunk(
                        chunk_id=f"{hash_prefix}:{idx}",
                        source_hash=source_hash,
                        chunk_index=idx,
                        ts=sec_ts,
                        corpus=corpus,
                        path=path,
                        content=header[:limit],
                        char_start=header_start,
                        char_end=min(header_end, header_start + limit),
                    )
                )
            continue

        header_prefix = f"{header}\n" if header else ""
        # 避免极长标题挤占全部正文预算
        if len(header_prefix) >= limit - 32:
            header_prefix = f"{header[: max(24, limit // 3)]}\n"
        body_budget = max(32, limit - len(header_prefix))

        units: list[tuple[str, int, int]] = []
        for p_txt, p_start, _ in paragraphs:
            units.extend(_split_oversized_unit(p_txt, p_start, body_budget))

        # 贪心装箱：同场景内相邻短段合并，绝不跨场景标题合并
        packed_groups: list[tuple[list[str], int, int]] = []
        cur_texts: list[str] = []
        cur_start: int | None = None
        cur_end = 0

        for u_txt, u_start, u_end in units:
            if not cur_texts:
                cur_texts = [u_txt]
                cur_start = u_start
                cur_end = u_end
                continue
            projected_body_len = sum(len(t) for t in cur_texts) + len(cur_texts) + len(u_txt)
            if projected_body_len <= body_budget:
                cur_texts.append(u_txt)
                cur_end = u_end
            else:
                if cur_start is not None:
                    packed_groups.append((cur_texts, cur_start, cur_end))
                cur_texts = [u_txt]
                cur_start = u_start
                cur_end = u_end
        if cur_texts and cur_start is not None:
            packed_groups.append((cur_texts, cur_start, cur_end))

        for group_idx, (texts, g_start, g_end) in enumerate(packed_groups):
            body = "\n".join(texts)
            content = f"{header_prefix}{body}" if header_prefix else body
            c_start = header_start if (group_idx == 0 and header) else g_start
            c_end = max(c_start, g_end)
            idx = len(chunks)
            chunks.append(
                SourceChunk(
                    chunk_id=f"{hash_prefix}:{idx}",
                    source_hash=source_hash,
                    chunk_index=idx,
                    ts=sec_ts,
                    corpus=corpus,
                    path=path,
                    content=content,
                    char_start=c_start,
                    char_end=c_end,
                )
            )

    return chunks
