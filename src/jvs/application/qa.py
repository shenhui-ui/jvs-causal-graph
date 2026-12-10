"""Causal QA preparation, prompt rendering, batch runner, and promptset diffing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jvs.config import JVSSettings
from jvs.domain.models import (
    CausalEdge,
    DegradationAssessment,
    DegradationClass,
    Event,
    FallbackPolicy,
    PreparedQA,
    QAAnswer,
    Question,
    QuestionIntent,
    RunMeta,
    SourceChunk,
    StateResolution,
    StateStatus,
    TraversalConfig,
    TraversalResult,
    TraversedEdge,
)
from jvs.domain.ports import LLMClientPort
from jvs.domain.rules import (
    assess_degradation,
    assess_qa_degradation,
    infer_question_intent,
    is_same_topic_event,
    is_valid_causal_edge,
    load_fallback_policy,
    resolve_temporal_states,
)
from jvs.domain.traversal import trace_causal_chain
from jvs.infrastructure.privacy.gate import PrivacyBlocked, PrivacyGate
from jvs.infrastructure.retrieval.hybrid import HybridRetriever
from jvs.infrastructure.storage.sqlite_store import SQLiteGraphStore

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INPUT_OR_REFUSED = 2
EXIT_PARTIAL_OR_DIFF = 3
EXIT_RESUME_CONFLICT = 4


class InputValidationError(ValueError):
    """Raised on malformed question sets, missing DBs, or untrusted promptset baselines."""


class ResumeConflictError(RuntimeError):
    """Raised when existing run outputs do not match the current batch identity."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def load_questions_jsonl(path: Path) -> list[Question]:
    """Read and strictly validate a JSONL question file."""
    if not path.is_file():
        raise InputValidationError(f"题集不存在: {path}")
    questions: list[Question] = []
    seen_qids: dict[str, int] = {}
    with path.open("r", encoding="utf-8-sig") as fh:
        for lineno, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError as exc:
                raise InputValidationError(f"题集第 {lineno} 行不是合法 JSON: {exc}") from exc
            if not isinstance(obj, dict):
                raise InputValidationError(f"题集第 {lineno} 行不是 JSON 对象")
            qid = obj.get("qid")
            if not qid:
                raise InputValidationError(f"题集第 {lineno} 行缺 qid")
            if not isinstance(qid, str):
                raise InputValidationError(f"题集第 {lineno} 行 qid 必须是字符串: {qid!r}")
            if qid in seen_qids:
                raise InputValidationError(
                    f"题集第 {lineno} 行 qid 重复: {qid} (已在第 {seen_qids[qid]} 行出现)"
                )
            if not isinstance(obj.get("question"), str) or not obj["question"].strip():
                raise InputValidationError(f"题集第 {lineno} 行缺有效 question 文本")
            seen_qids[qid] = lineno
            questions.append(Question.model_validate(obj))
    if not questions:
        raise InputValidationError(f"题集为空: {path}")
    return questions


def filter_source_chunks_for_privacy(
    chunks: Sequence[SourceChunk],
    privacy_gate: PrivacyGate,
    *,
    enabled: bool = True,
    max_keep: int | None = None,
) -> tuple[list[SourceChunk], list[dict[str, Any]]]:
    """切片级隐私拦截守卫：注入 Prompt 前剔除违规切片并递补，绝不绕过最终闸门。"""
    if not chunks:
        return [], []
    if max_keep is not None and max_keep <= 0:
        return [], []
    if not enabled or not privacy_gate.enabled:
        kept = list(chunks[:max_keep]) if max_keep is not None else list(chunks)
        return kept, []

    safe_chunks: list[SourceChunk] = []
    filtered: list[dict[str, Any]] = []
    for ch in chunks:
        # 若 privacy_gate 初始化失败，scan_text() 将直接抛出 PrivacyBlocked（Fail-Closed）
        report = privacy_gate.scan_text(ch.content)
        if report.clean:
            safe_chunks.append(ch)
            if max_keep is not None and len(safe_chunks) >= max_keep:
                break
        else:
            filtered.append(
                {
                    "chunk_id": ch.chunk_id,
                    "source_hash": ch.source_hash,
                    "counts": dict(report.counts),
                }
            )
    return safe_chunks, filtered


_QA_ENTITY_TOKEN_RE = re.compile(
    r"[0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)+|[A-Za-z][0-9A-Za-z_-]{1,24}|[0-9]+[A-Za-z]{1,8}"
)
_QA_SENTENCE_FIND_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]*[」』”\"']*")
_QA_CJK_SEG_RE = re.compile(r"[\u4e00-\u9fff]+")
_QA_QUESTION_STOP_RE = re.compile(
    r"(?:为什么|为何|什么原因|是什么|是多少|怎么样|有没有|能不能|是不是|对不对|对吗|"
    r"请问|一下|现在|目前|最终|最后|后来|当初|之前|以前|最初|一开始|关于|以及|或者|"
    r"因为|所以|是谁|在哪|哪个|哪份|哪条|哪次|哪些|什么时候|何时|多少|什么|怎么|如何|"
    r"代表|意味|含义|意思|正确|实际|具体|区别|作用|目的|记成|记错|误记|"
    r"了吗|的|了|呢|吗|啊|把|被|给|在|从|到|和|与|跟|对|于|是否|到底|究竟)"
)
_QA_GENERIC_BIGRAMS = frozenset(
    (
        "方案",
        "配置",
        "系统",
        "时间",
        "人员",
        "情况",
        "问题",
        "信息",
        "方式",
        "规则",
        "安排",
        "结果",
        "原因",
        "变更",
        "调整",
        "记录",
        "文档",
        "文件",
        "消息",
        "决定",
        "流程",
        "负责",
        "责人",
        "集群",
        "服务",
        "项目",
        "状态",
        "机制",
        "策略",
    )
)
_QA_COMMON_ASCII_TOKENS = frozenset(
    (
        "api",
        "http",
        "https",
        "url",
        "uri",
        "sql",
        "json",
        "yaml",
        "yml",
        "xml",
        "csv",
        "log",
        "ttl",
        "qps",
        "tps",
        "cpu",
        "gpu",
        "ram",
        "sla",
        "slo",
        "kpi",
        "okr",
        "pdf",
        "doc",
        "md",
        "id",
        "ip",
        "db",
        "io",
        "ui",
        "ux",
        "qa",
        "ci",
        "cd",
        "pr",
        "mr",
        "ok",
        "v1",
        "v2",
        "v3",
        "ms",
        "kb",
        "mb",
        "gb",
        "tb",
    )
)
_QA_CAUSAL_CUE_RE = re.compile(
    r"(?:因为|由于|导致|触发|考虑到|为了|改为|改期|推迟|延期|提前|切换|替换|替代|"
    r"升级|降级|调整为|调整成|取消|所以|因此|避免|解决|压测|故障|报错|超时|瓶颈|"
    r"because|due\s+to|caused|switched|changed|replaced|postponed)",
    re.IGNORECASE,
)
_QA_CORRECTION_CUE_RE = re.compile(
    r"(?:不对|不是|早不是|其实|实际|纠正|更正|记错|记混|误记|以为|搞错|早就|已经改|"
    r"早已|并非|错了|说错|写错|clarif|actually|not\s+|instead)",
    re.IGNORECASE,
)
_QA_TEMPORAL_CUE_RE = re.compile(
    r"(?:改到|改期|定在|推迟|延期|提前|取消|截止|失效|到期|值班|周[一二三四五六日天]|"
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]|\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2})",
    re.IGNORECASE,
)
_QA_FACT_CUE_RE = re.compile(
    r"(?:定为|采用|使用|负责|版本|上限|阈值|标准|包含|设为|配置为|默认|\d+)",
    re.IGNORECASE,
)


def _ascii_token_in_text(token_cf: str, text_cf: str) -> bool:
    if not token_cf or not text_cf:
        return False
    prefix = r"(?<![a-z0-9_.])" if token_cf[0].isalnum() else ""
    suffix = r"(?![a-z0-9_.])" if token_cf[-1].isalnum() else ""
    return re.search(f"{prefix}{re.escape(token_cf)}{suffix}", text_cf) is not None


def _extract_query_features(question: str) -> tuple[list[str], set[str], set[str]]:
    """提取查询中的 (ASCII实体词列表, 全部非停用2-gram, 高区分度2-gram)。"""
    q = (question or "").strip()
    entities: list[str] = []
    seen_ent: set[str] = set()
    for m in _QA_ENTITY_TOKEN_RE.finditer(q):
        tok = m.group(0).casefold()
        if len(tok) >= 2 and not tok.isdigit() and tok not in seen_ent:
            seen_ent.add(tok)
            entities.append(tok)

    stripped = _QA_QUESTION_STOP_RE.sub(" ", q)
    all_bg: set[str] = set()
    spec_bg: set[str] = set()
    for seg in _QA_CJK_SEG_RE.findall(stripped):
        for i in range(max(len(seg) - 1, 0)):
            bg = seg[i : i + 2]
            all_bg.add(bg)
            if bg not in _QA_GENERIC_BIGRAMS:
                spec_bg.add(bg)
    return entities, all_bg, spec_bg


