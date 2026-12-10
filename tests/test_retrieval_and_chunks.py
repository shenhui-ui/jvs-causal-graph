"""阶段 1A + 1B 单元测试：检索修复、10k 限流、组合根透传、切片双轨存储、四级回表与隐私守卫。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from tests.conftest import FakeLLMClient
from typer.testing import CliRunner

from jvs.application.engine import CausalEngine
from jvs.application.qa import EXIT_INPUT_OR_REFUSED, EXIT_OK
from jvs.cli.main import app as cli_app
from jvs.config import JVSSettings
from jvs.domain.models import (
    CausalEdge,
    Event,
    EvidenceDoc,
    ExtractedEventItem,
    ExtractedEventsBatch,
    Question,
    SourceChunk,
)
from jvs.domain.rules import chunk_source_text
from jvs.infrastructure.privacy.gate import PrivacyBlocked, PrivacyGate
from jvs.infrastructure.retrieval.hybrid import (
    HybridRetriever,
    date_distance_days,
    extract_embedded_dates,
    extract_keywords,
    extract_question_date,
)
from jvs.infrastructure.storage.corpus_index import (
    ReadOnlyCorpusIndex,
    _token_in_text_boundary,
)
from jvs.infrastructure.storage.sqlite_store import SQLiteGraphStore, _extract_trigram_terms
from jvs.mcp.server import create_mcp_server


def _build_legacy_readonly_db(
    db_path: Path,
    *,
    with_evid_doc: tuple[str, str, str] | None = None,
) -> None:
    """构造无 reason 列、无 corpus 列、无 events_fts、无 source_chunks 的历史只读旧库。"""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE events(
            id TEXT PRIMARY KEY,
            ts TEXT,
            type TEXT,
            subject TEXT,
            action TEXT,
            object TEXT,
            before TEXT,
            after TEXT,
            confidence REAL,
            source_hash TEXT,
            trust_level TEXT,
            evidence_ref TEXT
        );
        CREATE TABLE causal_edges(
            id TEXT PRIMARY KEY,
            from_event TEXT,
            to_event TEXT,
            type TEXT,
            rationale TEXT,
            confidence REAL,
            source_hash TEXT,
            evidence TEXT,
            strength TEXT
        );
        CREATE TABLE evid_docs(
            hash TEXT PRIMARY KEY,
            path TEXT,
            content TEXT,
            ingested_at TEXT
        );
        """
    )
    if with_evid_doc is not None:
        doc_hash, doc_path, doc_content = with_evid_doc
        conn.execute(
            "INSERT INTO evid_docs VALUES(?, ?, ?, ?)",
            (doc_hash, doc_path, doc_content, "2026-08-01T00:00:00+00:00"),
        )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# 1. 配置与 v201_compat 冻结基线一致性
# ---------------------------------------------------------------------------


def test_settings_safe_summary_exposes_all_1a_1b_fields():
    settings = JVSSettings()
    summary = settings.safe_summary()
    expected_keys = {
        "v201_compat",
        "fts_max_terms",
        "default_year",
        "lexical_full_scan_limit",
        "min_bigram",
        "lexical_relaxed_gate",
        "enable_chunk_injection",
        "enable_chunk_retrieval",
        "chunk_top_k",
        "chunk_max_chars",
        "chunk_privacy_filter",
    }
    assert expected_keys.issubset(summary.keys())
    assert summary["v201_compat"] is False
    assert summary["fts_max_terms"] == 64
    assert summary["default_year"] == 2026
    assert summary["lexical_full_scan_limit"] == 500
    assert summary["lexical_relaxed_gate"] is False
    assert summary["chunk_privacy_filter"] is True


