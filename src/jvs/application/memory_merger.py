"""多轮会话增量记忆合并服务：O(M×K) 索引单侧匹配、幂等去重、冲突告警与受控挂边。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from jvs.application.extraction import extract_events_from_text, sha256_hex
from jvs.config import JVSSettings
from jvs.domain.evolution import (
    classify_event_evolution,
    make_deterministic_event_id,
)
from jvs.domain.models import (
    CausalEdge,
    ConflictAlert,
    Event,
    EvidenceDoc,
    IncrementalMergeResult,
    IncrementalRelation,
    SourceChunk,
)
from jvs.domain.ports import EmbeddingPort, LLMClientPort
from jvs.domain.rules import chunk_source_text, normalize_edge_strength
from jvs.infrastructure.storage.sqlite_store import SQLiteGraphStore


class IncrementalMemoryService:
    """面向多轮会话增量入库的记忆合并编排器。

    核心性能与安全保证：
    1. 严格执行 O(M×K) 单侧索引召回（主键 + `idx_events_subject` + `events_fts`），
       严禁在合并过程中调用 `store.list_events()` 全表扫描；
    2. 缺省事件 ID 使用确定性内容哈希，消除 `len(existing)+1` 并发/删除碰撞；
    3. 全部规则推断边强制经 `apply_gate=True` 过置信度闸门，默认 `allow_rule_strong=False`
       防止外部 MCP Agent 单条消息误翻转有效决策状态。
    """

    def __init__(
        self,
        store: SQLiteGraphStore,
        *,
        settings: JVSSettings | None = None,
        llm: LLMClientPort | None = None,
        embedding_client: EmbeddingPort | None = None,
    ) -> None:
        self.store = store
        self.settings = settings or JVSSettings()
        self.llm = llm
        self.embedding_client = embedding_client

    def _retrieve_candidates_indexed(
        self,
        incoming: Event,
        *,
        staged_events: Sequence[Event],
        max_candidates: int = 30,
    ) -> list[Event]:
        """仅走索引（ID / subject / FTS5 / 受限 LIKE）召回存量候选，绝不触发 list_events()。"""
        limit = max(5, int(max_candidates))
        pool: dict[str, Event] = {}

        def _add(ev: Event | None) -> None:
            if ev is not None and ev.id and ev.id not in pool:
                pool[ev.id] = ev

        # 1) 精确主键命中
        if incoming.id and incoming.id.strip():
            _add(self.store.get_event(incoming.id.strip()))

        # 2) 按 subject 走 idx_events_subject 索引时间线（取首尾窗口，避免热点主体膨胀）
        subj = (incoming.subject or "").strip()
        if subj:
            try:
                tl = self.store.timeline(subject=subj)
            except ValueError:
                tl = None
            if tl is not None and tl.events:
                items = tl.events
                if len(items) > limit:
                    head_n = max(3, limit // 5)
                    tail_n = max(1, limit - head_n)
                    items = items[:head_n] + items[-tail_n:]
                for item in items:
                    _add(item.event)

        # 3) 按事件检索文本走 events_fts trigram 索引召回跨命名同主题候选
        query_blob = incoming.search_text().strip()
        if query_blob:
            if self.store.has_fts():
                fts_hits = self.store.search_fts(
                    query_blob,
                    limit=limit,
                    max_terms=min(32, self.settings.fts_max_terms),
                    legacy_compat=False,
                )
                for ev, _ in fts_hits:
                    _add(ev)
            else:
                # 兼容无 FTS5 历史库：走受限 LIKE 兜底，同样绝不调用 list_events()
                for ev in self.store.search_like_fallback(query_blob, limit=limit):
                    _add(ev)

        # 4) 合并同批次先于当前事件暂存的新事件（支持单批连续演进串链与批内去重）
        for ev in staged_events:
            _add(ev)

        return list(pool.values())

    def merge_events(
        self,
        incoming_events: Sequence[Event],
        *,
        allow_rule_strong: bool = False,
        auto_link: bool = True,
        embed: bool = False,
        evidence_doc: EvidenceDoc | None = None,
        chunks: Sequence[SourceChunk] = (),
        max_candidates_per_event: int = 30,
    ) -> IncrementalMergeResult:
        """执行多条增量事件的去重、原因无损补全、冲突告警与受控演化边自动挂载。"""
        self.store.init_db()
        result = IncrementalMergeResult(
            source_hash=evidence_doc.hash if evidence_doc is not None else None,
            total_incoming=len(incoming_events),
        )
        if not incoming_events and evidence_doc is None and not chunks:
            return result

        staged_events: list[Event] = []
        staged_by_id: dict[str, Event] = {}
        pending_edges: list[CausalEdge] = []
        seen_edge_ids: set[str] = set()
        db_reason_enrichments: list[tuple[str, str]] = []
        conflicts: list[ConflictAlert] = []
        total_candidates_checked = 0

        for raw_ev in incoming_events:
            ev = raw_ev
            if not ev.id or not ev.id.strip():
                gen_id = make_deterministic_event_id(ev)
                ev = ev.model_copy(update={"id": gen_id})

            candidates = self._retrieve_candidates_indexed(
                ev,
                staged_events=staged_events,
                max_candidates=max_candidates_per_event,
            )
            total_candidates_checked += len(candidates)

            assessment = classify_event_evolution(
                candidates,
                ev,
                conf_gate=self.settings.conf_gate,
                allow_rule_strong=allow_rule_strong,
            )

            if assessment.relation == IncrementalRelation.DUPLICATE:
                matched_id = assessment.matched_event_id or ev.id
                result.duplicate_events.append(matched_id)
                if assessment.enrich_reason_for and ev.reason and ev.reason.strip():
                    target_id = assessment.enrich_reason_for
                    cleaned_reason = ev.reason.strip()
                    if target_id in staged_by_id:
                        old_staged = staged_by_id[target_id]
                        if not (old_staged.reason and old_staged.reason.strip()):
                            updated = old_staged.model_copy(update={"reason": cleaned_reason})
                            staged_by_id[target_id] = updated
                            for idx, item in enumerate(staged_events):
                                if item.id == target_id:
                                    staged_events[idx] = updated
                                    break
                            if target_id not in result.enriched_reasons:
                                result.enriched_reasons.append(target_id)
                    else:
                        db_reason_enrichments.append((target_id, cleaned_reason))
                continue

            # 若新事件自身 ID 与库内/批内已存在节点偶然碰撞，附加确定性去碰撞后缀
            if ev.id in staged_by_id or self.store.get_event(ev.id) is not None:
                suffix = 1
                base_id = ev.id
                while f"{base_id}_{suffix}" in staged_by_id or (
                    self.store.get_event(f"{base_id}_{suffix}") is not None
                ):
                    suffix += 1
                new_id = f"{base_id}_{suffix}"
                old_id = ev.id
                ev = ev.model_copy(update={"id": new_id})
                # 同步修正本条评估产物里的 incoming_event_id / to_event
                fixed_edges: list[CausalEdge] = []
                for edge in assessment.inferred_edges:
                    if edge.to_event == old_id:
                        fixed_edges.append(edge.model_copy(update={"to_event": new_id}))
                    else:
                        fixed_edges.append(edge)
                assessment = assessment.model_copy(
                    update={
                        "inferred_edges": fixed_edges,
                        "conflicts": [
                            c.model_copy(update={"incoming_event_id": new_id})
                            if c.incoming_event_id == old_id
                            else c
                            for c in assessment.conflicts
                        ],
                    }
                )

            staged_events.append(ev)
            staged_by_id[ev.id] = ev
            conflicts.extend(assessment.conflicts)

            if auto_link and assessment.inferred_edges:
                for edge in assessment.inferred_edges:
                    if edge.id not in seen_edge_ids:
                        seen_edge_ids.add(edge.id)
                        pending_edges.append(edge)

        # 原子写入新增事件、原文证据文档与原文切片/FTS
        dual_res = self.store.ingest_events_and_source(
            staged_events,
            evidence_doc=evidence_doc,
            chunks=chunks,
        )
        result.inserted_events = [ev.id for ev in staged_events]
        result.evidence_docs_inserted = int(dual_res["evidence_docs_inserted"])
        result.chunks_inserted = int(dual_res["chunk_stats"]["inserted"])
        result.candidate_pool_checked = total_candidates_checked
        result.conflicts = conflicts

        # 对已存在于 SQLite 的去重命中节点无损补全 reason 并刷新 FTS5
        for target_id, reason_text in db_reason_enrichments:
            if (
                self.store.enrich_event_reason(target_id, reason_text)
                and target_id not in result.enriched_reasons
            ):
                result.enriched_reasons.append(target_id)

        # 全部自动推断边必须强制经过置信度闸门落库，并将规范化后的真实 strength 写回结果
        if auto_link and pending_edges:
            edge_stats = self.store.ingest_edges(
                pending_edges,
                conf_gate=self.settings.conf_gate,
                apply_gate=True,
            )
            normalized_edges: list[CausalEdge] = []
            for edge in pending_edges:
                norm_strength, _, _ = normalize_edge_strength(edge, self.settings.conf_gate)
                normalized_edges.append(edge.model_copy(update={"strength": norm_strength}))
            result.inferred_edges = normalized_edges
            result.edge_stats = edge_stats

        # 可选对新增事件生成并写入向量索引
        if embed and staged_events and self.embedding_client is not None:
            texts = [ev.search_text() for ev in staged_events]
            vectors = self.embedding_client.embed(texts)
            self.store.upsert_embeddings(
                [(ev.id, vec) for ev, vec in zip(staged_events, vectors, strict=True)]
            )

        return result

    def merge_text(
        self,
        text: str,
        *,
        corpus: str | None = None,
        path: str | None = None,
        allow_rule_strong: bool = False,
        auto_link: bool = True,
        embed: bool = False,
        max_candidates_per_event: int = 30,
    ) -> IncrementalMergeResult:
        """从原始文本抽取事件（经 LLM+PrivacyGate），双轨写入原文切片并增量合并到图谱。"""
        if self.llm is None:
            raise RuntimeError("merge_text() requires a configured LLM client")
        self.store.init_db()
        if not text.strip():
            return IncrementalMergeResult()

        digest = sha256_hex(text)
        assets = self.settings.resolve_assets_dir()
        raw_events = extract_events_from_text(
            text,
            self.llm,
            prompt_path=assets / "prompts" / "event_extract_v2.md",
            corpus=corpus,
            source_hash=digest,
            start_index=1,
        )
        # 强制使用确定性内容哈希 ID，替代依赖行数的递增编号
        deterministic_events = [
            ev.model_copy(update={"id": make_deterministic_event_id(ev)}) for ev in raw_events
        ]

        now_iso = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
        ev_doc = EvidenceDoc(
            hash=digest,
            path=path,
            content=text,
            ingested_at=now_iso,
        )
        chunks = chunk_source_text(
            text,
            source_hash=digest,
            corpus=corpus,
            path=path,
            max_chunk_chars=self.settings.chunk_max_chars,
        )
        return self.merge_events(
            deterministic_events,
            allow_rule_strong=allow_rule_strong,
            auto_link=auto_link,
            embed=embed,
            evidence_doc=ev_doc,
            chunks=chunks,
            max_candidates_per_event=max_candidates_per_event,
        )