def _has_grounded_evidence(
    question: str,
    anchors: Sequence[Event],
    chain_events: Sequence[Event],
    source_chunks: Sequence[SourceChunk],
    *,
    intent: QuestionIntent | None = None,
) -> bool:
    """检查检索命中的锚点/链表/原文切片是否对问题具备最低实质接地。

    防两类失误：
    1. 严防半真半假诱导拒答题（借用库内单个实体词如 Redis/连接池 + 虚构后半段诉求）漏拒；
    2. 对短问句与纠错题（问句常含用户误记词）保持合理容错，避免误拒合法题。
    """
    entities, all_bg, spec_bg = _extract_query_features(question)
    if not entities and not all_bg:
        return True

    corpus_parts: list[str] = []
    for ev in anchors:
        corpus_parts.append(ev.search_text())
        if ev.ts and ev.ts != "unknown":
            corpus_parts.append(ev.ts)
    for ev in chain_events:
        corpus_parts.append(ev.search_text())
    for ch in source_chunks:
        corpus_parts.append(ch.content)
    corpus_cf = " ".join(corpus_parts).casefold()
    if not corpus_cf.strip():
        return False

    # 1) ASCII 实体命中与未知高特异专名检查（纠错题免除单专名未命中拒答，因用户可能提误记组件名）
    ent_hits = sum(1 for tok in entities if _ascii_token_in_text(tok, corpus_cf))
    specific_ascii = [
        tok
        for tok in entities
        if len(tok) >= 4 and any(ch.isalpha() for ch in tok) and tok not in _QA_COMMON_ASCII_TOKENS
    ]
    if specific_ascii and intent != QuestionIntent.CORRECTION:
        spec_ascii_hits = sum(1 for tok in specific_ascii if _ascii_token_in_text(tok, corpus_cf))
        if spec_ascii_hits == 0:
            return False

    target_bg = spec_bg if spec_bg else all_bg
    if not target_bg:
        return ent_hits >= 1 and (ent_hits / max(len(entities), 1)) >= 0.5

    bg_hits = sum(1 for bg in target_bg if bg in corpus_cf)
    bg_cov = bg_hits / len(target_bg)

    if ent_hits == 0 and bg_hits == 0:
        return False

    # 2) 按停用词切分中文核心语义块，检测“前段借词 + 后段核心诉求全陌生”的半真半假诱导题
    stripped = _QA_QUESTION_STOP_RE.sub(" ", (question or "").strip())
    corpus_cjk_chars = set(_QA_CJK_SEG_RE.sub(lambda m: m.group(0), corpus_cf))
    spec_chunks: list[tuple[str, list[str]]] = []
    for seg in _QA_CJK_SEG_RE.findall(stripped):
        if len(seg) < 2:
            continue
        seg_bgs = [
            seg[i : i + 2]
            for i in range(len(seg) - 1)
            if seg[i : i + 2] not in _QA_GENERIC_BIGRAMS
        ]
        if seg_bgs:
            spec_chunks.append((seg, seg_bgs))

    # 统计完全未命中语义块与陌生汉字数（即在检索上下文中连单字都未出现过的核心汉字）
    unmatched_chunks = 0
    novel_chars = 0
    total_spec_chars = 0
    for seg, seg_bgs in spec_chunks:
        total_spec_chars += len(seg)
        seg_hits = sum(1 for bg in seg_bgs if bg in corpus_cf)
        if seg_hits == 0:
            unmatched_chunks += 1
        # 仅统计不属于纯泛词 2-gram 的陌生核心汉字
        for idx_c, ch in enumerate(seg):
            if ch in corpus_cjk_chars:
                continue
            prev_bg = seg[idx_c - 1 : idx_c + 1] if idx_c > 0 else ""
            next_bg = seg[idx_c : idx_c + 2] if idx_c + 1 < len(seg) else ""
            if prev_bg in _QA_GENERIC_BIGRAMS or next_bg in _QA_GENERIC_BIGRAMS:
                continue
            novel_chars += 1

    # 3) 有 ASCII 实体命中时：仍须检验长中文核心诉求是否几乎全是陌生词
    if ent_hits > 0:
        return not (
            intent != QuestionIntent.CORRECTION
            and len(target_bg) >= 6
            and (bg_hits == 0 or (bg_cov < 0.18 and novel_chars >= 5))
        )

    # 4) 无 ASCII 实体命中时：综合 2-gram 覆盖率与陌生核心汉字比例裁决
    if len(target_bg) <= 4:
        return bg_hits >= 1
    if bg_hits < 2 or bg_cov < 0.16:
        return False
    if (
        intent != QuestionIntent.CORRECTION
        and total_spec_chars >= 8
        and novel_chars >= 6
        and (novel_chars / total_spec_chars) >= 0.45
        and bg_cov < 0.45
    ):
        return False
    return not (
        intent != QuestionIntent.CORRECTION
        and unmatched_chunks >= 2
        and novel_chars >= 5
        and bg_cov < 0.30
    )


def _extract_relevant_chunk_sentences(
    question: str,
    source_chunks: Sequence[SourceChunk],
    *,
    active_ev: Event | None,
    superseded_ev: Event | None,
    intent: QuestionIntent | None,
    max_sentences: int = 2,
    max_chars: int = 220,
) -> tuple[list[str], list[SourceChunk]]:
    """从精排 SourceChunk 中抽取与问题最相关的 1~2 句干净原文短句，绝不整篇盲贴。"""
    if not source_chunks:
        return [], []

    entities, all_bg, spec_bg = _extract_query_features(question)
    q_bg = spec_bg if spec_bg else all_bg

    ev_entities: list[str] = []
    ev_bg: set[str] = set()
    for ev in (active_ev, superseded_ev):
        if ev is None:
            continue
        ent, abg, _ = _extract_query_features(ev.search_text())
        ev_entities.extend(ent)
        ev_bg.update(abg)

    valid_chunk_dates = sorted(
        {
            (ch.ts or "")[:10]
            for ch in source_chunks
            if ch.ts and ch.ts != "unknown" and len(ch.ts) >= 10
        }
    )
    latest_chunk_ts = valid_chunk_dates[-1] if valid_chunk_dates else ""

    # 切分每个切片的干净句子（跳过 Markdown 标题行，保留同一切片内句序以支持对话配对）
    chunk_sents: list[tuple[int, SourceChunk, list[str]]] = []
    candidates: list[tuple[float, int, int, str, SourceChunk]] = []

    for ch_rank, ch in enumerate(source_chunks):
        sents: list[str] = []
        for raw_line in ch.content.splitlines():
            ln = raw_line.strip()
            if not ln or ln.startswith("#"):
                continue
            # 对较短的对话单行（<=120字）保持整行完整，避免把发言人与其回答拆散
            if len(ln) <= 120:
                sents.append(ln)
            else:
                for seg in _QA_SENTENCE_FIND_RE.findall(ln):
                    cleaned_seg = seg.lstrip("」』”\"'").strip()
                    if len(cleaned_seg) >= 4:
                        sents.append(cleaned_seg)
        if not sents:
            continue
        chunk_sents.append((ch_rank, ch, sents))

        ch_ts = (ch.ts or "")[:10]
        is_active_hash = bool(
            active_ev is not None
            and active_ev.source_hash
            and ch.source_hash == active_ev.source_hash
        )
        for s_idx, sent in enumerate(sents):
            s_cf = sent.casefold()
            ent_hits = sum(1 for tok in entities if _ascii_token_in_text(tok, s_cf))
            bg_hits = sum(1 for bg in q_bg if bg in s_cf)
            q_cov = (bg_hits / len(q_bg)) if q_bg else 0.0

            ev_ent_hits = sum(1 for tok in set(ev_entities) if _ascii_token_in_text(tok, s_cf))
            ev_bg_hits = sum(1 for bg in ev_bg if bg in s_cf)
            ev_cov = (ev_bg_hits / len(ev_bg)) if ev_bg else 0.0

            score = (
                3.5 * ent_hits
                + 5.0 * q_cov
                + 0.35 * min(bg_hits, 6)
                + 1.4 * ev_ent_hits
                + 2.0 * ev_cov
                + (1.2 if is_active_hash else 0.0)
                + 0.6 / (1.0 + 0.3 * ch_rank)
            )
            if intent == QuestionIntent.CAUSAL_UPDATE and _QA_CAUSAL_CUE_RE.search(sent):
                score += 1.8
            elif intent == QuestionIntent.CORRECTION and _QA_CORRECTION_CUE_RE.search(sent):
                score += 2.4
            elif intent == QuestionIntent.TEMPORAL_STATE:
                if _QA_TEMPORAL_CUE_RE.search(sent):
                    score += 1.5
                if latest_chunk_ts and ch_ts == latest_chunk_ts:
                    score += 0.8
            elif intent == QuestionIntent.FACT_LOOKUP and _QA_FACT_CUE_RE.search(sent):
                score += 0.8

            # 纯反问句略降权，避免把纯提问句排在回答句前
            if sent.endswith(("？", "?")) and not _QA_CORRECTION_CUE_RE.search(sent):
                score -= 0.4

            candidates.append((score, ch_rank, s_idx, sent, ch))

    if not candidates:
        return [], []

    candidates.sort(key=lambda item: (item[0], -item[1], -item[2]), reverse=True)
    top_score, top_rank, top_s_idx, top_sent, top_ch = candidates[0]
    if top_score <= 0.5:
        return [], []

    sents_by_rank = {rk: sents for rk, _, sents in chunk_sents}
    top_chunk_list = sents_by_rank.get(top_rank, [])

    selected: list[str] = []
    used_chunks: list[SourceChunk] = []
    used_chunk_ids: set[str] = set()

    def _add_sent(text: str, ch: SourceChunk) -> None:
        cleaned = " ".join(text.split()).strip()
        if not cleaned or cleaned in selected:
            return
        selected.append(cleaned)
        if ch.chunk_id not in used_chunk_ids:
            used_chunk_ids.add(ch.chunk_id)
            used_chunks.append(ch)

    # 对话纠错/问答上下文自动配对（最多 2 句且受 max_chars 严格预算约束）
    if (
        intent == QuestionIntent.CORRECTION
        and top_s_idx > 0
        and _QA_CORRECTION_CUE_RE.search(top_sent)
    ):
        prev_sent = top_chunk_list[top_s_idx - 1]
        prev_cf = prev_sent.casefold()
        if any(bg in prev_cf for bg in q_bg) or any(
            _ascii_token_in_text(tok, prev_cf) for tok in entities
        ):
            _add_sent(prev_sent, top_ch)
            _add_sent(top_sent, top_ch)
    elif (
        top_sent.endswith(("？", "?"))
        and top_s_idx + 1 < len(top_chunk_list)
        and len(selected) < max_sentences
    ):
        _add_sent(top_sent, top_ch)
        _add_sent(top_chunk_list[top_s_idx + 1], top_ch)

    if not selected:
        _add_sent(top_sent, top_ch)

    # 若配额未满，再挑一条高分互补句（来自同切片后继句或次优高分句）
    for sc, _rk, _si, sent, ch in candidates[1:]:
        if len(selected) >= max_sentences:
            break
        if sc < max(1.0, top_score * 0.55):
            break
        if sent in selected:
            continue
        projected = sum(len(s) for s in selected) + len(sent) + 2
        if projected <= max_chars:
            _add_sent(sent, ch)

    # 严格控制总长度上限，防止整段盲贴
    clipped: list[str] = []
    used_len = 0
    for s in selected[:max_sentences]:
        remain = max_chars - used_len
        if remain <= 12:
            break
        if len(s) > remain:
            clipped.append(s[: max(remain - 1, 1)].rstrip() + "…")
            used_len = max_chars
            break
        clipped.append(s)
        used_len += len(s) + 1
    return clipped, used_chunks