def test_v201_compat_matches_frozen_c01_baseline_exactly(tmp_path: Path, assets_dir: Path):
    """验证 JVSSettings(v201_compat=True) 在 C01 上与 v2.0.1 冻结基线 40/40 逐题完全一致。"""
    repo_root = Path(__file__).resolve().parents[1]
    c01_dir = repo_root / "benchmarks" / "data" / "c01"
    baseline_path = repo_root / "benchmarks" / "baselines" / "v2.0.1" / "c01_offline_answers.jsonl"

    events = [
        Event.model_validate_json(ln)
        for ln in (c01_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    from jvs.domain.models import CausalEdge

    edges = [
        CausalEdge.model_validate_json(ln)
        for ln in (c01_dir / "edges.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    questions = [
        Question.model_validate_json(ln)
        for ln in (c01_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    baseline_by_qid = {
        row["qid"]: row
        for row in (
            json.loads(ln)
            for ln in baseline_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        )
    }

    corpus_idx = ReadOnlyCorpusIndex.from_directory(
        c01_dir / "corpus", manifest_path=c01_dir / "manifest.json"
    )
    db_path = tmp_path / "c01_compat.db"
    settings = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        v201_compat=True,
        qa_reverse_types=("cause", "trigger", "supersede"),  # 即使传入新值也应被 v201_compat 冻结
    )
    with CausalEngine(db_path, settings=settings, corpus_index=corpus_idx) as engine:
        engine.init()
        engine.ingest_events(events)
        engine.ingest_edges(edges, apply_gate=False)
        for q in questions:
            q_infer = Question(qid=q.qid, question=q.question)
            prep = engine.prepare_qa(q_infer)
            ans = engine.ask(q_infer, use_llm=False)
            ref = baseline_by_qid[q.qid]
            assert prep.source_chunks == []
            assert ans.anchors == ref["anchors"], f"{q.qid} anchors mismatch"
            assert ans.prompt_sha256 == ref["prompt_sha256"], f"{q.qid} prompt sha mismatch"
            assert ans.answer_text == ref["answer_text"], f"{q.qid} answer text mismatch"


# ---------------------------------------------------------------------------
# 2. 阶段 1A：长问句 4-gram、FTS 超 24 词、内嵌日期解析与独立消融开关
# ---------------------------------------------------------------------------


def test_long_query_keywords_and_fts_terms_not_truncated(tmp_path: Path):
    long_q = (
        "在2026年春季架构复盘会议上关于支付网关核心路由组件升级到v1.2版本并且引入Kafka"
        "将接口平均延迟压降到300ms以内之后最终敲定的灰度回滚策略与熔断阈值到底是什么？"
    )
    assert len(long_q) > 40

    # 旧逻辑被 7/6/5-gram 填满 70 截断至 60，丢失尾部 4-gram 与版本实体词
    old_kws = extract_keywords(long_q, v201_compat=True)
    new_kws = extract_keywords(long_q, v201_compat=False)
    assert "v1.2" in new_kws
    assert "v1" not in new_kws  # 复合词 v1.2 不应拆出残片 v1
    assert "Kafka" in new_kws
    assert "300ms" in new_kws
    assert "熔断阈值" in new_kws
    assert "熔断阈值" not in old_kws

    # FTS5 词项：旧 24 词上限丢掉句尾“熔断阈”/“断阈值”，新默认 64 词完整保留
    old_terms = _extract_trigram_terms(long_q, legacy_compat=True)
    new_terms = _extract_trigram_terms(long_q, max_terms=64, legacy_compat=False)
    assert len(old_terms) == 24
    assert len(new_terms) > 24
    assert "v1.2" in new_terms
    assert "熔断阈" in new_terms
    assert "熔断阈" not in old_terms

    # 实库验证 FTS5 能通过句尾关键词命中目标事件
    db = tmp_path / "long_fts.db"
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(
                    id="E_TAIL",
                    ts="2026-08-01",
                    subject="网关熔断",
                    action="设定",
                    object="熔断阈值",
                    after="连续错误率超5%",
                ),
                Event(
                    id="E_NOISE",
                    ts="2026-08-01",
                    subject="办公环境",
                    action="更换",
                    object="照明灯具",
                ),
            ]
        )
        old_hits = store.search_fts(long_q, limit=5, legacy_compat=True)
        new_hits = store.search_fts(long_q, limit=5, max_terms=64, legacy_compat=False)
        assert [ev.id for ev, _ in old_hits] == []
        assert [ev.id for ev, _ in new_hits] == ["E_TAIL"]


def test_default_year_and_unknown_ts_embedded_date_ranking(tmp_path: Path):
    assert extract_question_date("8月29日安排", default_year=2025) == "2025-08-29"
    assert extract_question_date("8月29日安排", default_year=None) is None
    assert extract_question_date("上周(8-21)评审结论", default_year=2026) == "2026-08-21"
    assert (
        extract_question_date("上周(8-21)评审结论", default_year=2026, legacy_compat=True)
        is None
    )
    assert extract_question_date("99月99日非法日期", default_year=2026) is None

    ev_unknown_near = Event(
        id="E_UNK",
        ts="unknown",
        type="change",
        subject="临时账号",
        action="生效",
        object="权限策略",
        after="有效期至 9 月 1 日",
    )
    ev_dated_far = Event(
        id="E_FAR",
        ts="2026-04-01",
        type="change",
        subject="临时账号",
        action="生效",
        object="权限策略",
        after="旧版初始配置",
    )
    assert date_distance_days(ev_unknown_near, "2026-09-01", parse_text_date=True) == 0
    assert date_distance_days(ev_unknown_near, "2026-09-01", parse_text_date=False) is None

    db = tmp_path / "embedded_date.db"
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events([ev_dated_far, ev_unknown_near])

        ret_v21 = HybridRetriever(store, settings=JVSSettings(db_path=db, default_year=2026))
        hits_v21 = ret_v21.retrieve("9月1日临时账号权限策略生效情况", k=2)
        assert hits_v21[0].event.id == "E_UNK"
        assert hits_v21[0].date_distance_days == 0

        ret_compat = HybridRetriever(store, settings=JVSSettings(db_path=db, v201_compat=True))
        hits_compat = ret_compat.retrieve("9月1日临时账号权限策略生效情况", k=2)
        # 兼容模式下 ts=unknown 无法解析内嵌日期，date_distance_days 为 None
        unk_hit = next(h for h in hits_compat if h.event.id == "E_UNK")
        assert unk_hit.date_distance_days is None


def test_lexical_relaxed_gate_is_independent_ablation_arm(tmp_path: Path):
    """验证 lexical_relaxed_gate 默认 False，仅在开启且非 v201_compat 时放宽短事件准入。"""
    db = tmp_path / "relaxed_gate.db"
    events = [
        # 极短事件：与查询只有 2 个 2-gram 重合（"灰度"、"白名"），无 3-gram/4-gram 重合
        Event(
            id="E_SHORT",
            ts="2026-08-10",
            type="change",
            subject="灰度",
            action="设",
            object="白名",
        ),
        # 强命中事件：确保不会触发全空时的 2-gram 最后兜底
        Event(
            id="E_OTHER",
            ts="2026-08-11",
            type="change",
            subject="灰度策略方案",
            action="更新",
            object="全量发布流程说明",
        ),
    ]
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(events)
        # 模拟无 FTS5 环境以纯观测 _lexical_rank 准入差异
        conn = store.connect()
        conn.execute("DROP TABLE events_fts")
        conn.commit()

        q = "灰度策略方案与白名控制说明"
        ret_strict = HybridRetriever(
            store,
            settings=JVSSettings(db_path=db, lexical_relaxed_gate=False, min_bigram=6),
        )
        strict_ids = [h.event.id for h in ret_strict.retrieve(q, k=5)]
        assert "E_OTHER" in strict_ids
        assert "E_SHORT" not in strict_ids

        ret_relaxed = HybridRetriever(
            store,
            settings=JVSSettings(db_path=db, lexical_relaxed_gate=True, min_bigram=6),
        )
        relaxed_ids = [h.event.id for h in ret_relaxed.retrieve(q, k=5)]
        assert "E_SHORT" in relaxed_ids

        # v201_compat=True 强制冻结关闭 lexical_relaxed_gate
        ret_compat = HybridRetriever(
            store,
            settings=JVSSettings(
                db_path=db, v201_compat=True, lexical_relaxed_gate=True, min_bigram=6
            ),
        )
        compat_ids = [h.event.id for h in ret_compat.retrieve(q, k=5)]
        assert "E_SHORT" not in compat_ids


# ---------------------------------------------------------------------------
# 3. 10k 候选池限流：FTS 可用大库零次调用 list_events()
# ---------------------------------------------------------------------------


def test_large_db_candidate_pool_never_calls_list_events(tmp_path: Path, monkeypatch):
    db = tmp_path / "large_pool.db"
    events = [
        Event(
            id=f"E{i:04d}",
            ts=f"2026-08-{(i % 28) + 1:02d}",
            type="change",
            subject=f"服务组件{i}",
            action="调整",
            object=f"参数{i}",
            after=f"数值{i}",
        )
        for i in range(60)
    ]
    events[42] = Event(
        id="E0042",
        ts="2026-08-21",
        type="decision",
        subject="风控网关连接池",
        action="扩容",
        object="最大连接数",
        before="20",
        after="120",
        reason="大促峰值压测等待飙升",
    )
    events[43] = Event(
        id="E0043",
        ts="2026-08-22",
        type="bugfix",
        subject="异常查单",
        action="修复",
        object="补偿任务",
    )

    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(events)
        assert store.event_count() == 60

        list_calls = 0
        orig_list = store.list_events

        def _spy_list_events():
            nonlocal list_calls
            list_calls += 1
            return orig_list()

        monkeypatch.setattr(store, "list_events", _spy_list_events)

        # lexical_full_scan_limit=20 < 60 -> 必须走 FTS 候选池限流，0 次调用 list_events()
        settings = JVSSettings(db_path=db, lexical_full_scan_limit=20)
        retriever = HybridRetriever(store, settings=settings)

        hits = retriever.retrieve("风控网关连接池为什么扩容到120？", k=5)
        assert list_calls == 0
        assert hits and hits[0].event.id == "E0042"

        # 2 字极短查询（无 3-gram）也必须走受限 LIKE 兜底，仍保持 0 次 list_events()
        short_hits = retriever.retrieve("查单", k=3)
        assert list_calls == 0
        assert any(h.event.id == "E0043" for h in short_hits)

        # 当 v201_compat=True 时，应回退走旧的全表扫描路径
        compat_ret = HybridRetriever(
            store, settings=JVSSettings(db_path=db, v201_compat=True, lexical_full_scan_limit=20)
        )
        compat_ret.retrieve("风控网关连接池", k=3)
        assert list_calls == 1


# ---------------------------------------------------------------------------
# 4. 组合根全链路配置透传（CausalEngine / CLI / MCP）
# ---------------------------------------------------------------------------


def test_composition_roots_propagate_settings_sdk_cli_mcp(
    tmp_path: Path,
    assets_dir: Path,
    monkeypatch,
):
    db = tmp_path / "wiring.db"
    raw_doc = (
        "# 2026-08-26 星云技术群\n\n"
        "陈:「这次上的版本是 v2.0 吧？」\n"
        "张总:「不是，是 v1.2，从 v1.1 升上来的。」\n"
    )
    doc_hash = hashlib.sha256(raw_doc.encode("utf-8")).hexdigest()
    ev = Event(
        id="E_VER",
        ts="2026-08-26",
        type="change",
        subject="本次上线版本",
        action="升级",
        object="v1.2",
        before="v1.1",
        after="v1.2",
        source_hash=doc_hash,
    )
    chunks = chunk_source_text(raw_doc, source_hash=doc_hash, corpus="星云技术群")
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events([ev])
        store.ingest_chunks(chunks)

    # 1) SDK (CausalEngine) 透传 enable_chunk_retrieval 与 v201_compat
    with CausalEngine(
        db,
        settings=JVSSettings(db_path=db, assets_dir=assets_dir, enable_chunk_retrieval=True),
        read_only=True,
    ) as eng_on:
        hits_on = eng_on.search("v2.0 版本是不是记混了", k=3)
        assert hits_on and hits_on[0].event.id == "E_VER"
        assert hits_on[0].chunk_rank == 1

    with CausalEngine(
        db,
        settings=JVSSettings(db_path=db, assets_dir=assets_dir, enable_chunk_retrieval=False),
        read_only=True,
    ) as eng_off:
        hits_off = eng_off.search("v2.0", k=3)
        assert hits_off == []

    # 2) CLI 透传 --v201-compat 与 JVS_* 环境变量
    runner = CliRunner()
    r_v21 = runner.invoke(cli_app, ["graph", "search", "v2.0", "--db", str(db), "--json"])
    assert r_v21.exit_code == 0
    assert len(json.loads(r_v21.stdout)) == 1

    r_compat = runner.invoke(
        cli_app, ["graph", "search", "v2.0", "--db", str(db), "--v201-compat", "--json"]
    )
    assert r_compat.exit_code == 0
    assert json.loads(r_compat.stdout) == []

    monkeypatch.setenv("JVS_ENABLE_CHUNK_RETRIEVAL", "false")
    r_env_off = runner.invoke(cli_app, ["graph", "search", "v2.0", "--db", str(db), "--json"])
    assert r_env_off.exit_code == 0
    assert json.loads(r_env_off.stdout) == []
    monkeypatch.delenv("JVS_ENABLE_CHUNK_RETRIEVAL")

    # 3) MCP 透传 settings 与 corpus_index
    server_on = create_mcp_server(
        db,
        settings=JVSSettings(db_path=db, assets_dir=assets_dir, enable_chunk_retrieval=True),
        read_only=True,
    )
    server_off = create_mcp_server(
        db,
        settings=JVSSettings(db_path=db, assets_dir=assets_dir, enable_chunk_retrieval=False),
        read_only=True,
    )

    async def _call_mcp():
        res_on = await server_on.call_tool("causal_search", {"query": "v2.0", "k": 3})
        payload_on = json.loads(res_on.content[0].text)
        assert payload_on["count"] == 1
        assert payload_on["hits"][0]["chunk_rank"] == 1

        res_off = await server_off.call_tool("causal_search", {"query": "v2.0", "k": 3})
        payload_off = json.loads(res_off.content[0].text)
        assert payload_off["count"] == 0

    asyncio.run(_call_mcp())


# ---------------------------------------------------------------------------
# 5. 阶段 1B：合批感知切片、双轨入库、四级回表链与第四路 Chunk-to-Event RRF
# ---------------------------------------------------------------------------


def test_batch_aware_chunk_source_text_and_edge_cases():
    assert chunk_source_text("", source_hash="a" * 64) == []
    assert chunk_source_text("   \n\n  ", source_hash="a" * 64) == []

    batch_md = (
        "# 2026-05-08 周会\n\n"
        "张总:「查支付状态接口延迟先优化到 300ms。」\n"
        "陈:「明白，先走从库观察。」\n\n"
        "# 2026-05-27 周会\n\n"
        "陈:「查支付状态已经切到主库了，从库延迟高。」\n"
        "王工:「蓝绿两套环境，蓝色是旧、绿色是新，我标清楚。」\n\n"
        "张总:「另外把支付订单消息先接到 Kafka，压测目标进一步下调到 250ms。」\n\n"
        "李琳:「第三方支付回调超时时间统一设为 5 秒，超时走主动查单补偿。」\n"
    )
    digest = hashlib.sha256(batch_md.encode("utf-8")).hexdigest()
    chunks = chunk_source_text(
        batch_md,
        source_hash=digest,
        corpus="周会合批",
        path="batch.md",
        max_chunk_chars=100,
    )
    assert len(chunks) >= 3
    # 合批多场景严格分离，每块继承对应场景日期与确定性 chunk_id
    assert chunks[0].ts == "2026-05-08"
    assert chunks[0].chunk_id == f"{digest[:12]}:0"
    assert all(ch.ts == "2026-05-27" for ch in chunks[1:])
    assert all("# 2026-05-27 周会" in ch.content for ch in chunks[1:])
    for idx, ch in enumerate(chunks):
        assert ch.chunk_index == idx
        assert ch.chunk_id == f"{digest[:12]}:{idx}"
        assert 0 <= ch.char_start <= ch.char_end <= len(batch_md)

    # 无标点超长文本切分不死循环且尊重长度上限
    long_flat = "甲" * 600
    flat_chunks = chunk_source_text(long_flat, source_hash="b" * 64, max_chunk_chars=100)
    assert len(flat_chunks) == 6
    assert all(len(c.content) <= 100 for c in flat_chunks)


def test_ingest_text_dual_track_and_prompt_injection(tmp_path: Path, assets_dir: Path):
    db = tmp_path / "dual_track.db"
    raw_text = (
        "# 2026-08-26 技术群\n\n"
        "陈:「这次上线的不是 v2.0 吗？」\n"
        "张总:「记混了，是 v1.2，从 v1.1 升级上来。」\n"
    )
    fake_llm = FakeLLMClient(
        structured_responses=[
            ExtractedEventsBatch(
                events=[
                    ExtractedEventItem(
                        ts="2026-08-26",
                        type="change",
                        subject="本次上线版本",
                        action="升级",
                        object="v1.2",
                        before="v1.1",
                        after="v1.2",
                        confidence=0.95,
                    )
                ]
            )
        ]
    )
    settings = JVSSettings(db_path=db, assets_dir=assets_dir)
    with CausalEngine(db, settings=settings, llm_client=fake_llm) as engine:
        res = engine.ingest_text(raw_text, corpus="技术群", path="chat.md", judge_edges=False)
        assert res["extracted_events"] == 1
        assert res["evidence_docs_inserted"] == 1
        assert res["chunks_inserted"] >= 1

        st = engine.stats()
        assert st["events"] == 1
        assert st["evidence_docs"] == 1
        assert st["source_chunks"] >= 1
        assert st["chunks_fts_indexed"] is True

        # 第四路 Chunk-to-Event RRF：事件表无 v2.0，仅凭原文切片召回事件并把原文切片注入 Prompt
        hits = engine.search("陈是不是把版本误记成了 v2.0？", k=3)
        assert hits and hits[0].event.id == "E001"
        assert hits[0].chunk_rank == 1

        prep = engine.prepare_qa("陈是不是把版本误记成了 v2.0？")
        assert len(prep.source_chunks) >= 1
        assert "v2.0" in prep.prompt
        assert "原文证据切片" in prep.prompt


def test_four_tier_fallback_chain_and_legacy_readonly_immutability(
    tmp_path: Path,
    assets_dir: Path,
):
    """严格验证四级回表链（source_chunks -> evid_docs -> ReadOnlyCorpusIndex -> []）与只读保护。"""
    # --- 二级回表：无 source_chunks 表，但有 evid_docs 表 ---
    doc_text = "# 2026-07-01 周会\n\n张总:「老订单表数据量大约 200 万条，采用白名单灰度。」\n"
    doc_hash = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
    db_l2 = tmp_path / "legacy_l2.db"
    _build_legacy_readonly_db(db_l2, with_evid_doc=(doc_hash, "0701.md", doc_text))
    conn = sqlite3.connect(db_l2)
    conn.execute(
        "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "E_L2",
            "2026-07-01",
            "decision",
            "老订单迁移",
            "采用",
            "白名单灰度",
            None,
            "白名单一期",
            0.9,
            doc_hash,
            "high",
            "周会#doc",
        ),
    )
    conn.commit()
    conn.close()
    l2_before = db_l2.read_bytes()

    with CausalEngine(
        db_l2, settings=JVSSettings(db_path=db_l2, assets_dir=assets_dir), read_only=True
    ) as eng_l2:
        st = eng_l2.stats()
        assert st["source_chunks"] == 0
        assert st["chunks_fts_indexed"] is False
        assert st["fts5_indexed"] is False
        hits = eng_l2.search("200 万条", k=3)
        assert hits and hits[0].event.id == "E_L2"
        prep = eng_l2.prepare_qa("老订单表数据量大约是多少？")
        assert len(prep.source_chunks) == 1
        assert "200 万条" in prep.source_chunks[0].content
    assert db_l2.read_bytes() == l2_before

    # --- 三级回表：无 source_chunks、evid_docs=0、无 FTS/reason 列 + 只读外部语料（含合批） ---
    corpus_dir = tmp_path / "ext_corpus"
    corpus_dir.mkdir()
    f1 = corpus_dir / "2026-05-08-周会.md"
    f2 = corpus_dir / "2026-05-27-周会.md"
    f1.write_text("# 2026-05-08 周会\n\n张总:「延迟目标先定 300ms。」\n", encoding="utf-8")
    f2.write_text(
        "# 2026-05-27 周会\n\n王工:「蓝绿环境蓝色是旧、绿色是新，版本误记为 v2.0 实为 v1.2。」\n",
        encoding="utf-8",
    )
    batch_bytes = f1.read_bytes() + b"\n\n" + f2.read_bytes()
    batch_hash = hashlib.sha256(batch_bytes).hexdigest()

    db_l3 = tmp_path / "legacy_l3.db"
    _build_legacy_readonly_db(db_l3, with_evid_doc=None)
    conn3 = sqlite3.connect(db_l3)
    conn3.execute(
        "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "E_0508",
            "2026-05-08",
            "decision",
            "接口延迟目标",
            "定为",
            "300ms",
            None,
            "300ms",
            0.9,
            batch_hash,
            "high",
            "batch",
        ),
    )
    conn3.execute(
        "INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "E_0527",
            "2026-05-27",
            "change",
            "蓝绿发布环境",
            "采用",
            "蓝绿发布",
            None,
            "v1.2",
            0.9,
            batch_hash,
            "high",
            "batch",
        ),
    )
    conn3.commit()
    conn3.close()
    l3_before = db_l3.read_bytes()

    corpus_idx = ReadOnlyCorpusIndex.from_directory(
        corpus_dir,
        batch_specs=[{"files": [f1.name, f2.name], "sha256": batch_hash}],
    )
    with CausalEngine(
        db_l3,
        settings=JVSSettings(db_path=db_l3, assets_dir=assets_dir, chunk_top_k=1),
        read_only=True,
        corpus_index=corpus_idx,
    ) as eng_l3:
        # 通过第四路检索原文独有词“蓝色是旧”/“v2.0”召回 05-27 事件
        hits = eng_l3.search("蓝色是旧 还是绿色是新 v2.0", k=2)
        assert hits and hits[0].event.id == "E_0527"
        assert hits[0].chunk_rank is not None
        # 合批精排：锚点是 05-27，top_k=1 必须精准挑出 2026-05-27 切片并剔除 2026-05-08 噪音
        prep = eng_l3.prepare_qa("蓝色是旧 还是绿色是新？")
        assert len(prep.source_chunks) == 1
        assert prep.source_chunks[0].ts == "2026-05-27"
        assert "蓝色是旧" in prep.source_chunks[0].content
        assert "300ms" not in prep.source_chunks[0].content
    # 严守红线：只读旧库一字节未改，且无 WAL/SHM 旁路文件
    assert db_l3.read_bytes() == l3_before
    assert not (tmp_path / "legacy_l3.db-wal").exists()

    # --- 四级退化：无 source_chunks、无 evid_docs、无 corpus_index -> 静默返回 [] 零报错 ---
    with CausalEngine(
        db_l3,
        settings=JVSSettings(db_path=db_l3, assets_dir=assets_dir),
        read_only=True,
        corpus_index=None,
    ) as eng_l4:
        prep_l4 = eng_l4.prepare_qa("蓝绿发布")
        assert prep_l4.source_chunks == []
        assert "原文证据切片" not in prep_l4.prompt
    assert db_l3.read_bytes() == l3_before


