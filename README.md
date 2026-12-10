# JVS — Temporal-Causal Knowledge Graph & Cross-Session Causal QA (v2.1)

[English](README.md) | [简体中文](README.zh-CN.md)

[![PyPI](https://img.shields.io/pypi/v/jvs-causal-graph.svg)](https://pypi.org/project/jvs-causal-graph/) [![JVS CI](https://github.com/shenhui-ui/jvs-causal-graph/actions/workflows/ci.yml/badge.svg)](https://github.com/shenhui-ui/jvs-causal-graph/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

JVS is a lightweight, local-first **temporal-causal knowledge graph** and **cross-session causal QA** engine designed for personal AI agents. Unlike generic RAG or flat agent memory systems, JVS enforces:

1. **Directed Causal Ontology & Confidence Gating**: Events (`subject / action / object / before / after / reason / ts / source_hash`) connected by typed, strength-graded edges (`strong`, `weak`, `pending`). Low-confidence (`<= 0.6`) edges are kept as 1-hop clues (`pending`) and prevented from polluting multi-hop reasoning.
2. **4-Way Hybrid Retrieval & Source-Chunk Backfill**: Fuses **FTS5 trigram**, **sqlite-vec KNN**, candidate-capped lexical reranking, and **Chunk-to-Event RRF** with 4-level backward-compatible `source_hash` chunk resolution (`source_chunks` → in-memory `evid_docs` → read-only corpus index → graceful empty fallback).
3. **Two-State Traversal, Temporal State Resolution & M1-11 Guard**: Separates `clue_seen` and `expanded` states in bidirectional BFS, resolves superseded/conflicting states via a 7-scenario truth table (T1–T7), and drives M1-11 graceful degradation via `assets/fallback.yaml`.
4. **Incremental Memory Merging & Opt-In Agentic Causal Loop**: Supports O(M×K) indexed incremental event merging (deterministic IDs, semantic dedup with lossless `reason` enrichment, conflict alerts, and confidence-gated auto-linking) plus an opt-in (`agentic=False` by default) budgeted multi-step exploration loop (query rewriting + full-range `timeline` expansion + strict M1-11 fallback).
5. **Fail-Closed Outbound Privacy Gate**: Inspects all payloads for known names (NFKC + casefold), credentials, and PII *before* any LLM or embedding call.
6. **Zero External Server Dependencies**: Runs on a single local SQLite file with **NetworkX** analytics, **Typer** CLI, **Python SDK**, **MCPServer** (`mcp >= 2.0`), and reproducible engineering benchmarks in `benchmarks/`.

---

## Architecture

```mermaid
flowchart LR
    A["Raw Notes / Incremental Events"] --> B["PrivacyGate (Fail-Closed)"]
    B --> C["Dual-Track Storage (events + source_chunks) & Merger"]
    C --> D["4-Way RRF (FTS5 + sqlite-vec + Lexical + Chunk)"]
    D --> E["2-State BFS + T1-T7 Temporal State Resolution"]
    E --> F["Deterministic QA / Opt-In Agentic Loop + M1-11"]
    F --> G["CLI / Python SDK / MCP 2.x Server"]
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [benchmarks/results/BENCHMARK_REPORT.zh-CN.md](benchmarks/results/BENCHMARK_REPORT.zh-CN.md) for layered dependency boundaries, truth-table rules, and full benchmark methodology.

---

## Verified Benchmarks (`python -m benchmarks.run_all`)

| Benchmark | Setup & Scale | Measured Result | Status |
| :--- | :--- | :--- | :--- |
| **Holdout Causal & State Resolution** | C02 unsealed holdout (24 Qs, 5 atomic metrics vs `v201_compat`) | `direct_cause_hit` `16.67% → 75.00%` (`+58.33pp`, `p=0.0156`); `latest_state_hit` `33.33% → 85.71%` (`+52.38pp`, `p=0.0034`); `evidence_grounded_hit` `47.62% → 85.71%` (`+38.10pp`, `p=0.0215`) | **PASS** (offline) |
| **10-Arm Bidirectional Ablation** | C01 sanitized dev set (40 Qs, forward + leave-one-out) | Rule causal-all-correct `20.00% → 50.00%` (`+30.00pp`, `p=0.000488`); `doc_any_hit@5` `95.0% → 100.0%` | **PASS** (offline) |
| **Online Two-Arm Blind LLM Eval** | `--mode llm` paired judge (T=0 + drift self-check) | Runner & mocked tests delivered; no `.env` credentials configured locally | **NOT_RUN** |
| **Prompt Token Savings** | 50 / 200 / 500 sessions vs full long-context concatenation | **`81.71%` / `90.60%` / `96.48%`** saved (C01 6.25 KiB small corpus overhead disclosed: `39.70%` saved) | **PASS** |
| **10k Hybrid Retrieval Latency** | 10,000 events, FTS5 + `sqlite-vec (64d)` 4-way RRF (200 runs) | FTS5 P95 **`2.93 ms`**; sqlite-vec P95 **`11.32 ms`**; Hybrid RRF P95 **`29.87 ms`** (gate `< 50 ms`, `list_events()=0`) | **PASS** |
| **10k 3-Hop BFS Latency** | 10,000 events / 10,000 edges, 2-state BFS (200 runs) | P50 **`0.19 ms`**, P95 **`0.22 ms`** (gate `< 10 ms`, 5,125 QPS) | **PASS** |
| **PrivacyGate Adversarial Suite** | 31 adversarial positives (NFKC/casing/12 PII rules) + 30 tech negatives | Recall **`100.00%`** (`31/31`), FPR **`0.00%`** (`0/30`), scan P95 **`78.00 μs`** | **PASS** |

---

## Quickstart

### 1. Install

Install via pip (PyPI package name: `jvs-causal-graph`, Python 3.11+):

```bash
pip install jvs-causal-graph
# With sqlite-vec vector search & MCP 2.x Server extras:
pip install "jvs-causal-graph[vec,mcp]"
```

Or install editable from source for local development:

```bash
pip install -e ".[all]"
```

Configure environment variables by copying `.env.example` to `.env`:

```bash
cp .env.example .env
# Set JVS_LLM_PROVIDER (openai | deepseek | doubao | sensenova | ollama | custom)
# and JVS_LLM_API_KEY
```

### 2. 1-Minute Offline Demo (`examples/`)

Run a complete graph ingestion, multi-hop traversal, offline QA, and rule evaluation walkthrough with zero API keys using the sanitized sample dataset in `examples/`:

```bash
jvs graph init --db demo.db
jvs graph ingest --db demo.db --events examples/events.jsonl --edges examples/edges.jsonl
jvs graph stats --db demo.db
jvs graph why EX1 --db demo.db --max-hops 3
jvs qa ask "为什么把数据库连接池从20扩容到60？" --db demo.db --offline
jvs qa run --db demo.db --questions examples/questions.jsonl --out demo_out --offline
jvs eval score --answers demo_out/answers.jsonl --questions demo_out/gold.jsonl
```

### 3. CLI Commands (`jvs`)

```bash
# Inspect graph stats & search (supports read-only legacy SQLite DBs)
jvs graph stats --db jvs_causal.db
jvs graph search "连接池扩容" --db jvs_causal.db --k 5
jvs graph why E1 --db jvs_causal.db --max-hops 3
jvs graph timeline --db jvs_causal.db --subject "连接池配置"

# Ingest raw notes into events + causal edges (LLM + PrivacyGate)
jvs graph ingest-text --db jvs_causal.db --file notes.md --corpus worklog

# Or run deterministic pipeline stages individually
jvs pipeline extract --file notes.md --out events.jsonl
jvs pipeline candidates --events events.jsonl --out pairs.jsonl
jvs pipeline judge-edges --events events.jsonl --candidates pairs.jsonl --out edges.jsonl
jvs graph ingest --db jvs_causal.db --events events.jsonl --edges edges.jsonl

# Incremental memory merge (O(M*K) dedup, conflict detection, gated auto-links)
jvs graph merge --db jvs_causal.db --events new_events.jsonl --json

# Single-question QA & batch evaluation (opt-in --agentic & --v201-compat)
jvs qa ask "为什么扩容连接池？" --db jvs_causal.db
jvs qa ask "为什么扩容连接池？" --db jvs_causal.db --offline --agentic --max-steps 3
jvs qa run --db jvs_causal.db --questions questions.jsonl --out out/ --agentic
jvs qa prompt --db jvs_causal.db --questions questions.jsonl --out prompts_out/

# Run reproducible engineering benchmarks
python -m benchmarks.run_all

# Evaluation & multi-run readout
jvs eval score --answers out/answers.jsonl --questions questions.jsonl
jvs eval judge --answers out/answers.jsonl --questions questions.jsonl --out out/scores.json
jvs eval readout judge-result.e1.md judge-result.e2.md judge-result.e3.md

# Fail-closed privacy & credential scan
jvs privacy scan ./workspace --names names.json

# Start MCP Server (stdio / sse / streamable-http)
jvs mcp serve --db jvs_causal.db
```

### 4. Python SDK (`CausalEngine`)

```python
from jvs import CausalEngine, JVSSettings

with CausalEngine("jvs_causal.db", settings=JVSSettings()) as engine:
    engine.init()
    hits = engine.search("连接池扩容", k=5)
    traversal, assessment = engine.why("E1")
    answer = engine.ask("为什么扩容连接池？", use_llm=False, agentic=True, max_steps=3)
    merge_res = engine.ingest_incremental([ev], allow_rule_strong=False)
```

### 5. MCP Integration (OpenClaw / Claude Code / Cursor / Antigravity)

Register JVS as a local stdio MCP server:

```json
{
  "mcpServers": {
    "jvs-causal-graph": {
      "command": "jvs",
      "args": ["mcp", "serve", "--db", "/path/to/jvs_causal.db"]
    }
  }
}
```

Exposed MCP tools: `causal_search`, `causal_why`, `causal_timeline`, `causal_ask` (supports `agentic` / `max_steps`), `causal_ingest_event`, `causal_ingest_incremental` (defaults to conservative `allow_rule_strong=False`), `causal_link_events`, `causal_graph_stats`, plus resource `jvs://graph/summary`.

---

## Project Layout

```text
jvs-causal-graph/
├── LICENSE                  # MIT License
├── README.md                # English documentation
├── README.zh-CN.md          # Simplified Chinese documentation
├── pyproject.toml           # Package manifest, dependencies, pytest & ruff config
├── .env.example             # Safe configuration template
├── .github/workflows/       # GitHub Actions CI & PyPI OIDC publish workflows
├── assets/                  # Versioned prompts & M1-11 fallback.yaml
├── benchmarks/              # Sanitized datasets, ablation & scale/token/privacy benchmarks
├── examples/                # Sanitized runnable sample dataset
├── src/jvs/
│   ├── assets/              # Packaged copy of prompts & fallback.yaml for wheel installs
│   ├── config.py            # pydantic-settings configuration & provider presets
│   ├── domain/              # Pure Pydantic models, causal rules, 2-state BFS, NetworkX analytics
│   ├── infrastructure/      # PrivacyGate, SQLite+FTS5+sqlite-vec store, Hybrid RRF, OpenAI+Tenacity
│   ├── application/         # Extraction, QA orchestration, Evaluation, CausalEngine facade
│   ├── cli/                 # Typer + Rich CLI
│   └── mcp/                 # MCPServer (mcp >= 2.0)
├── tests/                   # Offline pytest suite
├── scripts/
│   └── check.py             # Unified quality gate (ruff + pytest + hygiene)
└── docs/
    └── ARCHITECTURE.md      # Technical architecture & design decisions
```

Run quality checks anytime with:

```bash
python scripts/check.py
```

---

## License

Released under the [MIT License](LICENSE).