def _format_event_brief(ev: Event, effective_ts: str | None = None) -> str:
    ts_s = effective_ts if (effective_ts and effective_ts != "unknown") else (ev.ts or "unknown")
    subj = ev.subject or ev.object or ""
    act = ev.action or ""
    obj = ev.object or ""
    val = ev.after or ""
    parts: list[str] = [f"({ts_s})"]
    if subj:
        parts.append(f"{subj}:")
    core = " ".join(p for p in (act, obj) if p and p != subj)
    if core:
        parts.append(core)
    if ev.before and val and ev.before != val:
        parts.append(f"(由 {ev.before} 改为 {val})")
    elif val and val not in core:
        parts.append(val)
    return " ".join(parts).strip()


def _build_chunk_time_and_order_maps(
    events: Sequence[Event],
    chunks: Sequence[SourceChunk],
) -> tuple[dict[str, str], dict[str, tuple[int, int]]]:
    """按回表切片构建精准的 (source_ts_map, chunk_order_map)，严格防合批跨日与跨文档偏移串台。"""
    source_ts_map: dict[str, str] = {}
    chunk_order_map: dict[str, tuple[int, int]] = {}
    if not events or not chunks:
        return source_ts_map, chunk_order_map

    chunks_by_hash: dict[str, list[SourceChunk]] = {}
    for ch in chunks:
        if ch.source_hash:
            chunks_by_hash.setdefault(ch.source_hash, []).append(ch)

    valid_dates_by_hash: dict[str, set[str]] = {}
    for h, ch_list in chunks_by_hash.items():
        dates = {
            ch.ts[:10]
            for ch in ch_list
            if ch.ts and ch.ts != "unknown" and len(ch.ts) >= 10
        }
        valid_dates_by_hash[h] = dates
        # 仅当单个 source_hash 全部切片属于同一日期（单场景文档）时，才直接写入哈希级发言日
        if len(dates) == 1:
            source_ts_map[h] = next(iter(dates))

    for ev in events:
        if not ev.source_hash or ev.source_hash not in chunks_by_hash:
            continue
        ch_list = chunks_by_hash[ev.source_hash]
        ev_entities, ev_bg, _ = _extract_query_features(ev.search_text())
        ev_ts10 = (ev.ts or "")[:10]
        is_multi_date = len(valid_dates_by_hash.get(ev.source_hash, ())) > 1

        best_ch: SourceChunk | None = None
        best_score = -1.0
        for ch in ch_list:
            ch_cf = ch.content.casefold()
            ent_hit = sum(1 for tok in ev_entities if _ascii_token_in_text(tok, ch_cf))
            bg_hit = sum(1 for bg in ev_bg if bg in ch_cf)
            ov = (bg_hit / len(ev_bg)) if ev_bg else 0.0
            sc = 2.0 * ent_hit + 3.0 * ov
            ch_ts10 = (ch.ts or "")[:10]
            if ev_ts10 and ev_ts10 != "unknown" and ch_ts10 == ev_ts10:
                sc += 1.5 if is_multi_date else 0.3
            if sc > best_score:
                best_score = sc
                best_ch = ch

        if best_ch is None:
            continue

        ch_ts10 = (best_ch.ts or "")[:10]
        if (
            is_multi_date
            and ch_ts10
            and ch_ts10 != "unknown"
            and best_score > 0.0
            and ((ev.ts == "unknown" or not ev.ts) or best_score >= 1.0)
        ):
            source_ts_map[ev.id] = ch_ts10

        # 确定事件在其所属源文档切片内的纯净偏移（仅同源文档内参与 T6 排序，严禁混入跨文档编码）
        inner_pos = 0
        for probe in (ev.after, ev.object, ev.before, ev.subject):
            if probe and len(probe.strip()) >= 2:
                idx = best_ch.content.find(probe.strip())
                if idx >= 0:
                    inner_pos = idx
                    break
        if (
            len(ch_list) > 1
            or inner_pos > 0
            or best_ch.chunk_index > 0
            or best_ch.char_start > 0
        ):
            chunk_order_map[ev.id] = (best_ch.chunk_index, best_ch.char_start + inner_pos)

    return source_ts_map, chunk_order_map


def render_qa_prompt(
    question: Question | str,
    anchor: Event | None,
    chain: Sequence[TraversedEdge],
    events_by_id: Mapping[str, Event],
    *,
    extra_anchors: Sequence[Event] = (),
    neighbors: Sequence[tuple[int, Event]] = (),
    source_chunks: Sequence[SourceChunk] = (),
    state_resolutions: Sequence[StateResolution] = (),
    question_intent: QuestionIntent | None = None,
    settings: JVSSettings | None = None,
) -> str:
    """Pure, deterministic prompt renderer for causal QA."""
    cfg = settings or JVSSettings()
    q_obj = (
        question
        if isinstance(question, Question)
        else Question(qid="Q000", question=str(question))
    )
    lines = [f"问题：{q_obj.question}"]

    def _fmt_event(ev: Event | None, prefix: str = "锚点事件") -> str:
        if ev is None:
            return f"{prefix}：(unknown) None|None|None|None"
        before_s = f" before:{ev.before}" if ev.before is not None else ""
        after_s = f" after:{ev.after}" if ev.after else ""
        reason_s = f" reason:{ev.reason}" if ev.reason else ""
        return (
            f"{prefix}：[{ev.id}] ({ev.ts}) {ev.type}|{ev.subject}|{ev.action}|{ev.object}"
            f"{before_s}{after_s}{reason_s}"
        )

    lines.append(_fmt_event(anchor))
    for extra in extra_anchors:
        if anchor is not None and extra.id == anchor.id:
            continue
        lines.append(_fmt_event(extra, "相关锚点"))

    # 零标签泄漏红线：仅 v201_compat=True 保留旧版读取 q_obj.type=="证据定位" 行为；
    # 非兼容模式严禁读取 q_obj.type，统一经由纯问句意图分类器 infer_question_intent() 识别！
    effective_intent: QuestionIntent | None = None
    if not cfg.v201_compat and cfg.enable_intent_routing:
        effective_intent = (
            question_intent
            if question_intent is not None
            else infer_question_intent(q_obj.question)
        )

    is_evidence_locate = (
        (q_obj.type == "证据定位" or "定位" in q_obj.question)
        if cfg.v201_compat
        else (
            effective_intent == QuestionIntent.EVIDENCE_LOCATE
            if cfg.enable_intent_routing
            else ("定位" in q_obj.question)
        )
    )
    if is_evidence_locate:
        srcs: set[str] = set()
        for ev in ([anchor] if anchor else []) + list(extra_anchors):
            if ev.source_hash:
                srcs.add(f"[src: {ev.corpus or '?'}#{str(ev.source_hash)[:12]}]")
        if srcs:
            lines.append("该变更的出处引用：" + "、".join(sorted(srcs)))
        lines.append(
            "回答提示：本题为「证据定位」，证据行请输出上方给出的出处引用"
            "（形如 [src: 群聊4#xxxxxxxxxxxx]），不要只写图库事件；"
            "若出处引用不可用，再退化到图库事件。"
        )

    if chain:
        lines.append(
            "证据链（含 strong/weak/pending 边；weak、pending 均为弱关联、"
            "仅供参考，不参与多跳）："
        )
        anchor_ids = {ev.id for ev in ([anchor] if anchor else []) + list(extra_anchors)}
        seen_after: set[str] = set()

        def _after_suffix(eid: str) -> str:
            if not cfg.render_chain_after or eid in anchor_ids or eid in seen_after:
                return ""
            ev = events_by_id.get(eid)
            if ev and (ev.after or ev.reason):
                seen_after.add(eid)
                af = f" after:{ev.after}" if ev.after else ""
                rs = f" reason:{ev.reason}" if ev.reason else ""
                return f"{af}{rs}"
            return ""

        for edge in chain:
            fe = events_by_id.get(edge.from_event)
            te = events_by_id.get(edge.to_event)
            strength = edge.strength or "?"
            tag = "/弱" if strength in ("weak", "pending") else ""
            if strength == "pending":
                tag += "（低置信,仅线索）"
            direct = ""
            if cfg.prioritize_direct_edges and (
                edge.from_event in anchor_ids or edge.to_event in anchor_ids
            ):
                direct = "【直接连锚点】"
            f_txt = (
                f"({fe.ts}){fe.subject}{fe.action}{fe.object}"
                if fe
                else f"({edge.from_event})"
            )
            t_txt = (
                f"({te.ts}){te.subject}{te.action}{te.object}"
                if te
                else f"({edge.to_event})"
            )
            lines.append(
                f"- {edge.type}/{strength}{tag}{direct}: "
                f"{f_txt}{_after_suffix(edge.from_event)} → "
                f"{t_txt}{_after_suffix(edge.to_event)}"
                f"｜理由:{edge.rationale or ''}"
            )
    else:
        lines.append("证据链：空（仅锚点事件可用）")

    if neighbors:
        lines.append("时间邻近事件（同语料±12天内，仅背景参考，未必有因果关系）：")
        for delta, ev in neighbors:
            sign = "+" if delta > 0 else ""
            af = f" after:{ev.after}" if ev.after else ""
            rs = f" reason:{ev.reason}" if ev.reason else ""
            lines.append(
                f"- [{sign}{delta}天] [{ev.id}] ({ev.ts}) {ev.type}|{ev.subject}|"
                f"{ev.action}|{ev.object}{af}{rs}"
            )

    # 阶段 1C：时序状态演化消歧摘要（先构造条目再输出标题，严禁出现空标题或遗漏已知日期有效状态）
    if (not cfg.v201_compat) and cfg.enable_state_resolution and state_resolutions:
        has_parallel_or_superseded = any(
            r.status in (StateStatus.PARALLEL_REF, StateStatus.SUPERSEDED)
            for r in state_resolutions
        )
        state_lines: list[str] = []
        for r in state_resolutions:
            ev = events_by_id.get(r.event_id)
            desc = (
                _format_event_brief(ev, r.effective_ts)
                if ev is not None
                else f"({r.effective_ts}) {r.event_id}"
            )
            date_normalized = bool(
                ev is not None
                and r.effective_ts != "unknown"
                and r.effective_ts != (ev.ts or "unknown")[:10]
            )
            if r.status == StateStatus.ACTIVE and (
                r.supersedes or r.note or date_normalized or has_parallel_or_superseded
            ):
                cov = f"｜覆盖旧状态:{','.join(r.supersedes)}" if r.supersedes else ""
                note_s = f"｜{r.note}" if r.note else (
                    f"｜日期归一:{r.effective_ts}" if date_normalized else ""
                )
                state_lines.append(f"- [最新有效状态] [{r.event_id}] {desc}{cov}{note_s}")
            elif r.status == StateStatus.SUPERSEDED:
                if r.superseded_by:
                    state_lines.append(
                        f"- [已被覆盖旧状态 → {r.superseded_by}] [{r.event_id}] {desc}"
                        f"｜依据:{r.basis}"
                    )
                else:
                    note_s = f"｜{r.note}" if r.note else f"｜依据:{r.basis}"
                    state_lines.append(
                        f"- [已被覆盖旧状态 → 存在未解冲突] [{r.event_id}] {desc}{note_s}"
                    )
            elif r.status == StateStatus.CONFLICT_UNRESOLVED:
                state_lines.append(f"- [存在未解冲突] [{r.event_id}] {desc}｜{r.note}")
            elif r.status == StateStatus.PARALLEL_REF:
                state_lines.append(f"- [并行参考/未知日期] [{r.event_id}] {desc}｜{r.note}")
        if state_lines:
            lines.append(
                "时序状态演化消歧摘要（优先采纳最新有效状态，警惕已被覆盖的旧状态与未解冲突）："
            )
            lines.extend(state_lines)

    if (not cfg.v201_compat) and cfg.enable_chunk_injection and source_chunks:
        lines.append("原文证据切片（source_hash 回表精选，补齐结构化抽取细节）：")
        for ch in source_chunks:
            compact_content = " ".join(
                ln.strip() for ln in ch.content.splitlines() if ln.strip()
            )
            ts_label = ch.ts or "unknown"
            corpus_label = ch.corpus or "?"
            lines.append(
                f"- [chunk: {corpus_label}#{ch.source_hash[:12]} ({ts_label})] {compact_content}"
            )

    if cfg.prompt_cause_guidance:
        lines.append(
            "回答提示：「原因」优先回答直接触发因素（已发生的具体事实/问题/数据），"
            "而非「为了什么」的目的性动机；两者都要说时，直接触发因素放最前。"
        )
    if cfg.prompt_origin_guidance:
        lines.append(
            "回答提示：当问题在问某变更的「出处/来源/为什么这样调整」时，"
            "「原因」除了直接触发因素，还应覆盖该变更所在的背景语境"
            "（该变更属于哪类体系/主题的调整、出自哪个群聊/哪条工作线的讨论、针对哪个上游改动），"
            "并在「证据」中优先引用最能定位该变更来源的事件。"
        )
    if cfg.prompt_evidence_first:
        supplied: dict[str, Event] = {}
        for ev in ([anchor] if anchor else []) + list(extra_anchors):
            supplied[ev.id] = ev
        for edge in chain:
            for eid in (edge.from_event, edge.to_event):
                ev = events_by_id.get(eid)
                if ev is not None:
                    supplied[eid] = ev
        for _, ev in neighbors:
            supplied[ev.id] = ev
        lines.append("已提供事件的编号与出处对照（只定位上述材料，不增加因果关系）：")
        for eid, ev in supplied.items():
            src = (
                f" [src: workspace/events #{str(ev.source_hash)[:12]}]"
                if ev.source_hash
                else ""
            )
            lines.append(f"- {eid} ({ev.ts}) {ev.subject}|{ev.action}|{ev.object}{src}")
        lines.append(
            "先在已提供证据中定位支持结论的真实事件编号和出处，再组织答案。"
            "最终仅输出原因、结果、证据三行。编号不得猜测；不足时说明证据不足。"
        )

    # 阶段 1D：意图路由三行回答指令（严格保持 原因：/结果：/证据： 格式兼容）
    if (not cfg.v201_compat) and cfg.enable_intent_routing and effective_intent is not None:
        if effective_intent == QuestionIntent.CAUSAL_UPDATE:
            lines.append(
                "意图指令（因果更新）：「原因」须写明原方案背景与原文中的直接实质触发原因；"
                "「结果」须写明变更后的最新有效方案（如有被覆盖旧状态，须明确区分新旧方案）。"
            )
        elif effective_intent == QuestionIntent.CORRECTION:
            lines.append(
                "意图指令（事实纠错）：「原因」须写明误记内容与被纠正的原因依据；"
                "「结果」须写明正确事实并与误记内容形成明确对照。"
            )
        elif effective_intent == QuestionIntent.TEMPORAL_STATE:
            lines.append(
                "意图指令（时序状态）：若存在上游变更/改期/取消原因请在「原因」中写明；"
                "若无上游因果，「原因」直接陈述原文事实依据与核心结论值，严禁写空洞套话或把同日无关事件强拼为因果；"
                "「结果」给出最终有效时间/状态（若存在未解冲突请并列提示）。"
            )
        elif effective_intent == QuestionIntent.FACT_LOOKUP:
            lines.append(
                "意图指令（事实查询）：若存在上游因果则在「原因」中写明；"
                "若无上游因果，「原因」直接陈述原文事实依据与核心结论值，严禁写空洞套话或把同日无关事件强拼为因果；"
                "「结果」直接给出准确事实值。"
            )
        elif effective_intent == QuestionIntent.EVIDENCE_LOCATE:
            lines.append(
                "意图指令（证据定位）：「原因」简述对应记录的事实依据，「结果」写明核心内容，"
                "「证据」优先输出 [src: ...] 出处引用与事件编号。"
            )

    lines.append("请只依据以上信息回答，不编造。严格按以下三行格式输出（每行尽量简短、给出来源时间与编号）：")
    lines.append("原因：<为什么>")
    lines.append("结果：<产生了什么结果/后续动作>")
    lines.append("证据：<引用最关键的事件(时间+主体+对象)，如证据不足请明说>")
    return "\n".join(lines)