def test_chunk_to_event_prunes_unrelated_sibling_events(tmp_path: Path):
    """同一天的短文档包含两个无关议题时，第四路不得把无关邻居事件串台投影进 Top 锚点。"""
    doc = (
        "# 2026-08-29 技术群\n\n"
        "陈:「今晚值班表确认由小李负责应急响应。」\n"
        "王工:「旧版测试集群已经完成下线清理。」\n"
    )
    h = hashlib.sha256(doc.encode("utf-8")).hexdigest()
    db = tmp_path / "prune.db"
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(
                    id="E_DUTY",
                    ts="2026-08-29",
                    type="assign",
                    subject="今晚值班表",
                    action="指派",
                    object="小李应急响应",
                    source_hash=h,
                ),
                Event(
                    id="E_CLUSTER",
                    ts="2026-08-29",
                    type="change",
                    subject="旧版测试集群",
                    action="下线",
                    object="清理资源",
                    source_hash=h,
                ),
            ]
        )
        store.ingest_chunks(chunk_source_text(doc, source_hash=h))
        ret = HybridRetriever(store, settings=JVSSettings(db_path=db))
        hits = ret.retrieve("今晚值班表是谁负责？", k=5)
        assert [h.event.id for h in hits] == ["E_DUTY"]


# ---------------------------------------------------------------------------
# 6. 切片级隐私守卫与 PrivacyGate Fail-Closed 不降级验证
# ---------------------------------------------------------------------------


