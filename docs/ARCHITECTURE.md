# JVS v2.1 Architecture

## Layered Design

`src/jvs/` follows strict unidirectional dependencies:

```text
cli (Typer) / mcp (MCPServer)
          │
          ▼
   application (CausalEngine, QAService, AgenticCausalLoop,
                IncrementalMemoryService, Extraction, Evaluation)
          │
          ├──────────────────────────┐
          ▼                          ▼
  domain (pure Pydantic models,   infrastructure (SQLite+FTS5+chunks_fts+sqlite-vec,
          rules, T1-T7 state,                     ReadOnlyCorpusIndex, HybridRetriever,
          evolution, 2-state BFS,                 OpenAILLMClient, PrivacyGate)
          NetworkX, Protocol ports)
```

- **`domain/`**: Zero SQLite, zero HTTP, zero `os.environ`, zero hardcoded host paths.
- **`infrastructure/`**: Implements storage, retrieval, LLM calls, and fail-closed privacy checks.
- **`application/`**: Orchestrates end-to-end workflows without duplicating domain rules or storage SQL.

---

## Core Mechanisms

### 1. Confidence Gate & Two-State Causal Traversal

1. **Ingestion Gate (`domain/rules.py`)**:
   - Every incoming `CausalEdge` is evaluated via `normalize_edge_strength(edge, conf_gate=0.6)`.
   - Unparseable, `NaN`, `Inf`, out-of-range, or `<= 0.6` edges are **relabeled `pending`** (not deleted) so they remain available as 1-hop clues while being excluded from multi-hop propagation.
2. **Two-State BFS (`domain/traversal.py`)**:
   - `trace_causal_chain()` replaces multiple duplicated BFS loops from v1 with a single indexed implementation.
   - `clue_seen` (nodes displayed as 1-hop clues) is separated from `expanded` (nodes queued for further hops), ensuring a weak/pending clue never blocks an alternate strong path to the same node.
3. **M1-11 Fallback Classifier**:
   - `assess_degradation()` evaluates `TraversalResult` against `assets/fallback.yaml` (`no_chain`, `low_confidence`, `weak_only`) and emits calibrated degradation statements.

### 2. 4-Way Hybrid Retrieval & Source-Chunk Backfill (`infrastructure/retrieval/hybrid.py`)

`HybridRetriever` combines four signals using **Reciprocal Rank Fusion (RRF)**:
- **SQLite FTS5 Trigram BM25** (`events_fts`, `tokenize='trigram'`) with priority sampling for quoted phrases, compound identifiers/versions, and evenly distributed CJK trigrams;
- **SQLite Vector Search** (`sqlite-vec` `vec0`) when embeddings are configured and indexed;
- **Candidate-Capped Lexical + 2-gram + Date Proximity Reranking** (strictly bounded to the indexed candidate union above `lexical_full_scan_limit=500`, achieving zero `list_events()` full scans at 10k scale);
- **Chunk-to-Event RRF & 4-Level Source-Chunk Backfill**: resolves `source_hash` spans across `source_chunks` → in-memory `evid_docs` → `ReadOnlyCorpusIndex` (single & batch recipes) → graceful empty fallback, preserving full compatibility with read-only legacy SQLite DBs.

### 3. Temporal State Resolution, Intent Routing & M1-11 Guard (`domain/rules.py`)

- **T1–T7 Temporal State Truth Table (`resolve_temporal_states()`)**: deterministically classifies events into `ACTIVE`, `SUPERSEDED`, `CONFLICT_UNRESOLVED`, or `PARALLEL_REF` (priority: explicit `strong supersede` edge → normalized `after ≈ before` value closure → speaking date `source_ts` over scheduled date `event.ts` → same-day document order; unknown dates never override dated states without closure; cycles and equal-weight conflicts stay explicit).
- **Zero-Leakage Intent Routing (`infer_question_intent()`)**: classifies `CAUSAL_UPDATE`, `CORRECTION`, `TEMPORAL_STATE`, `FACT_LOOKUP`, and `EVIDENCE_LOCATE` solely from question text (never reading `Question.type`), driving both online prompts and offline extractive answers.
- **QA M1-11 Guard (`assess_qa_degradation()`)**: only `cause`, `trigger`, and `strong supersede` edges count as sufficient causal evidence; single-hop `weak`/`evolve` edges never bypass degradation. Setting `JVSSettings(v201_compat=True)` freezes v2.0.1 behavior byte-for-byte.

### 4. Incremental Memory Merging & Opt-In Agentic Causal Loop

- **O(M×K) Incremental Merger (`domain/evolution.py`, `application/memory_merger.py`)**: retrieves candidate history strictly through indexed ID/`subject` timeline/FTS5 lookups (zero `list_events()`), assigns deterministic content-hash IDs, deduplicates while losslessly enriching missing `reason` fields (atomically syncing `events_fts`), emits `ConflictAlert`s, and attaches confidence-gated edges (conservative `allow_rule_strong=False` default protects against single-turn external MCP state flips).
- **Budgeted Agentic Loop (`application/agentic_qa.py`)**: opt-in (`agentic=False` by default, `max_steps=3`) state machine layered over `QAService`: 1-step fast exit when initial evidence is sufficient; otherwise executes LLM/offline query rewriting (strictly Fail-Closed via `PrivacyGate`), full-range `timeline` expansion beyond `neighbor_days`, subject-guarded anchor promotion, and strict M1-11 fallback over budget, recording full `QAAnswer.agent_steps` traces.

### 5. Fail-Closed Outbound Privacy Gate (`infrastructure/privacy/gate.py`)

Every outbound call in `OpenAILLMClient`, `OpenAIEmbeddingClient`, and `QAService` preflight passes through `PrivacyGate.assert_outbound()`:
- Normalizes text with Unicode **NFKC + `casefold()`** to prevent full-width or casing bypasses;
- Blocks configured personal names/aliases (respecting structured non-person flags while refusing to strip humans via loose note substrings);
- Blocks API keys (`sk-`, `ghp_`, `AKIA`, `AIza`, `Bearer`, private keys), emails, URLs, Chinese mobile/ID numbers, and Feishu OpenIDs;
- Fails closed whenever `require_names=True` and the vocabulary file is missing or empty.

### 6. Reproducible QA, Evaluation & Benchmarking (`application/qa.py`, `application/evaluation.py`, `benchmarks/`)

- **Preflight Gate**: `QAService.run_batch()` scans all rendered prompts *before* issuing any LLM call.
- **Resume Identity**: `run-meta.json` (`jvs-run-meta/2`) tracks per-question prompt SHA-256, model ID, and `max_tokens`. Resumes reject mismatched identities rather than silently mixing incompatible measurements.
- **Locked Structured Judging**: `LLMJudge` acquires an OS-level lock (`msvcrt` / `fcntl`), ties scores to `rubric_sha256()`, and checkpoints atomically.
- **Strict Readout**: `compute_readout()` requires strict majority (`true * 2 > runs`), fails explicitly on tied questions, and reports Wilson 95% confidence intervals.
