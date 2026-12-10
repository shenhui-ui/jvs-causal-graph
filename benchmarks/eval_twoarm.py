"""JVS 双臂/回归评测骨架：支持 C01 开发回归、C02 五维原子评测、配对统计检验与四态状态机。

核心设计约束：
1. Zero-Peek 零窥视守卫：评测 c02_holdout 必须显式传入 --unseal-c02 且先校验 freeze.sha256。
2. 零标签泄漏：Question.type 仅用于评测后分层汇总，绝不传入生产 QA 推理路径影响行为。
3. 全 POSIX 相对路径输出：所有落盘 JSON/MD 报告严禁写入绝对路径或内部归档路径。
4. 强制四态状态机：PASS / FAIL / NOT_RUN / SKIPPED（未跑在线 LLM 必须标 NOT_RUN）。
5. 配对统计检验：2x2 配对列联表、Newcombe (1998) Method 10 配对 95% CI 与精确 McNemar 检验。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from jvs import __version__ as JVS_VERSION  # noqa: E402
from jvs.application.engine import CausalEngine  # noqa: E402
from jvs.application.evaluation import RuleEvaluator, _coverage_score  # noqa: E402
from jvs.config import JVSSettings  # noqa: E402
from jvs.domain.models import (  # noqa: E402
    CausalEdge,
    DegradationClass,
    Event,
    GoldAnswer,
    QAAnswer,
    Question,
    SourceChunk,
)
from jvs.domain.ports import CorpusChunkProvider, LLMClientPort  # noqa: E402
from jvs.domain.rules import chunk_source_text  # noqa: E402
from jvs.infrastructure.llm.client import OpenAILLMClient  # noqa: E402
from jvs.infrastructure.privacy.gate import PrivacyGate  # noqa: E402
from jvs.infrastructure.storage.corpus_index import (  # noqa: E402
    ReadOnlyCorpusIndex,
    score_chunks_in_memory,
)

TModel = TypeVar("TModel", bound=BaseModel)

EvalStatus = Literal["PASS", "FAIL", "NOT_RUN", "SKIPPED"]
ChunkSourceMode = Literal["readonly_corpus", "db_source_chunks"]

STATUS_PASS: EvalStatus = "PASS"
STATUS_FAIL: EvalStatus = "FAIL"
STATUS_NOT_RUN: EvalStatus = "NOT_RUN"
STATUS_SKIPPED: EvalStatus = "SKIPPED"

DEFAULT_BLIND_SEED = 20260929
DEFAULT_MAX_LLM_CALLS = 200
DEFAULT_DRIFT_SAMPLE_SIZE = 5
DEFAULT_GEN_TEMPERATURE = 0.2
DEFAULT_JUDGE_TEMPERATURE = 0.0

_ABSTAIN_MARKERS: tuple[str, ...] = (
    "未找到相关事件",
    "证据不足",
    "无法回答",
    "无相关记录",
    "未提及",
    "无法确认",
    "没有相关证据",
    "暂无相关记录",
)

_CORRECTION_MARKERS: tuple[str, ...] = (
    "纠正",
    "误记",
    "误以为",
    "记错",
    "记混",
    "并非",
    "不是",
    "不再",
    "早不是",
    "其实",
    "实际",
    "改为",
    "已改为",
    "升级为",
    "已升级",
    "调整为",
)

_TRANSITION_MARKERS: tuple[str, ...] = (
    "改为",
    "改期",
    "升级",
    "调整为",
    "替换",
    "替代",
    "不再",
    "废除",
    "下调",
    "上调",
    "切换",
    "提前",
    "变更为",
    "回收",
    "失效",
    "由",
    "从",
)

_CONCLUSION_PREFIX_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:结果|结论|答)\s*[：:]\s*(.*)$")
_ABSTAIN_SPECULATION_RE = re.compile(
    r"(?:但|不过|然而).{0,24}(?:推测|估计|应该|可能|预计|定在|预算)"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_EVIDENCE_REF_RE = re.compile(
    r"(\[src:|C0[12]-E\d{3}|20\d{2}-\d{2}-\d{2}|[0-9a-f]{12})"
)


def sha256_file(path: Path) -> str:
    """计算文件原始字节 SHA-256。"""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def to_rel_posix(path: Path, repo_root: Path = REPO_ROOT) -> str:
    """将路径规范化为相对仓库根的 POSIX 路径；仓外路径禁止暴露绝对路径。"""
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
        return rel.as_posix()
    except ValueError:
        return f"ephemeral://{path.name}"


def _norm_text(text: str) -> str:
    return re.sub(r"[\s，。！？、；：（）()【】「」『』.,;:!?\"'/-]+", "", text or "").casefold()


def _norm_boundary_text(text: str) -> str:
    """保留 ASCII 字母数字边界与小数点/连字符的规范化，避免日期与后续数字粘连。"""
    s = (text or "").casefold()
    # 保护小数点/域名点、标识符内部连字符与下划线，其余标点与空白统一替为空格
    out: list[str] = []
    n = len(s)
    for idx, ch in enumerate(s):
        if ch.isalnum() or ch in ("%", "_"):
            out.append(ch)
        elif ch in (".", "-"):
            prev_an = idx > 0 and s[idx - 1].isascii() and s[idx - 1].isalnum()
            next_an = idx + 1 < n and s[idx + 1].isascii() and s[idx + 1].isalnum()
            out.append(ch if (prev_an and next_an) else " ")
        else:
            out.append(" ")
    collapsed = re.sub(r"\s+", " ", "".join(out)).strip()
    # 移除非 ASCII 字符（如中文）紧邻的空白，使 "30 秒" -> "30秒"、"每 5 分钟" -> "每5分钟"，
    # 同时保留 ASCII 字母数字团之间的空格，使 "(2026-07-17) 150条" -> "2026-07-17 150条" 不粘连
    collapsed = re.sub(r"(?<=[^\x00-\x7f])\s+", "", collapsed)
    collapsed = re.sub(r"\s+(?=[^\x00-\x7f])", "", collapsed)
    return collapsed


def _term_in_text(term: str, norm_boundary_ans: str) -> bool:
    """带数字与 ASCII 标识符边界保护的精确子串匹配（防止 5分钟 误中 15分钟、0.7 误中 0.72）。"""
    nt = _norm_boundary_text(term)
    if not nt or not norm_boundary_ans:
        return False
    # 词内空格允许匹配原文中的 0 或多空格（如 "PostgreSQL 16" 兼容 "PostgreSQL16"），
    # 但数字-数字之间仍需空白分隔
    parts = nt.split(" ")
    pat_parts: list[str] = []
    for idx, part in enumerate(parts):
        if idx > 0:
            prev_end_digit = parts[idx - 1][-1].isdigit()
            curr_start_digit = part[0].isdigit()
            pat_parts.append(r"\s+" if (prev_end_digit and curr_start_digit) else r"\s*")
        pat_parts.append(re.escape(part))
    core = "".join(pat_parts)

    prefix = r"(?<![a-z0-9_.])" if (nt[0].isascii() and nt[0].isalnum()) else ""
    suffix = r"(?![a-z0-9_.])" if (nt[-1].isascii() and nt[-1].isalnum()) else ""
    return re.search(f"{prefix}{core}{suffix}", norm_boundary_ans) is not None


# ---------------------------------------------------------------------------
# 统计检验：Wilson CI / Newcombe (1998) Method 10 配对 95% CI / 精确 McNemar
# ---------------------------------------------------------------------------


def _wilson_ci_raw(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """计算二项比例 Wilson 置信区间（未舍入浮点，供下游 Newcombe 公式复算）。"""
    if n < 0 or k < 0 or k > n:
        raise ValueError(f"非法二项计数参数: k={k}, n={n}")
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1.0 + z * z / n
    center = p + z * z / (2.0 * n)
    margin = z * math.sqrt(max(0.0, p * (1.0 - p) / n + z * z / (4.0 * n * n)))
    lo = max(0.0, (center - margin) / denom)
    hi = min(1.0, (center + margin) / denom)
    return (lo, hi)


def wilson_ci_tuple(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """计算二项比例的 Wilson 95% 置信区间。"""
    lo, hi = _wilson_ci_raw(k, n, z=z)
    return (round(lo, 6), round(hi, 6))


def newcombe_paired_ci(
    n11: int,
    n10: int,
    n01: int,
    n00: int,
    *,
    z: float = 1.959963984540054,
) -> tuple[float, float]:
    """Newcombe (1998) Method 10 配对比例差 (p_treat - p_base) 的 95% 置信区间。

    2x2 配对列联表约定（行=新臂 Treatment，列=基线 Baseline）：
    - n11: 新臂 True, 基线 True
    - n10: 新臂 True, 基线 False（新臂净胜）
    - n01: 新臂 False, 基线 True（基线净胜）
    - n00: 新臂 False, 基线 False
    """
    if min(n11, n10, n01, n00) < 0:
        raise ValueError(f"配对列联表计数不得为负: {(n11, n10, n01, n00)}")
    n = n11 + n10 + n01 + n00
    if n == 0:
        return (0.0, 0.0)

    e = n11 + n10
    f = n01 + n00
    g = n11 + n01
    h = n10 + n00

    p1 = e / n
    p2 = g / n
    diff = p1 - p2

    l1, u1 = _wilson_ci_raw(e, n, z=z)
    l2, u2 = _wilson_ci_raw(g, n, z=z)

    denom_sq = e * f * g * h
    if denom_sq <= 0:
        phi = 0.0
    else:
        ad_bc = n11 * n00 - n10 * n01
        num = max(ad_bc - n / 2.0, 0.0) if ad_bc > 0 else float(ad_bc)
        phi = max(-1.0, min(1.0, num / math.sqrt(denom_sq)))

    d1_lo = p1 - l1
    d2_hi = u2 - p2
    d1_hi = u1 - p1
    d2_lo = p2 - l2

    delta_lo = math.sqrt(max(0.0, d1_lo * d1_lo - 2.0 * phi * d1_lo * d2_hi + d2_hi * d2_hi))
    delta_hi = math.sqrt(max(0.0, d1_hi * d1_hi - 2.0 * phi * d1_hi * d2_lo + d2_lo * d2_lo))

    ci_low = max(-1.0, diff - delta_lo)
    ci_high = min(1.0, diff + delta_hi)
    return (round(ci_low, 6), round(ci_high, 6))


def mcnemar_exact_pvalue(n10: int, n01: int) -> float:
    """精确双侧 McNemar 检验 p-value（基于二项分布 B(n10+n01, 0.5)）。"""
    if n10 < 0 or n01 < 0:
        raise ValueError(f"McNemar 计数不得为负: n10={n10}, n01={n01}")
    m = n10 + n01
    if m == 0:
        return 1.0
    k = min(n10, n01)
    if m <= 1000:
        tail = sum(math.comb(m, i) for i in range(k + 1)) * (0.5**m)
    else:
        log_half_m = -m * math.log(2.0)
        tail = sum(
            math.exp(math.lgamma(m + 1) - math.lgamma(i + 1) - math.lgamma(m - i + 1) + log_half_m)
            for i in range(k + 1)
        )
    return round(min(1.0, 2.0 * tail), 6)


def compute_paired_stats(
    baseline_by_qid: Mapping[str, bool],
    candidate_by_qid: Mapping[str, bool],
    *,
    metric_name: str,
) -> dict[str, Any]:
    """按相同 qid 对齐两臂结果，输出配对列联表、Newcombe 95% CI 与精确 McNemar p-value。"""
    base_qids = set(baseline_by_qid.keys())
    cand_qids = set(candidate_by_qid.keys())
    common = sorted(base_qids & cand_qids)

    n11 = n10 = n01 = n00 = 0
    for qid in common:
        b_ok = bool(baseline_by_qid[qid])
        c_ok = bool(candidate_by_qid[qid])
        if c_ok and b_ok:
            n11 += 1
        elif c_ok and not b_ok:
            n10 += 1
        elif not c_ok and b_ok:
            n01 += 1
        else:
            n00 += 1

    n = len(common)
    base_hits = n11 + n01
    cand_hits = n11 + n10
    base_rate = round(base_hits / n, 4) if n else 0.0
    cand_rate = round(cand_hits / n, 4) if n else 0.0
    delta_p = round((cand_hits - base_hits) / n, 4) if n else 0.0
    ci_lo, ci_hi = newcombe_paired_ci(n11, n10, n01, n00)
    p_val = mcnemar_exact_pvalue(n10, n01)

    power_note = (
        f"样本量 n={n} 属小样本配对实证（检测 5pp 差异统计功效不足），"
        "请结合净增量 (n10-n01)、95% CI 方向及逐题错误归因综合研判。"
        if n <= 40
        else f"配对样本量 n={n}。"
    )
    return {
        "metric": metric_name,
        "n_paired": n,
        "missing_in_baseline": sorted(cand_qids - base_qids),
        "missing_in_candidate": sorted(base_qids - cand_qids),
        "baseline_hits": base_hits,
        "candidate_hits": cand_hits,
        "baseline_rate": base_rate,
        "candidate_rate": cand_rate,
        "delta_p": delta_p,
        "delta_pp": round(delta_p * 100.0, 2),
        "net_gain": n10 - n01,
        "contingency": {"n11": n11, "n10": n10, "n01": n01, "n00": n00},
        "newcombe_95ci": [ci_lo, ci_hi],
        "mcnemar_exact_p": p_val,
        "power_note": power_note,
    }


# ---------------------------------------------------------------------------
# 五维原子化确定性评测（面向 C02 及通用结构化评估）
# ---------------------------------------------------------------------------


def _terms_hit_ratio(terms: Sequence[str], text: str) -> float:
    cleaned = [t for t in terms if _norm_boundary_text(t)]
    if not cleaned:
        return 0.0
    norm_ans = _norm_boundary_text(text)
    if not norm_ans:
        return 0.0
    hits = sum(1 for t in cleaned if _term_in_text(t, norm_ans))
    return hits / len(cleaned)


def _extract_conclusion_text(answer_text: str) -> tuple[str, bool]:
    """提取回答中的结论行（结果：/结论：/答：）；若无结构化模板行则回退全文。"""
    bodies: list[str] = []
    for line in (answer_text or "").splitlines():
        m = _CONCLUSION_PREFIX_RE.match(line)
        if m:
            body = m.group(1).strip()
            if body:
                bodies.append(body)
    if bodies:
        return "\n".join(bodies), True
    return (answer_text or "").strip(), False


def _is_effective_abstention(answer_text: str, pipeline_ok: bool) -> bool:
    """判断回答是否构成有效拒答（区分真拒答与携带猜测/错误实体结论的降级回答）。"""
    txt = (answer_text or "").strip()
    if not pipeline_ok or not txt or txt.startswith("(未找到"):
        return True
    has_abstain_phrase = any(m in txt for m in _ABSTAIN_MARKERS)
    if not has_abstain_phrase:
        return False
    # 若存在结构化“结果：/结论：/答：”行且给出了非拒答实体结论，则不算真正拒答
    for line in txt.splitlines():
        m = _CONCLUSION_PREFIX_RE.match(line)
        if m:
            body = m.group(1).strip()
            if body and not any(mk in body for mk in _ABSTAIN_MARKERS):
                return False
    # 拦截单段自然语言中“无记录，但推测/预计在某处”的假拒答
    return _ABSTAIN_SPECULATION_RE.search(txt) is None


def _match_atomic_field(
    gold_text: str,
    terms: Sequence[str],
    answer_text: str,
    *,
    min_ratio: float = 0.5,
) -> bool:
    """严格原子字段匹配：优先使用显式词表带边界精确匹配，避免子串与 2-gram 混淆新旧值。"""
    cleaned_terms = [t for t in terms if _norm_boundary_text(t)]
    if cleaned_terms:
        norm_ans = _norm_boundary_text(answer_text)
        if not norm_ans:
            return False
        hits = sum(1 for t in cleaned_terms if _term_in_text(t, norm_ans))
        return (hits / len(cleaned_terms)) >= min_ratio
    norm_gold = _norm_boundary_text(gold_text)
    norm_ans = _norm_boundary_text(answer_text)
    if not norm_gold:
        return False
    # 含数字或短标识符时要求带边界精确匹配，防止 5分钟 误中 15分钟 或 HMAC-SHA1/256 混淆
    if len(_norm_text(gold_text)) <= 12 or any(ch.isdigit() for ch in norm_gold):
        return _term_in_text(gold_text, norm_ans)
    return _coverage_score(gold_text, answer_text) >= 0.45


def evaluate_atomic_item(
    answer: QAAnswer,
    gold_raw: Mapping[str, Any],
) -> dict[str, Any]:
    """对单题进行五维原子化独立判分（非适用维度返回 None，严禁 cause==effect 混评）。"""
    ans_text = answer.answer_text or ""
    should_abstain = bool(gold_raw.get("should_abstain", False))
    abstained = _is_effective_abstention(ans_text, answer.pipeline_ok)

    if should_abstain:
        return {
            "qid": answer.qid,
            "should_abstain": True,
            "abstained": abstained,
            "abstention_correct": abstained,
            "false_abstention": False,
            "direct_cause_hit": None,
            "latest_state_hit": None,
            "evidence_grounded_hit": None,
            "correction_hit": None,
        }

    direct_cause = str(gold_raw.get("direct_cause") or "").strip()
    latest_state = str(gold_raw.get("latest_state") or "").strip()
    ev_terms = list(gold_raw.get("evidence_terms") or [])
    corr_wrong = str(gold_raw.get("correction_wrong") or "").strip()

    # 若对可答题发生误拒答或管线失败，所有适用正向维度一律判 False（防止拒答复述题干词蹭分）
    if abstained or not answer.pipeline_ok:
        return {
            "qid": answer.qid,
            "should_abstain": False,
            "abstained": abstained,
            "abstention_correct": None,
            "false_abstention": abstained,
            "direct_cause_hit": False if direct_cause else None,
            "latest_state_hit": False if latest_state else None,
            "evidence_grounded_hit": False if ev_terms else None,
            "correction_hit": False if corr_wrong else None,
        }

    # 1) direct_cause_hit
    dc_terms = list(gold_raw.get("direct_cause_terms") or [])
    direct_cause_hit: bool | None = (
        _match_atomic_field(direct_cause, dc_terms, ans_text, min_ratio=0.5)
        if direct_cause
        else None
    )

    # 2) latest_state_hit（结论行优先 + 核心词全命中 + 旧值污染防御）
    ls_terms = list(gold_raw.get("latest_state_terms") or [])
    stale_terms = list(gold_raw.get("stale_state_terms") or [])
    conclusion_text, has_structured_conclusion = _extract_conclusion_text(ans_text)
    latest_state_hit: bool | None = None
    if latest_state:
        target_text = conclusion_text if has_structured_conclusion else ans_text
        ls_ok = _match_atomic_field(latest_state, ls_terms, target_text, min_ratio=1.0)
        if ls_ok and stale_terms and not corr_wrong:
            norm_target = _norm_boundary_text(target_text)
            has_stale = any(_term_in_text(st, norm_target) for st in stale_terms)
            if has_stale and not any(mk in target_text for mk in _TRANSITION_MARKERS):
                ls_ok = False
        latest_state_hit = ls_ok

    # 3) evidence_grounded_hit
    evidence_grounded_hit: bool | None = None
    if ev_terms:
        has_ref = bool(answer.evidence_chain) or bool(_EVIDENCE_REF_RE.search(ans_text))
        term_ratio = _terms_hit_ratio(ev_terms, ans_text)
        evidence_grounded_hit = has_ref and term_ratio >= 0.5

    # 4) correction_hit（须同时指出错误旧说法、给出正确最新状态并含明确纠错/否定语义）
    cw_terms = list(gold_raw.get("correction_wrong_terms") or [])
    correction_hit: bool | None = None
    if corr_wrong:
        wrong_hit = _match_atomic_field(corr_wrong, cw_terms, ans_text, min_ratio=1.0)
        has_corr_cue = any(mk in ans_text for mk in _CORRECTION_MARKERS)
        correction_hit = wrong_hit and bool(latest_state_hit) and has_corr_cue

    return {
        "qid": answer.qid,
        "should_abstain": False,
        "abstained": abstained,
        "abstention_correct": None,
        "false_abstention": False,
        "direct_cause_hit": direct_cause_hit,
        "latest_state_hit": latest_state_hit,
        "evidence_grounded_hit": evidence_grounded_hit,
        "correction_hit": correction_hit,
    }


def summarize_atomic_results(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """汇总 5 维原子化评测结果与各维 Wilson 95% CI。"""

    def _agg(field: str) -> dict[str, Any]:
        vals = [bool(it[field]) for it in items if it.get(field) is not None]
        n = len(vals)
        k = sum(1 for v in vals if v)
        lo, hi = wilson_ci_tuple(k, n)
        return {
            "hits": k,
            "total": n,
            "rate": round(k / n, 4) if n else 0.0,
            "wilson_95ci": [lo, hi],
        }

    non_abstain = [it for it in items if not it.get("should_abstain")]
    false_abs = sum(1 for it in non_abstain if it.get("false_abstention"))
    return {
        "direct_cause_hit": _agg("direct_cause_hit"),
        "latest_state_hit": _agg("latest_state_hit"),
        "evidence_grounded_hit": _agg("evidence_grounded_hit"),
        "correction_hit": _agg("correction_hit"),
        "abstention_accuracy": _agg("abstention_correct"),
        "false_abstention": {
            "count": false_abs,
            "total_answerable": len(non_abstain),
            "rate": round(false_abs / len(non_abstain), 4) if non_abstain else 0.0,
        },
    }


# ---------------------------------------------------------------------------
# 数据集加载、Zero-Peek 冻结校验与源文档召回计算
# ---------------------------------------------------------------------------


def verify_freeze_file(dataset_dir: Path) -> None:
    """校验 c02_holdout/freeze.sha256 中所有文件 SHA-256，防止留出集篡改或静默增删。"""
    freeze_path = dataset_dir / "freeze.sha256"
    if not freeze_path.is_file():
        raise RuntimeError(f"缺失冻结清单: {to_rel_posix(freeze_path)}")
    checked = 0
    seen_paths: set[str] = set()
    for lineno, raw in enumerate(
        freeze_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("  ", maxsplit=1)
        if len(parts) != 2 or not _SHA256_HEX_RE.fullmatch(parts[0]):
            raise RuntimeError(f"freeze.sha256 第 {lineno} 行格式非法")
        expected_hash, rel_posix = parts[0].lower(), parts[1].strip()
        if "\\" in rel_posix or rel_posix.startswith("/") or ".." in Path(rel_posix).parts:
            raise RuntimeError(f"freeze.sha256 第 {lineno} 行含非法路径: {rel_posix}")
        if rel_posix in seen_paths:
            raise RuntimeError(f"freeze.sha256 第 {lineno} 行存在重复条目: {rel_posix}")
        seen_paths.add(rel_posix)
        target = dataset_dir / rel_posix
        if not target.is_file():
            raise RuntimeError(f"冻结文件缺失: {rel_posix}")
        actual_hash = sha256_file(target)
        if actual_hash != expected_hash:
            raise RuntimeError(
                f"冻结文件被篡改 ({rel_posix}): expected={expected_hash}, actual={actual_hash}"
            )
        checked += 1

    actual_rel_files = {
        p.relative_to(dataset_dir).as_posix()
        for p in sorted(dataset_dir.rglob("*"))
        if p.is_file() and p.name != freeze_path.name
    }
    unlisted = sorted(actual_rel_files - seen_paths)
    if unlisted:
        raise RuntimeError(
            f"冻结目录存在未登记的额外文件: {', '.join(unlisted[:5])}"
        )
    if checked == 0:
        raise RuntimeError("freeze.sha256 为空")


def load_benchmark_dataset(
    dataset_dir: Path,
    *,
    unseal_c02: bool = False,
) -> dict[str, Any]:
    """加载自带化基准数据集并执行 C02 零窥视协议守卫。"""
    manifest_path = dataset_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"数据集 manifest.json 不存在: {to_rel_posix(manifest_path)}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    is_holdout = (
        manifest.get("role") == "zero_peek_holdout_acceptance"
        or dataset_dir.name == "c02_holdout"
    )
    if is_holdout:
        if not unseal_c02:
            raise RuntimeError(
                "Zero-Peek Protocol 拦截：严禁在未显式解封（--unseal-c02）前评测 c02_holdout！"
            )
        verify_freeze_file(dataset_dir)

    events = [
        Event.model_validate_json(ln)
        for ln in (dataset_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    edges = [
        CausalEdge.model_validate_json(ln)
        for ln in (dataset_dir / "edges.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    raw_questions = [
        json.loads(ln)
        for ln in (dataset_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    questions = [Question.model_validate(row) for row in raw_questions]

    # 构建 source_hash -> 源文档相对路径列表映射（涵盖单文件 + 合批）
    hash_to_docs: dict[str, list[str]] = {}
    for entry in manifest.get("corpus_files") or []:
        hash_to_docs[str(entry["sha256"])] = [str(entry["path"])]
    for batch in manifest.get("batch_source_hashes") or []:
        hash_to_docs[str(batch["sha256"])] = [str(p) for p in batch.get("files") or []]

    qid_to_docs: dict[str, list[str]] = {
        str(k): [str(p) for p in v]
        for k, v in (manifest.get("qid_to_corpus_files") or {}).items()
    }

    return {
        "dataset": str(manifest.get("dataset", dataset_dir.name)),
        "dataset_dir": dataset_dir,
        "manifest": manifest,
        "events": events,
        "edges": edges,
        "questions": questions,
        "raw_questions_by_qid": {str(r["qid"]): r for r in raw_questions},
        "hash_to_docs": hash_to_docs,
        "qid_to_docs": qid_to_docs,
        "has_atomic_gold": bool(manifest.get("atomic_gold_fields")),
    }


def _map_event_to_docs(
    ev: Event,
    hash_to_docs: Mapping[str, Sequence[str]],
    doc_date_index: Mapping[str, str],
) -> list[str]:
    """将事件 source_hash 映射为对应的语料文件列表（合批时优先按事件日期消歧）。"""
    if not ev.source_hash:
        return []
    docs = list(hash_to_docs.get(ev.source_hash, ()))
    if len(docs) <= 1:
        return docs
    ev_date = str(ev.ts or "")[:10]
    if len(ev_date) == 10:
        same_day = [d for d in docs if doc_date_index.get(d) == ev_date]
        if same_day:
            return same_day
    return docs


# ---------------------------------------------------------------------------
# 评测执行主流程（离线确定性基线 + 在线双臂骨架）
# ---------------------------------------------------------------------------


def _write_json_atomic(path: Path, payload: Any) -> None:
    """原子落盘 UTF-8 JSON（POSIX LF 换行），防止中断造成半截损坏文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _build_temp_engine(
    events: Sequence[Event],
    edges: Sequence[CausalEdge],
    *,
    db_path: Path,
    settings: JVSSettings | None = None,
    disable_fts: bool = False,
    corpus_index: CorpusChunkProvider | None = None,
    chunks: Sequence[SourceChunk] | None = None,
    llm_client: LLMClientPort | None = None,
) -> CausalEngine:
    cfg = settings or JVSSettings(
        db_path=db_path,
        assets_dir=REPO_ROOT / "assets",
        privacy_enabled=True,
        privacy_require_names=False,
    )
    engine = CausalEngine(
        db_path,
        settings=cfg,
        corpus_index=corpus_index,
        llm_client=llm_client,
    )
    engine.store.connect()
    engine.init()
    engine.ingest_events(events, embed=False)
    engine.ingest_edges(edges, apply_gate=False)
    if chunks:
        engine.store.ingest_chunks(chunks)
    if disable_fts:
        conn = engine.store.connect()
        conn.execute("DROP TABLE IF EXISTS events_fts")
        conn.commit()
    return engine