def test_chunk_privacy_guard_prevents_preflight_avalanche_without_weakening_fail_closed(
    tmp_path: Path,
    assets_dir: Path,
):
    db = tmp_path / "priv_chunks.db"
    # 运行时拼接构造敏感项，避免触发仓库静态秘钥扫描
    fake_url = "https://" + "internal-gw.local/admin"
    fake_token = "sk-" + "9x8y7z6w" * 3
    clean_hash = "c" * 64
    dirty_hash = "d" * 64

    ev_clean = Event(
        id="E_CLEAN",
        ts="2026-08-20",
        type="decision",
        subject="缓存降级策略",
        action="启用",
        object="本地兜底开关",
        after="超时自动回退",
        source_hash=clean_hash,
    )
    ev_dirty_src = Event(
        id="E_DIRTY_SRC",
        ts="2026-08-21",
        type="change",
        subject="缓存降级策略",
        action="调整",
        object="控制台地址",
        after="仅限内网访问",
        source_hash=dirty_hash,
    )
    ch_clean = SourceChunk(
        chunk_id=f"{clean_hash[:12]}:0",
        source_hash=clean_hash,
        chunk_index=0,
        ts="2026-08-20",
        content="# 2026-08-20 周会\n缓存降级策略启用本地兜底开关，超时自动回退。",
    )
    ch_dirty_url = SourceChunk(
        chunk_id=f"{dirty_hash[:12]}:0",
        source_hash=dirty_hash,
        chunk_index=0,
        ts="2026-08-21",
        content=f"# 2026-08-21 周会\n缓存降级策略控制台迁至 {fake_url} 仅内网访问。",
    )
    ch_dirty_key = SourceChunk(
        chunk_id=f"{dirty_hash[:12]}:1",
        source_hash=dirty_hash,
        chunk_index=1,
        ts="2026-08-21",
        content=f"# 2026-08-21 周会\n缓存降级策略调试密钥临时配置为 {fake_token}。",
    )

    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events([ev_clean, ev_dirty_src])
        store.ingest_chunks([ch_clean, ch_dirty_url, ch_dirty_key])

    q_file = tmp_path / "qs.jsonl"
    q_file.write_text(
        json.dumps({"qid": "Q1", "question": "缓存降级策略启用了什么开关？"}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    # 1) chunk_privacy_filter=True：剔除含 URL/key 的脏切片，保留干净切片，preflight 通过
    gate_default = PrivacyGate(enabled=True, allow_urls=False)
    llm_ok = FakeLLMClient(privacy_gate=gate_default)
    cfg_filter_on = JVSSettings(
        db_path=db,
        assets_dir=assets_dir,
        chunk_privacy_filter=True,
        chunk_top_k=4,
    )
    with CausalEngine(
        db,
        settings=cfg_filter_on,
        read_only=True,
        llm_client=llm_ok,
        privacy_gate=gate_default,
    ) as eng_on:
        prep = eng_on.prepare_qa("缓存降级策略启用了什么开关？")
        assert len(prep.source_chunks) == 1
        assert prep.source_chunks[0].chunk_id == ch_clean.chunk_id
        assert prep.filtered_chunks_count == 2
        assert fake_url not in prep.prompt
        assert fake_token not in prep.prompt

        meta, rc = eng_on.run_qa_batch(q_file, tmp_path / "out_ok", use_llm=True)
        assert rc == EXIT_OK
        assert meta.blocked == []
        assert len(llm_ok.calls) == 1

    # 2) chunk_privacy_filter=False：脏切片入 Prompt -> 最终被 Fail-Closed 闸门拦死，0 次 LLM 调用
    llm_blk = FakeLLMClient(privacy_gate=gate_default)
    cfg_filter_off = JVSSettings(
        db_path=db,
        assets_dir=assets_dir,
        chunk_privacy_filter=False,
        chunk_top_k=4,
    )
    with CausalEngine(
        db,
        settings=cfg_filter_off,
        read_only=True,
        llm_client=llm_blk,
        privacy_gate=gate_default,
    ) as eng_off:
        meta_blk, rc_blk = eng_off.run_qa_batch(q_file, tmp_path / "out_blk", use_llm=True)
        assert rc_blk == EXIT_INPUT_OR_REFUSED
        assert meta_blk.status == "refused_privacy"
        assert len(meta_blk.blocked) == 1
        assert len(llm_blk.calls) == 0

    # 3) allow_urls=True 时仅放行内部 URL 切片，仍剔除含密钥切片
    gate_allow_url = PrivacyGate(enabled=True, allow_urls=True)
    with CausalEngine(
        db,
        settings=cfg_filter_on,
        read_only=True,
        privacy_gate=gate_allow_url,
    ) as eng_url:
        prep_url = eng_url.prepare_qa("缓存降级策略启用了什么开关？")
        kept_ids = {c.chunk_id for c in prep_url.source_chunks}
        assert ch_clean.chunk_id in kept_ids
        assert ch_dirty_url.chunk_id in kept_ids
        assert ch_dirty_key.chunk_id not in kept_ids
        assert prep_url.filtered_chunks_count == 1

    # 4) 问题本身含敏感密钥时，即使 chunk_privacy_filter=True，最终闸门依然 Fail-Closed 拒发
    with (
        CausalEngine(
            db,
            settings=cfg_filter_on,
            read_only=True,
            llm_client=FakeLLMClient(privacy_gate=gate_default),
            privacy_gate=gate_default,
        ) as eng_q_dirty,
        pytest.raises(PrivacyBlocked),
    ):
        eng_q_dirty.ask(f"缓存降级策略与 {fake_token} 有关吗？", use_llm=True)

    # 5) PrivacyGate 初始化失败（缺失强制词表）时，切片过滤也严格 Fail-Closed 抛出 PrivacyBlocked
    broken_gate = PrivacyGate(
        names_path=tmp_path / "missing_names.json", require_names=True, enabled=True
    )
    with (
        CausalEngine(
            db,
            settings=cfg_filter_on,
            read_only=True,
            privacy_gate=broken_gate,
        ) as eng_broken,
        pytest.raises(PrivacyBlocked),
    ):
        eng_broken.prepare_qa("缓存降级策略启用了什么开关？")


# ---------------------------------------------------------------------------
# 7. 边界回归：英文句末标点边界、非法日期防护、层级标题切分、混合存储、隐私递补与事务原子性
# ---------------------------------------------------------------------------


def test_ascii_boundary_allows_trailing_period_while_blocking_partial_versions(tmp_path: Path):
    """验证句末英文句号不阻断实体/版本号匹配，同时继续阻断 v1->v1.2 / v2->v20 / 5s->15s 误匹配。"""
    assert _token_in_text_boundary("v1.2", "upgraded to v1.2.") is True
    assert _token_in_text_boundary("kafka", "we migrated to kafka.") is True
    assert _token_in_text_boundary("300ms", "target latency is 300ms.") is True
    assert _token_in_text_boundary("v1", "upgraded to v1.2") is False
    assert _token_in_text_boundary("2", "upgraded to v1.2") is False
    assert _token_in_text_boundary("v2", "upgraded to v20") is False
    assert _token_in_text_boundary("5s", "timeout is 15s.") is False

    # 端到端无 FTS 词面检索：英文句末带 `.` 的事件必须被精准命中
    db = tmp_path / "en_dot.db"
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(
                    id="E_DOT",
                    ts="2026-08-10",
                    type="change",
                    subject="gateway",
                    action="upgraded",
                    object="to v1.2.",
                    after="migrated to Kafka.",
                ),
                Event(
                    id="E_OTHER",
                    ts="2026-08-11",
                    type="change",
                    subject="office",
                    action="replaced",
                    object="lamp.",
                ),
            ]
        )
        conn = store.connect()
        conn.execute("DROP TABLE events_fts")
        conn.commit()
        ret = HybridRetriever(store, settings=JVSSettings(db_path=db))
        hits = ret.retrieve("Why did we upgrade to v1.2 with Kafka?", k=2)
        assert hits and hits[0].event.id == "E_DOT"


