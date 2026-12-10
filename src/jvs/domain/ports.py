"""Domain port protocols decoupling application logic from storage, LLM, and privacy."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from jvs.domain.models import (
    CausalEdge,
    DegradationAssessment,
    Event,
    EvidenceDoc,
    QAAnswer,
    RetrievalHit,
    SourceChunk,
    TimelineResult,
    TraversalConfig,
    TraversalResult,
)

TModel = TypeVar("TModel", bound=BaseModel)


class PrivacyGatePort(Protocol):
    def assert_outbound(self, text: str, where: str = "llm") -> dict[str, int]: ...


class LLMClientPort(Protocol):
    @property
    def model_name(self) -> str: ...

    def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str: ...

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[TModel],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> TModel: ...


class EmbeddingPort(Protocol):
    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class GraphStorePort(Protocol):
    def init_db(self) -> None: ...

    def ingest_events(self, events: Iterable[Event]) -> dict[str, int]: ...

    def ingest_edges(
        self,
        edges: Iterable[CausalEdge],
        *,
        conf_gate: float = 0.6,
        apply_gate: bool = True,
    ) -> dict[str, int]: ...

    def get_event(self, event_id: str) -> Event | None: ...

    def get_incident_edges(self, event_id: str) -> list[CausalEdge]: ...

    def list_events(self) -> list[Event]: ...

    def list_edges(self) -> list[CausalEdge]: ...

    def stats(self) -> dict[str, Any]: ...


class ChunkStorePort(Protocol):
    """原文切片双轨存储与按 source_hash 反查扩展协议。"""

    def ingest_chunks(self, chunks: Iterable[SourceChunk]) -> dict[str, int]: ...

    def get_chunks_by_source_hashes(
        self,
        source_hashes: Sequence[str],
    ) -> list[SourceChunk]: ...

    def search_chunks_fts(
        self,
        query: str,
        *,
        limit: int = 20,
        max_terms: int = 64,
    ) -> list[tuple[SourceChunk, float]]: ...

    def get_evidence_docs_by_hashes(
        self,
        source_hashes: Sequence[str],
    ) -> list[EvidenceDoc]: ...

    def get_events_by_source_hashes(
        self,
        source_hashes: Sequence[str],
    ) -> list[Event]: ...


class CorpusChunkProvider(Protocol):
    """只读内存外部语料切片提供者协议（不写盘、不修改只读数据库）。"""

    def get_chunks_by_source_hashes(
        self,
        source_hashes: Sequence[str],
    ) -> list[SourceChunk]: ...

    def search_chunks(
        self,
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[SourceChunk, float]]: ...


class RetrieverPort(Protocol):
    def retrieve(self, query: str, k: int = 5) -> list[RetrievalHit]: ...

    def temporal_neighbors(
        self,
        anchor: Event,
        *,
        days: int = 12,
        limit: int = 5,
    ) -> list[tuple[int, Event]]: ...


class ChunkRetrieverPort(RetrieverPort, Protocol):
    """支持按锚点事件回表并精排原文切片的检索扩展协议。"""

    def retrieve_chunks_for_events(
        self,
        query: str,
        events: Sequence[Event],
        *,
        top_k: int | None = None,
        max_chars: int | None = None,
    ) -> list[SourceChunk]: ...


class CausalPort(Protocol):
    def why(
        self,
        event_id: str,
        *,
        config: TraversalConfig | None = None,
    ) -> tuple[TraversalResult, DegradationAssessment]: ...

    def timeline(
        self,
        *,
        subject: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
    ) -> TimelineResult: ...

    def ask(self, question: str, *, use_llm: bool = True) -> QAAnswer: ...