def _offline_extractive_answer(
    anchor: Event | None,
    chain: Sequence[TraversedEdge],
    events_by_id: Mapping[str, Event],
    degradation: DegradationAssessment | None,
    *,
    question: str = "",
    extra_anchors: Sequence[Event] = (),
    source_chunks: Sequence[SourceChunk] = (),
    state_resolutions: Sequence[StateResolution] = (),
    question_intent: QuestionIntent | None = None,
    settings: JVSSettings | None = None,
) -> tuple[str, list[str]]:
    """Build deterministic extractive answer and [src:] citations when LLM is disabled."""
    if anchor is None:
        return "(未找到相关事件，无法回答)", []

    cfg = settings or JVSSettings()

    # 严格兼容模式 v201_compat=True：100% 冻结旧版逻辑（40/40 与 v2.0.1 基线 0 漂移）
    if cfg.v201_compat:
        ev_chain: list[str] = []
        if anchor.source_hash:
            ev_chain.append(f"[src: workspace/events #{str(anchor.source_hash)[:12]}]")
        for edge in chain:
            for eid in (edge.from_event, edge.to_event):
                ev = events_by_id.get(eid)
                if ev and ev.source_hash:
                    ref = f"[src: workspace/events #{str(ev.source_hash)[:12]}]"
                    if ref not in ev_chain:
                        ev_chain.append(ref)

        cause_edge = next((e for e in chain if e.type in ("cause", "trigger")), None)
        if cause_edge and cause_edge.rationale:
            cause_line = cause_edge.rationale
        elif degradation and degradation.degraded and degradation.statement:
            cause_line = degradation.statement
        elif anchor.reason:
            cause_line = anchor.reason
        else:
            cause_line = "证据不足（图谱未发现明确上游原因边）"

        effect_line = (
            f"({anchor.ts}) {anchor.subject or anchor.object}: "
            f"{anchor.action or ''} {anchor.after or anchor.object or ''}"
        ).strip()
        src_text = " ".join(ev_chain[:3]) if ev_chain else f"{anchor.id} ({anchor.ts})"
        if (
            degradation
            and degradation.degraded
            and degradation.degradation_class != DegradationClass.NONE
        ):
            note = f" [降级:{degradation.degradation_class.value}]"
        else:
            note = ""
        text = f"原因：{cause_line}{note}\n结果：{effect_line}\n证据：{src_text}"
        return text, ev_chain

    # ---------- v2.1 离线抽取器：真实消费 1B 原文切片 + 1C 状态消歧 + 1D 意图路由 ----------
    all_anchors = [anchor, *[ev for ev in extra_anchors if ev.id != anchor.id]]
    chain_evs = [
        events_by_id[eid]
        for edge in chain
        for eid in (edge.from_event, edge.to_event)
        if eid in events_by_id
    ]
    effective_chunks = list(source_chunks) if cfg.enable_chunk_injection else []

    # 先识别 1D 纯问句意图（严禁读取 Question.type），供拒答守卫与模板分流共同消费
    effective_intent: QuestionIntent | None = None
    if cfg.enable_intent_routing:
        effective_intent = (
            question_intent
            if question_intent is not None
            else (infer_question_intent(question) if question.strip() else None)
        )

    # 0) 无实质接地证据拒答守卫（防止半真半假诱导题与泛词兜底强答）
    if question.strip() and not _has_grounded_evidence(
        question, all_anchors, chain_evs, effective_chunks, intent=effective_intent
    ):
        abstain_text = (
            "原因：证据不足，未在图谱或原文切片中找到与问题直接相关的记录。\n"
            "结果：无法确认，暂无相关记录。\n"
            "证据：无直接相关证据"
        )
        return abstain_text, []

    # 1) 消费 1C 状态消歧结果：识别最新 ACTIVE 状态、旧被覆盖状态与未解冲突（含环/分叉传播）
    res_by_id: dict[str, StateResolution] = (
        {r.event_id: r for r in state_resolutions}
        if (cfg.enable_state_resolution and state_resolutions)
        else {}
    )
    active_ev: Event = anchor
    superseded_ev: Event | None = None
    conflict_evs: list[Event] = []
    transition_basis: str | None = None

    def _collect_conflict_candidates(for_event: Event) -> list[Event]:
        """仅收集与 for_event 同一冲突组/同主题的未解冲突候选事件，绝不混入无关主题冲突。"""
        direct_conflicts = [
            events_by_id[r.event_id]
            for r in state_resolutions
            if r.status == StateStatus.CONFLICT_UNRESOLVED
            and r.event_id in events_by_id
            and (for_event.id in r.supersedes or r.event_id == for_event.id)
        ]
        if len(direct_conflicts) >= 2:
            return direct_conflicts
        topic_conflicts = [
            events_by_id[r.event_id]
            for r in state_resolutions
            if r.status == StateStatus.CONFLICT_UNRESOLVED
            and r.event_id in events_by_id
            and (
                r.event_id == for_event.id
                or for_event.id in r.note
                or is_same_topic_event(for_event, events_by_id[r.event_id])
            )
        ]
        return topic_conflicts

    anchor_res = res_by_id.get(anchor.id)
    if anchor_res is not None:
        if anchor_res.status == StateStatus.SUPERSEDED:
            winner_res = (
                res_by_id.get(anchor_res.superseded_by) if anchor_res.superseded_by else None
            )
            if (
                anchor_res.superseded_by
                and winner_res is not None
                and winner_res.status != StateStatus.CONFLICT_UNRESOLVED
            ):
                winner = events_by_id.get(anchor_res.superseded_by)
                if winner is not None:
                    active_ev = winner
                    superseded_ev = anchor
                    transition_basis = anchor_res.basis
            else:
                # 旧状态演进至环路或分叉互斥冲突：绝不静默裁决单胜者，并列展示冲突候选
                cands = _collect_conflict_candidates(anchor)
                if cands:
                    active_ev = cands[0]
                    conflict_evs = cands[1:]
                    superseded_ev = anchor
                    transition_basis = "conflict"
        elif anchor_res.status == StateStatus.ACTIVE and anchor_res.supersedes:
            prev = events_by_id.get(anchor_res.supersedes[-1])
            if prev is not None:
                superseded_ev = prev
                transition_basis = anchor_res.basis
        elif anchor_res.status == StateStatus.CONFLICT_UNRESOLVED:
            conflict_evs = [
                ev for ev in _collect_conflict_candidates(anchor) if ev.id != anchor.id
            ]
        elif anchor_res.status == StateStatus.PARALLEL_REF:
            # 未知日期无闭环参考节点：若消歧组内存在明确日期 ACTIVE 节点则以已知日期节点为主
            dated_active = next(
                (
                    events_by_id[r.event_id]
                    for r in state_resolutions
                    if r.status == StateStatus.ACTIVE
                    and r.effective_ts != "unknown"
                    and r.event_id in events_by_id
                ),
                None,
            )
            if dated_active is not None:
                active_ev = dated_active

    active_res = res_by_id.get(active_ev.id)
    active_ts = (
        active_res.effective_ts
        if (active_res is not None and active_res.effective_ts != "unknown")
        else (active_ev.ts or "unknown")
    )

    # 3) 消费 1B 原文切片：精准抽取与问题/意图最相关的 1~2 句短句
    chunk_sents, used_chunks = _extract_relevant_chunk_sentences(
        question,
        effective_chunks,
        active_ev=active_ev,
        superseded_ev=superseded_ev,
        intent=effective_intent,
        max_sentences=2,
        max_chars=220,
    )
    chunk_excerpt = " ".join(chunk_sents).strip()

    # 4) 收集 [src:] 证据引用（覆盖最新有效事件、被覆盖旧事件、链表与命中切片）
    ev_chain: list[str] = []

    def _push_src(ev: Event | None) -> None:
        if ev is not None and ev.source_hash:
            is_loc = effective_intent == QuestionIntent.EVIDENCE_LOCATE and bool(ev.corpus)
            label = ev.corpus if is_loc else "workspace/events"
            sep = "#" if label != "workspace/events" else " #"
            ref = f"[src: {label}{sep}{str(ev.source_hash)[:12]}]"
            if ref not in ev_chain:
                ev_chain.append(ref)

    _push_src(active_ev)
    _push_src(superseded_ev)
    _push_src(anchor)
    for cev in conflict_evs:
        _push_src(cev)
    for edge in chain:
        for eid in (edge.from_event, edge.to_event):
            _push_src(events_by_id.get(eid))
    for ch in used_chunks:
        if ch.source_hash:
            is_loc = effective_intent == QuestionIntent.EVIDENCE_LOCATE and bool(ch.corpus)
            label = ch.corpus if is_loc else "workspace/events"
            sep = "#" if label != "workspace/events" else " #"
            ref = f"[src: {label}{sep}{str(ch.source_hash)[:12]}]"
            if ref not in ev_chain:
                ev_chain.append(ref)

    # 5) 查找与核心焦点事件同一连通子链内的有效强因边（防止抓无关次锚点边张冠李戴）
    focus_ids = {active_ev.id, anchor.id}
    if superseded_ev is not None:
        focus_ids.add(superseded_ev.id)
    connected_nodes: set[str] = set(focus_ids)
    changed_conn = True
    while changed_conn:
        changed_conn = False
        for e in chain:
            if e.from_event in connected_nodes and e.to_event not in connected_nodes:
                connected_nodes.add(e.to_event)
                changed_conn = True
            elif e.to_event in connected_nodes and e.from_event not in connected_nodes:
                connected_nodes.add(e.from_event)
                changed_conn = True

    valid_causal_edges = [
        e
        for e in chain
        if is_valid_causal_edge(e, conf_gate=cfg.conf_gate)
        and e.rationale
        and (e.from_event in connected_nodes or e.to_event in connected_nodes)
    ]
    valid_causal_edges.sort(
        key=lambda e: (
            0 if (e.from_event in focus_ids or e.to_event in focus_ids) else 1,
            0 if str(e.type or "").lower() in ("cause", "trigger") else 1,
            -(e.confidence or 0.0),
        )
    )
    strong_cause_edge = valid_causal_edges[0] if valid_causal_edges else None

    # 6) 按修复后优先级组装 cause_line：
    # 强因边 rationale -> 节点自身 reason -> 精选原文短句 -> 状态演进/事实 -> 降级兜底
    node_reason = active_ev.reason or (anchor.reason if anchor.id != active_ev.id else None)
    cause_parts: list[str] = []
    used_degradation_fallback = False

    if effective_intent == QuestionIntent.CORRECTION:
        if chunk_excerpt:
            cause_parts.append(f"原文纠错依据：{chunk_excerpt}")
        if strong_cause_edge and strong_cause_edge.rationale:
            cause_parts.append(strong_cause_edge.rationale)
        elif node_reason:
            cause_parts.append(node_reason)
    else:
        if strong_cause_edge and strong_cause_edge.rationale:
            cause_parts.append(strong_cause_edge.rationale)
        if node_reason and node_reason not in " ".join(cause_parts):
            cause_parts.append(node_reason)
        if chunk_excerpt and (
            not cause_parts
            or effective_intent
            in (
                QuestionIntent.CAUSAL_UPDATE,
                QuestionIntent.FACT_LOOKUP,
                QuestionIntent.TEMPORAL_STATE,
            )
        ):
            if not cause_parts:
                is_fact_or_temp = effective_intent in (
                    QuestionIntent.FACT_LOOKUP,
                    QuestionIntent.TEMPORAL_STATE,
                )
                prefix = "原文事实依据：" if is_fact_or_temp else "原文依据："
                cause_parts.append(f"{prefix}{chunk_excerpt}")
            elif len(" ".join(cause_parts)) < 90:
                cause_parts.append(f"原文补充：{chunk_excerpt}")

    if not cause_parts:
        if conflict_evs:
            cause_parts.append("存在未解冲突（同日不同源互斥或状态覆盖环路），无法自动裁决单一最新状态")
        elif superseded_ev is not None:
            old_v = superseded_ev.after or superseded_ev.object or superseded_ev.id
            new_v = active_ev.after or active_ev.object or active_ev.id
            basis_lbl = transition_basis or "temporal_override"
            cause_parts.append(f"状态更新（{basis_lbl}）：由「{old_v}」变更为「{new_v}」")
        elif effective_intent in (
            QuestionIntent.FACT_LOOKUP,
            QuestionIntent.TEMPORAL_STATE,
            QuestionIntent.EVIDENCE_LOCATE,
        ):
            cause_parts.append(f"图谱事实记录：{_format_event_brief(active_ev, active_ts)}")
        elif degradation and degradation.degraded and degradation.statement:
            cause_parts.append(degradation.statement)
            used_degradation_fallback = True
        else:
            cause_parts.append("证据不足（图谱未发现明确上游原因边）")
            used_degradation_fallback = True

    cause_line = "；".join(cause_parts)

    # 7) 组装 effect_line（真实消费 1C 最新有效状态 / 冲突提示 与 1D 意图风格）
    if conflict_evs:
        cand_strs = [_format_event_brief(active_ev, active_ts)]
        for cev in conflict_evs[:2]:
            cres = res_by_id.get(cev.id)
            cts = cres.effective_ts if (cres and cres.effective_ts != "unknown") else cev.ts
            cand_strs.append(_format_event_brief(cev, cts))
        effect_line = (
            f"【存在未解冲突，请核对原文】并列候选：{' ｜ '.join(cand_strs)}"
        )
    elif superseded_ev is not None:
        old_val = superseded_ev.after or superseded_ev.object or ""
        new_val = active_ev.after or active_ev.object or ""
        subj = active_ev.subject or superseded_ev.subject or ""
        if old_val and new_val and old_val != new_val:
            effect_line = (
                f"({active_ts}) {subj}已由「{old_val}」改为「{new_val}」"
                f"（最新有效状态：{active_ev.id}，覆盖旧状态 {superseded_ev.id}）"
            )
        else:
            effect_line = (
                f"{_format_event_brief(active_ev, active_ts)}"
                f"（最新有效状态：{active_ev.id}，覆盖旧状态 {superseded_ev.id}）"
            )
    elif effective_intent == QuestionIntent.CORRECTION:
        base_brief = _format_event_brief(active_ev, active_ts)
        if chunk_excerpt:
            effect_line = f"实际纠正结果：{base_brief}｜原文核对：{chunk_excerpt}"
        else:
            effect_line = f"实际结果：{base_brief}"
    else:
        base_brief = _format_event_brief(active_ev, active_ts)
        if chunk_excerpt and effective_intent in (
            QuestionIntent.FACT_LOOKUP,
            QuestionIntent.TEMPORAL_STATE,
            QuestionIntent.CAUSAL_UPDATE,
        ):
            # 简短补齐结构化抽取遗漏的数值/原文结论细节
            tail_sent = chunk_sents[-1] if chunk_sents else ""
            if (
                tail_sent
                and tail_sent not in base_brief
                and len(base_brief) + len(tail_sent) <= 240
            ):
                effect_line = f"{base_brief}（原文：{tail_sent}）"
            else:
                effect_line = base_brief
        else:
            effect_line = base_brief

    # 8) 证据行与降级标注（保持 M1-11 可观测性且不吞噬核心事实；冲突态并列展示全部候选 ID）
    if conflict_evs:
        id_list = " / ".join([active_ev.id, *(c.id for c in conflict_evs[:2])])
        ev_id_tag = f"{id_list} ({active_ts})"
    else:
        ev_id_tag = f"{active_ev.id} ({active_ts})"
    if superseded_ev is not None:
        ev_id_tag += f" <- {superseded_ev.id}"
    src_text = (
        f"{' '.join(ev_chain[:3])} ｜ {ev_id_tag}" if ev_chain else ev_id_tag
    )
    if (
        degradation
        and degradation.degraded
        and degradation.degradation_class != DegradationClass.NONE
        and (effective_intent == QuestionIntent.CAUSAL_UPDATE or used_degradation_fallback)
    ):
        note = f" [降级:{degradation.degradation_class.value}]"
    else:
        note = ""

    text = f"原因：{cause_line}{note}\n结果：{effect_line}\n证据：{src_text}"
    return text, ev_chain