def test_date_parsing_invalid_dates_explicit_year_and_digit_boundary():
    """非法日期不得回退为 15 日，显式中文年份不得被 default_year 覆写，数字粘连不得误截。"""
    assert extract_question_date("2月30日发生了什么？", default_year=2026) is None
    assert extract_question_date("2026-02-30发生了什么？", default_year=2026) is None
    assert extract_question_date("2025年8月29日安排", default_year=2026) == "2025-08-29"
    assert extract_question_date("2026/08/29 评审结论", default_year=2025) == "2026-08-29"
    assert extract_embedded_dates("order 2026-08-291 done", default_year=2026) == []
    assert extract_embedded_dates("2025年8月29日完成", default_year=2026) == ["2025-08-29"]


def test_chunk_source_text_nested_headings_alt_dates_crlf_and_english_word_boundaries():
    """验证层级标题日期继承、非标准日期格式、CRLF 偏移与英文长段词边界不腰斩。"""
    md_nested = (
        "# 2026-05-27 架构周会\r\n\r\n"
        "## 议题一：支付状态\r\n"
        "陈:「查支付状态已经切到主库了。」\r\n\r\n"
        "## 议题二：消息队列\r\n"
        "张总:「先把订单消息接到 Kafka。」\r\n"
    )
    chunks = chunk_source_text(md_nested, source_hash="a" * 64, max_chunk_chars=200)
    # 父标题无正文且有子标题时不再产出空壳切片，子标题均继承父级 2026-05-27 与父场景头
    assert len(chunks) == 2
    assert all(c.ts == "2026-05-27" for c in chunks)
    assert all("# 2026-05-27 架构周会" in c.content for c in chunks)
    assert all(0 <= c.char_start <= c.char_end <= len(md_nested) for c in chunks)

    for hdr in (
        "# 2026/05/27 周会\n\n正文",
        "# 2026.5.27 周会\n\n正文",
        "# 2026年5月27日 周会\n\n正文",
    ):
        chs = chunk_source_text(hdr, source_hash="b" * 64)
        assert len(chs) == 1 and chs[0].ts == "2026-05-27"

    en_long = (
        "We upgraded the payment gateway service to version v1.2 with Kubernetes deployment "
        "and Kafka messaging pipeline for latency reduction " * 3
    )
    en_chunks = chunk_source_text(en_long, source_hash="c" * 64, max_chunk_chars=110)
    assert len(en_chunks) >= 3
    assert all(len(c.content) <= 110 for c in en_chunks)
    # 词边界回溯不应将关键单词腰斩
    joined_words = {w for c in en_chunks for w in c.content.split()}
    assert "upgraded" in joined_words
    assert "Kubernetes" in joined_words
    assert "v1.2" in joined_words