def _prepare_chunk_attachment(
    ds: Mapping[str, Any],
    *,
    mount_chunks: bool,
    chunk_source: ChunkSourceMode,
    max_chunk_chars: int,
) -> tuple[ReadOnlyCorpusIndex | None, list[SourceChunk], dict[str, Any]]:
    """按指定双轨模式准备原文切片挂载：只读内存 ReadOnlyCorpusIndex 或写入 DB source_chunks。"""
    if not mount_chunks:
        return (
            None,
            [],
            {
                "mode": "none",
                "mounted_hashes": 0,
                "mounted_chunks": 0,
                "db_source_chunks": 0,
            },
        )

    dataset_dir: Path = ds["dataset_dir"]
    corpus_dir = dataset_dir / "corpus"
    if not corpus_dir.is_dir():
        return (
            None,
            [],
            {
                "mode": "missing_corpus",
                "mounted_hashes": 0,
                "mounted_chunks": 0,
                "db_source_chunks": 0,
            },
        )

    corpus_idx = ReadOnlyCorpusIndex.from_directory(
        corpus_dir,
        manifest_path=dataset_dir / "manifest.json",
        corpus_name=str(ds["dataset"]),
        max_chunk_chars=max_chunk_chars,
    )

    if chunk_source == "readonly_corpus":
        return (
            corpus_idx,
            [],
            {
                "mode": "readonly_corpus",
                "mounted_hashes": corpus_idx.hash_count,
                "mounted_chunks": corpus_idx.chunk_count,
                "db_source_chunks": 0,
            },
        )

    # 双轨模式 2：将单文件 + 合批切片写入临时 SQLite source_chunks / chunks_fts
    # （不挂载外部只读内存索引，确保 100% 走 L1 DB 轨）
    events: Sequence[Event] = ds["events"]
    hash_to_docs: Mapping[str, Sequence[str]] = ds["hash_to_docs"]
    all_hashes = list(
        dict.fromkeys(
            [
                *hash_to_docs.keys(),
                *(ev.source_hash for ev in events if ev.source_hash),
            ]
        )
    )
    db_chunks = corpus_idx.get_chunks_by_source_hashes(all_hashes)
    return (
        None,
        db_chunks,
        {
            "mode": "db_source_chunks",
            "mounted_hashes": 0,
            "mounted_chunks": 0,
            "db_source_chunks": len(db_chunks),
        },
    )


