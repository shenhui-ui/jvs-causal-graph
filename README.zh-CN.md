# JVS — 时序-因果知识图谱与跨会话因果问答引擎 (v2.1)

[English](README.md) | [简体中文](README.zh-CN.md)

[![PyPI](https://img.shields.io/pypi/v/jvs-causal-graph.svg)](https://pypi.org/project/jvs-causal-graph/) [![JVS CI](https://github.com/shenhui-ui/jvs-causal-graph/actions/workflows/ci.yml/badge.svg)](https://github.com/shenhui-ui/jvs-causal-graph/actions/workflows/ci.yml) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

JVS 是一个轻量级、本地优先的**时序-因果知识图谱**与**跨会话因果问答（Causal QA）**引擎，专为个人 AI Agent 设计。不同于常规 RAG 或扁平化的 Agent 记忆存储，JVS 在架构上强制执行以下机制：

1. **有向因果本体与置信度闸门**：以结构化事件（`subject / action / object / before / after / reason / ts / source_hash`）为节点，通过带方向和强度分级（`strong`、`weak`、`pending`）的因果边连接；低置信度（`<= 0.6`）边会被自动标记为 `pending` 仅作一跳线索，禁止污染多跳因果推理。
2. **四路混合检索 + 原文切片双轨回表**：在本地 SQLite 内融合 **FTS5 trigram**、**sqlite-vec KNN**、限流词面重排与第四路 **Chunk-to-Event RRF**，通过 `source_hash` 实现四级兼容原文切片回表（`source_chunks` → `evid_docs` 内存切分 → 只读外部语料索引 → 静默退化），兼顾多跳降噪与细节保真。
3. **双态双向 BFS、时序状态消歧与 M1-11 降级守卫**：分离 `clue_seen` 与 `expanded` 状态避免弱线索阻断强链；内置 7 场景《时序覆盖消歧真值表》（T1–T7，区分显式覆盖、值域闭环、发言日与日程日反转、未知日期保护与同日冲突并列）；由 `assets/fallback.yaml` 驱动 M1-11 优雅降级。
4. **增量记忆合并与可选 Agentic 多步因果探查**：提供 O(M×K) 单侧索引增量合并（确定性哈希 ID、幂等去重并无损补全 `reason`、冲突告警与受控置信度闸门挂边）；在确定性 `QAService` 之上提供可选（默认关闭）的步数预算 Agentic 探查循环（Query 改写 + 跨全周期 `timeline` 扩展 + 超预算 M1-11 拒答）。
5. **Fail-Closed 出站隐私闸门（PrivacyGate）**：在调用任何 LLM 或 Embedding 接口前，自动检测所有外发文本中的已知人名（Unicode NFKC + `casefold` 规范化）、凭据密钥与个人敏感信息（PII），命中或词表异常即阻断。
6. **零外部服务依赖与全端集成**：仅依赖单个本地 SQLite 文件，内置 **NetworkX** 图分析、**Typer** CLI、**Python SDK**、**MCPServer**（`mcp >= 2.0`）以及可复现压测套件 `benchmarks/`。

---

## 架构总览

```mermaid
flowchart LR
    A["原始笔记 / 多轮增量事件"] --> B["PrivacyGate (Fail-Closed)"]
    B --> C["双轨存储 (events + source_chunks) & 增量合并"]
    C --> D["四路 RRF (FTS5 + sqlite-vec + Lexical + Chunk)"]
    D --> E["双态 BFS + T1-T7 时序状态消歧"]
    E --> F["确定性 QA / 可选 Agentic 多步循环 + M1-11 降级"]
    F --> G["CLI / Python SDK / MCP 2.x Server"]
```

关于分层依赖边界、置信度闸门规则、时序消歧真值表与评测压测口径的详细设计，请参阅 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 与 [benchmarks/results/BENCHMARK_REPORT.zh-CN.md](benchmarks/results/BENCHMARK_REPORT.zh-CN.md)。

---

## 实测量化基准（可复现：`python -m benchmarks.run_all`）

以下均为本仓库脱敏数据集与合成压测套件的**实测结果**（全量报告见 [benchmarks/results/BENCHMARK_REPORT.zh-CN.md](benchmarks/results/BENCHMARK_REPORT.zh-CN.md)）：

| 评测维度 | 实测口径与规模 | 实测结果 | 状态 |
| :--- | :--- | :--- | :--- |
| **因果更新 & 状态消歧** | C02 留出集一次性解封（24 题五维原子化，vs `v201_compat`） | `direct_cause_hit` `16.67% → 75.00%` (`+58.33pp`, `p=0.0156`)；`latest_state_hit` `33.33% → 85.71%` (`+52.38pp`, `p=0.0034`)；`evidence_grounded_hit` `47.62% → 85.71%` (`+38.10pp`, `p=0.0215`) | **PASS**（离线确定性） |
| **开发回归 10 臂消融** | C01 脱敏基准（40 题，正向增量 + `FULL-1X` 留一） | 规则三要素全中 `20.00% → 50.00%` (`+30.00pp`, `p=0.000488`)；`doc_any_hit@5` `95.0% → 100.0%` | **PASS**（离线确定性） |
| **在线双臂 LLM 盲评** | `--mode llm` 同场同模型（T=0 判分 + 漂移自证） | 脚手架与 Mock 单测已交付；本地未配 `.env` 凭证，未运行在线评测 | **NOT_RUN** |
| **Prompt Token 节省** | 50 / 200 / 500 会话长周期（vs 全量 Long-Context 拼接） | 分别节省 **`81.71%` / `90.60%` / `96.48%`**（C01 6.25 KiB 微语料诚实披露固定开销：节省 `39.70%`） | **PASS** |
| **10k 规模检索延迟** | 10,000 事件 + `FTS5` + `sqlite-vec (64d)` 四路 RRF（200 次采样） | FTS5 P95 **`2.93 ms`**；sqlite-vec P95 **`11.32 ms`**；四路 Hybrid RRF P95 **`29.87 ms`**（硬门槛 `< 50 ms`，`list_events()=0`） | **PASS** |
| **10k 规模多跳遍历** | 10,000 事件 / 10,000 边，3-hop 双态双向 BFS（200 次采样） | P50 **`0.19 ms`**，P95 **`0.22 ms`**（硬门槛 `< 10 ms`，5,125 QPS） | **PASS** |
| **PrivacyGate 安全压测** | 31 留出对抗正样本（含全角 NFKC/混写/12 类 PII）+ 30 技术负样本 | Recall **`100.00%`** (`31/31`)，FPR **`0.00%`** (`0/30`)，单次扫描 P95 **`78.00 μs`** | **PASS** |

---

## 快速开始

### 1. 安装与环境配置

通过 pip 安装（PyPI 包名：`jvs-causal-graph`，需 Python 3.11+）：

```bash
pip install jvs-causal-graph
# 启用 sqlite-vec 向量检索与 MCP 2.x Server：
pip install "jvs-causal-graph[vec,mcp]"
```

如需本地源码开发：

```bash
pip install -e ".[all]"
```

复制 `.env.example` 为 `.env` 并填写模型配置：

```bash
cp .env.example .env
# 设置 JVS_LLM_PROVIDER (openai | deepseek | doubao | sensenova | ollama | custom)
# 以及 JVS_LLM_API_KEY
```

### 2. 1 分钟离线体验（`examples/`）

无需配置任何 API Key，即可使用 `examples/` 下的脱敏示例数据集完整跑通入库、多跳因果溯源、离线问答与规则评分：

```bash
jvs graph init --db demo.db
jvs graph ingest --db demo.db --events examples/events.jsonl --edges examples/edges.jsonl
jvs graph stats --db demo.db
jvs graph why EX1 --db demo.db --max-hops 3
jvs qa ask "为什么把数据库连接池从20扩容到60？" --db demo.db --offline
jvs qa run --db demo.db --questions examples/questions.jsonl --out demo_out --offline
jvs eval score --answers demo_out/answers.jsonl --questions demo_out/gold.jsonl
```

### 3. CLI 常用命令（`jvs`）

```bash
# 查看图谱统计与检索（兼容只读历史 SQLite 数据库）
jvs graph stats --db jvs_causal.db
jvs graph search "连接池扩容" --db jvs_causal.db --k 5
jvs graph why E1 --db jvs_causal.db --max-hops 3
jvs graph timeline --db jvs_causal.db --subject "连接池配置"

# 从原始文本抽取事件与因果边（经过 LLM + PrivacyGate）
jvs graph ingest-text --db jvs_causal.db --file notes.md --corpus worklog

# 或分阶段执行确定性管线
jvs pipeline extract --file notes.md --out events.jsonl
jvs pipeline candidates --events events.jsonl --out pairs.jsonl
jvs pipeline judge-edges --events events.jsonl --candidates pairs.jsonl --out edges.jsonl
jvs graph ingest --db jvs_causal.db --events events.jsonl --edges edges.jsonl

# 增量事件合并（O(M×K) 索引去重、冲突告警与受控挂边）
jvs graph merge --db jvs_causal.db --events new_events.jsonl --json

# 单题问答与批量评测（支持可选 --agentic 多步因果探查与 --v201-compat 兼容模式）
jvs qa ask "为什么扩容连接池？" --db jvs_causal.db
jvs qa ask "为什么扩容连接池？" --db jvs_causal.db --offline --agentic --max-steps 3
jvs qa run --db jvs_causal.db --questions questions.jsonl --out out/ --agentic
jvs qa prompt --db jvs_causal.db --questions questions.jsonl --out prompts_out/

# 一键运行阶段 3 量化压测套件
python -m benchmarks.run_all

# 评分与多轮稳健性读数
jvs eval score --answers out/answers.jsonl --questions questions.jsonl
jvs eval judge --answers out/answers.jsonl --questions questions.jsonl --out out/scores.json
jvs eval readout judge-result.e1.md judge-result.e2.md judge-result.e3.md

# Fail-Closed 隐私与凭据扫描
jvs privacy scan ./workspace --names names.json

# 启动 MCP Server（支持 stdio / sse / streamable-http）
jvs mcp serve --db jvs_causal.db
```

### 4. Python SDK（`CausalEngine`）

```python
from jvs import CausalEngine, JVSSettings

with CausalEngine("jvs_causal.db", settings=JVSSettings()) as engine:
    engine.init()
    hits = engine.search("连接池扩容", k=5)
    traversal, assessment = engine.why("E1")
    answer = engine.ask("为什么扩容连接池？", use_llm=False, agentic=True, max_steps=3)
    merge_res = engine.ingest_incremental([ev], allow_rule_strong=False)
```

### 5. MCP 集成（OpenClaw / Claude Code / Cursor / Antigravity）

将 JVS 注册为本地 stdio MCP Server：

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

暴露的 MCP 工具：`causal_search`、`causal_why`、`causal_timeline`、`causal_ask`（支持 `agentic` / `max_steps`）、`causal_ingest_event`、`causal_ingest_incremental`（默认保守闸门 `allow_rule_strong=False`）、`causal_link_events`、`causal_graph_stats`，以及资源 `jvs://graph/summary`。

---

## 项目结构

```text
jvs-causal-graph/
├── LICENSE                  # MIT 许可证
├── README.md                # 英文文档
├── README.zh-CN.md          # 简体中文文档
├── pyproject.toml           # 包配置、依赖与 pytest / ruff 规则
├── .env.example             # 安全环境变量模板
├── .github/workflows/       # GitHub Actions CI 与 PyPI OIDC 发布工作流
├── assets/                  # 版本化提示词与 M1-11 fallback.yaml
├── benchmarks/              # 脱敏基准数据集、双方向消融与三大工程压测套件
├── examples/                # 脱敏可运行示例数据集
├── src/jvs/
│   ├── assets/              # 随 Wheel 打包的内置提示词与 fallback.yaml
│   ├── config.py            # pydantic-settings 配置与厂商预设
│   ├── domain/              # 纯 Pydantic 模型、因果规则、双态 BFS、NetworkX 分析
│   ├── infrastructure/      # PrivacyGate、SQLite+FTS5+sqlite-vec 存储、混合 RRF 检索、OpenAI+Tenacity
│   ├── application/         # 抽取、问答编排、评测、CausalEngine 外观层
│   ├── cli/                 # Typer + Rich 命令行
│   └── mcp/                 # MCPServer (mcp >= 2.0)
├── tests/                   # 离线 pytest 测试套件
├── scripts/
│   └── check.py             # 统一质量门禁（ruff + pytest + 卫生扫描）
└── docs/
    └── ARCHITECTURE.md      # 技术架构与核心设计决策
```

随时运行质量门禁：

```bash
python scripts/check.py
```

---

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