def test_privacy_filter_backfills_clean_chunks_up_to_top_k(tmp_path: Path, assets_dir: Path):
    """chunk_top_k=1 时若第 1 名切片命中隐私被剔除，必须自动递补干净的第 2 名高相关切片。"""
    db = tmp_path / "priv_backfill.db"
    fake_url = "https://" + "internal.local/admin"
    h = "f" * 64
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(
                    id="E1",
                    ts="2026-08-01",
                    type="change",
                    subject="缓存策略",
                    action="启用",
                    object="开关",
                    source_hash=h,
                )
            ]
        )
        store.ingest_chunks(
            [
                SourceChunk(
                    chunk_id=f"{h[:12]}:0",
                    source_hash=h,
                    chunk_index=0,
                    ts="2026-08-01",
                    content=f"# 2026-08-01\n缓存策略开关后台地址 {fake_url} 已上线。",
                ),
                SourceChunk(
                    chunk_id=f"{h[:12]}:1",
                    source_hash=h,
                    chunk_index=1,
                    ts="2026-08-01",
                    content="# 2026-08-01\n缓存策略开关启用本地兜底，超时自动回退。",
                ),
            ]
        )

    gate = PrivacyGate(enabled=True, allow_urls=False)
    cfg = JVSSettings(
        db_path=db,
        assets_dir=assets_dir,
        chunk_top_k=1,
        chunk_privacy_filter=True,
    )
    with CausalEngine(db, settings=cfg, read_only=True, privacy_gate=gate) as eng:
        prep = eng.prepare_qa("缓存策略开关后台地址是什么？")
        assert len(prep.source_chunks) == 1
        assert prep.source_chunks[0].chunk_id == f"{h[:12]}:1"
        assert prep.filtered_chunks_count == 1
        assert fake_url not in prep.prompt


