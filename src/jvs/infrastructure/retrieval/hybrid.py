"""混合检索器：融合 FTS5、sqlite-vec、词面重排、时间邻近度与原文切片 RRF。"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import datetime

from jvs.config import JVSSettings
from jvs.domain.models import Event, RetrievalHit, SourceChunk
from jvs.domain.ports import CorpusChunkProvider, EmbeddingPort
from jvs.domain.rules import chunk_source_text
from jvs.infrastructure.storage.corpus_index import (
    _token_in_text_boundary,
    score_chunks_in_memory,
)
from jvs.infrastructure.storage.sqlite_store import SQLiteGraphStore

_PREFERRED_TYPES = frozenset(("change", "decision", "bugfix"))
_STOPWORDS = frozenset(("为什么", "在", "把", "的", "处理", "方式", "从", "改成", "了", "改", "成"))
_STOP_3GRAMS = frozenset(("为什么", "怎么样", "是什么", "有没有", "能不能"))

_QUOTED_PATS_V21 = (
    r"「([^」]{2,30})」",
    r"【([^】]{2,30})】",
    r"『([^』]{2,30})』",
    r"“([^”]{2,30})”",
    r'"([^"]{2,30})"',
)
_COMPOUND_TOKEN_RE = re.compile(r"[0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)+")
_ALNUM_TOKEN_RE = re.compile(r"[A-Za-z][0-9A-Za-z_-]{1,24}|[0-9]+[A-Za-z]{1,8}")
_SEGMENT_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]+")
_MD_SHORT_DATE_RE = re.compile(
    r"(?<![A-Za-z0-9-])(0?[1-9]|1[0-2])-(0?[1-9]|[12]\d|3[01])(?![A-Za-z0-9-])"
)
_EMBEDDED_ISO_RE = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?!\d)"
)
_EMBEDDED_YM_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-/](\d{1,2})(?!\d|[-/]\d)")
_EMBEDDED_CN_YMD_RE = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"
)
_EMBEDDED_CN_MD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_EMBEDDED_CN_M_ONLY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月(?!\s*\d{1,2}\s*[日号])")


def _drop_digit_grams(items: Sequence[str]) -> list[str]:
    return [x for x in items if x and not str(x).isdigit()]


def _sample_evenly(items: Sequence[str], quota: int) -> list[str]:
    """超配额时按等步长均匀抽样，覆盖问句首、中、尾全部位置。"""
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


def _valid_iso_date(year: int, month: int, day: int) -> str | None:
    try:
        datetime(year, month, day)
    except ValueError:
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def extract_question_date(
    question: str,
    *,
    default_year: int | None = 2026,
    legacy_compat: bool = False,
) -> str | None:
    """从问题文本中提取基准 ISO 日期（支持参数化默认年份，不泄漏任何语料元数据）。"""
    q = question or ""
    if legacy_compat:
        m = re.search(r"(20\d{2})-(\d{2})-(\d{2})", q)
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        m = re.search(r"(20\d{2})-(\d{2})", q)
        if m:
            return f"{m.group(1)}-{m.group(2)}-15"
        m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", q)
        if m:
            return f"2026-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        m = re.search(r"(\d{1,2})\s*月", q)
        if m:
            return f"2026-{int(m.group(1)):02d}-15"
        return None

    for m in _EMBEDDED_ISO_RE.finditer(q):
        iso = _valid_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            return iso

    cn_ymd_spans: list[tuple[int, int]] = []
    for m in _EMBEDDED_CN_YMD_RE.finditer(q):
        cn_ymd_spans.append((m.start(), m.end()))
        iso = _valid_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso:
            return iso

    for m in _EMBEDDED_YM_RE.finditer(q):
        iso = _valid_iso_date(int(m.group(1)), int(m.group(2)), 15)
        if iso:
            return iso

    if default_year is not None:
        for m in _EMBEDDED_CN_MD_RE.finditer(q):
            if any(s <= m.start() and m.end() <= e for s, e in cn_ymd_spans):
                continue
            iso = _valid_iso_date(default_year, int(m.group(1)), int(m.group(2)))
            if iso:
                return iso

        for m in _MD_SHORT_DATE_RE.finditer(q):
            iso = _valid_iso_date(default_year, int(m.group(1)), int(m.group(2)))
            if iso:
                return iso

        for m in _EMBEDDED_CN_M_ONLY_RE.finditer(q):
            if any(s <= m.start() and m.end() <= e for s, e in cn_ymd_spans):
                continue
            iso = _valid_iso_date(default_year, int(m.group(1)), 15)
            if iso:
                return iso

    return None


def extract_embedded_dates(
    text: str,
    *,
    default_year: int | None = 2026,
) -> list[str]:
    """从事件文本中提取全部合法内嵌 ISO 日期候选（用于 ts='unknown' 事件日期补救）。"""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()

    for m in _EMBEDDED_ISO_RE.finditer(text):
        iso = _valid_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso and iso not in seen:
            seen.add(iso)
            found.append(iso)

    cn_ymd_spans: list[tuple[int, int]] = []
    for m in _EMBEDDED_CN_YMD_RE.finditer(text):
        cn_ymd_spans.append((m.start(), m.end()))
        iso = _valid_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if iso and iso not in seen:
            seen.add(iso)
            found.append(iso)

    if default_year is not None:
        for m in _EMBEDDED_CN_MD_RE.finditer(text):
            if any(s <= m.start() and m.end() <= e for s, e in cn_ymd_spans):
                continue
            iso = _valid_iso_date(default_year, int(m.group(1)), int(m.group(2)))
            if iso and iso not in seen:
                seen.add(iso)
                found.append(iso)

    return found


def date_distance_days(
    event: Event,
    qdate: str | None,
    *,
    default_year: int | None = 2026,
    parse_text_date: bool = True,
) -> int | None:
    """计算事件时间戳与问题日期之间的绝对天数差；ts='unknown' 时可尝试解析文本内嵌日期。"""
    if not qdate:
        return None
    try:
        d_q = datetime.strptime(qdate[:10], "%Y-%m-%d").date()
    except ValueError:
        return None

    ts = str(event.ts or "")[:10]
    if len(ts) == 10 and ts != "unknown":
        try:
            d_ev = datetime.strptime(ts, "%Y-%m-%d").date()
            return abs((d_ev - d_q).days)
        except ValueError:
            pass

    if not parse_text_date:
        return None

    embedded = extract_embedded_dates(event.search_text(), default_year=default_year)
    if not embedded:
        return None
    best: int | None = None
    for iso in embedded:
        try:
            d_ev = datetime.strptime(iso, "%Y-%m-%d").date()
        except ValueError:
            continue
        dist = abs((d_ev - d_q).days)
        if best is None or dist < best:
            best = dist
    return best


def extract_keywords(question: str, *, v201_compat: bool = False) -> list[str]:
    """提取查询关键词：默认分层窗口配额均衡保留实体词与 3~7 字短语；v201_compat=True 走旧逻辑。"""
    q = question or ""
    if v201_compat:
        kws: list[str] = []
        for pat in (r"「([^」]{2,30})」", r"【([^】]{2,30})】", r"『([^』]{2,30})』"):
            kws.extend(re.findall(pat, q))

        compact = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", q)
        n = len(compact)
        seen = set(kws)
        for window in (7, 6, 5, 4):
            for i in range(max(n - window + 1, 0)):
                gram = compact[i : i + window]
                if gram not in seen:
                    seen.add(gram)
                    kws.append(gram)
                if len(kws) >= 70:
                    break
            if len(kws) >= 70:
                break

        body = re.sub(r"[「」【】『』（）()，。？！、:：；;，,]", " ", q)
        for tok in body.split():
            if 2 <= len(tok) <= 16 and tok not in _STOPWORDS and tok not in seen:
                seen.add(tok)
                kws.append(tok)
        return _drop_digit_grams(kws)[:60]

    # v2.1 分层窗口配额：引号短语 -> 实体/版本词 -> 4-gram -> 3-gram -> 5~7-gram -> 分词
    result: list[str] = []
    seen: set[str] = set()

    def _push(items: Sequence[str]) -> None:
        for item in items:
            tok = item.strip()
            if tok and not tok.isdigit() and tok not in _STOPWORDS and tok not in seen:
                seen.add(tok)
                result.append(tok)

    # 层 1：引号短语
    quoted: list[str] = []
    for pat in _QUOTED_PATS_V21:
        quoted.extend(re.findall(pat, q))
    _push(quoted)

    # 层 2：复合版本号/标识符与英文/数字单位 token（如 v1.2、v2.0、Kafka、300ms、test_chen）
    entity_tokens: list[str] = []
    compound_spans: list[tuple[int, int]] = []
    for m in _COMPOUND_TOKEN_RE.finditer(q):
        tok = m.group(0)
        if len(tok) >= 2 and not tok.isdigit():
            entity_tokens.append(tok)
            compound_spans.append((m.start(), m.end()))
    for m in _ALNUM_TOKEN_RE.finditer(q):
        if any(cs <= m.start() and m.end() <= ce for cs, ce in compound_spans):
            continue
        tok = m.group(0)
        if len(tok) >= 2 and not tok.isdigit():
            entity_tokens.append(tok)
    _push(entity_tokens)

    # 层 3：按标点切分连续片段后分层抽取 4/3/5/6/7-gram，每层独立配额且均匀覆盖全句
    segments = _SEGMENT_RE.findall(q)
    buckets: dict[int, list[str]] = {4: [], 3: [], 5: [], 6: [], 7: []}
    bucket_seen: dict[int, set[str]] = {w: set() for w in buckets}

    for seg in segments:
        seg_len = len(seg)
        for w in (4, 3, 5, 6, 7):
            if seg_len < w:
                continue
            for i in range(seg_len - w + 1):
                gram = seg[i : i + w]
                if gram.isdigit():
                    continue
                if w == 3 and gram in _STOP_3GRAMS:
                    continue
                if gram not in bucket_seen[w]:
                    bucket_seen[w].add(gram)
                    buckets[w].append(gram)

    # 核心短窗口 4-gram 优先全量覆盖（100 字内连续零遗漏），3-gram 与 5~7-gram 均衡配额
    layer_quotas = (
        (4, 96),
        (3, 36),
        (5, 16),
        (6, 10),
        (7, 8),
    )
    for w, quota in layer_quotas:
        _push(_sample_evenly(buckets[w], quota))

    # 层 4：自然空白/标点分词
    body = re.sub(r"[「」【】『』（）()，。？！、:：；;，,?!\"'“”]", " ", q)
    natural_tokens = [tok for tok in body.split() if 2 <= len(tok) <= 16]
    _push(natural_tokens)

    return _drop_digit_grams(result)[:180]


def _extract_overlap_units(text: str) -> tuple[set[str], set[str]]:
    """提取用于切片与事件重合度计算的（实体/版本词集合, 非数字 2-gram 集合）。"""
    txt = (text or "").casefold()
    tokens: set[str] = set()
    for rx in (_COMPOUND_TOKEN_RE, _ALNUM_TOKEN_RE):
        for tok in rx.findall(txt):
            if len(tok) >= 2 and not tok.isdigit():
                tokens.add(tok)
    grams: set[str] = set()
    for seg in _SEGMENT_RE.findall(txt):
        for i in range(max(len(seg) - 1, 0)):
            g = seg[i : i + 2]
            if not g.isdigit():
                grams.add(g)
    return tokens, grams


def _overlap_ratio(
    src_tokens: set[str],
    src_grams: set[str],
    target_text_cf: str,
) -> float:
    """计算源特征集合在目标文本中的加权命中覆盖率（0.0 ~ 1.0）。"""
    if not target_text_cf or (not src_tokens and not src_grams):
        return 0.0
    total_w = 0.0
    hit_w = 0.0
    for tok in src_tokens:
        total_w += 3.0
        if _token_in_text_boundary(tok, target_text_cf):
            hit_w += 3.0
    for g in src_grams:
        total_w += 1.0
        if g in target_text_cf:
            hit_w += 1.0
    return hit_w / total_w if total_w > 0.0 else 0.0


class HybridRetriever:
    """多路倒数排名融合（RRF）检索器：FTS5 + sqlite-vec + 词面重排 + 第四路原文切片反查。"""

    def __init__(
        self,
        store: SQLiteGraphStore,
        *,
        embedding_client: EmbeddingPort | None = None,
        settings: JVSSettings | None = None,
        corpus_provider: CorpusChunkProvider | None = None,
        min_bigram: int | None = None,
        rrf_k: int = 60,
    ) -> None:
        self.store = store
        self.embedding_client = embedding_client
        self.settings = settings if settings is not None else JVSSettings()
        self.corpus_provider = corpus_provider
        self._min_bigram_override = min_bigram
        self.min_bigram = (
            min_bigram
            if min_bigram is not None
            else (6 if self.settings.v201_compat else self.settings.min_bigram)
        )
        self.rrf_k = rrf_k
        self._evid_doc_chunks_cache: dict[str, list[SourceChunk]] = {}

    # ------------------------------------------------------------------
    # 对旧版/自定义 GraphStorePort 实现的安全能力探测封装
    # ------------------------------------------------------------------

    def _store_has_fts(self) -> bool:
        fn = getattr(self.store, "has_fts", None)
        if callable(fn):
            return bool(fn())
        stats_fn = getattr(self.store, "stats", None)
        if callable(stats_fn):
            return bool(stats_fn().get("fts5_indexed"))
        return False

    def _store_has_vec(self) -> bool:
        fn = getattr(self.store, "has_vec", None)
        if callable(fn):
            return bool(fn())
        stats_fn = getattr(self.store, "stats", None)
        if callable(stats_fn):
            return bool(stats_fn().get("vec_indexed"))
        return False

    def _store_event_count(self) -> int:
        fn = getattr(self.store, "event_count", None)
        if callable(fn):
            return int(fn())
        stats_fn = getattr(self.store, "stats", None)
        if callable(stats_fn):
            return int(stats_fn().get("events", 0))
        return 0

    def _store_has_source_chunks(self) -> bool:
        fn = getattr(self.store, "has_source_chunks", None)
        return bool(fn()) if callable(fn) else False

    def _store_source_chunk_count(self) -> int:
        fn = getattr(self.store, "source_chunk_count", None)
        return int(fn()) if callable(fn) else 0

    def _store_has_chunk_fts(self) -> bool:
        fn = getattr(self.store, "has_chunk_fts", None)
        return bool(fn()) if callable(fn) else False

    def _store_search_fts(
        self,
        query: str,
        *,
        limit: int,
        max_terms: int,
        legacy_compat: bool,
    ) -> list[tuple[Event, float]]:
        fn = getattr(self.store, "search_fts", None)
        if not callable(fn):
            return []
        try:
            return list(
                fn(
                    query,
                    limit=limit,
                    max_terms=max_terms,
                    legacy_compat=legacy_compat,
                )
            )
        except TypeError:
            return list(fn(query, limit=limit))

    def _store_search_like_fallback(self, query: str, *, limit: int) -> list[Event]:
        fn = getattr(self.store, "search_like_fallback", None)
        if callable(fn):
            return list(fn(query, limit=limit))
        return []

    def _store_get_chunks_by_hashes(self, hashes: Sequence[str]) -> list[SourceChunk]:
        fn = getattr(self.store, "get_chunks_by_source_hashes", None)
        return list(fn(hashes)) if callable(fn) else []

    def _store_get_evid_docs_by_hashes(self, hashes: Sequence[str]) -> list[object]:
        fn = getattr(self.store, "get_evidence_docs_by_hashes", None)
        return list(fn(hashes)) if callable(fn) else []

    def _store_list_evid_docs(self, *, limit: int | None = None) -> list[object]:
        fn = getattr(self.store, "list_evidence_docs", None)
        return list(fn(limit=limit)) if callable(fn) else []

    def _store_get_events_by_hashes(self, hashes: Sequence[str]) -> list[Event]:
        fn = getattr(self.store, "get_events_by_source_hashes", None)
        if callable(fn):
            return list(fn(hashes))
        hash_set = set(hashes)
        return [ev for ev in self.store.list_events() if ev.source_hash in hash_set]

    def _lexical_rank(
        self,
        query: str,
        events: Sequence[Event],
        *,
        limit: int,
    ) -> list[tuple[Event, tuple[int, int, int, int]]]:
        """使用关键词命中 + 非数字字符 2-gram + 类型/日期邻近度重排候选事件。"""
        compat = self.settings.v201_compat
        default_year = 2026 if compat else self.settings.default_year
        kws = extract_keywords(query, v201_compat=compat)
        q_clean = query or ""
        qdate = extract_question_date(
            q_clean, default_year=default_year, legacy_compat=compat
        )
        grams = {
            q_clean[i : i + 2]
            for i in range(max(len(q_clean) - 1, 0))
            if q_clean[i] != " " and q_clean[i + 1] != " "
        }
        grams_list = _drop_digit_grams(sorted(grams))
        grams_cf = [g.casefold() for g in grams_list]
        q_grams_count = len(grams_list)
        short_mode = len(q_clean.strip()) <= 4
        relaxed_gate = (not compat) and self.settings.lexical_relaxed_gate
        effective_min_bigram = (
            6 if (compat and self._min_bigram_override is None) else self.min_bigram
        )
        # 预计算规范化关键词元信息，避免在候选循环内重复 casefold / isascii 判断
        prepared_kws: list[tuple[str, bool, int]] = []
        if not compat:
            for kw in kws:
                if not kw:
                    continue
                kw_cf = kw.casefold()
                is_ascii_tok = kw_cf.isascii()
                weight = 2 if (len(kw) >= 4 or is_ascii_tok) else 1
                prepared_kws.append((kw_cf, is_ascii_tok, weight))

        scored: list[tuple[tuple[int, int, int, int], Event]] = []
        for ev in events:
            txt = ev.search_text()
            if compat:
                kw_hits = sum(1 for kw in kws if kw and kw in txt)
                bg_hits = sum(1 for g in grams_list if g in txt)
            else:
                txt_cf = txt.casefold()
                kw_hits = 0
                for kw_cf, is_ascii_tok, weight in prepared_kws:
                    matched = (
                        _token_in_text_boundary(kw_cf, txt_cf)
                        if is_ascii_tok
                        else (kw_cf in txt_cf)
                    )
                    if matched:
                        # 实体/版本号与 4+ 字短语权重高于 3-gram，避免短词噪声淹没精确长词
                        kw_hits += weight
                bg_hits = sum(1 for g_cf in grams_cf if g_cf in txt_cf)

            gate_passed = (
                kw_hits > 0
                or bg_hits >= effective_min_bigram
                or (short_mode and bg_hits >= 1)
            )
            if not gate_passed and relaxed_gate and bg_hits >= 2 and q_grams_count > 0:
                # 独立可开关消融臂（DECISIONS-20261103 §三）：按覆盖率动态放宽短事件准入
                ev_clean_len = len(re.sub(r"\s+", "", txt))
                ev_est_grams = max(ev_clean_len - 1, 1)
                denom = max(min(q_grams_count, ev_est_grams), 1)
                dyn_threshold = max(
                    2, min(effective_min_bigram, math.ceil(denom * 0.25))
                )
                if bg_hits >= dyn_threshold or (bg_hits / denom) >= 0.22:
                    gate_passed = True

            if gate_passed:
                dist = date_distance_days(
                    ev,
                    qdate,
                    default_year=default_year,
                    parse_text_date=not compat,
                )
                pref = 1 if (ev.type or "") in _PREFERRED_TYPES else 0
                prox = -dist if dist is not None else -999999
                key = (kw_hits, 1 if dist is not None else 0, prox, bg_hits + pref)
                scored.append((key, ev))

        if not scored and q_clean.strip():
            # 最后兜底：放宽至 2 个非数字 2-gram 命中
            for ev in events:
                txt = ev.search_text()
                if compat:
                    bg_hits = sum(1 for g in grams_list if g in txt)
                else:
                    txt_cf = txt.casefold()
                    bg_hits = sum(1 for g_cf in grams_cf if g_cf in txt_cf)
                if bg_hits >= 2:
                    scored.append(((0, 0, 0, bg_hits), ev))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [(ev, key) for key, ev in scored[:limit]]

    # ------------------------------------------------------------------
    # 四级兼容原文切片回表与第四路 Chunk-to-Event 检索
    # ------------------------------------------------------------------

    def _chunks_from_evid_doc(
        self,
        doc_hash: str,
        content: str | None,
        path: str | None,
        max_chars: int,
    ) -> list[SourceChunk]:
        cache_key = f"{doc_hash}:{max_chars}"
        cached = self._evid_doc_chunks_cache.get(cache_key)
        if cached is not None:
            return cached
        if not content or not content.strip():
            self._evid_doc_chunks_cache[cache_key] = []
            return []
        chunks = chunk_source_text(
            content,
            source_hash=doc_hash,
            path=path,
            max_chunk_chars=max_chars,
        )
        self._evid_doc_chunks_cache[cache_key] = chunks
        return chunks

    def resolve_chunks_by_hashes(
        self,
        source_hashes: Sequence[str],
        *,
        max_chars: int | None = None,
    ) -> list[SourceChunk]:
        """四级兼容回表：source_chunks -> evid_docs 内存切分 -> ReadOnlyCorpusIndex -> []。"""
        unique_hashes = list(dict.fromkeys(h for h in source_hashes if h))
        if not unique_hashes:
            return []

        char_limit = max_chars if max_chars is not None else self.settings.chunk_max_chars
        by_hash: dict[str, list[SourceChunk]] = {}

        # 一级：优先查 source_chunks 表
        if self._store_has_source_chunks():
            for ch in self._store_get_chunks_by_hashes(unique_hashes):
                by_hash.setdefault(ch.source_hash, []).append(ch)

        # 二级：缺失项退化查 evid_docs 并在内存中按合批感知切分
        missing_after_l1 = [h for h in unique_hashes if h not in by_hash]
        if missing_after_l1:
            docs = self._store_get_evid_docs_by_hashes(missing_after_l1)
            for doc in docs:
                doc_hash = getattr(doc, "hash", "")
                chunks = self._chunks_from_evid_doc(
                    doc_hash,
                    getattr(doc, "content", None),
                    getattr(doc, "path", None),
                    char_limit,
                )
                if chunks:
                    by_hash[doc_hash] = chunks

        # 三级：仍缺失项退化查挂载的只读外部语料索引（绝不写盘、绝不改只读库）
        missing_after_l2 = [h for h in unique_hashes if h not in by_hash]
        if missing_after_l2 and self.corpus_provider is not None:
            for ch in self.corpus_provider.get_chunks_by_source_hashes(missing_after_l2):
                by_hash.setdefault(ch.source_hash, []).append(ch)

        # 四级：均无时按源哈希保序返回已有切片（全空则为 []，零异常）
        ordered: list[SourceChunk] = []
        for h in unique_hashes:
            ordered.extend(by_hash.get(h, ()))
        return ordered

    def _merge_with_corpus_chunks(
        self,
        query: str,
        db_hits: list[tuple[SourceChunk, float]],
        *,
        covered_hashes: set[str],
        limit: int,
    ) -> list[tuple[SourceChunk, float]]:
        """混合存储（DB 切片 + 外部只读语料）场景下公平重排合并，防止新切片短路旧语料。"""
        if self.corpus_provider is None:
            return db_hits
        corpus_hits = self.corpus_provider.search_chunks(query, limit=limit)
        if not corpus_hits:
            return db_hits
        if not covered_hashes and self._store_has_source_chunks():
            c_hashes = list(
                dict.fromkeys(ch.source_hash for ch, _ in corpus_hits if ch.source_hash)
            )
            covered_hashes = {
                ch.source_hash for ch in self._store_get_chunks_by_hashes(c_hashes)
            }
        extra_corpus = [
            ch for ch, _ in corpus_hits if ch.source_hash not in covered_hashes
        ]
        if not extra_corpus:
            return db_hits
        if not db_hits:
            return [
                (ch, sc)
                for ch, sc in corpus_hits
                if ch.source_hash not in covered_hashes
            ][:limit]
        # 同量纲重排合并少量候选（最多约 2*limit 条切片），消除 BM25 与平滑 IDF 量纲差异
        combined: list[SourceChunk] = []
        seen_cids: set[str] = set()
        for ch, _ in db_hits:
            if ch.chunk_id not in seen_cids:
                seen_cids.add(ch.chunk_id)
                combined.append(ch)
        for ch in extra_corpus:
            if ch.chunk_id not in seen_cids:
                seen_cids.add(ch.chunk_id)
                combined.append(ch)
        return score_chunks_in_memory(query, combined, limit=limit)

    def _search_chunks(
        self,
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[SourceChunk, float]]:
        """四级兼容切片检索：chunks_fts -> evid_docs 内存检索 -> corpus_provider -> []。"""
        if not query.strip() or limit <= 0:
            return []

        # 一级：优先走 SQLite source_chunks / chunks_fts（适合 10k 规模低延迟）
        chunk_count = self._store_source_chunk_count()
        if chunk_count > 0:
            db_hits: list[tuple[SourceChunk, float]] = []
            if self._store_has_chunk_fts():
                db_hits = self.store.search_chunks_fts(
                    query,
                    limit=limit,
                    max_terms=self.settings.fts_max_terms,
                )
            # 小规模切片库且 FTS 无命中（如 2 字短查询）时内存打分兜底
            if not db_hits and chunk_count <= self.settings.lexical_full_scan_limit:
                list_chunks_fn = getattr(self.store, "list_source_chunks", None)
                if callable(list_chunks_fn):
                    all_chunks = list_chunks_fn()
                    db_hits = score_chunks_in_memory(query, all_chunks, limit=limit)
            if self.corpus_provider is not None:
                return self._merge_with_corpus_chunks(
                    query, db_hits, covered_hashes=set(), limit=limit
                )
            return db_hits

        # 二级：无 source_chunks 时尝试既有 evid_docs 表内存切分检索（仅受限小规模）
        evid_docs = self._store_list_evid_docs(
            limit=self.settings.lexical_full_scan_limit + 1
        )
        if evid_docs and len(evid_docs) <= self.settings.lexical_full_scan_limit:
            doc_chunks: list[SourceChunk] = []
            covered: set[str] = set()
            for doc in evid_docs:
                doc_hash = getattr(doc, "hash", "")
                if doc_hash:
                    covered.add(doc_hash)
                doc_chunks.extend(
                    self._chunks_from_evid_doc(
                        doc_hash,
                        getattr(doc, "content", None),
                        getattr(doc, "path", None),
                        self.settings.chunk_max_chars,
                    )
                )
            doc_hits = (
                score_chunks_in_memory(query, doc_chunks, limit=limit)
                if doc_chunks
                else []
            )
            if self.corpus_provider is not None:
                return self._merge_with_corpus_chunks(
                    query, doc_hits, covered_hashes=covered, limit=limit
                )
            return doc_hits

        # 三级：退化查只读内存外部语料提供者
        if self.corpus_provider is not None:
            return self.corpus_provider.search_chunks(query, limit=limit)

        # 四级：静默返回空列表
        return []

    def _chunk_to_event_rank(
        self,
        query: str,
        *,
        limit: int,
    ) -> list[tuple[Event, float]]:
        """第四路 Chunk-to-Event 检索：切片命中后按 source_hash 反查事件并执行合批二次精排。"""
        chunk_hits = self._search_chunks(query, limit=max(limit, 16))
        if not chunk_hits:
            return []

        hashes = list(dict.fromkeys(ch.source_hash for ch, _ in chunk_hits if ch.source_hash))
        if not hashes:
            return []

        linked_events = self._store_get_events_by_hashes(hashes)
        if not linked_events:
            return []

        events_by_hash: dict[str, list[Event]] = {}
        ev_dates_by_hash: dict[str, set[str]] = {}
        for ev in linked_events:
            if ev.source_hash:
                events_by_hash.setdefault(ev.source_hash, []).append(ev)
                ets = (ev.ts or "unknown")[:10]
                if len(ets) == 10 and ets != "unknown":
                    ev_dates_by_hash.setdefault(ev.source_hash, set()).add(ets)

        chunk_dates_by_hash: dict[str, set[str]] = {}
        for ch, _ in chunk_hits:
            cts = (ch.ts or "unknown")[:10]
            if ch.source_hash and len(cts) == 10 and cts != "unknown":
                chunk_dates_by_hash.setdefault(ch.source_hash, set()).add(cts)

        q_tokens, q_grams = _extract_overlap_units(query)
        ev_best_score: dict[str, float] = {}
        ev_map: dict[str, Event] = {}

        for ch, raw_chunk_score in chunk_hits:
            evs = events_by_hash.get(ch.source_hash)
            if not evs:
                continue
            raw_sc = max(float(raw_chunk_score), 1e-6)
            chunk_cf = ch.content.casefold()
            ch_ts = (ch.ts or "unknown")[:10]
            has_ch_ts = len(ch_ts) == 10 and ch_ts != "unknown"
            # 仅在多日期合批（同 source_hash 存在多日事件/切片且存在同日候选）时强罚跨日事件，
            # 避免单场景文档内“发言日 != 日程日”被误砍 85% 分数
            ev_dates = ev_dates_by_hash.get(ch.source_hash, set())
            ch_dates = chunk_dates_by_hash.get(ch.source_hash, set())
            is_multi_date_batch = len(evs) > 1 and (
                len(ch_dates) > 1 or (has_ch_ts and ch_ts in ev_dates and len(ev_dates) > 1)
            )

            # 对同 source_hash 下所有事件按切片内容重合度 + 查询重合度 + 日期对齐二次精排
            local_scored: list[tuple[float, float, float, Event]] = []
            max_q_ov = 0.0
            for ev in evs:
                ev_text = ev.search_text()
                ev_cf = ev_text.casefold()
                ev_tokens, ev_grams = _extract_overlap_units(ev_text)

                ev_ts = (ev.ts or "unknown")[:10]
                has_ev_ts = len(ev_ts) == 10 and ev_ts != "unknown"
                if has_ch_ts and has_ev_ts:
                    if ch_ts == ev_ts:
                        date_factor = 1.35
                    elif is_multi_date_batch:
                        date_factor = 0.15
                    else:
                        date_factor = 0.95
                else:
                    date_factor = 0.85

                chunk_ev_ov = _overlap_ratio(ev_tokens, ev_grams, chunk_cf)
                query_ev_ov = _overlap_ratio(q_tokens, q_grams, ev_cf)
                if query_ev_ov > max_q_ov:
                    max_q_ov = query_ev_ov

                if len(evs) == 1:
                    proj = raw_sc * date_factor * (
                        0.60 + 0.25 * chunk_ev_ov + 0.15 * query_ev_ov
                    )
                else:
                    proj = raw_sc * date_factor * (
                        0.10 + 0.35 * chunk_ev_ov + 0.55 * query_ev_ov
                    )
                local_scored.append((proj, query_ev_ov, chunk_ev_ov, ev))

            local_scored.sort(key=lambda item: (item[0], item[3].id), reverse=True)
            # 同切片无关事件剪枝：防止同一文档内多个无关议题串台污染第四路 RRF
            selected_local: list[tuple[float, Event]] = []
            if len(evs) == 1:
                selected_local = [(local_scored[0][0], local_scored[0][3])]
            elif max_q_ov > 0.0:
                best_proj = local_scored[0][0]
                for proj_score, q_ov, _, ev in local_scored:
                    if q_ov > 0.0 and proj_score >= 0.45 * best_proj:
                        selected_local.append((proj_score, ev))
                    if len(selected_local) >= 2:
                        break
            else:
                # 有损压缩救回路径：同切片事件摘要均未命中查询词时，仅投影与切片最贴合的 Top-1
                best_proj, _, best_c_ov, best_ev = local_scored[0]
                if best_c_ov > 0.05:
                    selected_local = [(best_proj, best_ev)]

            for proj_score, ev in selected_local:
                ev_map[ev.id] = ev
                prev = ev_best_score.get(ev.id)
                if prev is None:
                    ev_best_score[ev.id] = proj_score
                elif proj_score > prev:
                    ev_best_score[ev.id] = proj_score + 0.05 * prev
                else:
                    ev_best_score[ev.id] = prev + 0.05 * proj_score

        ranked = sorted(
            ((ev_map[eid], sc) for eid, sc in ev_best_score.items()),
            key=lambda item: (item[1], item[0].id),
            reverse=True,
        )
        return ranked[:limit]

    def retrieve_chunks_for_events(
        self,
        query: str,
        events: Sequence[Event],
        *,
        top_k: int | None = None,
        max_chars: int | None = None,
    ) -> list[SourceChunk]:
        """按锚点事件回表原文切片，并结合 Query 与锚点实体/日期对齐二次精排去噪。"""
        if (
            self.settings.v201_compat
            or not self.settings.enable_chunk_injection
            or not events
        ):
            return []

        k_limit = self.settings.chunk_top_k if top_k is None else int(top_k)
        char_limit = self.settings.chunk_max_chars if max_chars is None else int(max_chars)
        if k_limit <= 0:
            return []

        ordered_hashes: list[str] = []
        events_by_hash: dict[str, list[tuple[int, Event]]] = {}
        for rank_idx, ev in enumerate(events):
            if not ev.source_hash:
                continue
            if ev.source_hash not in events_by_hash:
                ordered_hashes.append(ev.source_hash)
                events_by_hash[ev.source_hash] = []
            events_by_hash[ev.source_hash].append((rank_idx, ev))

        if not ordered_hashes:
            return []

        candidates = self.resolve_chunks_by_hashes(ordered_hashes, max_chars=char_limit)
        if not candidates:
            return []

        # 统计每个 source_hash 是否为多日期合批文档，避免误伤单场景“发言日 != 日程日”切片
        distinct_ts_by_hash: dict[str, set[str]] = {}
        for ch in candidates:
            cts = (ch.ts or "unknown")[:10]
            if len(cts) == 10 and cts != "unknown":
                distinct_ts_by_hash.setdefault(ch.source_hash, set()).add(cts)

        # 结合 Query 相关性 + 锚点实体重合度 + 场景日期对齐综合精排
        query_scores = {
            ch.chunk_id: sc
            for ch, sc in score_chunks_in_memory(query, candidates, limit=len(candidates))
        }

        scored: list[tuple[float, int, SourceChunk]] = []
        seen_ids: set[str] = set()
        for ch in candidates:
            if ch.chunk_id in seen_ids:
                continue
            seen_ids.add(ch.chunk_id)

            q_sc = query_scores.get(ch.chunk_id, 0.0)
            ch_cf = ch.content.casefold()
            ch_ts = (ch.ts or "unknown")[:10]
            has_ch_ts = len(ch_ts) == 10 and ch_ts != "unknown"
            is_multi_date = len(distinct_ts_by_hash.get(ch.source_hash, ())) > 1

            best_anchor_bonus = 0.0
            for rank_idx, ev in events_by_hash.get(ch.source_hash, ()):
                ev_tokens, ev_grams = _extract_overlap_units(ev.search_text())
                ov = _overlap_ratio(ev_tokens, ev_grams, ch_cf)
                ev_ts = (ev.ts or "unknown")[:10]
                has_ev_ts = len(ev_ts) == 10 and ev_ts != "unknown"
                if has_ch_ts and has_ev_ts:
                    if ch_ts == ev_ts:
                        date_bonus = 2.0
                    elif is_multi_date:
                        date_bonus = -1.5
                    else:
                        date_bonus = 0.4
                else:
                    date_bonus = 0.2
                rank_weight = 1.0 / (1.0 + 0.25 * rank_idx)
                anchor_sc = rank_weight * (3.0 * ov + date_bonus)
                if anchor_sc > best_anchor_bonus:
                    best_anchor_bonus = anchor_sc

            total_sc = q_sc + best_anchor_bonus
            scored.append((total_sc, -ch.chunk_index, ch))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        # 剔除与查询、锚点及日期均零相关的合批噪音切片（全为 0 时仅保留 Top-1 兜底）
        positive = [item for item in scored if item[0] > 0.0]
        selected = (positive if positive else scored[:1])[:k_limit]
        results: list[SourceChunk] = []
        for total_sc, _, ch in selected:
            content = ch.content.strip()
            if len(content) > char_limit:
                content = content[: max(char_limit - 3, 1)].rstrip() + "..."
            results.append(
                ch.model_copy(
                    update={"content": content, "score": round(float(total_sc), 6)}
                )
            )
        return results

    def retrieve(self, query: str, k: int = 5) -> list[RetrievalHit]:
        """执行多路 RRF 混合检索：FTS5 + sqlite-vec + 词面重排 + 第四路 Chunk-to-Event。"""
        if k <= 0 or not query.strip():
            return []

        compat = self.settings.v201_compat
        default_year = 2026 if compat else self.settings.default_year

        has_fts = self._store_has_fts()
        total_events = self._store_event_count()
        use_candidate_pool = (
            (not compat)
            and has_fts
            and total_events > self.settings.lexical_full_scan_limit
        )
        pool_limit = max(k * 8, 40) if use_candidate_pool else max(k * 5, 25)

        fts_hits = self._store_search_fts(
            query,
            limit=pool_limit,
            max_terms=24 if compat else self.settings.fts_max_terms,
            legacy_compat=compat,
        )

        vec_hits: list[tuple[Event, float]] = []
        if self.embedding_client is not None and self._store_has_vec():
            vectors = self.embedding_client.embed([query])
            if vectors:
                vec_hits = self.store.search_vector(vectors[0], limit=pool_limit)

        chunk_event_hits: list[tuple[Event, float]] = []
        if (not compat) and self.settings.enable_chunk_retrieval:
            chunk_pool_limit = (
                min(pool_limit, max(k * 3, 15))
                if use_candidate_pool
                else min(pool_limit, max(k * 6, 30))
            )
            chunk_event_hits = self._chunk_to_event_rank(query, limit=chunk_pool_limit)

        if use_candidate_pool:
            # 10k 规模限流优化：仅在 FTS + Vec + Chunk 并集候选池内重排，彻底消除 O(N) 全表扫描
            pool_map: dict[str, Event] = {}
            for ev, _ in fts_hits:
                pool_map[ev.id] = ev
            for ev, _ in vec_hits:
                pool_map[ev.id] = ev
            for ev, _ in chunk_event_hits:
                pool_map[ev.id] = ev
            candidate_events = list(pool_map.values())
            if not candidate_events:
                candidate_events = self._store_search_like_fallback(query, limit=pool_limit)
            lex_hits = self._lexical_rank(query, candidate_events, limit=pool_limit)
        else:
            all_events = self.store.list_events()
            lex_hits = self._lexical_rank(query, all_events, limit=pool_limit)

        qdate = extract_question_date(
            query, default_year=default_year, legacy_compat=compat
        )
        events_by_id: dict[str, Event] = {}
        fts_rank_map: dict[str, int] = {}
        vec_rank_map: dict[str, int] = {}
        lex_rank_map: dict[str, int] = {}
        chunk_rank_map: dict[str, int] = {}
        scores: dict[str, float] = {}

        for rank, (ev, _) in enumerate(fts_hits, start=1):
            events_by_id[ev.id] = ev
            fts_rank_map[ev.id] = rank
            scores[ev.id] = scores.get(ev.id, 0.0) + 1.2 / (self.rrf_k + rank)

        for rank, (ev, _) in enumerate(vec_hits, start=1):
            events_by_id[ev.id] = ev
            vec_rank_map[ev.id] = rank
            scores[ev.id] = scores.get(ev.id, 0.0) + 1.1 / (self.rrf_k + rank)

        for rank, (ev, _) in enumerate(lex_hits, start=1):
            events_by_id[ev.id] = ev
            lex_rank_map[ev.id] = rank
            scores[ev.id] = scores.get(ev.id, 0.0) + 1.0 / (self.rrf_k + rank)

        for rank, (ev, _) in enumerate(chunk_event_hits, start=1):
            events_by_id[ev.id] = ev
            chunk_rank_map[ev.id] = rank
            scores[ev.id] = scores.get(ev.id, 0.0) + 0.75 / (self.rrf_k + rank)

        # 时间邻近度与因果关键事件类型微加权
        for eid, ev in events_by_id.items():
            if qdate is not None:
                dist = date_distance_days(
                    ev,
                    qdate,
                    default_year=default_year,
                    parse_text_date=not compat,
                )
                if dist is not None:
                    scores[eid] += 0.005 / (1.0 + dist)
            if (ev.type or "") in _PREFERRED_TYPES:
                scores[eid] += 0.001

        ranked_ids = sorted(scores, key=lambda eid: scores[eid], reverse=True)[:k]
        results: list[RetrievalHit] = []
        for eid in ranked_ids:
            ev = events_by_id[eid]
            results.append(
                RetrievalHit(
                    event=ev,
                    score=round(scores[eid], 6),
                    fts_rank=fts_rank_map.get(eid),
                    vec_rank=vec_rank_map.get(eid),
                    lexical_rank=lex_rank_map.get(eid),
                    chunk_rank=chunk_rank_map.get(eid),
                    date_distance_days=date_distance_days(
                        ev,
                        qdate,
                        default_year=default_year,
                        parse_text_date=not compat,
                    ),
                )
            )
        return results

    def temporal_neighbors(
        self,
        anchor: Event,
        *,
        days: int = 12,
        limit: int = 5,
    ) -> list[tuple[int, Event]]:
        """在相同 corpus/source_hash 范围内查找锚点事件 ±days 天内的时间邻近事件（大库走索引）。"""
        ts = str(anchor.ts or "")[:10]
        try:
            base = datetime.strptime(ts, "%Y-%m-%d").date()
        except ValueError:
            return []

        anchor_scope = anchor.corpus or anchor.source_hash
        if not anchor_scope:
            return []

        scope_fn = getattr(self.store, "get_events_by_scope", None)
        pool = (
            list(scope_fn(anchor_scope))
            if callable(scope_fn)
            else self.store.list_events()
        )

        candidates: list[tuple[int, int, Event]] = []
        for ev in pool:
            if ev.id == anchor.id:
                continue
            ev_scope = ev.corpus or ev.source_hash
            if not ev_scope or ev_scope != anchor_scope:
                continue
            try:
                ev_date = datetime.strptime(str(ev.ts or "")[:10], "%Y-%m-%d").date()
            except ValueError:
                continue
            delta = (ev_date - base).days
            if abs(delta) <= days:
                candidates.append((abs(delta), delta, ev))

        candidates.sort(key=lambda item: (item[0], item[1], item[2].id))
        return [(delta, ev) for _, delta, ev in candidates[:limit]]