class QAService:
    """Application service orchestrating causal retrieval, prompt rendering, QA, and batch runs."""

    def __init__(
        self,
        store: SQLiteGraphStore,
        retriever: HybridRetriever,
        *,
        settings: JVSSettings | None = None,
        llm: LLMClientPort | None = None,
        privacy_gate: PrivacyGate | None = None,
        fallback_policy: FallbackPolicy | None = None,
    ) -> None:
        self.store = store
        self.retriever = retriever
        self.settings = settings or JVSSettings()
        self.llm = llm
        self.privacy_gate = privacy_gate or PrivacyGate(
            names_path=self.settings.resolve_privacy_names_path(),
            require_names=self.settings.privacy_require_names,
            enabled=self.settings.privacy_enabled,
        )
        if fallback_policy is not None:
            self.fallback_policy = fallback_policy
        else:
            policy_path = self.settings.resolve_assets_dir() / "fallback.yaml"
            self.fallback_policy = load_fallback_policy(policy_path)

    def _traversal_config(self) -> TraversalConfig:
        return TraversalConfig(
            max_hops=self.settings.max_hops,
            conf_gate=self.settings.conf_gate,
            allow_weak_expand=self.settings.allow_weak_expand,
            reverse_enabled=self.settings.reverse_enabled,
            allowed_reverse_types=self.settings.effective_qa_reverse_types,
        )

    def prepare(self, question: Question | str) -> PreparedQA:
        """Retrieve anchors, traverse causal chains, assess fallback, and render prompt."""
        q_obj = (
            question
            if isinstance(question, Question)
            else Question(qid="Q000", question=str(question))
        )
        hits = self.retriever.retrieve(q_obj.question, k=self.settings.anchor_k)
        anchors = [h.event for h in hits]
        primary = anchors[0] if anchors else None

        events_by_id: dict[str, Event] = {ev.id: ev for ev in anchors}
        chain: list[TraversedEdge] = []
        seen_pairs: set[tuple[str, str]] = set()
        traversed_starts: set[str] = set()
        tcfg = self._traversal_config()

        primary_traversal: TraversalResult | None = None
        for idx, anchor in enumerate(anchors):
            traversed_starts.add(anchor.id)
            res = trace_causal_chain(
                anchor.id,
                self.store.get_event,
                self.store.get_incident_edges,
                tcfg,
            )
            if idx == 0:
                primary_traversal = res
            for ev in res.events:
                events_by_id[ev.id] = ev
            for edge in res.edges:
                pair = (edge.from_event, edge.to_event)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    chain.append(edge)

        neighbors: list[tuple[int, Event]] = []
        if primary is not None and self.settings.include_temporal_neighbors:
            anchor_ids = {a.id for a in anchors}
            neighbors = [
                (d, ev)
                for d, ev in self.retriever.temporal_neighbors(
                    primary, days=self.settings.neighbor_days, limit=5
                )
                if ev.id not in anchor_ids
            ][:4]

        # 阶段 1C：走索引补充同 subject 与同 source_hash 关联事件（严禁 list_events()）
        state_events_map: dict[str, Event] = dict(events_by_id)
        state_edges_map: dict[str, CausalEdge | TraversedEdge] = {
            e.edge_id: e for e in chain
        }
        state_resolutions: list[StateResolution] = []
        if (
            (not self.settings.v201_compat)
            and self.settings.enable_state_resolution
            and anchors
        ):
            added_ids: list[str] = []
            # 1) 同 subject 索引查询（idx_events_subject），受控限流保障 10k 性能
            timeline_fn = getattr(self.store, "timeline", None)
            if callable(timeline_fn):
                seen_subjects: list[str] = []
                for anc in anchors[:3]:
                    subj = (anc.subject or "").strip()
                    if len(subj) >= 2 and subj not in seen_subjects:
                        seen_subjects.append(subj)
                for subj in seen_subjects:
                    try:
                        tl = timeline_fn(subject=subj)
                    except ValueError:
                        continue
                    tl_items = list(tl.events)
                    if len(tl_items) > 25:
                        tl_items = tl_items[:5] + tl_items[-20:]
                    for item in tl_items:
                        ev = item.event
                        if ev.id not in state_events_map:
                            state_events_map[ev.id] = ev
                            events_by_id[ev.id] = ev
                            added_ids.append(ev.id)

            # 2) 同 source_hash 索引查询（idx_events_source_hash），仅纳入同主题事件防合批串台
            by_hash_fn = getattr(self.store, "get_events_by_source_hashes", None)
            if callable(by_hash_fn):
                anchors_by_hash: dict[str, list[Event]] = {}
                for anc in anchors[:3]:
                    if anc.source_hash:
                        anchors_by_hash.setdefault(anc.source_hash, []).append(anc)
                anchor_hashes = list(anchors_by_hash.keys())
                if anchor_hashes:
                    hash_events = by_hash_fn(anchor_hashes)
                    per_hash_count: dict[str, int] = {}
                    for ev in hash_events:
                        h = ev.source_hash or ""
                        if per_hash_count.get(h, 0) >= 25:
                            continue
                        if ev.id in state_events_map:
                            continue
                        ref_anchors = anchors_by_hash.get(h, ())
                        if not any(is_same_topic_event(ev, ref) for ref in ref_anchors):
                            continue
                        per_hash_count[h] = per_hash_count.get(h, 0) + 1
                        state_events_map[ev.id] = ev
                        events_by_id[ev.id] = ev
                        added_ids.append(ev.id)

            incident_fn = getattr(self.store, "get_incident_edges", None)
            if callable(incident_fn) and added_ids:
                for eid in added_ids:
                    for edge in incident_fn(eid):
                        if (
                            edge.id not in state_edges_map
                            and edge.from_event in state_events_map
                            and edge.to_event in state_events_map
                        ):
                            state_edges_map[edge.id] = edge

            def _run_state_resolution() -> list[StateResolution]:
                s_events = list(state_events_map.values())
                r_hashes = list(
                    dict.fromkeys(ev.source_hash for ev in s_events if ev.source_hash)
                )
                m_chunks: list[SourceChunk] = []
                resolve_fn = getattr(self.retriever, "resolve_chunks_by_hashes", None)
                if callable(resolve_fn) and r_hashes:
                    m_chunks = list(
                        resolve_fn(r_hashes, max_chars=self.settings.chunk_max_chars)
                    )
                sts_map, ord_map = _build_chunk_time_and_order_maps(s_events, m_chunks)
                return resolve_temporal_states(
                    s_events,
                    list(state_edges_map.values()),
                    source_ts_map=sts_map,
                    chunk_order_map=ord_map,
                    default_year=self.settings.default_year,
                    conf_gate=self.settings.conf_gate,
                )

            state_resolutions = _run_state_resolution()

            # 若主锚点已被未遍历过的最新 ACTIVE 节点覆盖，对其补跑一次因果链追踪并纳入证据链
            if primary is not None and state_resolutions:
                res_map_init = {r.event_id: r for r in state_resolutions}
                p_res_init = res_map_init.get(primary.id)
                if (
                    p_res_init is not None
                    and p_res_init.status == StateStatus.SUPERSEDED
                    and p_res_init.superseded_by
                    and p_res_init.superseded_by not in traversed_starts
                ):
                    winner_id = p_res_init.superseded_by
                    traversed_starts.add(winner_id)
                    w_res = trace_causal_chain(
                        winner_id,
                        self.store.get_event,
                        self.store.get_incident_edges,
                        tcfg,
                    )
                    added_new_graph_items = False
                    for ev in w_res.events:
                        if ev.id not in events_by_id:
                            events_by_id[ev.id] = ev
                        if ev.id not in state_events_map:
                            state_events_map[ev.id] = ev
                            added_new_graph_items = True
                    for edge in w_res.edges:
                        pair = (edge.from_event, edge.to_event)
                        if pair not in seen_pairs:
                            seen_pairs.add(pair)
                            chain.append(edge)
                        if edge.edge_id not in state_edges_map:
                            state_edges_map[edge.edge_id] = edge
                            added_new_graph_items = True
                    if added_new_graph_items:
                        state_resolutions = _run_state_resolution()

        if self.settings.prioritize_direct_edges and anchors:
            anchor_ids = {a.id for a in anchors}
            chain.sort(
                key=lambda ed: (
                    0 if (ed.from_event in anchor_ids or ed.to_event in anchor_ids) else 1,
                    0 if ed.strength == "strong" else 1,
                    -(ed.confidence or 0.0),
                )
            )

        degradation: DegradationAssessment | None = None
        causal_evidence_sufficient: bool | None = None
        if self.settings.v201_compat:
            if primary_traversal is not None and primary_traversal.ok:
                degradation = assess_degradation(primary_traversal, self.fallback_policy)
        elif anchors:
            degradation, causal_evidence_sufficient = assess_qa_degradation(
                primary_traversal,
                chain,
                self.fallback_policy,
                conf_gate=self.settings.conf_gate,
                total_events=len(events_by_id),
            )

        # 若状态消歧发现锚点已被更新的 ACTIVE 覆盖或处于未解冲突，确保相关事件均参与回表
        chunk_target_events: list[Event] = list(anchors)
        if state_resolutions and primary is not None:
            res_map = {r.event_id: r for r in state_resolutions}
            existing_ids = {e.id for e in chunk_target_events}
            p_res = res_map.get(primary.id)
            if p_res is not None and p_res.status == StateStatus.SUPERSEDED and p_res.superseded_by:
                winner_ev = events_by_id.get(p_res.superseded_by)
                if winner_ev is not None and winner_ev.id not in existing_ids:
                    chunk_target_events.insert(0, winner_ev)
                    existing_ids.add(winner_ev.id)
            for r in state_resolutions:
                if r.status == StateStatus.CONFLICT_UNRESOLVED and r.event_id not in existing_ids:
                    c_ev = events_by_id.get(r.event_id)
                    if c_ev is not None:
                        chunk_target_events.insert(0, c_ev)
                        existing_ids.add(c_ev.id)

        source_chunks: list[SourceChunk] = []
        filtered_chunks_count = 0
        if (
            (not self.settings.v201_compat)
            and self.settings.enable_chunk_injection
            and chunk_target_events
            and self.settings.chunk_top_k > 0
        ):
            # 开启切片级隐私过滤时多取候选再过滤截断，避免被剔除的脏切片白白挤占干净切片配额
            need_overfetch = self.settings.chunk_privacy_filter and self.privacy_gate.enabled
            fetch_k = (
                max(self.settings.chunk_top_k * 3, self.settings.chunk_top_k + 8)
                if need_overfetch
                else self.settings.chunk_top_k
            )
            raw_chunks = self.retriever.retrieve_chunks_for_events(
                q_obj.question,
                chunk_target_events,
                top_k=fetch_k,
                max_chars=self.settings.chunk_max_chars,
            )
            source_chunks, filtered_records = filter_source_chunks_for_privacy(
                raw_chunks,
                self.privacy_gate,
                enabled=self.settings.chunk_privacy_filter,
                max_keep=self.settings.chunk_top_k,
            )
            filtered_chunks_count = len(filtered_records)

        # 阶段 1D：零标签泄漏纯问句意图分类（严禁读取 q_obj.type）
        question_intent: QuestionIntent | None = None
        if (not self.settings.v201_compat) and self.settings.enable_intent_routing:
            question_intent = infer_question_intent(q_obj.question)

        prompt = render_qa_prompt(
            q_obj,
            primary,
            chain,
            events_by_id,
            extra_anchors=anchors[1:],
            neighbors=neighbors,
            source_chunks=source_chunks,
            state_resolutions=state_resolutions,
            question_intent=question_intent,
            settings=self.settings,
        )
        prompt_sha = _sha256_bytes(prompt.encode("utf-8"))
        return PreparedQA(
            qid=q_obj.qid,
            question=q_obj.question,
            prompt=prompt,
            prompt_sha256=prompt_sha,
            anchors=anchors,
            chain=chain,
            degradation=degradation,
            neighbors=neighbors,
            source_chunks=source_chunks,
            filtered_chunks_count=filtered_chunks_count,
            state_resolutions=state_resolutions,
            question_intent=question_intent,
            causal_evidence_sufficient=causal_evidence_sufficient,
        )

    def ask(self, question: Question | str, *, use_llm: bool = True) -> QAAnswer:
        """Answer a single question using the causal graph (LLM or offline extractive mode)."""
        prep = self.prepare(question)
        if not prep.anchors:
            return QAAnswer(
                qid=prep.qid,
                question=prep.question,
                answer_text="(未找到相关事件，无法回答)",
                pipeline_ok=False,
                prompt_sha256=prep.prompt_sha256,
                trace="no_anchors",
            )

        events_by_id: dict[str, Event] = {ev.id: ev for ev in prep.anchors}
        extra_ids: set[str] = {
            *(e.from_event for e in prep.chain),
            *(e.to_event for e in prep.chain),
        }
        for res in prep.state_resolutions:
            extra_ids.add(res.event_id)
            if res.superseded_by:
                extra_ids.add(res.superseded_by)
            extra_ids.update(res.supersedes)
        missing_ids = [eid for eid in extra_ids if eid not in events_by_id]
        if missing_ids:
            batch_fn = getattr(self.store, "get_events_by_ids", None)
            if callable(batch_fn):
                events_by_id.update(batch_fn(missing_ids))
            else:
                for eid in missing_ids:
                    fetched = self.store.get_event(eid)
                    if fetched is not None:
                        events_by_id[eid] = fetched

        ev_chain: list[str] = []
        for ev in prep.anchors:
            if ev.source_hash:
                ref = f"[src: workspace/events #{str(ev.source_hash)[:12]}]"
                if ref not in ev_chain:
                    ev_chain.append(ref)
        for edge in prep.chain:
            for eid in (edge.from_event, edge.to_event):
                ev = events_by_id.get(eid)
                if ev and ev.source_hash:
                    ref = f"[src: workspace/events #{str(ev.source_hash)[:12]}]"
                    if ref not in ev_chain:
                        ev_chain.append(ref)

        if not use_llm:
            ans_text, offline_chain = _offline_extractive_answer(
                prep.anchors[0],
                prep.chain,
                events_by_id,
                prep.degradation,
                question=prep.question,
                extra_anchors=prep.anchors[1:],
                source_chunks=prep.source_chunks,
                state_resolutions=prep.state_resolutions,
                question_intent=prep.question_intent,
                settings=self.settings,
            )
            intent_tag = prep.question_intent.value if prep.question_intent else "none"
            return QAAnswer(
                qid=prep.qid,
                question=prep.question,
                answer_text=ans_text,
                evidence_chain=offline_chain,
                anchors=[a.id for a in prep.anchors],
                degradation=prep.degradation,
                pipeline_ok=True,
                prompt_sha256=prep.prompt_sha256,
                trace=(
                    f"mode=offline anchors={len(prep.anchors)} edges={len(prep.chain)} "
                    f"chunks={len(prep.source_chunks)} intent={intent_tag}"
                ),
            )

        if self.llm is None:
            raise RuntimeError("use_llm=True requires a configured LLM client")

        # Fail-closed privacy check before calling LLM
        self.privacy_gate.assert_outbound(prep.prompt, where=f"qa/ask/{prep.qid}")
        t0 = datetime.now(UTC)
        answer_text = self.llm.complete_text(
            [{"role": "user", "content": prep.prompt}]
        )
        latency_ms = int((datetime.now(UTC) - t0).total_seconds() * 1000)
        deg_tag = (
            prep.degradation.degradation_class.value
            if prep.degradation
            else DegradationClass.NONE.value
        )
        return QAAnswer(
            qid=prep.qid,
            question=prep.question,
            answer_text=answer_text,
            evidence_chain=ev_chain,
            anchors=[a.id for a in prep.anchors],
            degradation=prep.degradation,
            latency_ms=latency_ms,
            pipeline_ok=bool(answer_text.strip()),
            prompt_sha256=prep.prompt_sha256,
            trace=(
                f"mode=llm model={self.llm.model_name} "
                f"anchors={len(prep.anchors)} edges={len(prep.chain)} deg={deg_tag}"
            ),
        )

    def _preflight(
        self, questions: Sequence[Question]
    ) -> tuple[list[PreparedQA], list[dict[str, Any]]]:
        prepared: list[PreparedQA] = []
        blocked: list[dict[str, Any]] = []
        for q in questions:
            prep = self.prepare(q)
            prepared.append(prep)
            try:
                self.privacy_gate.assert_outbound(prep.prompt, where=f"preflight/{q.qid}")
            except PrivacyBlocked as exc:
                blocked.append(
                    {
                        "qid": q.qid,
                        "reason": str(exc),
                        "prompt_sha256": prep.prompt_sha256,
                    }
                )
        return prepared, blocked

    @staticmethod
    def _inspect_resume(
        answers_path: Path,
        meta_path: Path,
        *,
        expected_prompts: Mapping[str, str],
        expected_model: str,
        expected_max_tokens: int,
    ) -> tuple[dict[str, QAAnswer], int, int, list[dict[str, str]]]:
        reused: dict[str, QAAnswer] = {}
        dropped_failed = 0
        broken_lines = 0
        conflicts: list[dict[str, str]] = []

        if not answers_path.is_file():
            return reused, dropped_failed, broken_lines, conflicts

        prev_prompts: dict[str, str] = {}
        prev_model: str | None = None
        prev_max_tokens: int | None = None
        has_prev_meta = False

        if meta_path.is_file():
            try:
                raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                has_prev_meta = isinstance(raw_meta, dict)
                for p in (raw_meta.get("prompts") or []):
                    if isinstance(p, dict) and p.get("qid") and p.get("prompt_sha256"):
                        prev_prompts[str(p["qid"])] = str(p["prompt_sha256"])
                prev_model = (raw_meta.get("provider") or {}).get("model")
                prev_max_tokens = (raw_meta.get("settings") or {}).get("llm_max_tokens")
            except (OSError, ValueError):
                has_prev_meta = False

        with answers_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    raw = json.loads(s)
                    ans = QAAnswer.model_validate(raw)
                except (ValueError, Exception):
                    broken_lines += 1
                    continue
                if not ans.pipeline_ok:
                    dropped_failed += 1
                    continue

                reason: str | None = None
                if not has_prev_meta:
                    reason = "no_previous_meta"
                elif ans.qid not in expected_prompts:
                    reason = "qid_not_in_current_set"
                elif ans.qid not in prev_prompts:
                    reason = "prompt_sha_missing_in_previous_meta"
                elif prev_prompts[ans.qid] != expected_prompts[ans.qid]:
                    reason = "prompt_changed"
                elif prev_model != expected_model:
                    reason = "model_changed"
                elif prev_max_tokens != expected_max_tokens:
                    reason = "max_tokens_changed"

                if reason is not None:
                    conflicts.append({"qid": ans.qid, "reason": reason})
                else:
                    reused[ans.qid] = ans

        return reused, dropped_failed, broken_lines, conflicts

    def run_batch(
        self,
        questions_path: Path,
        out_dir: Path,
        *,
        use_llm: bool = True,
        agentic: bool = False,
        max_steps: int = 3,
        allow_blocked: bool = False,
        discard_incompatible: bool = False,
        dry_run: bool = False,
    ) -> tuple[RunMeta, int]:
        """Run a batch QA evaluation with preflight privacy gate and identity-checked resume."""
        questions = load_questions_jsonl(questions_path)
        prepared, blocked = self._preflight(questions)
        blocked_qids = {b["qid"] for b in blocked}

        base_model_id = self.llm.model_name if (use_llm and self.llm) else "offline-extractive"
        model_id = f"{base_model_id}|agentic:{max(1, int(max_steps))}" if agentic else base_model_id
        expected_prompts = {p.qid: p.prompt_sha256 for p in prepared}

        answers_path = out_dir / "answers.jsonl"
        gold_path = out_dir / "gold.jsonl"
        meta_path = out_dir / "run-meta.json"

        reused, dropped_failed, broken_lines, conflicts = self._inspect_resume(
            answers_path,
            meta_path,
            expected_prompts=expected_prompts,
            expected_model=model_id,
            expected_max_tokens=self.settings.llm_max_tokens,
        )

        prompt_entries = [
            {
                "qid": p.qid,
                "prompt_sha256": p.prompt_sha256,
                "prompt_bytes": len(p.prompt.encode("utf-8")),
                "anchors": len(p.anchors),
                "chain": len(p.chain),
                "source_chunks": len(p.source_chunks),
                "filtered_chunks": p.filtered_chunks_count,
                "gate": "blocked" if p.qid in blocked_qids else "sendable",
            }
            for p in prepared
        ]

        meta = RunMeta(
            started_at=_now_iso(),
            db_path=str(self.store.db_path),
            db_sha256=_sha256_file(self.store.db_path) if not self.store.is_memory else None,
            questions_path=str(questions_path),
            questions_sha256=_sha256_file(questions_path),
            provider={
                "model": model_id,
                "mode": (
                    ("agentic-llm" if use_llm else "agentic-offline")
                    if agentic
                    else ("llm" if use_llm else "offline")
                ),
                "agentic": agentic,
                "max_steps": max(1, int(max_steps)) if agentic else 1,
            },
            settings=self.settings.safe_summary(),
            requested=len(questions),
            sendable=len(questions) - len(blocked),
            blocked=blocked,
            prompts=prompt_entries,
            resume={
                "reused": len(reused),
                "discarded_failed": dropped_failed,
                "broken_lines_skipped": broken_lines,
                "discarded_incompatible": len(conflicts) if discard_incompatible else 0,
                "conflict_count": len(conflicts),
                "conflicts": conflicts[:20],
            },
        )

        if blocked and not allow_blocked:
            meta.status = "refused_privacy"
            meta.finished_at = _now_iso()
            return meta, EXIT_INPUT_OR_REFUSED

        if conflicts and not discard_incompatible:
            meta.status = "refused_resume_conflict"
            meta.finished_at = _now_iso()
            return meta, EXIT_RESUME_CONFLICT

        if dry_run:
            meta.status = "dry_run_ok"
            meta.finished_at = _now_iso()
            return meta, EXIT_OK

        out_dir.mkdir(parents=True, exist_ok=True)
        final_answers: list[QAAnswer] = []
        written_this_run = 0
        failed_qids: list[str] = []

        agentic_loop = None
        if agentic:
            from jvs.application.agentic_qa import AgenticCausalLoop

            agentic_loop = AgenticCausalLoop(self, max_steps=max_steps)

        for q in questions:
            if q.qid in blocked_qids:
                failed_qids.append(q.qid)
                continue
            if q.qid in reused and not conflicts:
                final_answers.append(reused[q.qid])
                continue
            if q.qid in reused and discard_incompatible:
                final_answers.append(reused[q.qid])
                continue
            if agentic_loop is not None:
                ans = agentic_loop.ask(q, use_llm=use_llm)
            else:
                ans = self.ask(q, use_llm=use_llm)
            final_answers.append(ans)
            written_this_run += 1
            if not ans.pipeline_ok:
                failed_qids.append(q.qid)

        with answers_path.open("w", encoding="utf-8") as fh:
            for ans in final_answers:
                fh.write(ans.model_dump_json() + "\n")

        with gold_path.open("w", encoding="utf-8") as fh:
            for q in questions:
                gold_row = {
                    "qid": q.qid,
                    "cause": q.gold_answer.cause,
                    "evidence_hint": q.gold_answer.evidence_hint,
                    "effect": q.gold_answer.effect,
                }
                fh.write(json.dumps(gold_row, ensure_ascii=False) + "\n")

        meta.records_ok = sum(1 for a in final_answers if a.pipeline_ok)
        meta.written_this_run = written_this_run
        meta.failed_qids = failed_qids
        meta.status = "completed" if not failed_qids else "partial"
        meta.finished_at = _now_iso()
        _write_json_atomic(meta_path, meta.model_dump())

        rc = EXIT_OK if not failed_qids else EXIT_PARTIAL_OR_DIFF
        return meta, rc

    def export_promptset(
        self,
        questions_path: Path,
        out_dir: Path,
        *,
        baseline_dir: Path | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Export offline per-question production prompts and verify/diff optional baseline."""
        questions = load_questions_jsonl(questions_path)
        prompts_dir = out_dir / "prompts"
        meta_path = out_dir / "prompt-meta.json"

        if (prompts_dir.exists() or meta_path.exists()) and not force:
            raise InputValidationError(
                f"输出目录已存在提示词产物（使用 --force 覆盖）: {out_dir}"
            )

        if baseline_dir is not None:
            self._validate_baseline_dir(baseline_dir)

        if force:
            if prompts_dir.exists():
                shutil.rmtree(prompts_dir)
            if meta_path.exists():
                meta_path.unlink()

        prompts_dir.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        total_chars = 0
        rendered_by_qid: dict[str, str] = {}

        for q in questions:
            prep = self.prepare(q)
            rendered_by_qid[q.qid] = prep.prompt
            out_file = prompts_dir / f"{q.qid}.md"
            raw_bytes = prep.prompt.encode("utf-8")
            out_file.write_bytes(raw_bytes)
            total_chars += len(prep.prompt)
            items.append(
                {
                    "qid": q.qid,
                    "file": f"prompts/{q.qid}.md",
                    "sha256": prep.prompt_sha256,
                    "bytes": len(raw_bytes),
                    "chars": len(prep.prompt),
                }
            )

        stats = self.store.stats()
        graph_sha = (
            _sha256_file(self.store.db_path) if not self.store.is_memory else None
        )
        qs_sha = _sha256_file(questions_path)
        meta_payload = {
            "schema": "jvs-promptset/2",
            "generated_at": _now_iso(),
            "total": len(questions),
            "total_chars": total_chars,
            "graph": {
                "path": str(self.store.db_path),
                "sha256": graph_sha,
                "events": stats["events"],
                "edges": stats["edges"],
            },
            "questions": {
                "path": str(questions_path),
                "sha256": qs_sha,
            },
            "settings": self.settings.safe_summary(),
            "prompts": items,
        }
        _write_json_atomic(meta_path, meta_payload)

        diff_report: dict[str, Any] | None = None
        if baseline_dir is not None:
            diff_report = self._diff_promptset(rendered_by_qid, baseline_dir)

        return {
            "total": len(questions),
            "total_chars": total_chars,
            "prompts_dir": str(prompts_dir),
            "meta_path": str(meta_path),
            "graph": meta_payload["graph"],
            "questions": meta_payload["questions"],
            "diff": diff_report,
        }

    @staticmethod
    def _validate_baseline_dir(baseline_dir: Path) -> dict[str, str]:
        """Recompute hashes from baseline prompt files on disk; reject tampered baselines."""
        base_meta_path = baseline_dir / "prompt-meta.json"
        base_prompts_dir = baseline_dir / "prompts"
        if not base_meta_path.is_file() or not base_prompts_dir.is_dir():
            raise InputValidationError(f"基线目录缺少 prompt-meta.json 或 prompts/: {baseline_dir}")
        try:
            base_meta = json.loads(base_meta_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise InputValidationError(f"基线 prompt-meta.json 损坏: {exc}") from exc

        entries = base_meta.get("prompts")
        if not isinstance(entries, list) or not entries:
            raise InputValidationError(f"基线 prompt-meta.json 缺少 prompts 列表: {baseline_dir}")

        baseline_texts: dict[str, str] = {}
        for entry in entries:
            qid = entry.get("qid")
            expected_sha = entry.get("sha256")
            if not qid or not expected_sha:
                raise InputValidationError("基线 prompt-meta.json 条目缺少 qid 或 sha256")
            prompt_file = base_prompts_dir / f"{qid}.md"
            if not prompt_file.is_file():
                raise InputValidationError(f"基线提示词文件缺失: {prompt_file}")
            raw_bytes = prompt_file.read_bytes()
            actual_sha = _sha256_bytes(raw_bytes)
            if actual_sha != expected_sha:
                raise InputValidationError(
                    f"基线文件哈希校验失败（可能被篡改）: {prompt_file}"
                )
            baseline_texts[qid] = raw_bytes.decode("utf-8")
        return baseline_texts

    def _diff_promptset(
        self,
        current_by_qid: Mapping[str, str],
        baseline_dir: Path,
    ) -> dict[str, Any]:
        baseline_texts = self._validate_baseline_dir(baseline_dir)
        cur_qids = set(current_by_qid.keys())
        base_qids = set(baseline_texts.keys())

        same = 0
        changed: list[dict[str, Any]] = []
        for qid in sorted(cur_qids & base_qids):
            if current_by_qid[qid] == baseline_texts[qid]:
                same += 1
            else:
                b_len = len(baseline_texts[qid])
                a_len = len(current_by_qid[qid])
                changed.append(
                    {
                        "qid": qid,
                        "before_chars": b_len,
                        "after_chars": a_len,
                        "delta": a_len - b_len,
                    }
                )
        only_new = sorted(cur_qids - base_qids)
        only_base = sorted(base_qids - cur_qids)
        chars_before = sum(len(v) for v in baseline_texts.values())
        chars_after = sum(len(v) for v in current_by_qid.values())
        different = bool(changed or only_new or only_base)
        return {
            "same": same,
            "changed": changed,
            "only_new": only_new,
            "only_base": only_base,
            "chars_before": chars_before,
            "chars_after": chars_after,
            "different": different,
        }