def test_mixed_source_chunks_and_corpus_index_does_not_short_circuit_old_docs(
    tmp_path: Path,
    assets_dir: Path,
):
    """增量双轨库同时挂载只读外部语料时，新文档命中弱词不得短路老文档的专有词第四路召回。"""
    db = tmp_path / "mixed_store.db"
    old_doc = "# 2026-05-01 周会\n\n老文档提到神秘代号 Phoenix99 决定启用。"
    old_h = "1" * 64
    new_doc = "# 2026-09-01 周会\n\n新文档讨论周会安排与日常节奏。"
    new_h = "2" * 64
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(
                    id="E_OLD",
                    ts="2026-05-01",
                    type="decision",
                    subject="核心项目",
                    action="启动",
                    object="一期方案",
                    source_hash=old_h,
                ),
                Event(
                    id="E_NEW",
                    ts="2026-09-01",
                    type="meeting",
                    subject="例会",
                    action="安排",
                    object="周会节奏",
                    source_hash=new_h,
                ),
            ]
        )
        store.ingest_chunks(chunk_source_text(new_doc, source_hash=new_h))

    # 同时验证 ReadOnlyCorpusIndex.from_directory() 能自动发现目录内的 manifest.json
    cdir = tmp_path / "ext_c"
    cdir.mkdir()
    (cdir / "old.md").write_text(old_doc, encoding="utf-8")
    (cdir / "manifest.json").write_text(
        json.dumps({"batch_hashes": [{"files": ["old.md"], "sha256": old_h}]}),
        encoding="utf-8",
    )
    corpus_idx = ReadOnlyCorpusIndex.from_directory(cdir)
    with CausalEngine(
        db,
        settings=JVSSettings(db_path=db, assets_dir=assets_dir),
        read_only=True,
        corpus_index=corpus_idx,
    ) as eng:
        hits = eng.search("周会提到的 Phoenix99 是什么？", k=5)
        assert hits and hits[0].event.id == "E_OLD"
        assert hits[0].chunk_rank == 1


def test_single_scene_schedule_date_not_penalized_and_zero_score_batch_noise_dropped(
    tmp_path: Path,
):
    """单场景文档内发言日 != 日程日不得被误砍 85% 分数；合批 0 分无关场景切片不注入。"""
    db = tmp_path / "scene_date.db"
    h_single = "3" * 64
    h_batch = "4" * 64
    single_doc = "# 2026-08-24 星云技术群\n\n张总:「项目上线改到 2026-08-28，代号 OrionX。」\n"
    batch_doc = (
        "# 2026-05-08 周会\n\n李琳:「茶水间咖啡豆下周补货。」\n\n"
        "# 2026-05-27 周会\n\n王工:「核心网关切换主库查询。」\n"
    )
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(
                    id="E_SCHED",
                    ts="2026-08-28",  # 日程日，不同于发言日 2026-08-24
                    type="schedule",
                    subject="项目上线",
                    action="定于",
                    object="2026-08-28",
                    source_hash=h_single,
                ),
                Event(
                    id="E_BATCH",
                    ts="2026-05-27",
                    type="change",
                    subject="核心网关",
                    action="切换",
                    object="主库查询",
                    source_hash=h_batch,
                ),
            ]
        )
        store.ingest_chunks(chunk_source_text(single_doc, source_hash=h_single))
        store.ingest_chunks(chunk_source_text(batch_doc, source_hash=h_batch))

        ret = HybridRetriever(store, settings=JVSSettings(db_path=db, chunk_top_k=4))
        hits = ret.retrieve("OrionX 什么时候上线？", k=3)
        assert hits and hits[0].event.id == "E_SCHED"
        assert hits[0].chunk_rank == 1

        # 合批文档查“核心网关切换主库查询”，0 分的“咖啡豆”无关场景切片不得被塞入
        chunks = ret.retrieve_chunks_for_events(
            "核心网关切换主库查询", [store.get_event("E_BATCH")], top_k=4
        )
        assert len(chunks) == 1
        assert "核心网关" in chunks[0].content
        assert "咖啡豆" not in chunks[0].content