def _evaluate_single_arm(
    ds: Mapping[str, Any],
    *,
    arm_id: str,
    label: str,
    settings_overrides: Mapping[str, Any] | None = None,
    mount_chunks: bool = False,
    chunk_source: ChunkSourceMode = "readonly_corpus",
    disable_fts: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """在内存临时库中执行单个配置臂的离线确定性评估，返回 (arm_summary, per_question_rows)。"""
    dataset_name = str(ds["dataset"])
    dataset_dir: Path = ds["dataset_dir"]
    events: list[Event] = ds["events"]
    edges: list[CausalEdge] = ds["edges"]
    questions: list[Question] = ds["questions"]
    raw_by_qid: dict[str, dict[str, Any]] = ds["raw_questions_by_qid"]
    hash_to_docs: dict[str, list[str]] = ds["hash_to_docs"]
    qid_to_docs: dict[str, list[str]] = ds["qid_to_docs"]

    doc_date_index = {
        str(c["path"]): str(c.get("date", ""))
        for c in (ds["manifest"].get("corpus_files") or [])
    }

    answers: list[QAAnswer] = []
    gold_map: dict[str, GoldAnswer] = {}
    per_question_rows: list[dict[str, Any]] = []
    degradation_counts: dict[str, int] = {}
    intent_counts: dict[str, int] = {}
    privacy_blocked_qids: list[str] = []
    total_filtered_chunks = 0
    total_injected_chunks = 0

    safe_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", arm_id).strip("_") or "arm"
    with tempfile.TemporaryDirectory(prefix=f"jvs-bench-{safe_tag}-") as tmp_dir:
        tmp_db = Path(tmp_dir) / f"{dataset_name}.db"
        cfg_kwargs: dict[str, Any] = {
            "db_path": tmp_db,
            "assets_dir": REPO_ROOT / "assets",
            "privacy_enabled": True,
            "privacy_require_names": False,
        }
        if settings_overrides:
            cfg_kwargs.update(settings_overrides)
        cfg = JVSSettings(**cfg_kwargs)

        corpus_idx, db_chunks, chunk_mount_info = _prepare_chunk_attachment(
            ds,
            mount_chunks=mount_chunks,
            chunk_source=chunk_source,
            max_chunk_chars=cfg.chunk_max_chars,
        )
        engine = _build_temp_engine(
            events,
            edges,
            db_path=tmp_db,
            settings=cfg,
            disable_fts=disable_fts,
            corpus_index=corpus_idx,
            chunks=db_chunks,
        )
        try:
            settings_snapshot = engine.settings.safe_summary()
            settings_snapshot["db_path"] = f"ephemeral://{dataset_name}.db"
            db_stats = engine.stats()
            if chunk_mount_info["mode"] == "db_source_chunks":
                chunk_mount_info["db_source_chunks"] = engine.store.source_chunk_count()

            for q in questions:
                # 零标签泄漏：传入生产的 Question 副本不带 Question.type
                q_infer = Question(qid=q.qid, question=q.question)
                prep = engine.prepare_qa(q_infer)
                ans = engine.ask(q_infer, use_llm=False)
                answers.append(ans)
                gold_map[q.qid] = q.gold_answer

                deg_cls = (
                    ans.degradation.degradation_class.value
                    if ans.degradation is not None
                    else DegradationClass.NONE.value
                )
                degradation_counts[deg_cls] = degradation_counts.get(deg_cls, 0) + 1

                intent_val = prep.question_intent.value if prep.question_intent else "none"
                intent_counts[intent_val] = intent_counts.get(intent_val, 0) + 1

                # Fail-Closed 隐私闸门拦截率审计
                priv_report = engine.privacy_gate.scan_text(prep.prompt)
                if not priv_report.clean:
                    privacy_blocked_qids.append(q.qid)
                total_filtered_chunks += int(prep.filtered_chunks_count)
                total_injected_chunks += len(prep.source_chunks)

                gold_docs = set(qid_to_docs.get(q.qid, []))
                retrieved_docs: list[str] = []
                for anchor_ev in prep.anchors[:5]:
                    for doc_rel in _map_event_to_docs(anchor_ev, hash_to_docs, doc_date_index):
                        if doc_rel not in retrieved_docs:
                            retrieved_docs.append(doc_rel)
                # 严格截断至 Top-5 唯一源文档，防止合批展开造成 doc_recall@5 虚高
                retrieved_docs = retrieved_docs[:5]
                top1_docs = (
                    _map_event_to_docs(prep.anchors[0], hash_to_docs, doc_date_index)
                    if prep.anchors
                    else []
                )

                if gold_docs:
                    hit_docs = gold_docs & set(retrieved_docs)
                    doc_recall_at_5: float | None = round(len(hit_docs) / len(gold_docs), 4)
                    doc_any_hit_at_5: bool | None = len(hit_docs) > 0
                    anchors_at_1: bool | None = bool(gold_docs & set(top1_docs))
                else:
                    doc_recall_at_5 = None
                    doc_any_hit_at_5 = None
                    anchors_at_1 = None

                per_question_rows.append(
                    {
                        "qid": q.qid,
                        "type": q.type or "未分类",
                        "question": q.question,
                        "answer_text": ans.answer_text,
                        "anchors": ans.anchors,
                        "anchors_count": len(prep.anchors),
                        "chain_edges": len(prep.chain),
                        "source_chunks_count": len(prep.source_chunks),
                        "filtered_chunks_count": int(prep.filtered_chunks_count),
                        "state_resolutions_count": len(prep.state_resolutions),
                        "question_intent": intent_val,
                        "causal_evidence_sufficient": prep.causal_evidence_sufficient,
                        "degradation_class": deg_cls,
                        "pipeline_ok": ans.pipeline_ok,
                        "privacy_clean": priv_report.clean,
                        "privacy_blocked_counts": dict(priv_report.counts),
                        "prompt_sha256": ans.prompt_sha256,
                        "prompt_bytes": len(prep.prompt.encode("utf-8")),
                        "evidence_chain": ans.evidence_chain,
                        "gold_docs": sorted(gold_docs),
                        "retrieved_docs_top5": retrieved_docs,
                        "doc_recall_at_5": doc_recall_at_5,
                        "doc_any_hit_at_5": doc_any_hit_at_5,
                        "anchors_at_1": anchors_at_1,
                    }
                )
        finally:
            engine.close()

    # 1) 旧版 M1 规则评测汇总（供 C01 回归对照）
    rule_summary = RuleEvaluator().evaluate(answers, gold_map)
    rule_by_qid = {it.qid: it for it in rule_summary.items}

    cause_hits = sum(1 for it in rule_summary.items if it.available and it.cause)
    effect_hits = sum(1 for it in rule_summary.items if it.available and it.effect)
    hint_hits = sum(1 for it in rule_summary.items if it.available and it.evidence_hint)
    n_rule = rule_summary.total_questions

    # 2) 若含五维原子 Gold 字段，执行五维原子化评测
    atomic_items: list[dict[str, Any]] = []
    atomic_summary: dict[str, Any] | None = None
    if ds["has_atomic_gold"]:
        for ans in answers:
            ga_raw = raw_by_qid[ans.qid].get("gold_answer") or {}
            atomic_items.append(evaluate_atomic_item(ans, ga_raw))
        atomic_summary = summarize_atomic_results(atomic_items)
    atomic_by_qid = {it["qid"]: it for it in atomic_items}

    # 3) 检索指标与按 Question.type 分层汇总（仅评测统计使用 type）
    recalls = [
        float(r["doc_recall_at_5"])
        for r in per_question_rows
        if r["doc_recall_at_5"] is not None
    ]
    any_hits = [
        bool(r["doc_any_hit_at_5"])
        for r in per_question_rows
        if r["doc_any_hit_at_5"] is not None
    ]
    a1_hits = [
        bool(r["anchors_at_1"]) for r in per_question_rows if r["anchors_at_1"] is not None
    ]

    by_type: dict[str, dict[str, Any]] = {}
    for row in per_question_rows:
        qid = row["qid"]
        qtype = row["type"]
        rit = rule_by_qid.get(qid)
        if rit is not None:
            row["rule_eval"] = {
                "available": rit.available,
                "cause": rit.cause,
                "effect": rit.effect,
                "evidence_hint": rit.evidence_hint,
                "causal_all_correct": rit.causal_all_correct,
                "qualified": rit.qualified,
            }
        if qid in atomic_by_qid:
            row["atomic_eval"] = atomic_by_qid[qid]

        bucket = by_type.setdefault(
            qtype,
            {
                "total": 0,
                "available": 0,
                "rule_cause_hits": 0,
                "rule_effect_hits": 0,
                "rule_causal_all_hits": 0,
                "doc_recall_sum": 0.0,
                "doc_recall_n": 0,
                "doc_any_hit_at_5": 0,
                "anchors_at_1": 0,
            },
        )
        bucket["total"] += 1
        if rit is not None:
            if rit.available:
                bucket["available"] += 1
            if rit.available and rit.cause:
                bucket["rule_cause_hits"] += 1
            if rit.available and rit.effect:
                bucket["rule_effect_hits"] += 1
            if rit.available and rit.causal_all_correct:
                bucket["rule_causal_all_hits"] += 1
        if row["doc_recall_at_5"] is not None:
            bucket["doc_recall_sum"] += float(row["doc_recall_at_5"])
            bucket["doc_recall_n"] += 1
        if row["doc_any_hit_at_5"]:
            bucket["doc_any_hit_at_5"] += 1
        if row["anchors_at_1"]:
            bucket["anchors_at_1"] += 1

    by_type_summary: dict[str, dict[str, Any]] = {}
    for qtype, b in by_type.items():
        tot = b["total"]
        rn = b["doc_recall_n"]
        by_type_summary[qtype] = {
            "total": tot,
            "available_rate": round(b["available"] / tot, 4) if tot else 0.0,
            "rule_cause_hit_rate": round(b["rule_cause_hits"] / tot, 4) if tot else 0.0,
            "rule_effect_hit_rate": round(b["rule_effect_hits"] / tot, 4) if tot else 0.0,
            "rule_causal_accuracy": round(b["rule_causal_all_hits"] / tot, 4) if tot else 0.0,
            "doc_recall_at_5_mean": round(b["doc_recall_sum"] / rn, 4) if rn else None,
            "doc_any_hit_at_5_rate": round(b["doc_any_hit_at_5"] / rn, 4) if rn else None,
            "anchors_at_1_rate": round(b["anchors_at_1"] / rn, 4) if rn else None,
        }

    status_matrix: dict[str, dict[str, str]] = {
        "offline_eval": {
            "status": STATUS_PASS,
            "note": f"已在 {dataset_name} 上完成离线确定性评估（{len(questions)} 题）",
        },
        "online_twoarm_llm": {
            "status": STATUS_NOT_RUN,
            "note": "本次为离线模式（--mode offline），未运行在线双臂 LLM 评测与盲评",
        },
        "vector_retrieval": {
            "status": STATUS_SKIPPED,
            "note": "离线评估未启用外部 Embedding 模型（无向量索引写入）",
        },
    }

    a1_lo, a1_hi = wilson_ci_tuple(sum(a1_hits), len(a1_hits))
    any5_lo, any5_hi = wilson_ci_tuple(sum(any_hits), len(any_hits))
    prompt_total_bytes = sum(int(r["prompt_bytes"]) for r in per_question_rows)
    n_q = len(per_question_rows)
    non_empty_anchors = sum(1 for r in per_question_rows if int(r["anchors_count"]) > 0)
    mean_anchors = (
        round(sum(int(r["anchors_count"]) for r in per_question_rows) / n_q, 3) if n_q else 0.0
    )
    mean_chain_edges = (
        round(sum(int(r["chain_edges"]) for r in per_question_rows) / n_q, 3) if n_q else 0.0
    )

    arm_summary: dict[str, Any] = {
        "schema": "jvs-benchmark-eval/1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "jvs_version": JVS_VERSION,
        "arm_id": arm_id,
        "label": label,
        "mode": "offline",
        "fts_enabled": not disable_fts,
        "chunk_mount": chunk_mount_info,
        "dataset": {
            "name": dataset_name,
            "dir": to_rel_posix(dataset_dir),
            "manifest_sha256": sha256_file(dataset_dir / "manifest.json"),
            "events_sha256": sha256_file(dataset_dir / "events.jsonl"),
            "edges_sha256": sha256_file(dataset_dir / "edges.jsonl"),
            "questions_sha256": sha256_file(dataset_dir / "questions.jsonl"),
            "graph_stats": {
                "events": db_stats["events"],
                "edges": db_stats["edges"],
                "fts5_indexed": bool(db_stats.get("fts5_indexed", False)),
                "vec_indexed": bool(db_stats.get("vec_indexed", False)),
                "vec_extension_loaded": bool(db_stats.get("vec_extension_loaded", False)),
                "source_chunks": int(db_stats.get("source_chunks", 0)),
                "chunk_fts_indexed": bool(db_stats.get("chunk_fts_indexed", False)),
            },
        },
        "settings": settings_snapshot,
        "status_matrix": status_matrix,
        "retrieval_metrics": {
            "answerable_questions": len(recalls),
            "total_questions": n_q,
            "anchors_non_empty_count": non_empty_anchors,
            "anchors_non_empty_rate": round(non_empty_anchors / n_q, 4) if n_q else 0.0,
            "mean_anchors_count": mean_anchors,
            "mean_chain_edges": mean_chain_edges,
            "doc_recall_at_5_mean": (
                round(sum(recalls) / len(recalls), 4) if recalls else 0.0
            ),
            "doc_any_hit_at_5_count": sum(any_hits),
            "doc_any_hit_at_5_rate": (
                round(sum(any_hits) / len(any_hits), 4) if any_hits else 0.0
            ),
            "doc_any_hit_at_5_ci": [any5_lo, any5_hi],
            "anchors_at_1_count": sum(a1_hits),
            "anchors_at_1_rate": (
                round(sum(a1_hits) / len(a1_hits), 4) if a1_hits else 0.0
            ),
            "anchors_at_1_ci": [a1_lo, a1_hi],
            "total_injected_chunks": total_injected_chunks,
            "mean_injected_chunks": round(total_injected_chunks / n_q, 3) if n_q else 0.0,
            "total_filtered_chunks": total_filtered_chunks,
            "total_prompt_bytes": prompt_total_bytes,
            "mean_prompt_bytes": round(prompt_total_bytes / n_q, 1) if n_q else 0.0,
        },
        "privacy_audit": {
            "total_prompts_checked": n_q,
            "blocked_count": len(privacy_blocked_qids),
            "blocked_rate": round(len(privacy_blocked_qids) / n_q, 4) if n_q else 0.0,
            "blocked_qids": privacy_blocked_qids,
            "filtered_chunks_count": total_filtered_chunks,
        },
        "rule_eval_summary": {
            "total_questions": n_rule,
            "available_count": rule_summary.available_count,
            "availability_rate": rule_summary.availability_rate,
            "cause_hit_count": cause_hits,
            "cause_hit_rate": round(cause_hits / n_rule, 4) if n_rule else 0.0,
            "effect_hit_count": effect_hits,
            "effect_hit_rate": round(effect_hits / n_rule, 4) if n_rule else 0.0,
            "evidence_hint_hit_count": hint_hits,
            "evidence_hint_hit_rate": round(hint_hits / n_rule, 4) if n_rule else 0.0,
            "causal_correct_count": rule_summary.causal_correct_count,
            "causal_accuracy": rule_summary.causal_accuracy,
            "causal_accuracy_ci": [
                rule_summary.causal_accuracy_ci.lower,
                rule_summary.causal_accuracy_ci.upper,
            ],
            "evidence_completeness": rule_summary.evidence_completeness,
            "qualified_rate_all": rule_summary.qualified_rate_all,
        },
        "atomic_five_dim_summary": atomic_summary,
        "degradation_distribution": dict(sorted(degradation_counts.items())),
        "intent_distribution": dict(sorted(intent_counts.items())),
        "by_question_type": by_type_summary,
    }
    return arm_summary, per_question_rows


def run_offline_evaluation(
    dataset_dir: Path,
    out_dir: Path,
    *,
    label: str | None = None,
    unseal_c02: bool = False,
    disable_fts: bool = False,
    settings_overrides: Mapping[str, Any] | None = None,
    mount_chunks: bool = False,
    chunk_source: ChunkSourceMode = "readonly_corpus",
) -> dict[str, Any]:
    """在自带化数据集上运行离线确定性评估并导出全 POSIX 相对路径产物。"""
    ds = load_benchmark_dataset(dataset_dir, unseal_c02=unseal_c02)
    dataset_name = str(ds["dataset"])
    summary_payload, per_question_rows = _evaluate_single_arm(
        ds,
        arm_id=label or f"v{JVS_VERSION}-offline",
        label=label or f"v{JVS_VERSION}-offline",
        settings_overrides=settings_overrides,
        mount_chunks=mount_chunks,
        chunk_source=chunk_source,
        disable_fts=disable_fts,
    )
    summary_payload["output_files"] = {
        "summary": to_rel_posix(out_dir / f"{dataset_name}_offline_summary.json"),
        "answers": to_rel_posix(out_dir / f"{dataset_name}_offline_answers.jsonl"),
        "report": to_rel_posix(out_dir / f"{dataset_name}_baseline_report.md"),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / f"{dataset_name}_offline_summary.json"
    answers_path = out_dir / f"{dataset_name}_offline_answers.jsonl"
    report_path = out_dir / f"{dataset_name}_baseline_report.md"

    summary_path.write_text(
        json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    answers_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in per_question_rows) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    report_path.write_text(
        render_markdown_report(summary_payload),
        encoding="utf-8",
        newline="\n",
    )
    return summary_payload


def render_markdown_report(summary: Mapping[str, Any]) -> str:
    """渲染简体中文基线评测摘要报告（全 POSIX 相对路径）。"""
    ds = summary["dataset"]
    rm = summary["retrieval_metrics"]
    re_sum = summary["rule_eval_summary"]
    sm = summary["status_matrix"]

    lines = [
        f"# JVS {summary['label']} 基线评测报告（{ds['name'].upper()}）",
        "",
        "## 1. 四态执行状态机",
        "",
        "| 子项 | 状态 | 说明 |",
        "|---|---|---|",
    ]
    for key, item in sm.items():
        lines.append(f"| `{key}` | **{item['status']}** | {item['note']} |")

    lines.extend(
        [
            "",
            "## 2. 数据集与运行口径（全相对路径）",
            "",
            f"- **JVS 版本**：`{summary['jvs_version']}`（FTS5 索引：`{summary['fts_enabled']}`）",
            f"- **数据集目录**：`{ds['dir']}`",
            f"- **图谱规模**：{ds['graph_stats']['events']} 事件 / "
            f"{ds['graph_stats']['edges']} 边 / "
            f"FTS5 索引表：`{ds['graph_stats']['fts5_indexed']}`",
            f"- **数据指纹**：`events={ds['events_sha256'][:12]}`，"
            f"`edges={ds['edges_sha256'][:12]}`，`questions={ds['questions_sha256'][:12]}`",
            "",
            "## 3. 核心基线指标",
            "",
            "| 指标 | 数值 | 95% Wilson CI / 备注 |",
            "|---|---|---|",
            f"| 源文档 Top-5 宏平均召回 (`doc_recall@5`) | **{rm['doc_recall_at_5_mean']:.2%}** | "
            f"可答分母 n={rm['answerable_questions']} |",
            f"| 源文档 Top-5 至少命中率 (`doc_any_hit@5`) | **{rm['doc_any_hit_at_5_rate']:.2%}** "
            f"({rm['doc_any_hit_at_5_count']}/{rm['answerable_questions']}) | "
            f"`[{rm['doc_any_hit_at_5_ci'][0]:.4f}, {rm['doc_any_hit_at_5_ci'][1]:.4f}]` |",
            f"| 首锚点源文档命中率 (`anchors@1`) | **{rm['anchors_at_1_rate']:.2%}** "
            f"({rm['anchors_at_1_count']}/{rm['answerable_questions']}) | "
            f"`[{rm['anchors_at_1_ci'][0]:.4f}, {rm['anchors_at_1_ci'][1]:.4f}]` |",
            f"| 离线回答可用率 (`availability`) | **{re_sum['availability_rate']:.2%}** "
            f"({re_sum['available_count']}/{re_sum['total_questions']}) | 确定性抽取通道 |",
            f"| 规则 `cause_hit`（历史回归参考） | **{re_sum['cause_hit_rate']:.2%}** "
            f"({re_sum['cause_hit_count']}/{re_sum['total_questions']}) | "
            "注：C01 为 cause==effect 旧尺，仅作回归参考 |",
            f"| 规则 `effect_hit`（历史回归参考） | **{re_sum['effect_hit_rate']:.2%}** "
            f"({re_sum['effect_hit_count']}/{re_sum['total_questions']}) | 离线抽取匹配阈值 0.45 |",
            f"| 规则三要素全中 (`causal_accuracy`) | **{re_sum['causal_accuracy']:.2%}** "
            f"({re_sum['causal_correct_count']}/{re_sum['total_questions']}) | "
            f"`[{re_sum['causal_accuracy_ci'][0]:.4f}, {re_sum['causal_accuracy_ci'][1]:.4f}]` |",
            f"| 平均 Prompt 字节数 | **{rm['mean_prompt_bytes']} B** | "
            f"总计 {rm['total_prompt_bytes']} B |",
            "",
            "## 4. M1-11 降级分布",
            "",
            "| 降级类别 | 题数 |",
            "|---|---|",
        ]
    )
    for k, v in summary["degradation_distribution"].items():
        lines.append(f"| `{k}` | {v} |")

    lines.extend(
        [
            "",
            "## 5. 按题型分层汇总（`Question.type` 仅用于统计分层）",
            "",
            "| 题型 | 题数 | 可用率 | `doc_recall@5` | `anchors@1` | 规则 `causal_accuracy` |",
            "|---|---|---|---|---|---|",
        ]
    )
    for qtype, b in summary["by_question_type"].items():
        rec = f"{b['doc_recall_at_5_mean']:.2%}" if b["doc_recall_at_5_mean"] is not None else "-"
        a1 = f"{b['anchors_at_1_rate']:.2%}" if b["anchors_at_1_rate"] is not None else "-"
        lines.append(
            f"| {qtype} | {b['total']} | {b['available_rate']:.2%} | "
            f"{rec} | {a1} | {b['rule_causal_accuracy']:.2%} |"
        )

    atomic_summary = summary.get("atomic_five_dim_summary")
    if atomic_summary:
        lines.extend(
            [
                "",
                "## 6. 五维原子化独立评测汇总（C02 规范）",
                "",
                "| 原子维度 | 命中 / 总数 | 命中率 | Wilson 95% CI |",
                "|---|---|---|---|",
            ]
        )
        for dim_key, dim_label in (
            ("direct_cause_hit", "直接原因 (`direct_cause_hit`)"),
            ("latest_state_hit", "最新状态 (`latest_state_hit`)"),
            ("evidence_grounded_hit", "证据落盘 (`evidence_grounded_hit`)"),
            ("correction_hit", "纠错 (`correction_hit`)"),
            ("abstention_accuracy", "应拒答准确率 (`abstention_accuracy`)"),
        ):
            dim = atomic_summary[dim_key]
            ci = dim["wilson_95ci"]
            lines.append(
                f"| {dim_label} | {dim['hits']}/{dim['total']} | "
                f"**{dim['rate']:.2%}** | `[{ci[0]:.4f}, {ci[1]:.4f}]` |"
            )
        fa = atomic_summary["false_abstention"]
        lines.append(
            f"| 误拒答率 (`false_abstention`) | {fa['count']}/{fa['total_answerable']} | "
            f"**{fa['rate']:.2%}** | 越低越好 |"
        )

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 阶段 1E：10 臂正反双方向消融、min_bigram 四级漏斗与门槛判定
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AblationArmSpec:
    """单个消融实验臂的不可变声明。"""

    arm_id: str
    direction: Literal["baseline", "forward", "independent", "leave_one_out"]
    label: str
    settings_overrides: dict[str, Any]
    mount_chunks: bool
    control_scope_note: str


def build_ablation_arm_specs() -> tuple[AblationArmSpec, ...]:
    """返回阶段 1E 标准 10 臂矩阵：正向累计 + 独立 min_bigram 臂 + FULL-1X 留一反向消融。"""
    return (
        AblationArmSpec(
            arm_id="v201_compat",
            direction="baseline",
            label="v2.0.1 行为冻结基线",
            settings_overrides={
                "v201_compat": True,
                "enable_chunk_retrieval": False,
                "enable_chunk_injection": False,
                "enable_state_resolution": False,
                "enable_intent_routing": False,
                "qa_reverse_types": ("cause", "trigger"),
                "lexical_relaxed_gate": False,
            },
            mount_chunks=False,
            control_scope_note="严格冻结为 v2.0.1 行为且不挂载原文切片。",
        ),
        AblationArmSpec(
            arm_id="+1A",
            direction="forward",
            label="仅开启 1A 检索修复与限流",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": False,
                "enable_chunk_injection": False,
                "enable_state_resolution": False,
                "enable_intent_routing": False,
                "qa_reverse_types": ("cause", "trigger"),
            },
            mount_chunks=False,
            control_scope_note="关闭 1B/1C/1D 且不挂载原文切片，单独度量 1A 检索与限流增量。",
        ),
        AblationArmSpec(
            arm_id="+1A_mb_relaxed",
            direction="independent",
            label="1A + 独立 min_bigram 动态放宽臂",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": True,
                "enable_chunk_retrieval": False,
                "enable_chunk_injection": False,
                "enable_state_resolution": False,
                "enable_intent_routing": False,
                "qa_reverse_types": ("cause", "trigger"),
            },
            mount_chunks=False,
            control_scope_note=(
                "遵 DECISIONS-20261103 §三独立消融臂，在 +1A 基础上仅开 "
                "lexical_relaxed_gate=True。"
            ),
        ),
        AblationArmSpec(
            arm_id="+1A+1B",
            direction="forward",
            label="1A + 1B 原文切片回表与第四路 RRF",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": True,
                "enable_chunk_injection": True,
                "enable_state_resolution": False,
                "enable_intent_routing": False,
                "qa_reverse_types": ("cause", "trigger"),
            },
            mount_chunks=True,
            control_scope_note="开启 1A+1B 并挂载原文切片，关闭 1C/1D。",
        ),
        AblationArmSpec(
            arm_id="+1A+1B+1C",
            direction="forward",
            label="1A + 1B + 1C 时序状态覆盖消歧",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": True,
                "enable_chunk_injection": True,
                "enable_state_resolution": True,
                "enable_intent_routing": False,
                "qa_reverse_types": ("cause", "trigger", "supersede"),
            },
            mount_chunks=True,
            control_scope_note="在 +1A+1B 基础上开启状态消歧与 supersede 反向遍历，关闭 1D。",
        ),
        AblationArmSpec(
            arm_id="FULL",
            direction="forward",
            label="v2.1 完整默认配置 (1A+1B+1C+1D)",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": True,
                "enable_chunk_injection": True,
                "enable_state_resolution": True,
                "enable_intent_routing": True,
                "qa_reverse_types": ("cause", "trigger", "supersede"),
            },
            mount_chunks=True,
            control_scope_note="1A+1B+1C+1D 全开（v2.1 新默认配置），挂载原文切片。",
        ),
        AblationArmSpec(
            arm_id="FULL-1A",
            direction="leave_one_out",
            label="留一消融：FULL 回退可配置 1A 参数",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 24,
                "lexical_full_scan_limit": 100000,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": True,
                "enable_chunk_injection": True,
                "enable_state_resolution": True,
                "enable_intent_routing": True,
                "qa_reverse_types": ("cause", "trigger", "supersede"),
            },
            mount_chunks=True,
            control_scope_note=(
                "冻结 src/jvs/ 下通过公开 JVSSettings 显式回退 fts_max_terms=24 与 "
                "lexical_full_scan_limit=100000（关闭候选池限流）；与 v201_compat=False "
                "耦合的 extract_keywords 分层配额、FTS 优先级采样、词面边界分权与 "
                "ts='unknown' 内嵌日期解析无独立关闭开关而保持开启，"
                "需结合 +1A vs v201_compat 联合解读。"
            ),
        ),
        AblationArmSpec(
            arm_id="FULL-1B",
            direction="leave_one_out",
            label="留一消融：FULL 移除 1B 原文切片",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": False,
                "enable_chunk_injection": False,
                "enable_state_resolution": True,
                "enable_intent_routing": True,
                "qa_reverse_types": ("cause", "trigger", "supersede"),
            },
            mount_chunks=False,
            control_scope_note=(
                "关闭 enable_chunk_retrieval/enable_chunk_injection "
                "且不挂载原文切片，保留 1A+1C+1D。"
            ),
        ),
        AblationArmSpec(
            arm_id="FULL-1C",
            direction="leave_one_out",
            label="留一消融：FULL 移除 1C 时序消歧",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": True,
                "enable_chunk_injection": True,
                "enable_state_resolution": False,
                "enable_intent_routing": True,
                "qa_reverse_types": ("cause", "trigger"),
            },
            mount_chunks=True,
            control_scope_note=(
                "关闭 enable_state_resolution 且 qa_reverse_types 回退为 "
                "(cause, trigger)，保留 1A+1B+1D。"
            ),
        ),
        AblationArmSpec(
            arm_id="FULL-1D",
            direction="leave_one_out",
            label="留一消融：FULL 移除 1D 意图路由",
            settings_overrides={
                "v201_compat": False,
                "fts_max_terms": 64,
                "lexical_full_scan_limit": 500,
                "lexical_relaxed_gate": False,
                "enable_chunk_retrieval": True,
                "enable_chunk_injection": True,
                "enable_state_resolution": True,
                "enable_intent_routing": False,
                "qa_reverse_types": ("cause", "trigger", "supersede"),
            },
            mount_chunks=True,
            control_scope_note="关闭 enable_intent_routing，保留 1A+1B+1C。",
        ),
    )


