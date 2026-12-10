"""只读内存外部语料切片索引与通用词面打分（绝不写盘、绝不修改只读数据库）。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jvs.domain.models import SourceChunk
from jvs.domain.rules import chunk_source_text

_QUOTED_PATTERNS = (
    r"「([^」]{2,30})」",
    r"【([^】]{2,30})】",
    r"『([^』]{2,30})』",
    r"“([^”]{2,30})”",
    r'"([^"]{2,30})"',
)
_COMPOUND_TOKEN_RE = re.compile(r"[0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)+")
_ALNUM_TOKEN_RE = re.compile(r"[A-Za-z][0-9A-Za-z_-]{1,24}|[0-9]+[A-Za-z]{1,8}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ISO_OR_MD_DATE_RE = re.compile(
    r"(?:(19\d{2}|20\d{2})-(\d{1,2})-(\d{1,2}))|(?:(\d{1,2})\s*月\s*(\d{1,2})\s*[日号])"
)

_STOP_3GRAMS = frozenset(("为什么", "怎么样", "是什么", "有没有", "能不能"))
_STOP_2GRAMS = frozenset(
    (
        "什么",
        "怎么",
        "为什",
        "哪个",
        "哪种",
        "哪些",
        "哪天",
        "多少",
        "是谁",
        "的是",
        "了吗",
        "的吗",
        "是否",
        "请问",
        "如何",
        "何时",
        "哪里",
        "后来",
        "最终",
        "实际",
        "正确",
        "最初",
        "之前",
        "现在",
        "当前",
    )
)


def _token_in_text_boundary(token_cf: str, text_cf: str) -> bool:
    """对 ASCII 标识符与版本号执行边界匹配（防 v1 误中 v1.2 / v20，放行句末 `.`）。"""
    if not token_cf or not text_cf or token_cf not in text_cf:
        return False
    prefix = (
        r"(?<![a-z0-9_])(?<![a-z0-9]\.)"
        if (token_cf[0].isascii() and token_cf[0].isalnum())
        else ""
    )
    suffix = (
        r"(?![a-z0-9_])(?!\.[a-z0-9])"
        if (token_cf[-1].isascii() and token_cf[-1].isalnum())
        else ""
    )
    return re.search(f"{prefix}{re.escape(token_cf)}{suffix}", text_cf) is not None


def _extract_query_features(query: str) -> dict[str, list[str]]:
    """提取通用多粒度查询特征：引号短语、实体/版本 token、4-gram、3-gram、非停用 2-gram。"""
    q = query or ""
    phrases: list[str] = []
    seen_p: set[str] = set()
    for pat in _QUOTED_PATTERNS:
        for m in re.findall(pat, q):
            cleaned = m.strip().casefold()
            if len(cleaned) >= 2 and cleaned not in seen_p:
                seen_p.add(cleaned)
                phrases.append(cleaned)

    tokens: list[str] = []
    seen_t: set[str] = set()
    for rx in (_COMPOUND_TOKEN_RE, _ALNUM_TOKEN_RE):
        for tok in rx.findall(q):
            cf = tok.strip().casefold()
            if len(cf) >= 2 and not cf.isdigit() and cf not in seen_t:
                seen_t.add(cf)
                tokens.append(cf)

    grams4: list[str] = []
    grams3: list[str] = []
    grams2: list[str] = []
    seen4: set[str] = set()
    seen3: set[str] = set()
    seen2: set[str] = set()

    for run in _CJK_RUN_RE.findall(q):
        n = len(run)
        for i in range(max(n - 3, 0)):
            g4 = run[i : i + 4]
            if g4 not in seen4:
                seen4.add(g4)
                grams4.append(g4)
        for i in range(max(n - 2, 0)):
            g3 = run[i : i + 3]
            if g3 not in seen3 and g3 not in _STOP_3GRAMS:
                seen3.add(g3)
                grams3.append(g3)
        for i in range(max(n - 1, 0)):
            g2 = run[i : i + 2]
            if g2 not in seen2 and g2 not in _STOP_2GRAMS:
                seen2.add(g2)
                grams2.append(g2)

    return {
        "phrases": phrases,
        "tokens": tokens,
        "grams4": grams4,
        "grams3": grams3,
        "grams2": grams2,
    }


def _extract_query_month_days(query: str) -> set[tuple[int, int]]:
    """提取问句中的 (月, 日) 集合用于切片日期对齐微加成。"""
    mds: set[tuple[int, int]] = set()
    for m in _ISO_OR_MD_DATE_RE.finditer(query or ""):
        if m.group(2) and m.group(3):
            mo, dy = int(m.group(2)), int(m.group(3))
        else:
            mo, dy = int(m.group(4)), int(m.group(5))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            mds.add((mo, dy))
    return mds


def score_chunks_in_memory(
    query: str,
    chunks: Sequence[SourceChunk],
    *,
    limit: int = 20,
) -> list[tuple[SourceChunk, float]]:
    """基于平滑 IDF 的通用多粒度内存切片检索打分（无任何领域硬编码词表）。"""
    if not query.strip() or not chunks or limit <= 0:
        return []

    feats = _extract_query_features(query)
    phrases = feats["phrases"]
    tokens = feats["tokens"]
    grams4 = feats["grams4"]
    grams3 = feats["grams3"]
    grams2 = feats["grams2"]
    q_mds = _extract_query_month_days(query)

    if not (phrases or tokens or grams4 or grams3 or grams2):
        # 极短纯 ASCII / 单字符兜底
        q_cf = query.strip().casefold()
        hits = [
            (ch.model_copy(update={"score": 1.0}), 1.0)
            for ch in chunks
            if q_cf in ch.content.casefold()
        ]
        return hits[:limit]

    n_docs = len(chunks)
    texts_cf = [ch.content.casefold() for ch in chunks]

    # 计算各项特征的文档频次（按内容去重，避免同一内容同时在单文件与合批中失真 IDF）
    unique_texts: list[str] = list(dict.fromkeys(texts_cf))
    n_unique = max(len(unique_texts), 1)

    def _idf(term: str, *, boundary: bool = False) -> float:
        if boundary:
            df = sum(1 for t in unique_texts if _token_in_text_boundary(term, t))
        else:
            df = sum(1 for t in unique_texts if term in t)
        return math.log((n_unique + 1.0) / (df + 1.0)) + 1.0

    phrase_w = [(p, 5.0 * _idf(p)) for p in phrases]
    token_w = [
        (
            t,
            (3.5 if (len(t) >= 4 or any(c in t for c in "._-")) else 1.5)
            * _idf(t, boundary=True),
        )
        for t in tokens
    ]
    g4_w = [(g, 2.2 * _idf(g)) for g in grams4]
    g3_w = [(g, 1.1 * _idf(g)) for g in grams3]
    g2_w = [(g, 0.45 * _idf(g)) for g in grams2]

    strong_scored: list[tuple[float, int, SourceChunk]] = []
    fallback_scored: list[tuple[float, int, SourceChunk]] = []
    short_query = len(re.sub(r"\s+", "", query)) <= 4

    for idx, (ch, txt_cf) in enumerate(zip(chunks, texts_cf, strict=True)):
        score = 0.0
        strong_hits = 0
        g2_hits = 0

        for p, w in phrase_w:
            if p in txt_cf:
                score += w
                strong_hits += 1
        for t, w in token_w:
            if _token_in_text_boundary(t, txt_cf):
                score += w
                strong_hits += 1
        for g, w in g4_w:
            if g in txt_cf:
                score += w
                strong_hits += 1
        for g, w in g3_w:
            if g in txt_cf:
                score += w
                strong_hits += 1
        for g, w in g2_w:
            if g in txt_cf:
                score += w
                g2_hits += 1

        if score <= 0.0:
            continue

        # 切片场景日期对齐微加成
        if q_mds and ch.ts and len(ch.ts) >= 10:
            try:
                c_mo = int(ch.ts[5:7])
                c_dy = int(ch.ts[8:10])
                if (c_mo, c_dy) in q_mds:
                    score += 1.5
            except ValueError:
                pass

        # 轻度长度归一化，避免极长切片仅凭长度白占优势
        norm_score = score / (1.0 + 0.0005 * max(len(txt_cf) - 200, 0))
        if strong_hits > 0 or g2_hits >= 2 or (short_query and g2_hits >= 1):
            strong_scored.append((norm_score, -idx, ch))
        elif g2_hits >= 1 and n_docs > 0:
            fallback_scored.append((norm_score, -idx, ch))

    chosen = strong_scored if strong_scored else fallback_scored
    chosen.sort(key=lambda item: (item[0], item[1]), reverse=True)

    # 返回时按唯一内容上限计数，允许同一内容对应的单文件/合批切片均被保留供上层按 DB 真实 hash 过滤
    results: list[tuple[SourceChunk, float]] = []
    seen_chunk_ids: set[str] = set()
    unique_contents: set[str] = set()
    for sc, _, ch in chosen:
        if ch.chunk_id in seen_chunk_ids:
            continue
        content_sig = ch.content.strip()
        if content_sig not in unique_contents and len(unique_contents) >= limit:
            break
        seen_chunk_ids.add(ch.chunk_id)
        unique_contents.add(content_sig)
        rounded = round(float(sc), 6)
        results.append((ch.model_copy(update={"score": rounded}), rounded))
    return results


class ReadOnlyCorpusIndex:
    """只读内存外部语料切片索引（支持单文件 SHA-256 与合批哈希映射，绝不写盘）。"""

    def __init__(
        self,
        chunks_by_hash: Mapping[str, Sequence[SourceChunk]] | None = None,
        *,
        max_chunk_chars: int = 420,
    ) -> None:
        self.max_chunk_chars = max(80, int(max_chunk_chars))
        self._chunks_by_hash: dict[str, list[SourceChunk]] = {}
        if chunks_by_hash:
            for h, items in chunks_by_hash.items():
                self._chunks_by_hash[str(h)] = list(items)

    @property
    def hash_count(self) -> int:
        return len(self._chunks_by_hash)

    @property
    def chunk_count(self) -> int:
        return sum(len(v) for v in self._chunks_by_hash.values())

    def add_document(
        self,
        text: str,
        *,
        source_hash: str | None = None,
        corpus: str | None = None,
        path: str | None = None,
    ) -> str:
        """在内存中切分并登记单篇文档，返回其 source_hash。"""
        digest = source_hash or hashlib.sha256(text.encode("utf-8")).hexdigest()
        chunks = chunk_source_text(
            text,
            source_hash=digest,
            corpus=corpus,
            path=path,
            max_chunk_chars=self.max_chunk_chars,
        )
        if chunks:
            self._chunks_by_hash[digest] = chunks
        return digest

    def add_batch(
        self,
        file_paths: Sequence[Path],
        *,
        source_hash: str | None = None,
        separator: str = "\n\n",
        corpus: str | None = None,
        base_dir: Path | None = None,
    ) -> str | None:
        """按排序文件名以原始字节拼接规则计算合批 SHA-256 并在内存中切分登记。"""
        ordered = sorted((Path(p) for p in file_paths), key=lambda p: p.name)
        raw_parts: list[bytes] = []
        rel_names: list[str] = []
        for p in ordered:
            if not p.is_file():
                continue
            raw_parts.append(p.read_bytes())
            if base_dir is not None:
                try:
                    rel_names.append(p.resolve().relative_to(base_dir.resolve()).as_posix())
                except ValueError:
                    rel_names.append(p.name)
            else:
                rel_names.append(p.name)
        if not raw_parts:
            return None

        sep_bytes = separator.encode("utf-8")
        joined_bytes = sep_bytes.join(raw_parts)
        computed_sha = hashlib.sha256(joined_bytes).hexdigest()
        joined_text = joined_bytes.decode("utf-8", errors="replace")
        rel_label = "+".join(rel_names)

        target_hashes = [computed_sha]
        if source_hash and source_hash not in target_hashes:
            target_hashes.insert(0, source_hash)

        for digest in target_hashes:
            chunks = chunk_source_text(
                joined_text,
                source_hash=digest,
                corpus=corpus,
                path=rel_label,
                max_chunk_chars=self.max_chunk_chars,
            )
            if chunks:
                self._chunks_by_hash[digest] = chunks
        return target_hashes[0]

    @classmethod
    def from_directory(
        cls,
        corpus_dir: Path,
        *,
        manifest_path: Path | None = None,
        batch_specs: Sequence[Mapping[str, Any]] | None = None,
        corpus_name: str | None = None,
        max_chunk_chars: int = 420,
        extensions: Sequence[str] = (".md", ".txt"),
    ) -> ReadOnlyCorpusIndex:
        """从只读语料目录加载全部 .md/.txt 及可选合批哈希映射，全程纯内存零写盘。"""
        root = Path(corpus_dir)
        if not root.is_dir():
            raise FileNotFoundError(f"语料目录不存在: {root}")

        index = cls(max_chunk_chars=max_chunk_chars)
        ext_set = {e.lower() for e in extensions}
        tag = corpus_name or root.name

        files_by_name: dict[str, Path] = {}
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            if path.suffix.lower() not in ext_set:
                continue
            raw_bytes = path.read_bytes()
            digest = hashlib.sha256(raw_bytes).hexdigest()
            rel_posix = path.relative_to(root).as_posix()
            text = raw_bytes.decode("utf-8", errors="replace")
            index.add_document(text, source_hash=digest, corpus=tag, path=rel_posix)
            files_by_name[path.name] = path

        # 收集可选 manifest.json 中的合批映射（兼容目录内与父目录及两类键名）
        specs: list[Mapping[str, Any]] = []
        resolved_manifest = manifest_path
        if resolved_manifest is None:
            for candidate_manifest in (root / "manifest.json", root.parent / "manifest.json"):
                if candidate_manifest.is_file():
                    resolved_manifest = candidate_manifest
                    break

        manifest_base = root.parent
        if resolved_manifest is not None and resolved_manifest.is_file():
            manifest_base = resolved_manifest.parent
            try:
                manifest_data = json.loads(resolved_manifest.read_text(encoding="utf-8"))
                if isinstance(manifest_data, dict):
                    raw_batches = (
                        manifest_data.get("batch_source_hashes")
                        or manifest_data.get("batch_hashes")
                        or []
                    )
                    if isinstance(raw_batches, list):
                        specs.extend(b for b in raw_batches if isinstance(b, Mapping))
            except (OSError, ValueError):
                pass

        if batch_specs:
            specs.extend(batch_specs)

        for spec in specs:
            raw_files = spec.get("files") or []
            if not isinstance(raw_files, Sequence) or isinstance(raw_files, (str, bytes)):
                continue
            resolved_paths: list[Path] = []
            for item in raw_files:
                rel_item = str(item)
                cand1 = manifest_base / rel_item
                cand2 = root / rel_item
                if cand1.is_file():
                    resolved_paths.append(cand1)
                elif cand2.is_file():
                    resolved_paths.append(cand2)
                elif Path(rel_item).name in files_by_name:
                    resolved_paths.append(files_by_name[Path(rel_item).name])
            if not resolved_paths:
                continue
            sep = str(spec.get("separator") or "\n\n")
            if sep == "\\n\\n":
                sep = "\n\n"
            expected_sha = str(spec.get("sha256") or "").strip() or None
            index.add_batch(
                resolved_paths,
                source_hash=expected_sha,
                separator=sep,
                corpus=tag,
                base_dir=manifest_base,
            )

        return index

    def get_chunks_by_source_hashes(
        self,
        source_hashes: Sequence[str],
    ) -> list[SourceChunk]:
        """按 source_hash 列表回表获取原文切片（保序、零写盘）。"""
        out: list[SourceChunk] = []
        seen_hashes: set[str] = set()
        for h in source_hashes:
            if not h or h in seen_hashes:
                continue
            seen_hashes.add(h)
            out.extend(self._chunks_by_hash.get(h, ()))
        return out

    def search_chunks(
        self,
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[SourceChunk, float]]:
        """在内存中检索与 query 相关的原文切片。"""
        all_chunks: list[SourceChunk] = []
        for items in self._chunks_by_hash.values():
            all_chunks.extend(items)
        return score_chunks_in_memory(query, all_chunks, limit=limit)