def test_sqlite_like_escaping_rechunk_idempotency_and_transaction_rollback(tmp_path: Path):
    """验证 LIKE 通配符转义、重切分防脏混合、双轨事务原子回滚与 FTS5 特殊符号。"""
    db = tmp_path / "robust.db"
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(id="E1", ts="2026-08-01", subject="支付网关", action="升级", object="路由"),
                Event(id="E2", ts="2026-08-02", subject="办公系统", action="维护", object="灯具"),
            ]
        )
        # 1) LIKE 通配符转义与多词拆分
        assert store.search_like_fallback("_", limit=10) == []
        assert store.search_like_fallback("%", limit=10) == []
        assert [e.id for e in store.search_like_fallback("支付 路由", limit=10)] == ["E1"]

        # 2) FTS5 特殊符号不崩溃
        for q in ("AND", "OR", "NOT", "*", '"""', "(((", "a:b", "foo\x00bar", '「a"b」'):
            assert isinstance(store.search_fts(q, limit=5), list)
            assert isinstance(store.search_chunks_fts(q, limit=5), list)

        # 3) 同 source_hash 以不同 max_chunk_chars 重入库绝不混合新旧切片
        doc = "# 2026-08-01 周会\n\n" + "\n\n".join(
            f"议题{i}：讨论高并发支付核心链路优化细节。" for i in range(12)
        )
        h = "e" * 64
        c_big = chunk_source_text(doc, source_hash=h, max_chunk_chars=300)
        c_small = chunk_source_text(doc, source_hash=h, max_chunk_chars=100)
        assert len(c_small) > len(c_big)

        s1 = store.ingest_chunks(c_big)
        assert s1["inserted"] == len(c_big)
        s2 = store.ingest_chunks(c_small, replace_existing=False)
        assert s2["inserted"] == 0 and s2["skipped_duplicate"] == len(c_small)
        assert len(store.get_chunks_by_source_hashes([h])) == len(c_big)

        s3 = store.ingest_chunks(c_small, replace_existing=True)
        assert s3["inserted"] == len(c_small)
        assert len(store.get_chunks_by_source_hashes([h])) == len(c_small)

        # 4) ingest_events_and_source 事务中途异常必须完整回滚 evid_docs 与 source_chunks
        rollback_hash = "9" * 64

        def _failing_events():
            yield Event(
                id="E_OK_BEFORE_CRASH",
                ts="2026-08-05",
                subject="测试",
                action="写",
                object="入",
                source_hash=rollback_hash,
            )
            raise RuntimeError("simulated mid-transaction failure")

        with pytest.raises(RuntimeError, match="simulated mid-transaction failure"):
            store.ingest_events_and_source(
                _failing_events(),
                evidence_doc=EvidenceDoc(hash=rollback_hash, path="rb.md", content="回滚内容"),
                chunks=[
                    SourceChunk(
                        chunk_id=f"{rollback_hash[:12]}:0",
                        source_hash=rollback_hash,
                        chunk_index=0,
                        content="回滚切片内容",
                    )
                ],
            )
        assert store.get_event("E_OK_BEFORE_CRASH") is None
        assert store.get_chunks_by_source_hashes([rollback_hash]) == []
        assert store.get_evidence_docs_by_hashes([rollback_hash]) == []


def test_compat_freezes_min_bigram_minimal_store_and_indexed_temporal_neighbors(
    tmp_path: Path,
    monkeypatch,
):
    """验证 v201_compat 冻结 min_bigram、最小 Store 兼容与 temporal_neighbors 索引查询。"""

    class MinimalStore:
        def list_events(self):
            return [
                Event(id="E_MIN", ts="2026-08-01", subject="支付网关", action="升级", object="v1.2")
            ]

        def search_fts(self, query, limit=20):
            return []

    ret_min = HybridRetriever(MinimalStore())
    min_hits = ret_min.retrieve("支付网关升级", k=3)
    assert min_hits and min_hits[0].event.id == "E_MIN"

    db = tmp_path / "compat_and_neighbors.db"
    with SQLiteGraphStore(db) as store:
        store.init_db()
        e1 = Event(
            id="E1", ts="2026-08-10", subject="A", action="do", object="X", corpus="c1"
        )
        e2 = Event(
            id="E2", ts="2026-08-15", subject="B", action="do", object="Y", corpus="c1"
        )
        e3 = Event(
            id="E3", ts="2026-08-12", subject="C", action="do", object="Z", corpus="c2"
        )
        store.ingest_events([e1, e2, e3])

        ret_compat = HybridRetriever(
            store, settings=JVSSettings(db_path=db, v201_compat=True, min_bigram=1)
        )
        assert ret_compat.min_bigram == 6

        # temporal_neighbors 必须走 get_events_by_scope 索引查询，0 次调用 list_events()
        list_calls = 0

        def _forbidden_list():
            nonlocal list_calls
            list_calls += 1
            return []

        monkeypatch.setattr(store, "list_events", _forbidden_list)
        neighbors = HybridRetriever(store, settings=JVSSettings(db_path=db)).temporal_neighbors(
            e1, days=10, limit=5
        )
        assert list_calls == 0
        assert [(d, ev.id) for d, ev in neighbors] == [(5, "E2")]


def test_cli_graph_why_and_search_respect_env_settings(tmp_path: Path):
    """验证 CLI graph why 与 graph search 不因默认选项覆盖 JVS_* 环境变量配置。"""
    db = tmp_path / "cli_env.db"
    with SQLiteGraphStore(db) as store:
        store.init_db()
        store.ingest_events(
            [
                Event(id="E1", ts="2026-08-01", subject="网关", action="变更", object="配置1"),
                Event(id="E2", ts="2026-08-02", subject="网关", action="变更", object="配置2"),
                Event(id="E3", ts="2026-08-03", subject="网关", action="变更", object="配置3"),
            ]
        )
        store.ingest_edges(
            [
                CausalEdge(
                    id="ED1",
                    from_event="E1",
                    to_event="E2",
                    type="cause",
                    strength="weak",
                    confidence=0.8,
                ),
                CausalEdge(
                    id="ED2",
                    from_event="E2",
                    to_event="E3",
                    type="cause",
                    strength="weak",
                    confidence=0.8,
                ),
            ],
            apply_gate=False,
        )

    runner = CliRunner()
    res_why = runner.invoke(
        cli_app,
        ["graph", "why", "E1", "--db", str(db), "--json"],
        env={"JVS_ALLOW_WEAK_EXPAND": "true"},
    )
    assert res_why.exit_code == 0, res_why.output
    edge_ids = [e["edge_id"] for e in json.loads(res_why.stdout)["traversal"]["edges"]]
    assert edge_ids == ["ED1", "ED2"]

    res_search = runner.invoke(
        cli_app,
        ["graph", "search", "网关变更", "--db", str(db), "--json"],
        env={"JVS_ANCHOR_K": "2"},
    )
    assert res_search.exit_code == 0, res_search.output
    assert len(json.loads(res_search.stdout)) == 2