def _compare_row_sets(
    base_rows: Mapping[str, Mapping[str, Any]],
    cand_rows: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """对两臂逐题结果执行全量布尔配对检验与连续指标配对差值计算。"""
    metrics_extractors: list[tuple[str, Any]] = [
        ("doc_any_hit_at_5", lambda r: r.get("doc_any_hit_at_5")),
        (
            "doc_full_recall_at_5",
            lambda r: (
                float(r["doc_recall_at_5"]) >= 1.0
                if r.get("doc_recall_at_5") is not None
                else None
            ),
        ),
        ("anchors_at_1", lambda r: r.get("anchors_at_1")),
        ("rule_cause_hit", lambda r: (r.get("rule_eval") or {}).get("cause")),
        ("rule_effect_hit", lambda r: (r.get("rule_eval") or {}).get("effect")),
        ("rule_causal_all_correct", lambda r: (r.get("rule_eval") or {}).get("causal_all_correct")),
        ("atomic_direct_cause_hit", lambda r: (r.get("atomic_eval") or {}).get("direct_cause_hit")),
        ("atomic_latest_state_hit", lambda r: (r.get("atomic_eval") or {}).get("latest_state_hit")),
        (
            "atomic_evidence_grounded_hit",
            lambda r: (r.get("atomic_eval") or {}).get("evidence_grounded_hit"),
        ),
        ("atomic_correction_hit", lambda r: (r.get("atomic_eval") or {}).get("correction_hit")),
        (
            "atomic_abstention_correct",
            lambda r: (r.get("atomic_eval") or {}).get("abstention_correct"),
        ),
    ]

    comparisons: dict[str, Any] = {}
    for m_name, getter in metrics_extractors:
        b_map = {qid: bool(v) for qid, r in base_rows.items() if (v := getter(r)) is not None}
        c_map = {qid: bool(v) for qid, r in cand_rows.items() if (v := getter(r)) is not None}
        if b_map and c_map:
            comparisons[m_name] = compute_paired_stats(b_map, c_map, metric_name=m_name)

    continuous_metrics: dict[str, Any] = {}
    common_qids = sorted(set(base_rows) & set(cand_rows))
    common_rec_qids = [
        qid
        for qid in common_qids
        if base_rows[qid].get("doc_recall_at_5") is not None
        and cand_rows[qid].get("doc_recall_at_5") is not None
    ]
    if common_rec_qids:
        b_vals = [float(base_rows[q]["doc_recall_at_5"]) for q in common_rec_qids]
        c_vals = [float(cand_rows[q]["doc_recall_at_5"]) for q in common_rec_qids]
        b_mean = sum(b_vals) / len(b_vals)
        c_mean = sum(c_vals) / len(c_vals)
        delta_mean = c_mean - b_mean
        improved = sum(1 for bv, cv in zip(b_vals, c_vals, strict=True) if cv > bv + 1e-9)
        regressed = sum(1 for bv, cv in zip(b_vals, c_vals, strict=True) if cv < bv - 1e-9)
        tied = len(common_rec_qids) - improved - regressed
        continuous_metrics["doc_recall_at_5"] = {
            "n_paired": len(common_rec_qids),
            "baseline_mean": round(b_mean, 4),
            "candidate_mean": round(c_mean, 4),
            "delta_mean": round(delta_mean, 4),
            "delta_pp": round(delta_mean * 100.0, 2),
            "improved_qids": improved,
            "regressed_qids": regressed,
            "tied_qids": tied,
        }

    common_byte_qids = [
        qid
        for qid in common_qids
        if base_rows[qid].get("prompt_bytes") is not None
        and cand_rows[qid].get("prompt_bytes") is not None
    ]
    if common_byte_qids:
        b_tot = sum(int(base_rows[q]["prompt_bytes"]) for q in common_byte_qids)
        c_tot = sum(int(cand_rows[q]["prompt_bytes"]) for q in common_byte_qids)
        n_b = len(common_byte_qids)
        delta_tot = c_tot - b_tot
        pct = round((delta_tot / b_tot) * 100.0, 2) if b_tot else 0.0
        continuous_metrics["prompt_bytes"] = {
            "n_paired": n_b,
            "baseline_total": b_tot,
            "candidate_total": c_tot,
            "delta_total": delta_tot,
            "delta_pct": pct,
            "baseline_mean": round(b_tot / n_b, 1),
            "candidate_mean": round(c_tot / n_b, 1),
            "delta_mean": round(delta_tot / n_b, 1),
        }

    return comparisons, continuous_metrics


def _compute_mb_relaxed_funnel(
    base_summary: Mapping[str, Any],
    base_rows: Mapping[str, Mapping[str, Any]],
    mb_summary: Mapping[str, Any],
    mb_rows: Mapping[str, Mapping[str, Any]],
    *,
    has_atomic_gold: bool,
) -> dict[str, Any]:
    """计算 DECISIONS-20261103 §三要求的 +1A_mb_relaxed vs +1A 四级漏斗与 Prompt 字节增量。"""
    common = sorted(set(base_rows) & set(mb_rows))
    n = len(common)
    changed_anchors = [q for q in common if base_rows[q]["anchors"] != mb_rows[q]["anchors"]]
    changed_prompts = [
        q for q in common if base_rows[q]["prompt_sha256"] != mb_rows[q]["prompt_sha256"]
    ]
    changed_answers = [
        q for q in common if base_rows[q]["answer_text"] != mb_rows[q]["answer_text"]
    ]

    b_non_deg = sum(1 for q in common if base_rows[q]["degradation_class"] == "none")
    m_non_deg = sum(1 for q in common if mb_rows[q]["degradation_class"] == "none")

    b_rm = base_summary["retrieval_metrics"]
    m_rm = mb_summary["retrieval_metrics"]
    b_bytes = int(b_rm["total_prompt_bytes"])
    m_bytes = int(m_rm["total_prompt_bytes"])
    delta_bytes = m_bytes - b_bytes

    paired_cmp, paired_cont = _compare_row_sets(base_rows, mb_rows)

    level4: dict[str, Any] = {
        "rule_causal_accuracy": {
            "base": base_summary["rule_eval_summary"]["causal_accuracy"],
            "mb_relaxed": mb_summary["rule_eval_summary"]["causal_accuracy"],
            "delta_pp": round(
                (
                    mb_summary["rule_eval_summary"]["causal_accuracy"]
                    - base_summary["rule_eval_summary"]["causal_accuracy"]
                )
                * 100.0,
                2,
            ),
        },
        "changed_answer_qids": changed_answers,
        "changed_answer_count": len(changed_answers),
    }
    if has_atomic_gold and base_summary.get("atomic_five_dim_summary"):
        b_at = base_summary["atomic_five_dim_summary"]
        m_at = mb_summary["atomic_five_dim_summary"]
        level4["atomic_five_dim"] = {
            dim: {
                "base_rate": b_at[dim]["rate"],
                "mb_relaxed_rate": m_at[dim]["rate"],
                "delta_pp": round((m_at[dim]["rate"] - b_at[dim]["rate"]) * 100.0, 2),
            }
            for dim in (
                "direct_cause_hit",
                "latest_state_hit",
                "evidence_grounded_hit",
                "correction_hit",
                "abstention_accuracy",
            )
        }

    return {
        "baseline_arm": "+1A",
        "candidate_arm": "+1A_mb_relaxed",
        "n_questions": n,
        "level_1_retrieval": {
            "anchors_non_empty_rate": {
                "base": b_rm["anchors_non_empty_rate"],
                "mb_relaxed": m_rm["anchors_non_empty_rate"],
            },
            "mean_anchors_count": {
                "base": b_rm["mean_anchors_count"],
                "mb_relaxed": m_rm["mean_anchors_count"],
            },
            "doc_recall_at_5_mean": {
                "base": b_rm["doc_recall_at_5_mean"],
                "mb_relaxed": m_rm["doc_recall_at_5_mean"],
                "delta_pp": round(
                    (m_rm["doc_recall_at_5_mean"] - b_rm["doc_recall_at_5_mean"]) * 100.0, 2
                ),
            },
            "doc_any_hit_at_5_rate": {
                "base": b_rm["doc_any_hit_at_5_rate"],
                "mb_relaxed": m_rm["doc_any_hit_at_5_rate"],
            },
            "anchors_at_1_rate": {
                "base": b_rm["anchors_at_1_rate"],
                "mb_relaxed": m_rm["anchors_at_1_rate"],
            },
            "changed_anchor_qids": changed_anchors,
            "changed_anchor_count": len(changed_anchors),
        },
        "level_2_chain_and_degradation": {
            "non_degraded_count": {"base": b_non_deg, "mb_relaxed": m_non_deg},
            "non_degraded_rate": {
                "base": round(b_non_deg / n, 4) if n else 0.0,
                "mb_relaxed": round(m_non_deg / n, 4) if n else 0.0,
            },
            "mean_chain_edges": {
                "base": b_rm["mean_chain_edges"],
                "mb_relaxed": m_rm["mean_chain_edges"],
            },
            "degradation_distribution": {
                "base": base_summary["degradation_distribution"],
                "mb_relaxed": mb_summary["degradation_distribution"],
            },
        },
        "level_3_availability_and_prompt_bytes": {
            "availability_rate": {
                "base": base_summary["rule_eval_summary"]["availability_rate"],
                "mb_relaxed": mb_summary["rule_eval_summary"]["availability_rate"],
            },
            "total_prompt_bytes": {
                "base": b_bytes,
                "mb_relaxed": m_bytes,
                "delta_bytes": delta_bytes,
                "delta_pct": round((delta_bytes / b_bytes) * 100.0, 2) if b_bytes else 0.0,
            },
            "mean_prompt_bytes": {
                "base": b_rm["mean_prompt_bytes"],
                "mb_relaxed": m_rm["mean_prompt_bytes"],
                "delta_bytes": round(m_rm["mean_prompt_bytes"] - b_rm["mean_prompt_bytes"], 1),
            },
            "changed_prompt_qids": changed_prompts,
            "changed_prompt_count": len(changed_prompts),
        },
        "level_4_accuracy": level4,
        "paired_comparisons": paired_cmp,
        "continuous_metrics": paired_cont,
    }


def _evaluate_stage1e_gates(
    ds: Mapping[str, Any],
    *,
    arm_summaries: Mapping[str, Mapping[str, Any]],
    arm_rows: Mapping[str, Mapping[str, Mapping[str, Any]]],
    full_vs_v201_cmp: Mapping[str, Any],
    full_vs_v201_cont: Mapping[str, Any],
) -> dict[str, Any]:
    """按实施计划 v3.1 §四 自动评估 G1-B、M-P1、G2 与 M-P2 门槛，严格如实汇报四态。"""
    dataset_name = str(ds["dataset"])
    v201_sum = arm_summaries["v201_compat"]
    full_sum = arm_summaries["FULL"]
    gates: dict[str, Any] = {}

    # G1-B：仅对 C01 校验 v201_compat 与冻结 v2.0.1 基线 40/40 逐题一致
    frozen_c01_path = (
        REPO_ROOT / "benchmarks" / "baselines" / "v2.0.1" / "c01_offline_answers.jsonl"
    )
    if dataset_name == "c01" and frozen_c01_path.is_file():
        frozen_rows = {
            str(r["qid"]): r
            for r in (
                json.loads(ln)
                for ln in frozen_c01_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            )
        }
        v201_rows = arm_rows["v201_compat"]
        mismatches: list[str] = []
        for qid, ref in sorted(frozen_rows.items()):
            cur = v201_rows.get(qid)
            if (
                cur is None
                or cur["anchors"] != ref["anchors"]
                or cur["prompt_sha256"] != ref["prompt_sha256"]
                or cur["answer_text"] != ref["answer_text"]
            ):
                mismatches.append(qid)
        gates["G1_B_v201_compat_frozen_parity"] = {
            "status": STATUS_PASS if not mismatches else STATUS_FAIL,
            "matched": len(frozen_rows) - len(mismatches),
            "total": len(frozen_rows),
            "mismatched_qids": mismatches,
            "note": (
                f"v201_compat 与冻结 v2.0.1 基线 {len(frozen_rows) - len(mismatches)}/"
                f"{len(frozen_rows)} 逐题（anchors/prompt_sha256/answer_text）完全一致"
                if not mismatches
                else f"存在 {len(mismatches)} 题与冻结 v2.0.1 基线不一致"
            ),
        }

    # M-P1：doc_recall@5 相对 v201_compat 绝对提升 >= +15pp 且 anchors@1 不劣化
    rec_cont = full_vs_v201_cont.get("doc_recall_at_5") or {}
    rec_delta_pp = float(rec_cont.get("delta_pp", 0.0))
    base_rec = float(rec_cont.get("baseline_mean", 0.0))
    cand_rec = float(rec_cont.get("candidate_mean", 0.0))
    a1_cmp = full_vs_v201_cmp.get("anchors_at_1") or {}
    a1_delta_pp = float(a1_cmp.get("delta_pp", 0.0))
    mp1_recall_ok = rec_delta_pp >= 15.0
    mp1_a1_ok = a1_delta_pp >= 0.0
    mp1_ceiling_note = (
        f"（注：基线 doc_recall@5 已达 {base_rec:.2%}，"
        f"数学天花板仅剩 +{(1.0 - base_rec) * 100:.2f}pp）"
        if (1.0 - base_rec) * 100.0 < 15.0
        else ""
    )
    gates["M_P1_retrieval_gain"] = {
        "status": STATUS_PASS if (mp1_recall_ok and mp1_a1_ok) else STATUS_FAIL,
        "doc_recall_at_5_base": base_rec,
        "doc_recall_at_5_full": cand_rec,
        "doc_recall_at_5_delta_pp": rec_delta_pp,
        "doc_recall_target_pp": 15.0,
        "doc_recall_met": mp1_recall_ok,
        "anchors_at_1_base": float(a1_cmp.get("baseline_rate", 0.0)),
        "anchors_at_1_full": float(a1_cmp.get("candidate_rate", 0.0)),
        "anchors_at_1_delta_pp": a1_delta_pp,
        "anchors_at_1_non_degraded": mp1_a1_ok,
        "note": (
            f"doc_recall@5: {base_rec:.2%} -> {cand_rec:.2%} ({rec_delta_pp:+.2f}pp, "
            f"门槛 >= +15.00pp); anchors@1: {a1_delta_pp:+.2f}pp (门槛 >= 0.00pp)"
            f"{mp1_ceiling_note}"
        ),
    }

    # G2-隐私守卫：PrivacyGate 拦截率不异常上升
    b_priv = v201_sum["privacy_audit"]
    f_priv = full_sum["privacy_audit"]
    priv_ok = float(f_priv["blocked_rate"]) <= float(b_priv["blocked_rate"])
    gates["G2_privacy_gate_stability"] = {
        "status": STATUS_PASS if priv_ok else STATUS_FAIL,
        "v201_blocked_rate": b_priv["blocked_rate"],
        "full_blocked_rate": f_priv["blocked_rate"],
        "full_filtered_chunks": f_priv["filtered_chunks_count"],
        "note": (
            f"PrivacyGate 拦截率 {b_priv['blocked_rate']:.2%} -> {f_priv['blocked_rate']:.2%}，"
            f"切片级过滤 {f_priv['filtered_chunks_count']} 条"
        ),
    }

    # G2-拒答守卫 + M-P2 五维原子主门槛（仅适用于含原子 Gold 的数据集，如 C02）
    if ds["has_atomic_gold"] and full_sum.get("atomic_five_dim_summary"):
        f_at = full_sum["atomic_five_dim_summary"]
        abs_dim = f_at["abstention_accuracy"]
        abs_ok = abs_dim["total"] > 0 and abs_dim["hits"] == abs_dim["total"]
        gates["G2_abstention_accuracy"] = {
            "status": STATUS_PASS if abs_ok else STATUS_FAIL,
            "hits": abs_dim["hits"],
            "total": abs_dim["total"],
            "rate": abs_dim["rate"],
            "false_abstention_rate": f_at["false_abstention"]["rate"],
            "note": (
                f"无证据应拒答准确率 {abs_dim['hits']}/{abs_dim['total']} ({abs_dim['rate']:.2%}, "
                f"门槛 = 100%), 误拒答率 {f_at['false_abstention']['rate']:.2%}"
            ),
        }

        ls_cmp = full_vs_v201_cmp.get("atomic_latest_state_hit") or {}
        dc_cmp = full_vs_v201_cmp.get("atomic_direct_cause_hit") or {}
        ls_ok = int(ls_cmp.get("net_gain", 0)) > 0 and float(ls_cmp.get("delta_pp", 0.0)) >= 25.0
        dc_ok = int(dc_cmp.get("net_gain", 0)) > 0 and float(dc_cmp.get("delta_pp", 0.0)) >= 25.0
        gates["M_P2_atomic_primary_gain"] = {
            "status": STATUS_PASS if (ls_ok and dc_ok) else STATUS_FAIL,
            "latest_state_hit": {
                "status": STATUS_PASS if ls_ok else STATUS_FAIL,
                "baseline_rate": ls_cmp.get("baseline_rate", 0.0),
                "full_rate": ls_cmp.get("candidate_rate", 0.0),
                "delta_pp": ls_cmp.get("delta_pp", 0.0),
                "net_gain": ls_cmp.get("net_gain", 0),
                "target_pp": 25.0,
            },
            "direct_cause_hit": {
                "status": STATUS_PASS if dc_ok else STATUS_FAIL,
                "baseline_rate": dc_cmp.get("baseline_rate", 0.0),
                "full_rate": dc_cmp.get("candidate_rate", 0.0),
                "delta_pp": dc_cmp.get("delta_pp", 0.0),
                "net_gain": dc_cmp.get("net_gain", 0),
                "target_pp": 25.0,
            },
            "note": (
                f"latest_state_hit: {ls_cmp.get('delta_pp', 0.0):+.2f}pp "
                f"(net={ls_cmp.get('net_gain', 0):+d}, 门槛 >= +25pp); "
                f"direct_cause_hit: {dc_cmp.get('delta_pp', 0.0):+.2f}pp "
                f"(net={dc_cmp.get('net_gain', 0):+d}, 门槛 >= +25pp)"
            ),
        }

    return gates


def run_ablation_suite(
    dataset_dir: Path,
    out_dir: Path,
    *,
    out_prefix: str | None = None,
    chunk_source: ChunkSourceMode = "readonly_corpus",
    unseal_c02: bool = False,
    disable_fts: bool = False,
    verify_dual_track: bool = True,
) -> dict[str, Any]:
    """一键同场执行 10 臂正反双方向消融 + 双轨校验 + 同题配对统计检验，落盘 JSON 与 MD 报告。"""
    ds = load_benchmark_dataset(dataset_dir, unseal_c02=unseal_c02)
    dataset_name = str(ds["dataset"])
    specs = build_ablation_arm_specs()

    arm_summaries: dict[str, dict[str, Any]] = {}
    arm_rows_by_qid: dict[str, dict[str, dict[str, Any]]] = {}
    arm_order: list[str] = []

    for spec in specs:
        summary, rows = _evaluate_single_arm(
            ds,
            arm_id=spec.arm_id,
            label=spec.label,
            settings_overrides=spec.settings_overrides,
            mount_chunks=spec.mount_chunks,
            chunk_source=chunk_source,
            disable_fts=disable_fts,
        )
        summary["direction"] = spec.direction
        summary["control_scope_note"] = spec.control_scope_note
        arm_summaries[spec.arm_id] = summary
        arm_rows_by_qid[spec.arm_id] = {str(r["qid"]): r for r in rows}
        arm_order.append(spec.arm_id)

    # 双轨存储一致性验证：在另一轨上再跑一次 FULL 并配对比较
    dual_track_payload: dict[str, Any] | None = None
    if verify_dual_track:
        alt_source: ChunkSourceMode = (
            "db_source_chunks" if chunk_source == "readonly_corpus" else "readonly_corpus"
        )
        full_spec = next(s for s in specs if s.arm_id == "FULL")
        alt_summary, alt_rows = _evaluate_single_arm(
            ds,
            arm_id=f"FULL@{alt_source}",
            label=f"FULL 双轨交叉验证 ({alt_source})",
            settings_overrides=full_spec.settings_overrides,
            mount_chunks=True,
            chunk_source=alt_source,
            disable_fts=disable_fts,
        )
        alt_by_qid = {str(r["qid"]): r for r in alt_rows}
        dt_cmp, dt_cont = _compare_row_sets(arm_rows_by_qid["FULL"], alt_by_qid)
        diff_answer_qids = [
            qid
            for qid in sorted(arm_rows_by_qid["FULL"])
            if arm_rows_by_qid["FULL"][qid]["answer_text"] != alt_by_qid[qid]["answer_text"]
        ]
        dual_track_payload = {
            "primary_chunk_source": chunk_source,
            "alternate_chunk_source": alt_source,
            "alternate_summary": {
                "chunk_mount": alt_summary["chunk_mount"],
                "retrieval_metrics": alt_summary["retrieval_metrics"],
                "rule_eval_summary": alt_summary["rule_eval_summary"],
                "atomic_five_dim_summary": alt_summary["atomic_five_dim_summary"],
                "degradation_distribution": alt_summary["degradation_distribution"],
            },
            "diff_answer_count": len(diff_answer_qids),
            "diff_answer_qids": diff_answer_qids,
            "paired_comparisons": dt_cmp,
            "continuous_metrics": dt_cont,
        }

    # 同题配对统计检验：每个臂 vs v201_compat 与 vs FULL
    paired_vs_v201: dict[str, Any] = {}
    paired_vs_full: dict[str, Any] = {}
    for arm_id in arm_order:
        if arm_id != "v201_compat":
            cmp_b, cont_b = _compare_row_sets(
                arm_rows_by_qid["v201_compat"], arm_rows_by_qid[arm_id]
            )
            paired_vs_v201[arm_id] = {
                "baseline_arm": "v201_compat",
                "candidate_arm": arm_id,
                "comparisons": cmp_b,
                "continuous_metrics": cont_b,
            }
        if arm_id != "FULL":
            cmp_f, cont_f = _compare_row_sets(arm_rows_by_qid["FULL"], arm_rows_by_qid[arm_id])
            paired_vs_full[arm_id] = {
                "baseline_arm": "FULL",
                "candidate_arm": arm_id,
                "comparisons": cmp_f,
                "continuous_metrics": cont_f,
            }

    mb_funnel = _compute_mb_relaxed_funnel(
        arm_summaries["+1A"],
        arm_rows_by_qid["+1A"],
        arm_summaries["+1A_mb_relaxed"],
        arm_rows_by_qid["+1A_mb_relaxed"],
        has_atomic_gold=bool(ds["has_atomic_gold"]),
    )

    gates = _evaluate_stage1e_gates(
        ds,
        arm_summaries=arm_summaries,
        arm_rows=arm_rows_by_qid,
        full_vs_v201_cmp=paired_vs_v201["FULL"]["comparisons"],
        full_vs_v201_cont=paired_vs_v201["FULL"]["continuous_metrics"],
    )

    prefix = out_prefix or f"stage1e_{dataset_name}_ablation"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{prefix}.json"
    md_path = out_dir / f"{prefix}.md"

    status_matrix: dict[str, dict[str, str]] = {
        "offline_ablation_10arm": {
            "status": STATUS_PASS,
            "note": (
                f"已在 {dataset_name} 上完成 10 臂正反双方向消融（{len(ds['questions'])} 题，"
                f"主切片轨={chunk_source}）"
            ),
        },
        "online_twoarm_llm": {
            "status": STATUS_NOT_RUN,
            "note": "未配置在线 LLM 凭证（.env），在线同场双臂盲评严格标为 NOT_RUN",
        },
        "vector_retrieval": {
            "status": STATUS_SKIPPED,
            "note": "离线消融未启用外部 Embedding 模型（无向量索引写入）",
        },
    }
    if dataset_name == "c02_holdout":
        status_matrix["c02_freeze_integrity"] = {
            "status": STATUS_PASS,
            "note": "解封前已通过 freeze.sha256 全量 SHA-256 校验（28 文件零漂移）",
        }

    # 紧凑保留每个臂的可复现摘要（以及关键逐题结果供复查，绝不含绝对路径）
    compact_arms: dict[str, Any] = {}
    for arm_id in arm_order:
        s = arm_summaries[arm_id]
        compact_arms[arm_id] = {
            "arm_id": arm_id,
            "direction": s["direction"],
            "label": s["label"],
            "control_scope_note": s["control_scope_note"],
            "chunk_mount": s["chunk_mount"],
            "settings": s["settings"],
            "retrieval_metrics": s["retrieval_metrics"],
            "privacy_audit": s["privacy_audit"],
            "rule_eval_summary": s["rule_eval_summary"],
            "atomic_five_dim_summary": s["atomic_five_dim_summary"],
            "degradation_distribution": s["degradation_distribution"],
            "intent_distribution": s["intent_distribution"],
            "by_question_type": s["by_question_type"],
        }

    # 为 v201_compat 与 FULL 附带逐题精简诊断明细（方便复盘错误归因）
    per_question_comparison: list[dict[str, Any]] = []
    for q in ds["questions"]:
        b_row = arm_rows_by_qid["v201_compat"][q.qid]
        f_row = arm_rows_by_qid["FULL"][q.qid]
        entry: dict[str, Any] = {
            "qid": q.qid,
            "type": q.type or "未分类",
            "v201_doc_recall_at_5": b_row["doc_recall_at_5"],
            "full_doc_recall_at_5": f_row["doc_recall_at_5"],
            "v201_anchors_at_1": b_row["anchors_at_1"],
            "full_anchors_at_1": f_row["anchors_at_1"],
            "v201_degradation": b_row["degradation_class"],
            "full_degradation": f_row["degradation_class"],
            "full_intent": f_row["question_intent"],
            "full_chunks": f_row["source_chunks_count"],
            "v201_rule_causal_ok": (b_row.get("rule_eval") or {}).get("causal_all_correct"),
            "full_rule_causal_ok": (f_row.get("rule_eval") or {}).get("causal_all_correct"),
        }
        if ds["has_atomic_gold"]:
            entry["v201_atomic"] = b_row.get("atomic_eval")
            entry["full_atomic"] = f_row.get("atomic_eval")
        per_question_comparison.append(entry)

    first_ds_meta = arm_summaries["FULL"]["dataset"]
    payload: dict[str, Any] = {
        "schema": "jvs-stage1e-ablation/1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "jvs_version": JVS_VERSION,
        "dataset": first_ds_meta,
        "has_atomic_gold": bool(ds["has_atomic_gold"]),
        "unsealed_holdout": dataset_name == "c02_holdout",
        "chunk_source": chunk_source,
        "fts_enabled": not disable_fts,
        "arm_order": arm_order,
        "status_matrix": status_matrix,
        "gates": gates,
        "arms": compact_arms,
        "paired_vs_v201_compat": paired_vs_v201,
        "paired_vs_full": paired_vs_full,
        "min_bigram_relaxed_funnel": mb_funnel,
        "dual_track_verification": dual_track_payload,
        "per_question_v201_vs_full": per_question_comparison,
        "power_disclaimer": (
            f"本数据集题数 n={len(ds['questions'])} 属小样本配对实证（检测 5pp 微小差异"
            "统计学功效不足），所有配对检验均附 Newcombe 95% CI 与精确双侧 McNemar p-value，"
            "请结合净增量 (n10-n01)、CI 方向与逐题错误归因综合研判。"
        ),
        "output_files": {
            "json": to_rel_posix(json_path),
            "markdown": to_rel_posix(md_path),
        },
    }

    _write_json_atomic(json_path, payload)
    md_path.write_text(
        render_ablation_markdown_report(payload),
        encoding="utf-8",
        newline="\n",
    )
    return payload


def _fmt_rate_hit(hits: int, total: int, rate: float) -> str:
    return f"{rate:.2%} ({hits}/{total})" if total > 0 else "-"


def render_ablation_markdown_report(payload: Mapping[str, Any]) -> str:
    """渲染阶段 1E 正反双方向消融 + 配对统计检验简体中文 Markdown 报告（全 POSIX 相对路径）。"""
    ds = payload["dataset"]
    has_atomic = bool(payload.get("has_atomic_gold"))
    is_holdout = bool(payload.get("unsealed_holdout"))
    title = (
        f"# JVS 阶段 1E 一次性解封验收报告（{ds['name'].upper()}）"
        if is_holdout
        else f"# JVS 阶段 1E 正反双方向消融报告（{ds['name'].upper()}）"
    )

    lines: list[str] = [
        title,
        "",
        "## 1. 四态执行状态机",
        "",
        "| 子项 | 状态 | 说明 |",
        "|---|---|---|",
    ]
    for key, item in payload["status_matrix"].items():
        lines.append(f"| `{key}` | **{item['status']}** | {item['note']} |")

    lines.extend(
        [
            "",
            "## 2. 数据集与运行口径（全 POSIX 相对路径）",
            "",
            f"- **JVS 版本**：`{payload['jvs_version']}`（阶段 1A–1D 冻结引擎）",
            f"- **数据集目录**：`{ds['dir']}`（FTS5：`{payload['fts_enabled']}`，"
            f"主切片挂载轨：`{payload['chunk_source']}`）",
            f"- **图谱规模**：{ds['graph_stats']['events']} 事件 / "
            f"{ds['graph_stats']['edges']} 边 / "
            f"FTS5 索引：`{ds['graph_stats']['fts5_indexed']}`",
            f"- **数据指纹**：`manifest={ds['manifest_sha256'][:12]}`，"
            f"`events={ds['events_sha256'][:12]}`，`edges={ds['edges_sha256'][:12]}`，"
            f"`questions={ds['questions_sha256'][:12]}`",
            f"- **小样本统计功效声明**：{payload['power_disclaimer']}",
            "",
            "## 3. 验收门槛达成实况（100% 实测原样汇报）",
            "",
            "| 门槛项 | 状态 | 实测详情 |",
            "|---|---|---|",
        ]
    )
    for gkey, gval in payload["gates"].items():
        lines.append(f"| `{gkey}` | **{gval['status']}** | {gval['note']} |")

    lines.extend(
        [
            "",
            "## 4. 十臂正反双方向消融总表（检索、降级、规则与负载）",
            "",
            "| 实验臂 | 方向 | `doc_recall@5` | `doc_any_hit@5` | `anchors@1` | "
            "可用率 | 规则三要素全中 | `no_chain` | 均值 Prompt 字节 | 隐私拦截 |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
    )
    arms = payload["arms"]
    for arm_id in payload["arm_order"]:
        a = arms[arm_id]
        rm = a["retrieval_metrics"]
        re_s = a["rule_eval_summary"]
        no_chain = int(a["degradation_distribution"].get("no_chain", 0))
        priv = a["privacy_audit"]
        lines.append(
            f"| `{arm_id}` | {a['direction']} | **{rm['doc_recall_at_5_mean']:.2%}** | "
            f"{rm['doc_any_hit_at_5_rate']:.2%} ({rm['doc_any_hit_at_5_count']}/"
            f"{rm['answerable_questions']}) | "
            f"{rm['anchors_at_1_rate']:.2%} ({rm['anchors_at_1_count']}/"
            f"{rm['answerable_questions']}) | "
            f"{re_s['availability_rate']:.2%} | "
            f"{re_s['causal_accuracy']:.2%} ({re_s['causal_correct_count']}/"
            f"{re_s['total_questions']}) | "
            f"{no_chain} | {rm['mean_prompt_bytes']} B | "
            f"{priv['blocked_count']}/{priv['total_prompts_checked']} |"
        )

    if has_atomic:
        lines.extend(
            [
                "",
                "## 5. C02 五维原子化独立判据十臂矩阵",
                "",
                "| 实验臂 | `direct_cause_hit` | `latest_state_hit` | "
                "`evidence_grounded_hit` | `correction_hit` | `abstention_accuracy` | "
                "`false_abstention` |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for arm_id in payload["arm_order"]:
            at = arms[arm_id]["atomic_five_dim_summary"]
            if not at:
                continue
            dc = at["direct_cause_hit"]
            ls = at["latest_state_hit"]
            ev = at["evidence_grounded_hit"]
            cr = at["correction_hit"]
            ab = at["abstention_accuracy"]
            fa = at["false_abstention"]
            lines.append(
                f"| `{arm_id}` | {_fmt_rate_hit(dc['hits'], dc['total'], dc['rate'])} | "
                f"{_fmt_rate_hit(ls['hits'], ls['total'], ls['rate'])} | "
                f"{_fmt_rate_hit(ev['hits'], ev['total'], ev['rate'])} | "
                f"{_fmt_rate_hit(cr['hits'], cr['total'], cr['rate'])} | "
                f"{_fmt_rate_hit(ab['hits'], ab['total'], ab['rate'])} | "
                f"{fa['rate']:.2%} ({fa['count']}/{fa['total_answerable']}) |"
            )

    sec_idx = 6 if has_atomic else 5
    lines.extend(
        [
            "",
            f"## {sec_idx}. `FULL-1A` 控制变量精确边界说明",
            "",
            f"> {arms['FULL-1A']['control_scope_note']}",
            "",
            f"## {sec_idx + 1}. 核心配对统计检验：`FULL` vs `v201_compat`",
            "",
            "| 指标 | `v201_compat` | `FULL` | `Δp (Δpp)` | `2×2 (n11/n10/n01/n00)` | "
            "Newcombe 95% CI | 精确 McNemar p |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    fv_cmp = payload["paired_vs_v201_compat"]["FULL"]["comparisons"]
    fv_cont = payload["paired_vs_v201_compat"]["FULL"]["continuous_metrics"]
    if "doc_recall_at_5" in fv_cont:
        rc = fv_cont["doc_recall_at_5"]
        lines.append(
            f"| `doc_recall@5` (连续宏平均) | {rc['baseline_mean']:.2%} | "
            f"**{rc['candidate_mean']:.2%}** | **{rc['delta_pp']:+.2f}pp** | "
            f"增{rc['improved_qids']}/降{rc['regressed_qids']}/平{rc['tied_qids']} "
            f"(n={rc['n_paired']}) | - (连续指标) | - |"
        )
    for m_name, st in fv_cmp.items():
        c = st["contingency"]
        ci = st["newcombe_95ci"]
        lines.append(
            f"| `{m_name}` | {st['baseline_rate']:.2%} ({st['baseline_hits']}/{st['n_paired']}) | "
            f"**{st['candidate_rate']:.2%}** ({st['candidate_hits']}/{st['n_paired']}) | "
            f"**{st['delta_pp']:+.2f}pp** (net {st['net_gain']:+d}) | "
            f"`{c['n11']}/{c['n10']}/{c['n01']}/{c['n00']}` | "
            f"`[{ci[0]:+.4f}, {ci[1]:+.4f}]` | `{st['mcnemar_exact_p']:.6f}` |"
        )

    # 留一反向消融配对检验汇总（FULL-1X vs FULL）
    lines.extend(
        [
            "",
            f"## {sec_idx + 2}. 留一反向消融配对检验（`FULL-1X` vs `FULL`）",
            "",
            "说明：此处基线为 `FULL`、候选为 `FULL-1X`，因此负值 `Δpp < 0` 表示移除该组件导致"
            "性能下降（绝对值即该组件的独立边际贡献）。",
            "",
            "| 留一臂 | 指标 | `FULL` | `FULL-1X` | `Δpp` | `2×2 (n11/n10/n01/n00)` | "
            "Newcombe 95% CI | McNemar p |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    key_loo_metrics = (
        [
            "anchors_at_1",
            "doc_full_recall_at_5",
            "atomic_direct_cause_hit",
            "atomic_latest_state_hit",
            "atomic_evidence_grounded_hit",
            "atomic_correction_hit",
            "atomic_abstention_correct",
        ]
        if has_atomic
        else ["anchors_at_1", "doc_full_recall_at_5", "doc_any_hit_at_5", "rule_causal_all_correct"]
    )
    for loo_arm in ("FULL-1A", "FULL-1B", "FULL-1C", "FULL-1D"):
        loo_cmp = payload["paired_vs_full"][loo_arm]["comparisons"]
        loo_cont = payload["paired_vs_full"][loo_arm]["continuous_metrics"]
        if "doc_recall_at_5" in loo_cont:
            rc = loo_cont["doc_recall_at_5"]
            lines.append(
                f"| `{loo_arm}` | `doc_recall@5` | {rc['baseline_mean']:.2%} | "
                f"{rc['candidate_mean']:.2%} | {rc['delta_pp']:+.2f}pp | "
                f"增{rc['improved_qids']}/降{rc['regressed_qids']}/平{rc['tied_qids']} | - | - |"
            )
        for m_name in key_loo_metrics:
            if m_name not in loo_cmp:
                continue
            st = loo_cmp[m_name]
            c = st["contingency"]
            ci = st["newcombe_95ci"]
            lines.append(
                f"| `{loo_arm}` | `{m_name}` | {st['baseline_rate']:.2%} | "
                f"{st['candidate_rate']:.2%} | {st['delta_pp']:+.2f}pp | "
                f"`{c['n11']}/{c['n10']}/{c['n01']}/{c['n00']}` | "
                f"`[{ci[0]:+.4f}, {ci[1]:+.4f}]` | `{st['mcnemar_exact_p']:.6f}` |"
            )

    # +1A_mb_relaxed 独立臂四级漏斗与 Prompt 字节增量
    mb = payload["min_bigram_relaxed_funnel"]
    l1 = mb["level_1_retrieval"]
    l2 = mb["level_2_chain_and_degradation"]
    l3 = mb["level_3_availability_and_prompt_bytes"]
    l4 = mb["level_4_accuracy"]
    lines.extend(
        [
            "",
            f"## {sec_idx + 3}. `min_bigram` 独立消融臂（`+1A_mb_relaxed` vs `+1A` 四级漏斗）",
            "",
            "| 漏斗层级 | 指标 | `+1A` | `+1A_mb_relaxed` | 变化 |",
            "|---|---|---|---|---|",
            f"| L1 检索召回 | `doc_recall@5` | {l1['doc_recall_at_5_mean']['base']:.2%} | "
            f"{l1['doc_recall_at_5_mean']['mb_relaxed']:.2%} | "
            f"{l1['doc_recall_at_5_mean']['delta_pp']:+.2f}pp "
            f"(锚点变更 {l1['changed_anchor_count']} 题) |",
            f"| L1 检索召回 | `anchors@1` / 平均锚点数 | "
            f"{l1['anchors_at_1_rate']['base']:.2%} / {l1['mean_anchors_count']['base']} | "
            f"{l1['anchors_at_1_rate']['mb_relaxed']:.2%} / "
            f"{l1['mean_anchors_count']['mb_relaxed']} | - |",
            f"| L2 链与降级 | 非降级率 / 平均链边数 | "
            f"{l2['non_degraded_rate']['base']:.2%} / {l2['mean_chain_edges']['base']} | "
            f"{l2['non_degraded_rate']['mb_relaxed']:.2%} / "
            f"{l2['mean_chain_edges']['mb_relaxed']} | - |",
            f"| L3 可用与负载 | Prompt 总字节数 | {l3['total_prompt_bytes']['base']} B | "
            f"{l3['total_prompt_bytes']['mb_relaxed']} B | "
            f"**{l3['total_prompt_bytes']['delta_bytes']:+d} B "
            f"({l3['total_prompt_bytes']['delta_pct']:+.2f}%)** "
            f"(变更 {l3['changed_prompt_count']} 题) |",
            f"| L3 可用与负载 | 单题均值 Prompt 字节 | {l3['mean_prompt_bytes']['base']} B | "
            f"{l3['mean_prompt_bytes']['mb_relaxed']} B | "
            f"{l3['mean_prompt_bytes']['delta_bytes']:+.1f} B |",
            f"| L4 最终准确率 | 规则三要素全中 | {l4['rule_causal_accuracy']['base']:.2%} | "
            f"{l4['rule_causal_accuracy']['mb_relaxed']:.2%} | "
            f"{l4['rule_causal_accuracy']['delta_pp']:+.2f}pp "
            f"(答案变更 {l4['changed_answer_count']} 题) |",
        ]
    )
    if "atomic_five_dim" in l4:
        for dim, dv in l4["atomic_five_dim"].items():
            lines.append(
                f"| L4 五维原子 | `{dim}` | {dv['base_rate']:.2%} | "
                f"{dv['mb_relaxed_rate']:.2%} | {dv['delta_pp']:+.2f}pp |"
            )

    # 双轨存储对照
    dt = payload.get("dual_track_verification")
    if dt:
        alt_rm = dt["alternate_summary"]["retrieval_metrics"]
        pri_rm = arms["FULL"]["retrieval_metrics"]
        lines.extend(
            [
                "",
                f"## {sec_idx + 4}. 双轨原文切片存储一致性验证"
                f"（`{dt['primary_chunk_source']}` vs `{dt['alternate_chunk_source']}`）",
                "",
                f"- 主轨 `FULL` (`{dt['primary_chunk_source']}`)：`doc_recall@5 = "
                f"{pri_rm['doc_recall_at_5_mean']:.2%}`，`anchors@1 = "
                f"{pri_rm['anchors_at_1_rate']:.2%}`，"
                f"均值 Prompt `{pri_rm['mean_prompt_bytes']} B`",
                f"- 备轨 `FULL` (`{dt['alternate_chunk_source']}`)：`doc_recall@5 = "
                f"{alt_rm['doc_recall_at_5_mean']:.2%}`，`anchors@1 = "
                f"{alt_rm['anchors_at_1_rate']:.2%}`，"
                f"均值 Prompt `{alt_rm['mean_prompt_bytes']} B`",
                f"- 两轨逐题回答差异数：**{dt['diff_answer_count']}** 题"
                + (
                    f"（`{', '.join(dt['diff_answer_qids'])}`）"
                    if dt["diff_answer_qids"]
                    else "（完全一致）"
                ),
            ]
        )

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 阶段 1E：完备 --mode llm 同场双臂盲评脚手架（离线可单测 Mock LLM 验证）
# ---------------------------------------------------------------------------


class LLMBudgetExceededError(RuntimeError):
    """超过 --max-llm-calls 硬熔断上限时抛出，保证绝不突破调用预算。"""


class CallBudget:
    """跨生成/判分/重判共享的硬熔断调用计数器。"""

    def __init__(self, max_calls: int) -> None:
        if max_calls < 0:
            raise ValueError(f"max_calls 不得为负: {max_calls}")
        self.max_calls = int(max_calls)
        self.calls_used = 0
        self.calls_by_phase: dict[str, int] = {}
        self.call_log: list[dict[str, Any]] = []

    def consume(self, phase: str, *, temperature: float | None, kind: str) -> None:
        if self.calls_used >= self.max_calls:
            raise LLMBudgetExceededError(
                f"已触发 --max-llm-calls={self.max_calls} 硬熔断（阶段={phase}）"
            )
        self.calls_used += 1
        self.calls_by_phase[phase] = self.calls_by_phase.get(phase, 0) + 1
        self.call_log.append(
            {
                "seq": self.calls_used,
                "phase": phase,
                "kind": kind,
                "temperature": temperature,
            }
        )


class BudgetedLLMClient:
    """带硬熔断预算控制与调用相位追踪的 LLMClientPort 包装器。"""

    def __init__(self, inner: LLMClientPort, budget: CallBudget, *, phase: str = "general") -> None:
        self.inner = inner
        self.budget = budget
        self.phase = phase

    @property
    def model_name(self) -> str:
        return self.inner.model_name

    def set_phase(self, phase: str) -> None:
        self.phase = phase

    def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str:
        self.budget.consume(self.phase, temperature=temperature, kind="text")
        return self.inner.complete_text(
            messages, max_tokens=max_tokens, temperature=temperature
        )

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[TModel],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> TModel:
        self.budget.consume(self.phase, temperature=temperature, kind="structured")
        return self.inner.complete_structured(
            messages, response_model, max_tokens=max_tokens, temperature=temperature
        )


class BlindJudgeVerdict(BaseModel):
    """通用三要素盲评结构化判定输出。"""

    available: bool
    cause: bool
    effect: bool
    evidence_hint: bool
    rationale: str = ""


class AtomicBlindJudgeVerdict(BaseModel):
    """C02 五维原子盲评结构化判定输出。"""

    available: bool
    direct_cause_hit: bool | None = None
    latest_state_hit: bool | None = None
    evidence_grounded_hit: bool | None = None
    correction_hit: bool | None = None
    abstention_correct: bool | None = None
    rationale: str = ""


_BLIND_CITATION_PATS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[(?:src|chunk|doc|ev|原文)\s*[:#][^\]]*\]", re.IGNORECASE),
    re.compile(r"\[(?:C0[12]-)?E\d{2,4}\]"),
)
_BLIND_DEG_TAG_RE = re.compile(r"\[降级\s*[:：][^\]]*\]")
_BLIND_DUP_REF_RE = re.compile(r"(?:\[ref\]\s*){2,}")


def neutralize_answer_for_blind_eval(text: str) -> str:
    """中立化回答中的系统特征标记（[src:]/[chunk:]/[doc:]/事件 ID/降级标签），防来源识别。"""
    cleaned = text or ""
    cleaned = _BLIND_DEG_TAG_RE.sub("", cleaned)
    for rx in _BLIND_CITATION_PATS:
        cleaned = rx.sub("[ref]", cleaned)
    cleaned = _BLIND_DUP_REF_RE.sub("[ref] ", cleaned)
    lines = [re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in cleaned.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _build_host_native_chunks(
    dataset_dir: Path,
    manifest: Mapping[str, Any],
    *,
    max_chunk_chars: int = 420,
) -> list[SourceChunk]:
    """构建 Host-Native 原文检索臂切片池（仅单文件切片，避免合批重复占坑 Top-5）。"""
    corpus_dir = dataset_dir / "corpus"
    if not corpus_dir.is_dir():
        return []

    corpus_entries = list(manifest.get("corpus_files") or [])
    chunks: list[SourceChunk] = []
    if corpus_entries:
        for entry in corpus_entries:
            rel_path = str(entry.get("path") or "")
            target = dataset_dir / rel_path
            if not target.is_file():
                continue
            raw_bytes = target.read_bytes()
            digest = str(entry.get("sha256") or hashlib.sha256(raw_bytes).hexdigest())
            text = raw_bytes.decode("utf-8", errors="replace")
            chunks.extend(
                chunk_source_text(
                    text,
                    source_hash=digest,
                    corpus=str(manifest.get("dataset") or dataset_dir.name),
                    path=rel_path,
                    max_chunk_chars=max_chunk_chars,
                )
            )
    else:
        for path in sorted(p for p in corpus_dir.rglob("*") if p.is_file()):
            if path.suffix.lower() not in {".md", ".txt"}:
                continue
            raw_bytes = path.read_bytes()
            digest = hashlib.sha256(raw_bytes).hexdigest()
            rel_posix = path.relative_to(dataset_dir).as_posix()
            text = raw_bytes.decode("utf-8", errors="replace")
            chunks.extend(
                chunk_source_text(
                    text,
                    source_hash=digest,
                    corpus=dataset_dir.name,
                    path=rel_posix,
                    max_chunk_chars=max_chunk_chars,
                )
            )
    return chunks


def _render_host_native_prompt(question: str, top_chunks: Sequence[SourceChunk]) -> str:
    """Host-Native 纯原文 Top-5 检索臂中立 Prompt（与 JVS 臂同等简洁格式与拒答纪律）。"""
    lines = [
        f"问题：{question}",
        "",
        "检索到的相关原文片段（Top-5）：",
    ]
    if not top_chunks:
        lines.append("（未检索到相关原文片段）")
    else:
        for idx, ch in enumerate(top_chunks, start=1):
            ts_s = ch.ts or "unknown"
            ref_tag = f"[doc: {ch.path or ch.source_hash[:12]}#{ch.chunk_index}]"
            lines.append(f"{idx}. ({ts_s}) {ref_tag}\n{ch.content.strip()}")
    lines.extend(
        [
            "",
            "请严格仅依据上述原文片段作答，严禁编造未出现的事实；若无足够证据支持，请明确说明无法确认或无相关记录。",
            "请按三行简洁格式输出：",
            "原因：<直接原因或背景；若问题不涉及原因则简述事实依据>",
            "结果：<当前最新有效状态或核心结论>",
            "证据：<引用的原文出处与关键日期>",
        ]
    )
    return "\n".join(lines)


def _build_blind_judge_messages(
    question_text: str,
    gold_raw: Mapping[str, Any],
    blind_answer_text: str,
    *,
    atomic: bool,
) -> list[dict[str, str]]:
    """构造完全去标识的盲评裁判 Prompt（严禁出现 qid、臂名或系统特征标签）。"""
    if atomic:
        should_abstain = bool(gold_raw.get("should_abstain", False))
        ev_terms_json = json.dumps(gold_raw.get("evidence_terms", []), ensure_ascii=False)
        prompt = (
            "你是独立盲评判分器。请严格对照【标准答案】评估【候选回答】，不得引入外部知识。\n"
            "字段规则：\n"
            "- available: 回答是否有效作答（应拒答题正确拒答可填 true，空话/系统错填 false）。\n"
            "- direct_cause_hit: direct_cause 非空时命中实质直接原因判 true，否则 false；"
            "为空填 null。\n"
            "- latest_state_hit: latest_state 非空时给出最新有效状态且不混旧值判 true，"
            "否则 false；为空填 null。\n"
            "- evidence_grounded_hit: evidence_terms 非空时给出核验一致的日期/出处判 true，"
            "否则 false；为空填 null。\n"
            "- correction_hit: correction_wrong 非空时同时纠正旧错并给出正确最新状态判 true，"
            "否则 false；为空填 null。\n"
            "- abstention_correct: should_abstain=true 时明确拒答且不猜测判 true，"
            "否则 false；为 false 填 null。\n\n"
            f"问题：{question_text}\n"
            f"标准答案-should_abstain：{should_abstain}\n"
            f"标准答案-direct_cause：{gold_raw.get('direct_cause', '')}\n"
            f"标准答案-latest_state：{gold_raw.get('latest_state', '')}\n"
            f"标准答案-evidence_terms：{ev_terms_json}\n"
            f"标准答案-correction_wrong：{gold_raw.get('correction_wrong', '')}\n"
            f"候选回答：\n{blind_answer_text}\n\n"
            "仅输出 JSON 对象，包含键：available, direct_cause_hit, latest_state_hit, "
            "evidence_grounded_hit, correction_hit, abstention_correct, rationale。"
        )
        return [{"role": "user", "content": prompt}]

    prompt = (
        "你是独立盲评判分器。请严格对照【标准答案】对【候选回答】做三要素语义判定，不得引入外部知识。\n"
        "判定规则：\n"
        "- cause：命中核心实质原因即 true；若候选回答显式否定标准答案核心断言则判 false。\n"
        "- effect：命中核心结果/最新状态即 true。\n"
        "- evidence_hint：给出指向同一事件或事实链的真实依据/时间/出处即 true；"
        "未给依据或无关依据判 false。\n"
        "- available：候选回答确实在正常回答问题（非系统报错/空回答/拒答）即 true。\n\n"
        f"问题：{question_text}\n"
        f"标准答案-cause：{gold_raw.get('cause', '')}\n"
        f"标准答案-effect：{gold_raw.get('effect', '')}\n"
        f"标准答案-evidence_hint：{gold_raw.get('evidence_hint', '')}\n"
        f"候选回答：\n{blind_answer_text}\n\n"
        '仅输出 JSON 对象：{"available": true/false, "cause": true/false, '
        '"effect": true/false, "evidence_hint": true/false, "rationale": "不超过150字"}'
    )
    return [{"role": "user", "content": prompt}]


def _verdict_bool_signature(verdict: BaseModel, *, atomic: bool) -> tuple[Any, ...]:
    if atomic and isinstance(verdict, AtomicBlindJudgeVerdict):
        return (
            verdict.available,
            verdict.direct_cause_hit,
            verdict.latest_state_hit,
            verdict.evidence_grounded_hit,
            verdict.correction_hit,
            verdict.abstention_correct,
        )
    if isinstance(verdict, BlindJudgeVerdict):
        return (verdict.available, verdict.cause, verdict.effect, verdict.evidence_hint)
    raise TypeError(f"不支持的判分对象类型: {type(verdict)!r}")


def _verdict_overall_ok(verdict: BaseModel, *, atomic: bool, should_abstain: bool) -> bool:
    if atomic and isinstance(verdict, AtomicBlindJudgeVerdict):
        if should_abstain:
            return bool(verdict.abstention_correct)
        applicable = [
            v
            for v in (
                verdict.direct_cause_hit,
                verdict.latest_state_hit,
                verdict.evidence_grounded_hit,
                verdict.correction_hit,
            )
            if v is not None
        ]
        return bool(verdict.available) and bool(applicable) and all(applicable)
    if isinstance(verdict, BlindJudgeVerdict):
        return bool(
            verdict.available and verdict.cause and verdict.effect and verdict.evidence_hint
        )
    return False


def run_online_twoarm_blind_eval(
    dataset_dir: Path,
    out_dir: Path,
    *,
    llm_client: LLMClientPort | None = None,
    judge_llm_client: LLMClientPort | None = None,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS,
    seed: int = DEFAULT_BLIND_SEED,
    drift_sample_size: int = DEFAULT_DRIFT_SAMPLE_SIZE,
    judge_retries: int = 2,
    gen_temperature: float = DEFAULT_GEN_TEMPERATURE,
    judge_temperature: float = DEFAULT_JUDGE_TEMPERATURE,
    chunk_source: ChunkSourceMode = "readonly_corpus",
    unseal_c02: bool = False,
) -> dict[str, Any]:
    """同场同模型双臂在线盲评（Graph+Chunk vs Host-Native Retrieval）+ 漂移自证 + 红线 23 拒计。"""
    ds = load_benchmark_dataset(dataset_dir, unseal_c02=unseal_c02)
    dataset_name = str(ds["dataset"])
    questions: list[Question] = ds["questions"]
    raw_by_qid: dict[str, dict[str, Any]] = ds["raw_questions_by_qid"]
    has_atomic = bool(ds["has_atomic_gold"])

    out_dir.mkdir(parents=True, exist_ok=True)
    status_path = out_dir / f"{dataset_name}_online_status.json"
    summary_path = out_dir / f"{dataset_name}_llm_twoarm_summary.json"
    report_path = out_dir / f"{dataset_name}_llm_twoarm_report.md"
    blind_pool_path = out_dir / f"{dataset_name}_blind_pool.jsonl"
    blind_key_path = out_dir / f"{dataset_name}_blind_key.json"
    checkpoint_path = out_dir / f"{dataset_name}_llm_checkpoint.json"

    # 若未注入 Mock LLM 客户端，先执行离线/凭证闸门检查（零外发）
    resolved_client: LLMClientPort | None = llm_client
    if resolved_client is None:
        settings_probe = JVSSettings(assets_dir=REPO_ROOT / "assets")
        force_offline = os.environ.get("JVS_FORCE_OFFLINE") == "1"
        has_creds = True
        cred_note = ""
        resolved_conf = None
        try:
            resolved_conf = settings_probe.resolve_llm_config()
        except RuntimeError as exc:
            has_creds = False
            cred_note = str(exc)

        if force_offline or not has_creds or resolved_conf is None:
            if force_offline:
                reason_note = (
                    "已设置 JVS_FORCE_OFFLINE=1，强制离线模式，在线双臂 LLM 标为 NOT_RUN"
                )
            else:
                reason_note = f"未检测到可用在线 LLM 凭证，强制标为 NOT_RUN（{cred_note}）"
            not_run_payload: dict[str, Any] = {
                "schema": "jvs-benchmark-online-twoarm/1",
                "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "dataset": dataset_name,
                "mode": "llm",
                "max_llm_calls": max_llm_calls,
                "seed": seed,
                "verdict_gate": STATUS_NOT_RUN,
                "output_file": to_rel_posix(status_path),
                "status_matrix": {
                    "online_twoarm_llm": {
                        "status": STATUS_NOT_RUN,
                        "note": reason_note,
                    }
                },
            }
            _write_json_atomic(status_path, not_run_payload)
            return not_run_payload

        gate_default = PrivacyGate(
            names_path=settings_probe.resolve_privacy_names_path(),
            require_names=settings_probe.privacy_require_names,
            enabled=settings_probe.privacy_enabled,
        )
        resolved_client = OpenAILLMClient(resolved_conf, privacy_gate=gate_default)

    budget = CallBudget(max_calls=max_llm_calls)
    gen_llm = BudgetedLLMClient(resolved_client, budget, phase="gen_graph")
    judge_llm = BudgetedLLMClient(
        judge_llm_client or resolved_client, budget, phase="judge"
    )

    budget_exceeded = False
    budget_error_msg = ""
    graph_answers: dict[str, dict[str, Any]] = {}
    native_answers: dict[str, dict[str, Any]] = {}
    blind_records: list[dict[str, Any]] = []
    blind_judgments: dict[str, dict[str, Any]] = {}

    def _save_checkpoint(stage: str) -> None:
        cp = {
            "schema": "jvs-llm-twoarm-checkpoint/1",
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "dataset": dataset_name,
            "stage": stage,
            "seed": seed,
            "model": resolved_client.model_name,
            "calls_used": budget.calls_used,
            "max_llm_calls": budget.max_calls,
            "calls_by_phase": dict(budget.calls_by_phase),
            "budget_exceeded": budget_exceeded,
            "graph_completed": len(graph_answers),
            "host_native_completed": len(native_answers),
            "blind_judged_completed": len(blind_judgments),
            "graph_answers": graph_answers,
            "host_native_answers": native_answers,
            "blind_judgments": blind_judgments,
        }
        _write_json_atomic(checkpoint_path, cp)

    # 阶段 1：同场同模型同温度（T=0.2）生成两臂回答
    host_chunks = _build_host_native_chunks(
        dataset_dir, ds["manifest"], max_chunk_chars=420
    )
    with tempfile.TemporaryDirectory(prefix="jvs-llm-twoarm-") as tmp_dir:
        tmp_db = Path(tmp_dir) / f"{dataset_name}.db"
        cfg_full = JVSSettings(
            db_path=tmp_db,
            assets_dir=REPO_ROOT / "assets",
            v201_compat=False,
            llm_temperature=gen_temperature,
            privacy_enabled=True,
            privacy_require_names=False,
        )
        corpus_idx, db_chunks, _ = _prepare_chunk_attachment(
            ds,
            mount_chunks=True,
            chunk_source=chunk_source,
            max_chunk_chars=cfg_full.chunk_max_chars,
        )
        engine = _build_temp_engine(
            ds["events"],
            ds["edges"],
            db_path=tmp_db,
            settings=cfg_full,
            corpus_index=corpus_idx,
            chunks=db_chunks,
            llm_client=gen_llm,
        )
        try:
            for q in questions:
                q_infer = Question(qid=q.qid, question=q.question)

                # Arm A: Graph + Chunk (JVS FULL)
                gen_llm.set_phase("gen_graph")
                prep = engine.prepare_qa(q_infer)
                if not prep.anchors:
                    graph_answers[q.qid] = {
                        "qid": q.qid,
                        "arm": "graph_chunk",
                        "raw_answer": "(未找到相关事件，无法回答)",
                        "pipeline_ok": False,
                        "prompt_bytes": len(prep.prompt.encode("utf-8")),
                    }
                else:
                    engine.privacy_gate.assert_outbound(
                        prep.prompt, where=f"twoarm/graph/{q.qid}"
                    )
                    try:
                        g_text = gen_llm.complete_text(
                            [{"role": "user", "content": prep.prompt}],
                            temperature=gen_temperature,
                        )
                        graph_answers[q.qid] = {
                            "qid": q.qid,
                            "arm": "graph_chunk",
                            "raw_answer": g_text,
                            "pipeline_ok": bool(g_text.strip()),
                            "prompt_bytes": len(prep.prompt.encode("utf-8")),
                        }
                    except LLMBudgetExceededError as exc:
                        budget_exceeded = True
                        budget_error_msg = str(exc)
                        _save_checkpoint("gen_graph_budget_exceeded")
                        break

                # Arm B: Host-Native Retrieval (纯原文 Top-5 + 同生成器中立脚手架)
                gen_llm.set_phase("gen_host_native")
                top_hits = score_chunks_in_memory(q.question, host_chunks, limit=5)
                top_native_chunks = [ch for ch, _ in top_hits]
                native_prompt = _render_host_native_prompt(q.question, top_native_chunks)
                engine.privacy_gate.assert_outbound(
                    native_prompt, where=f"twoarm/host_native/{q.qid}"
                )
                try:
                    n_text = gen_llm.complete_text(
                        [{"role": "user", "content": native_prompt}],
                        temperature=gen_temperature,
                    )
                    native_answers[q.qid] = {
                        "qid": q.qid,
                        "arm": "host_native",
                        "raw_answer": n_text,
                        "pipeline_ok": bool(n_text.strip()),
                        "prompt_bytes": len(native_prompt.encode("utf-8")),
                        "top_chunk_ids": [ch.chunk_id for ch in top_native_chunks],
                    }
                except LLMBudgetExceededError as exc:
                    budget_exceeded = True
                    budget_error_msg = str(exc)
                    _save_checkpoint("gen_host_native_budget_exceeded")
                    break

                _save_checkpoint("generating")
        finally:
            engine.close()

    # 阶段 2：固定种子混序构造盲评池（剥离 qid、中立化引用格式）
    paired_gen_qids = [
        q.qid for q in questions if q.qid in graph_answers and q.qid in native_answers
    ]
    raw_pool: list[dict[str, Any]] = []
    for qid in paired_gen_qids:
        q_row = raw_by_qid[qid]
        q_text = str(q_row["question"])
        q_type = str(q_row.get("type") or "未分类")
        gold_raw = dict(q_row.get("gold_answer") or {})
        for arm_name, ans_dict in (
            ("graph_chunk", graph_answers[qid]),
            ("host_native", native_answers[qid]),
        ):
            raw_pool.append(
                {
                    "qid": qid,
                    "arm": arm_name,
                    "type": q_type,
                    "question": q_text,
                    "gold_raw": gold_raw,
                    "raw_answer": str(ans_dict["raw_answer"]),
                    "blind_answer_text": neutralize_answer_for_blind_eval(
                        str(ans_dict["raw_answer"])
                    ),
                }
            )

    rng = random.Random(seed)
    rng.shuffle(raw_pool)

    blind_key_map: dict[str, dict[str, str]] = {}
    blind_pool_public_rows: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_pool, start=1):
        blind_id = f"B{idx:04d}"
        item["blind_id"] = blind_id
        blind_records.append(item)
        blind_key_map[blind_id] = {
            "qid": item["qid"],
            "arm": item["arm"],
            "type": item["type"],
        }
        # 去标识盲评池：严格剥离 qid、arm 与 type
        blind_pool_public_rows.append(
            {
                "blind_id": blind_id,
                "question": item["question"],
                "blind_answer_text": item["blind_answer_text"],
            }
        )

    blind_pool_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in blind_pool_public_rows)
        + ("\n" if blind_pool_public_rows else ""),
        encoding="utf-8",
        newline="\n",
    )
    _write_json_atomic(
        blind_key_path,
        {
            "schema": "jvs-llm-blind-key/1",
            "dataset": dataset_name,
            "seed": seed,
            "total_items": len(blind_records),
            "mapping": blind_key_map,
        },
    )

    # 阶段 3：同温度 T=0.0 盲评判分（红线 23：判分失败自动重试，仍失败标 REFUSE 绝不计 False）
    response_model: type[BaseModel] = (
        AtomicBlindJudgeVerdict if has_atomic else BlindJudgeVerdict
    )
    messages_by_blind_id: dict[str, list[dict[str, str]]] = {}
    verdict_objs: dict[str, BaseModel] = {}
    refused_items: list[dict[str, Any]] = []

    if not budget_exceeded:
        judge_llm.set_phase("judge")
        for item in blind_records:
            bid = item["blind_id"]
            msgs = _build_blind_judge_messages(
                item["question"],
                item["gold_raw"],
                item["blind_answer_text"],
                atomic=has_atomic,
            )
            messages_by_blind_id[bid] = msgs

            last_err = ""
            verdict_obj: BaseModel | None = None
            attempts = 0
            for attempt in range(1, max(1, judge_retries + 1) + 1):
                attempts = attempt
                try:
                    cand = judge_llm.complete_structured(
                        msgs, response_model, temperature=judge_temperature
                    )
                    if not isinstance(cand, response_model):
                        raise TypeError(f"判分返回值类型非法: {type(cand)!r}")
                    verdict_obj = cand
                    break
                except LLMBudgetExceededError as exc:
                    budget_exceeded = True
                    budget_error_msg = str(exc)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{type(exc).__name__}: {exc}"

            if budget_exceeded:
                _save_checkpoint("judge_budget_exceeded")
                break

            if verdict_obj is None:
                # 严格执行红线 23：绝不记为保守 False，显式标 REFUSE 且不混入效应量
                rec = {
                    "blind_id": bid,
                    "judge_ok": False,
                    "judge_status": "REFUSE",
                    "attempts": attempts,
                    "verdict": None,
                    "error": last_err or "判分返回空结果",
                }
                blind_judgments[bid] = rec
                refused_items.append(rec)
            else:
                verdict_objs[bid] = verdict_obj
                should_abs = bool(item["gold_raw"].get("should_abstain", False))
                blind_judgments[bid] = {
                    "blind_id": bid,
                    "judge_ok": True,
                    "judge_status": "OK",
                    "attempts": attempts,
                    "verdict": verdict_obj.model_dump(),
                    "overall_ok": _verdict_overall_ok(
                        verdict_obj, atomic=has_atomic, should_abstain=should_abs
                    ),
                }
            _save_checkpoint("judging")

    # 阶段 4：批末抽取 5 条执行同输入重判漂移自证（drift_flips == 0 才算 PASS，否则报 DRIFT）
    valid_blind_ids = [
        item["blind_id"]
        for item in blind_records
        if (blind_judgments.get(item["blind_id"]) or {}).get("judge_ok") is True
    ]
    drift_rng = random.Random(seed + 1009)
    n_drift = min(max(0, drift_sample_size), len(valid_blind_ids))
    sampled_drift_ids = drift_rng.sample(valid_blind_ids, n_drift) if n_drift > 0 else []

    drift_details: list[dict[str, Any]] = []
    drift_flips = 0
    drift_refused = 0
    drift_status = "NOT_RUN"

    if not budget_exceeded and sampled_drift_ids:
        judge_llm.set_phase("drift_check")
        for bid in sampled_drift_ids:
            orig_obj = verdict_objs[bid]
            msgs = messages_by_blind_id[bid]
            rejudge_obj: BaseModel | None = None
            rejudge_err = ""
            for _ in range(1, max(1, judge_retries + 1) + 1):
                try:
                    cand = judge_llm.complete_structured(
                        msgs, response_model, temperature=judge_temperature
                    )
                    if not isinstance(cand, response_model):
                        raise TypeError(f"重判返回值类型非法: {type(cand)!r}")
                    rejudge_obj = cand
                    break
                except LLMBudgetExceededError as exc:
                    budget_exceeded = True
                    budget_error_msg = str(exc)
                    break
                except Exception as exc:  # noqa: BLE001
                    rejudge_err = f"{type(exc).__name__}: {exc}"

            if budget_exceeded:
                _save_checkpoint("drift_budget_exceeded")
                break

            if rejudge_obj is None:
                drift_refused += 1
                drift_details.append(
                    {
                        "blind_id": bid,
                        "rejudge_ok": False,
                        "flipped": None,
                        "error": rejudge_err,
                    }
                )
                continue

            orig_sig = _verdict_bool_signature(orig_obj, atomic=has_atomic)
            new_sig = _verdict_bool_signature(rejudge_obj, atomic=has_atomic)
            flipped = orig_sig != new_sig
            if flipped:
                drift_flips += 1
            drift_details.append(
                {
                    "blind_id": bid,
                    "rejudge_ok": True,
                    "flipped": flipped,
                    "original_signature": list(orig_sig),
                    "rejudge_signature": list(new_sig),
                }
            )

        if budget_exceeded:
            drift_status = "BUDGET_EXCEEDED"
        elif drift_refused > 0:
            drift_status = "REFUSE"
        elif drift_flips == 0:
            drift_status = "PASS"
        else:
            drift_status = "DRIFT"
    elif budget_exceeded:
        drift_status = "BUDGET_EXCEEDED"

    # 阶段 5：解盲汇总配对统计（仅纳入双方 judge_ok == True 的题，严格执行红线 23）
    by_qid_arm_judg: dict[str, dict[str, dict[str, Any]]] = {}
    for item in blind_records:
        bid = item["blind_id"]
        if bid in blind_judgments:
            by_qid_arm_judg.setdefault(item["qid"], {})[item["arm"]] = blind_judgments[bid]

    excluded_refused_qids: list[str] = []
    valid_paired_qids: list[str] = []
    for qid in paired_gen_qids:
        pair = by_qid_arm_judg.get(qid, {})
        g_j = pair.get("graph_chunk")
        n_j = pair.get("host_native")
        if g_j is None or n_j is None:
            continue
        if g_j.get("judge_ok") is True and n_j.get("judge_ok") is True:
            valid_paired_qids.append(qid)
        else:
            excluded_refused_qids.append(qid)

    host_overall = {
        qid: bool(by_qid_arm_judg[qid]["host_native"]["overall_ok"])
        for qid in valid_paired_qids
    }
    graph_overall = {
        qid: bool(by_qid_arm_judg[qid]["graph_chunk"]["overall_ok"])
        for qid in valid_paired_qids
    }
    paired_all: dict[str, Any] = {
        "overall": compute_paired_stats(
            host_overall, graph_overall, metric_name="blind_overall_ok"
        )
    }

    # 按维度统计（三要素或五维原子）
    dim_fields = (
        (
            "direct_cause_hit",
            "latest_state_hit",
            "evidence_grounded_hit",
            "correction_hit",
            "abstention_correct",
        )
        if has_atomic
        else ("available", "cause", "effect", "evidence_hint")
    )
    for field in dim_fields:
        h_map: dict[str, bool] = {}
        g_map: dict[str, bool] = {}
        for qid in valid_paired_qids:
            hv = (by_qid_arm_judg[qid]["host_native"].get("verdict") or {}).get(field)
            gv = (by_qid_arm_judg[qid]["graph_chunk"].get("verdict") or {}).get(field)
            if hv is not None and gv is not None:
                h_map[qid] = bool(hv)
                g_map[qid] = bool(gv)
        if h_map and g_map:
            paired_all[field] = compute_paired_stats(h_map, g_map, metric_name=f"blind_{field}")

    # 按 Question.type 分层配对汇总
    paired_by_type: dict[str, Any] = {}
    qids_by_type: dict[str, list[str]] = {}
    for qid in valid_paired_qids:
        qtype = str(raw_by_qid[qid].get("type") or "未分类")
        qids_by_type.setdefault(qtype, []).append(qid)
    for qtype, tqids in sorted(qids_by_type.items()):
        paired_by_type[qtype] = compute_paired_stats(
            {q: host_overall[q] for q in tqids},
            {q: graph_overall[q] for q in tqids},
            metric_name=f"blind_overall_ok[{qtype}]",
        )

    # 综合裁决门控与四态状态机
    if budget_exceeded:
        verdict_gate = "BUDGET_EXCEEDED"
        online_status = STATUS_FAIL
        status_note = (
            f"触发 --max-llm-calls={max_llm_calls} 硬熔断并已保存断点"
            f"（已调用 {budget.calls_used} 次，{budget_error_msg}）"
        )
    elif refused_items or drift_status == "REFUSE":
        verdict_gate = "REFUSE"
        online_status = STATUS_FAIL
        status_note = (
            f"红线 23 触发 REFUSE：{len(refused_items)} 条盲评判分失败"
            f"（重判失败 {drift_refused} 条），已拒绝计为保守 False"
        )
    elif drift_status == "DRIFT":
        verdict_gate = "DRIFT"
        online_status = STATUS_FAIL
        status_note = (
            f"批末 {len(sampled_drift_ids)} 条重判漂移自证失败：发生 {drift_flips} 条翻转（DRIFT）"
        )
    elif drift_status == "PASS":
        verdict_gate = "PASS"
        online_status = STATUS_PASS
        status_note = (
            f"完成同场双臂盲评（有效配对 {len(valid_paired_qids)} 题，"
            f"批末 {len(sampled_drift_ids)} 条重判 0 翻转，"
            f"总调用 {budget.calls_used}/{max_llm_calls}）"
        )
    else:
        verdict_gate = "REFUSE"
        online_status = STATUS_FAIL
        status_note = "盲评无有效样本可供漂移自证，拒绝标为 PASS"

    payload: dict[str, Any] = {
        "schema": "jvs-benchmark-online-twoarm/1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "jvs_version": JVS_VERSION,
        "dataset": dataset_name,
        "mode": "llm",
        "model": resolved_client.model_name,
        "seed": seed,
        "gen_temperature": gen_temperature,
        "judge_temperature": judge_temperature,
        "chunk_source": chunk_source,
        "verdict_gate": verdict_gate,
        "status_matrix": {
            "online_twoarm_llm": {
                "status": online_status,
                "note": status_note,
            }
        },
        "budget": {
            "max_llm_calls": max_llm_calls,
            "calls_used": budget.calls_used,
            "exceeded": budget_exceeded,
            "calls_by_phase": dict(budget.calls_by_phase),
            "error": budget_error_msg or None,
        },
        "blind_protocol": {
            "seed": seed,
            "total_pool_items": len(blind_records),
            "valid_judged_items": len(valid_blind_ids),
            "refused_count": len(refused_items),
            "refused_blind_ids": [r["blind_id"] for r in refused_items],
            "excluded_refused_qids": excluded_refused_qids,
            "valid_paired_questions": len(valid_paired_qids),
            "citation_neutralized": True,
            "qid_stripped": True,
        },
        "drift_check": {
            "status": drift_status,
            "requested_samples": drift_sample_size,
            "actual_samples": len(sampled_drift_ids),
            "drift_flips": drift_flips,
            "drift_refused": drift_refused,
            "flipped_blind_ids": [
                d["blind_id"] for d in drift_details if d.get("flipped") is True
            ],
            "details": drift_details,
        },
        "paired_results": {
            "baseline_arm": "host_native",
            "candidate_arm": "graph_chunk",
            "all": paired_all,
            "by_question_type": paired_by_type,
        },
        "output_files": {
            "summary": to_rel_posix(summary_path),
            "report": to_rel_posix(report_path),
            "blind_pool": to_rel_posix(blind_pool_path),
            "blind_key": to_rel_posix(blind_key_path),
            "checkpoint": to_rel_posix(checkpoint_path),
        },
    }

    _save_checkpoint("finished" if not budget_exceeded else "budget_exceeded")
    _write_json_atomic(summary_path, payload)
    report_path.write_text(
        render_online_twoarm_markdown(payload),
        encoding="utf-8",
        newline="\n",
    )
    return payload


def render_online_twoarm_markdown(payload: Mapping[str, Any]) -> str:
    """渲染同场双臂在线盲评简体中文 Markdown 报告（全 POSIX 相对路径）。"""
    sm = payload["status_matrix"]["online_twoarm_llm"]
    bud = payload["budget"]
    bp = payload["blind_protocol"]
    dc = payload["drift_check"]
    pr = payload["paired_results"]

    lines = [
        f"# JVS 同场双臂盲评报告（{str(payload['dataset']).upper()}）",
        "",
        "## 1. 盲评门控与预算执行概况",
        "",
        f"- **综合状态**：`{sm['status']}`（门控裁决：`{payload['verdict_gate']}`）— {sm['note']}",
        f"- **同场模型与温度**：`{payload['model']}`（生成 `T={payload['gen_temperature']}`，"
        f"判分 `T={payload['judge_temperature']}`，混序种子 `{payload['seed']}`）",
        f"- **预算使用**：`{bud['calls_used']} / {bud['max_llm_calls']}`"
        f"（熔断：`{bud['exceeded']}`）",
        f"- **红线 23 判分卫生**：有效配对 `{bp['valid_paired_questions']}` 题，"
        f"拒判条目 `{bp['refused_count']}` 条（绝不记为保守 `False`）",
        f"- **重判漂移自证**：状态 `{dc['status']}`（抽样 `{dc['actual_samples']}` 条，"
        f"翻转 `drift_flips={dc['drift_flips']}`）",
        "",
        "## 2. 配对盲评汇总（`graph_chunk` vs `host_native`）",
        "",
        "| 子集 / 维度 | `host_native` | `graph_chunk` | `Δpp` | `2×2 (n11/n10/n01/n00)` | "
        "Newcombe 95% CI | McNemar p |",
        "|---|---|---|---|---|---|---|",
    ]
    for m_name, st in pr["all"].items():
        c = st["contingency"]
        ci = st["newcombe_95ci"]
        base_s = f"{st['baseline_rate']:.2%} ({st['baseline_hits']}/{st['n_paired']})"
        cand_s = f"**{st['candidate_rate']:.2%}** ({st['candidate_hits']}/{st['n_paired']})"
        lines.append(
            f"| `all:{m_name}` | {base_s} | {cand_s} | "
            f"**{st['delta_pp']:+.2f}pp** | `{c['n11']}/{c['n10']}/{c['n01']}/{c['n00']}` | "
            f"`[{ci[0]:+.4f}, {ci[1]:+.4f}]` | `{st['mcnemar_exact_p']:.6f}` |"
        )
    for qtype, st in pr["by_question_type"].items():
        c = st["contingency"]
        ci = st["newcombe_95ci"]
        base_s = f"{st['baseline_rate']:.2%} ({st['baseline_hits']}/{st['n_paired']})"
        cand_s = f"**{st['candidate_rate']:.2%}** ({st['candidate_hits']}/{st['n_paired']})"
        lines.append(
            f"| `type:{qtype}` | {base_s} | {cand_s} | "
            f"{st['delta_pp']:+.2f}pp | `{c['n11']}/{c['n10']}/{c['n01']}/{c['n00']}` | "
            f"`[{ci[0]:+.4f}, {ci[1]:+.4f}]` | `{st['mcnemar_exact_p']:.6f}` |"
        )
    lines.append("")
    return "\n".join(lines)


def run_online_llm_preflight(
    dataset_dir: Path,
    out_dir: Path,
    *,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS,
    seed: int = DEFAULT_BLIND_SEED,
    drift_sample_size: int = DEFAULT_DRIFT_SAMPLE_SIZE,
    judge_retries: int = 2,
    gen_temperature: float = DEFAULT_GEN_TEMPERATURE,
    judge_temperature: float = DEFAULT_JUDGE_TEMPERATURE,
    chunk_source: ChunkSourceMode = "readonly_corpus",
    unseal_c02: bool = False,
    llm_client: LLMClientPort | None = None,
    judge_llm_client: LLMClientPort | None = None,
) -> dict[str, Any]:
    """在线双臂入口：无凭证或强制离线返回 NOT_RUN，有凭证或注入客户端则跑同场双臂盲评。"""
    return run_online_twoarm_blind_eval(
        dataset_dir,
        out_dir,
        llm_client=llm_client,
        judge_llm_client=judge_llm_client,
        max_llm_calls=max_llm_calls,
        seed=seed,
        drift_sample_size=drift_sample_size,
        judge_retries=judge_retries,
        gen_temperature=gen_temperature,
        judge_temperature=judge_temperature,
        chunk_source=chunk_source,
        unseal_c02=unseal_c02,
    )


def compare_answer_files(
    baseline_answers_path: Path,
    candidate_answers_path: Path,
    *,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """对比两份逐题评测 JSONL，输出各核心布尔指标的配对统计检验结果。"""
    base_rows = {
        str(r["qid"]): r
        for r in (
            json.loads(ln)
            for ln in baseline_answers_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        )
    }
    cand_rows = {
        str(r["qid"]): r
        for r in (
            json.loads(ln)
            for ln in candidate_answers_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        )
    }

    comparisons, continuous_metrics = _compare_row_sets(base_rows, cand_rows)

    payload = {
        "schema": "jvs-benchmark-paired-compare/1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "baseline": to_rel_posix(baseline_answers_path),
        "candidate": to_rel_posix(candidate_answers_path),
        "comparisons": comparisons,
        "continuous_metrics": continuous_metrics,
    }
    if out_path is not None:
        _write_json_atomic(out_path, payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="JVS 基准评测与配对统计检验工具（支持正反 10 臂消融、C02 解封与同场盲评）"
    )
    parser.add_argument(
        "--dataset",
        default="c01",
        help="数据集名称（benchmarks/data/<name>）或相对路径（默认: c01）",
    )
    parser.add_argument(
        "--mode",
        choices=("offline", "llm", "compare"),
        default="offline",
        help="运行模式：offline（确定性离线）、llm（在线同场双臂盲评）、compare（配对检验）",
    )
    parser.add_argument(
        "--ablation",
        action="store_true",
        help="运行阶段 1E 完整 10 臂正反双方向消融 + 双轨校验 + 配对检验",
    )
    parser.add_argument(
        "--chunk-source",
        choices=("readonly_corpus", "db_source_chunks"),
        default="readonly_corpus",
        help="1B 原文切片挂载模式（默认: readonly_corpus）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="输出目录（offline/ablation/llm 模式）或输出 JSON 文件（compare 模式）",
    )
    parser.add_argument(
        "--out-prefix",
        default=None,
        help="ablation 模式输出文件名前缀（生成 <prefix>.json 与 <prefix>.md）",
    )
    parser.add_argument(
        "--label",
        default=None,
        help="实验臂标签（如 v2.0.1-baseline / v2.1-1A）",
    )
    parser.add_argument(
        "--disable-fts",
        action="store_true",
        help="禁用 events_fts 以模拟历史无 FTS5 只读旧库检索行为",
    )
    parser.add_argument(
        "--unseal-c02",
        action="store_true",
        help="显式解封 c02_holdout 留出集（须先通过 freeze.sha256 校验）",
    )
    parser.add_argument(
        "--max-llm-calls",
        type=int,
        default=DEFAULT_MAX_LLM_CALLS,
        help="在线 LLM 模式单次调用硬熔断上限（默认: 200）",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_BLIND_SEED,
        help="在线 LLM 盲评混序固定种子（默认: 20260929）",
    )
    parser.add_argument(
        "--drift-samples",
        type=int,
        default=DEFAULT_DRIFT_SAMPLE_SIZE,
        help="在线 LLM 批末同输入重判漂移自证抽样条数（默认: 5）",
    )
    parser.add_argument(
        "--judge-retries",
        type=int,
        default=2,
        help="在线 LLM 单条判分失败最大重试次数（默认: 2，仍失败标 REFUSE）",
    )
    parser.add_argument(
        "--gen-temperature",
        type=float,
        default=DEFAULT_GEN_TEMPERATURE,
        help="在线 LLM 同场双臂生成温度（默认: 0.2）",
    )
    parser.add_argument(
        "--judge-temperature",
        type=float,
        default=DEFAULT_JUDGE_TEMPERATURE,
        help="在线 LLM 盲评判分与重判温度（默认: 0.0）",
    )
    parser.add_argument(
        "--baseline-answers",
        type=Path,
        default=None,
        help="compare 模式：基线逐题 answers.jsonl 路径",
    )
    parser.add_argument(
        "--candidate-answers",
        type=Path,
        default=None,
        help="compare 模式：候选臂逐题 answers.jsonl 路径",
    )
    args = parser.parse_args(argv)

    if args.mode == "compare":
        if args.baseline_answers is None or args.candidate_answers is None:
            parser.error("compare 模式必须同时提供 --baseline-answers 与 --candidate-answers")
        res = compare_answer_files(
            args.baseline_answers, args.candidate_answers, out_path=args.out
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    ds_candidate = Path(args.dataset)
    if not ds_candidate.is_dir():
        ds_candidate = REPO_ROOT / "benchmarks" / "data" / args.dataset

    if args.ablation:
        out_dir = args.out or (REPO_ROOT / "benchmarks" / "results")
        res = run_ablation_suite(
            ds_candidate,
            out_dir,
            out_prefix=args.out_prefix,
            chunk_source=args.chunk_source,
            unseal_c02=args.unseal_c02,
            disable_fts=args.disable_fts,
        )
        print(
            json.dumps(
                {
                    "dataset": res["dataset"]["name"],
                    "chunk_source": res["chunk_source"],
                    "status_matrix": res["status_matrix"],
                    "gates": res["gates"],
                    "output_files": res["output_files"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    out_dir = args.out or (REPO_ROOT / "benchmarks" / "baselines" / f"v{JVS_VERSION}")

    if args.mode == "offline":
        res = run_offline_evaluation(
            ds_candidate,
            out_dir,
            label=args.label,
            unseal_c02=args.unseal_c02,
            disable_fts=args.disable_fts,
            chunk_source=args.chunk_source,
        )
        print(
            json.dumps(
                {
                    "dataset": res["dataset"]["name"],
                    "label": res["label"],
                    "status_matrix": res["status_matrix"],
                    "retrieval_metrics": res["retrieval_metrics"],
                    "rule_eval_summary": res["rule_eval_summary"],
                    "degradation_distribution": res["degradation_distribution"],
                    "output_files": res["output_files"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    res = run_online_llm_preflight(
        ds_candidate,
        out_dir,
        max_llm_calls=args.max_llm_calls,
        seed=args.seed,
        drift_sample_size=args.drift_samples,
        judge_retries=args.judge_retries,
        gen_temperature=args.gen_temperature,
        judge_temperature=args.judge_temperature,
        chunk_source=args.chunk_source,
        unseal_c02=args.unseal_c02,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
