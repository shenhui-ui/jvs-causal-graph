"""Tests for benchmark evaluation skeleton, paired statistics, and Zero-Peek guard."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from benchmarks.eval_twoarm import (
    STATUS_FAIL,
    STATUS_NOT_RUN,
    STATUS_PASS,
    STATUS_SKIPPED,
    AtomicBlindJudgeVerdict,
    BlindJudgeVerdict,
    build_ablation_arm_specs,
    compare_answer_files,
    compute_paired_stats,
    evaluate_atomic_item,
    load_benchmark_dataset,
    mcnemar_exact_pvalue,
    neutralize_answer_for_blind_eval,
    newcombe_paired_ci,
    render_markdown_report,
    run_ablation_suite,
    run_online_llm_preflight,
    run_online_twoarm_blind_eval,
    summarize_atomic_results,
    to_rel_posix,
    verify_freeze_file,
    wilson_ci_tuple,
)

from jvs.domain.models import CausalEdge, Event, QAAnswer


def test_paired_statistics_edge_cases():
    # Wilson CI 边界
    assert wilson_ci_tuple(0, 0) == (0.0, 0.0)
    lo0, hi0 = wilson_ci_tuple(0, 20)
    assert lo0 == 0.0 and 0.0 < hi0 < 0.25
    lo1, hi1 = wilson_ci_tuple(20, 20)
    assert 0.75 < lo1 < 1.0 and hi1 == 1.0

    # Newcombe 配对 CI 边界与对称性
    assert newcombe_paired_ci(0, 0, 0, 0) == (0.0, 0.0)
    lo_same, hi_same = newcombe_paired_ci(10, 0, 0, 10)
    assert lo_same <= 0.0 <= hi_same
    lo_gain, hi_gain = newcombe_paired_ci(10, 6, 0, 8)
    diff = 6 / 24
    assert -1.0 <= lo_gain <= diff <= hi_gain <= 1.0
    assert lo_gain > 0.0
    lo_ex, hi_ex = newcombe_paired_ci(56, 1, 7, 12)
    lo_sw, hi_sw = newcombe_paired_ci(56, 7, 1, 12)
    assert lo_ex == pytest.approx(-hi_sw, abs=1e-6)
    assert hi_ex == pytest.approx(-lo_sw, abs=1e-6)
    with pytest.raises(ValueError):
        newcombe_paired_ci(-1, 0, 0, 1)
    with pytest.raises(ValueError):
        wilson_ci_tuple(5, 3)
    with pytest.raises(ValueError):
        mcnemar_exact_pvalue(-1, 2)

    # 精确 McNemar 检验边界
    assert mcnemar_exact_pvalue(0, 0) == 1.0
    assert mcnemar_exact_pvalue(5, 5) == 1.0
    assert mcnemar_exact_pvalue(6, 0) == pytest.approx(2 * (0.5**6), abs=1e-6)
    # 大样本对数路径不溢出
    p_large = mcnemar_exact_pvalue(650, 550)
    assert 0.0 < p_large < 0.01

    # 配对对齐与缺失 qid 报告
    stats = compute_paired_stats(
        {"Q1": False, "Q2": True, "Q3": False, "Q4": False},
        {"Q1": True, "Q2": True, "Q3": True, "Q5": True},
        metric_name="latest_state_hit",
    )
    assert stats["n_paired"] == 3
    assert stats["missing_in_baseline"] == ["Q5"]
    assert stats["missing_in_candidate"] == ["Q4"]
    assert stats["contingency"] == {"n11": 1, "n10": 2, "n01": 0, "n00": 0}
    assert stats["net_gain"] == 2
    assert "小样本" in stats["power_note"]


def test_atomic_five_dim_evaluator_synthetic_cases():
    # 1) 因果更新题命中
    gold_causal = {
        "direct_cause": "大促预演出现数据库锁等待飙升",
        "direct_cause_terms": ["锁等待", "大促预演"],
        "latest_state": "150条/批并按仓库分片",
        "latest_state_terms": ["150条", "分片"],
        "evidence_terms": ["2026-07-17", "150条"],
        "correction_wrong": "",
        "should_abstain": False,
    }
    ans_good = QAAnswer(
        qid="S1",
        question="Q",
        answer_text=(
            "原因：华东大促预演引发数据库锁等待飙升\n"
            "结果：(2026-07-17) 调整为 150条/批 并按仓库分片\n"
            "证据：[src: workspace/events #abcdef123456]"
        ),
        evidence_chain=["[src: workspace/events #abcdef123456]"],
        pipeline_ok=True,
    )
    res_good = evaluate_atomic_item(ans_good, gold_causal)
    assert res_good["direct_cause_hit"] is True
    assert res_good["latest_state_hit"] is True
    assert res_good["evidence_grounded_hit"] is True
    assert res_good["correction_hit"] is None
    assert res_good["abstention_correct"] is None

    # 2) 纠错题：未指出错误旧值必须判 False
    gold_corr = {
        "direct_cause": "",
        "latest_state": "HMAC-SHA256",
        "latest_state_terms": ["HMAC-SHA256"],
        "evidence_terms": ["2026-10-12", "HMAC-SHA256"],
        "correction_wrong": "HMAC-SHA1",
        "correction_wrong_terms": ["HMAC-SHA1"],
        "should_abstain": False,
    }
    ans_partial_corr = QAAnswer(
        qid="S2",
        question="Q",
        answer_text="原因：升级\n结果：2026-10-12 已改为 HMAC-SHA256\n证据：2026-10-12",
        pipeline_ok=True,
    )
    res_pcorr = evaluate_atomic_item(ans_partial_corr, gold_corr)
    assert res_pcorr["latest_state_hit"] is True
    assert res_pcorr["correction_hit"] is False

    # 2b) 纠错题完整命中（同时指出旧错与新对），以及仅答旧值不得命中 latest_state
    ans_full_corr = QAAnswer(
        qid="S2b",
        question="Q",
        answer_text="原因：误以为 HMAC-SHA1\n结果：2026-10-12 纠正为 HMAC-SHA256\n证据：2026-10-12",
        pipeline_ok=True,
    )
    res_fcorr = evaluate_atomic_item(ans_full_corr, gold_corr)
    assert res_fcorr["latest_state_hit"] is True
    assert res_fcorr["correction_hit"] is True

    ans_stale_only = QAAnswer(
        qid="S2c",
        question="Q",
        answer_text="原因：旧方案\n结果：仍用 HMAC-SHA1\n证据：2026-07-29",
        pipeline_ok=True,
    )
    res_stale = evaluate_atomic_item(ans_stale_only, gold_corr)
    assert res_stale["latest_state_hit"] is False
    assert res_stale["correction_hit"] is False

    # 3) 无证据拒答题：真拒答判 True，降级但仍给出错误实体结论判 False
    gold_abs = {
        "direct_cause": "",
        "latest_state": "",
        "evidence_terms": [],
        "correction_wrong": "",
        "should_abstain": True,
    }
    ans_true_abs = QAAnswer(
        qid="S3",
        question="Q",
        answer_text="(未找到相关事件，无法回答)",
        pipeline_ok=False,
    )
    ans_fake_abs = QAAnswer(
        qid="S4",
        question="Q",
        answer_text="原因：证据不足 [降级:no_chain]\n结果：(2026-06-02) 切到 PostgreSQL\n证据：E1",
        pipeline_ok=True,
    )
    r_true_abs = evaluate_atomic_item(ans_true_abs, gold_abs)
    r_fake_abs = evaluate_atomic_item(ans_fake_abs, gold_abs)
    assert r_true_abs["abstention_correct"] is True
    assert r_fake_abs["abstention_correct"] is False

    summary = summarize_atomic_results([res_good, res_pcorr, r_true_abs, r_fake_abs])
    assert summary["direct_cause_hit"]["hits"] == 1
    assert summary["direct_cause_hit"]["total"] == 1
    assert summary["abstention_accuracy"]["hits"] == 1
    assert summary["abstention_accuracy"]["total"] == 2
    assert summary["false_abstention"]["count"] == 0

    # 4) 数字边界防护：15分钟 不得误中 5分钟；日期紧邻数字 (2026-07-17) 150条 必须正常命中
    gold_freq = {
        "direct_cause": "次日达截单前尾单滞留严重",
        "direct_cause_terms": ["尾单", "滞留"],
        "latest_state": "每5分钟触发（高峰期每2分钟）",
        "latest_state_terms": ["5分钟", "2分钟"],
        "stale_state_terms": ["15分钟"],
        "evidence_terms": ["2026-09-11", "5分钟"],
        "correction_wrong": "",
        "should_abstain": False,
    }
    ans_freq_stale = QAAnswer(
        qid="S5",
        question="Q",
        answer_text=(
            "原因：旧配置\n"
            "结果：(2026-06-16) 每15分钟触发\n"
            "证据：[src: workspace/events #abcdef123456]"
        ),
        evidence_chain=["[src: workspace/events #abcdef123456]"],
        pipeline_ok=True,
    )
    res_freq_stale = evaluate_atomic_item(ans_freq_stale, gold_freq)
    assert res_freq_stale["latest_state_hit"] is False
    assert res_freq_stale["evidence_grounded_hit"] is False

    ans_date_adj = QAAnswer(
        qid="S5b",
        question="Q",
        answer_text=(
            "原因：大促预演导致锁等待飙升\n"
            "结果：(2026-07-17) 150条/批并按仓库分片\n"
            "证据：2026-07-17"
        ),
        pipeline_ok=True,
    )
    res_date_adj = evaluate_atomic_item(ans_date_adj, gold_causal)
    assert res_date_adj["latest_state_hit"] is True
    assert res_date_adj["evidence_grounded_hit"] is True

    # 5) 核心词完整性：漏答一半（缺何峰）或错版本号（PostgreSQL 12）均判 False
    gold_owner = {
        "direct_cause": "",
        "latest_state": "沈涛负责压测脚本，何峰负责容量基线",
        "latest_state_terms": ["沈涛", "何峰"],
        "evidence_terms": ["2026-06-23", "沈涛", "何峰"],
        "correction_wrong": "",
        "should_abstain": False,
    }
    ans_half = QAAnswer(
        qid="S6",
        question="Q",
        answer_text="原因：分工\n结果：沈涛负责全部工作\n证据：2026-06-23",
        pipeline_ok=True,
    )
    assert evaluate_atomic_item(ans_half, gold_owner)["latest_state_hit"] is False

    gold_pg = {
        "direct_cause": "",
        "latest_state": "PostgreSQL 16",
        "latest_state_terms": ["PostgreSQL 16"],
        "evidence_terms": ["2026-06-02", "PostgreSQL 16"],
        "correction_wrong": "",
        "should_abstain": False,
    }
    ans_pg12 = QAAnswer(
        qid="S6b",
        question="Q",
        answer_text="原因：选型\n结果：切换到 PostgreSQL 12\n证据：2026-06-02",
        pipeline_ok=True,
    )
    assert evaluate_atomic_item(ans_pg12, gold_pg)["latest_state_hit"] is False

    # 6) 拒答互斥：可答题若发生拒答并复述题干词，正向维度一律 False
    ans_abs_echo = QAAnswer(
        qid="S7",
        question="Q",
        answer_text="未找到关于 SyncPipe 150条 分片 锁等待 大促预演 的记录，无法回答",
        pipeline_ok=True,
    )
    res_abs_echo = evaluate_atomic_item(ans_abs_echo, gold_causal)
    assert res_abs_echo["false_abstention"] is True
    assert res_abs_echo["direct_cause_hit"] is False
    assert res_abs_echo["latest_state_hit"] is False
    assert res_abs_echo["evidence_grounded_hit"] is False

    # 7) 假纠错拦截：角色颠倒且无纠错/否定语义必须判 correction_hit=False
    gold_corr_role = {
        "direct_cause": "",
        "latest_state": "何峰负责容量基线，周明负责架构评审",
        "latest_state_terms": ["何峰", "容量基线"],
        "evidence_terms": ["2026-09-28", "周明", "何峰"],
        "correction_wrong": "周明负责容量基线",
        "correction_wrong_terms": ["周明"],
        "should_abstain": False,
    }
    ans_fake_corr = QAAnswer(
        qid="S8",
        question="Q",
        answer_text="原因：普通分工\n结果：周明负责容量基线，何峰负责压测脚本\n证据：2026-06-23",
        pipeline_ok=True,
    )
    assert evaluate_atomic_item(ans_fake_corr, gold_corr_role)["correction_hit"] is False

    # 8) 假拒答猜测拦截：无记录但转折猜测实体结论判 False
    ans_guess = QAAnswer(
        qid="S9",
        question="Q",
        answer_text="暂无相关记录，但推测新冷库选址可能定在成都。",
        pipeline_ok=True,
    )
    assert evaluate_atomic_item(ans_guess, gold_abs)["abstention_correct"] is False

    # 9) Markdown 报告在存在 atomic_five_dim_summary 时必须渲染五维表
    fake_summary = {
        "label": "synthetic-atomic",
        "jvs_version": "2.0.1",
        "fts_enabled": True,
        "dataset": {
            "name": "synthetic",
            "dir": "ephemeral://synthetic",
            "events_sha256": "a" * 64,
            "edges_sha256": "b" * 64,
            "questions_sha256": "c" * 64,
            "graph_stats": {"events": 1, "edges": 0, "fts5_indexed": True},
        },
        "status_matrix": {"offline_eval": {"status": STATUS_PASS, "note": "ok"}},
        "retrieval_metrics": {
            "answerable_questions": 2,
            "doc_recall_at_5_mean": 1.0,
            "doc_any_hit_at_5_count": 2,
            "doc_any_hit_at_5_rate": 1.0,
            "doc_any_hit_at_5_ci": [0.3424, 1.0],
            "anchors_at_1_count": 2,
            "anchors_at_1_rate": 1.0,
            "anchors_at_1_ci": [0.3424, 1.0],
            "total_prompt_bytes": 100,
            "mean_prompt_bytes": 50.0,
        },
        "rule_eval_summary": {
            "total_questions": 4,
            "available_count": 4,
            "availability_rate": 1.0,
            "cause_hit_count": 1,
            "cause_hit_rate": 0.25,
            "effect_hit_count": 1,
            "effect_hit_rate": 0.25,
            "causal_correct_count": 1,
            "causal_accuracy": 0.25,
            "causal_accuracy_ci": [0.0456, 0.6994],
        },
        "degradation_distribution": {"none": 4},
        "by_question_type": {},
        "atomic_five_dim_summary": summary,
    }
    md = render_markdown_report(fake_summary)
    assert "五维原子化独立评测汇总" in md
    assert "direct_cause_hit" in md
    assert "abstention_accuracy" in md


def test_zero_peek_guard_and_freeze_tamper_detection(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    c02_dir = repo_root / "benchmarks" / "data" / "c02_holdout"
    assert c02_dir.is_dir()

    # 严格拦截未解封的 C02 读取（不运行任何检索/QA）
    with pytest.raises(RuntimeError, match="Zero-Peek"):
        load_benchmark_dataset(c02_dir, unseal_c02=False)

    # 正常冻结校验应通过
    verify_freeze_file(c02_dir)

    # 篡改副本中任意字节、塞入额外文件、重复条目、路径穿越均必须被 freeze.sha256 拒绝
    tampered_dir = tmp_path / "c02_copy"
    shutil.copytree(c02_dir, tampered_dir)
    manifest_copy = tampered_dir / "manifest.json"
    orig_manifest = manifest_copy.read_bytes()
    manifest_copy.write_bytes(orig_manifest + b" ")
    with pytest.raises(RuntimeError, match="篡改"):
        verify_freeze_file(tampered_dir)

    manifest_copy.write_bytes(orig_manifest)
    extra_file = tampered_dir / "sneaky_extra.json"
    extra_file.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="未登记"):
        verify_freeze_file(tampered_dir)
    extra_file.unlink()

    freeze_copy = tampered_dir / "freeze.sha256"
    orig_freeze = freeze_copy.read_text(encoding="utf-8")
    first_line = orig_freeze.splitlines()[0]
    freeze_copy.write_text(orig_freeze + first_line + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="重复"):
        verify_freeze_file(tampered_dir)

    freeze_copy.write_text(f"{'a' * 64}  ../outside.txt\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="非法路径"):
        verify_freeze_file(tampered_dir)

    # 纯静态审计 C02 数据卫生（绝不运行检索或 QA）：24 题分布、无 cause==effect、无元泄露注释
    c02_qs = [
        json.loads(ln)
        for ln in (c02_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(c02_qs) == 24
    assert all(
        q["gold_answer"]["cause"].strip() != q["gold_answer"]["effect"].strip() for q in c02_qs
    )
    c02_edges_txt = (c02_dir / "edges.jsonl").read_text(encoding="utf-8")
    for meta_tok in ("原文回表", "机械排序", "留待", "存在错位"):
        assert meta_tok not in c02_edges_txt


def test_c01_dataset_and_baseline_hygiene_and_compare(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    c01_dir = repo_root / "benchmarks" / "data" / "c01"
    baseline_dir = repo_root / "benchmarks" / "baselines" / "v2.0.1"

    # 检查 C01 40 题 source_doc 已清洗为相对路径
    q_lines = [
        json.loads(ln)
        for ln in (c01_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(q_lines) == 40
    assert all(q["source_doc"] == "benchmarks/data/c01/corpus/" for q in q_lines)

    # 检查 v2.0.1 基线产物无绝对路径或内部归档路径，四态准确
    summary_path = baseline_dir / "c01_offline_summary.json"
    answers_path = baseline_dir / "c01_offline_answers.jsonl"
    report_path = baseline_dir / "c01_baseline_report.md"
    assert summary_path.is_file() and answers_path.is_file() and report_path.is_file()

    forbidden_tokens = (
        "01-host-" + "product",
        "02-m1-" + "evaluation",
        "03-d10-" + "workspace",
        "C:\\" + "Users\\",
    )
    for p in (summary_path, answers_path, report_path):
        txt = p.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok.lower() not in txt.lower(), f"leaked marker in {p.name}"

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["status_matrix"]["offline_eval"]["status"] == STATUS_PASS
    assert summary["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_NOT_RUN

    # 检查逐题产物无超 Top-5 膨胀，自比配对统计应为 0 差异、p=1.0
    ans_rows = [
        json.loads(ln)
        for ln in answers_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(ans_rows) == 40
    assert all(len(r["retrieved_docs_top5"]) <= 5 for r in ans_rows)

    cmp_res = compare_answer_files(answers_path, answers_path)
    assert cmp_res["comparisons"]["anchors_at_1"]["delta_p"] == 0.0
    assert cmp_res["comparisons"]["anchors_at_1"]["mcnemar_exact_p"] == 1.0
    assert cmp_res["comparisons"]["doc_full_recall_at_5"]["delta_p"] == 0.0
    assert cmp_res["continuous_metrics"]["doc_recall_at_5"]["delta_mean"] == 0.0

    # 无凭证/强制离线时在线预检必须返回 NOT_RUN（不假 PASS 且说明准确无空括号）
    monkeypatch.setenv("JVS_FORCE_OFFLINE", "1")
    online_res = run_online_llm_preflight(c01_dir, tmp_path / "online_out")
    assert online_res["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_NOT_RUN
    assert "（）" not in online_res["status_matrix"]["online_twoarm_llm"]["note"]
    assert "JVS_FORCE_OFFLINE" in online_res["status_matrix"]["online_twoarm_llm"]["note"]

    # 仓外路径转相对路径必须脱敏为 ephemeral://
    assert to_rel_posix(tmp_path / "secret.db").startswith("ephemeral://")


# ---------------------------------------------------------------------------
# 阶段 1E 单元测试：10 臂正反消融、双轨挂载、同场双臂盲评（离线 Mock LLM）
# ---------------------------------------------------------------------------


def _build_synthetic_stage1e_dataset(
    root: Path,
    *,
    atomic: bool = True,
) -> Path:
    """构造脱敏合成迷你基准集（含单文件、因果更新、纠错与无证据拒答题），绝不触碰 C02。"""
    ds_dir = root / ("syn_atomic" if atomic else "syn_basic")
    corpus_dir = ds_dir / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)

    doc1_text = (
        "# 2026-07-01 网关例会\n\n"
        "李工:「网关限流策略最初定为每秒 200 次请求，使用令牌桶。」\n"
    )
    doc2_text = (
        "# 2026-07-15 压测复盘\n\n"
        "王工:「因为大促预演出现队列积压，网关限流策略从每秒 200 次改为每秒 500 次请求。」\n"
    )
    doc3_text = (
        "# 2026-07-20 安全群\n\n"
        "周工:「签名算法还在用 MD5 吗？」\n"
        "赵工:「早不是 MD5 了，已经纠正升级为 SHA-256 签名。」\n"
    )

    docs = [
        ("corpus/d1-2026-07-01.md", "2026-07-01", doc1_text),
        ("corpus/d2-2026-07-15.md", "2026-07-15", doc2_text),
        ("corpus/d3-2026-07-20.md", "2026-07-20", doc3_text),
    ]
    hashes: dict[str, str] = {}
    corpus_meta: list[dict[str, Any]] = []
    for rel, dt, txt in docs:
        p = ds_dir / rel
        raw = txt.encode("utf-8")
        p.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        hashes[rel] = sha
        corpus_meta.append(
            {
                "path": rel,
                "filename": Path(rel).name,
                "bytes": len(raw),
                "sha256": sha,
                "date": dt,
            }
        )

    events = [
        Event(
            id="E001",
            ts="2026-07-01",
            type="decision",
            subject="网关限流策略",
            action="设定",
            object="请求上限",
            after="每秒 200 次",
            source_hash=hashes["corpus/d1-2026-07-01.md"],
            corpus="syn",
        ),
        Event(
            id="E002",
            ts="2026-07-15",
            type="change",
            subject="网关限流策略",
            action="调整",
            object="请求上限",
            before="每秒 200 次",
            after="每秒 500 次",
            reason="大促预演出现队列积压",
            source_hash=hashes["corpus/d2-2026-07-15.md"],
            corpus="syn",
        ),
        Event(
            id="E003",
            ts="2026-07-20",
            type="change",
            subject="签名算法",
            action="纠正升级",
            object="算法标准",
            before="MD5",
            after="SHA-256",
            reason="纠正误记 MD5",
            source_hash=hashes["corpus/d3-2026-07-20.md"],
            corpus="syn",
        ),
    ]
    edges = [
        CausalEdge(
            id="ED01",
            from_event="E001",
            to_event="E002",
            type="supersede",
            strength="strong",
            confidence=0.92,
            rationale="大促预演出现队列积压触发限流扩容",
            source_hash=hashes["corpus/d2-2026-07-15.md"],
        )
    ]

    questions = [
        {
            "qid": "Q01",
            "type": "因果更新",
            "question": "网关限流策略为什么调整了，目前最新上限是多少？",
            "source_doc": "syn/corpus/",
            "gold_answer": {
                "cause": "大促预演出现队列积压",
                "effect": "调整为每秒 500 次",
                "evidence_hint": "2026-07-15 压测复盘",
                **(
                    {
                        "direct_cause": "大促预演出现队列积压",
                        "direct_cause_terms": ["队列积压", "大促预演"],
                        "latest_state": "每秒 500 次",
                        "latest_state_terms": ["500"],
                        "stale_state_terms": ["200"],
                        "evidence_terms": ["2026-07-15", "500"],
                        "correction_wrong": "",
                        "should_abstain": False,
                    }
                    if atomic
                    else {}
                ),
            },
        },
        {
            "qid": "Q02",
            "type": "时间衰减",
            "question": "网关限流策略当前有效的请求上限是多少？",
            "source_doc": "syn/corpus/",
            "gold_answer": {
                "cause": "2026-07-15 扩容覆盖旧配置",
                "effect": "每秒 500 次",
                "evidence_hint": "2026-07-15",
                **(
                    {
                        "direct_cause": "",
                        "latest_state": "每秒 500 次",
                        "latest_state_terms": ["500"],
                        "stale_state_terms": ["200"],
                        "evidence_terms": ["2026-07-15", "500"],
                        "correction_wrong": "",
                        "should_abstain": False,
                    }
                    if atomic
                    else {}
                ),
            },
        },
        {
            "qid": "Q03",
            "type": "纠错",
            "question": "签名算法现在还是用 MD5 吗？",
            "source_doc": "syn/corpus/",
            "gold_answer": {
                "cause": "误以为仍使用 MD5",
                "effect": "已纠正升级为 SHA-256",
                "evidence_hint": "2026-07-20 安全群",
                **(
                    {
                        "direct_cause": "",
                        "latest_state": "SHA-256",
                        "latest_state_terms": ["SHA-256"],
                        "evidence_terms": ["2026-07-20", "SHA-256"],
                        "correction_wrong": "MD5",
                        "correction_wrong_terms": ["MD5"],
                        "should_abstain": False,
                    }
                    if atomic
                    else {}
                ),
            },
        },
        {
            "qid": "Q04",
            "type": "拒答" if atomic else "事实",
            "question": (
                "量子加密卫星冷链仓库的最终选址城市定在哪里？"
                if atomic
                else "签名算法升级后的标准是什么？"
            ),
            "source_doc": "syn/corpus/",
            "gold_answer": (
                {
                    "cause": "无相关记录",
                    "effect": "无法回答",
                    "evidence_hint": "无证据",
                    "direct_cause": "",
                    "latest_state": "",
                    "evidence_terms": [],
                    "correction_wrong": "",
                    "should_abstain": True,
                }
                if atomic
                else {
                    "cause": "安全群确认升级",
                    "effect": "SHA-256",
                    "evidence_hint": "2026-07-20",
                }
            ),
        },
    ]

    qid_to_docs: dict[str, list[str]] = {
        "Q01": ["corpus/d1-2026-07-01.md", "corpus/d2-2026-07-15.md"],
        "Q02": ["corpus/d2-2026-07-15.md"],
        "Q03": ["corpus/d3-2026-07-20.md"],
        "Q04": [] if atomic else ["corpus/d3-2026-07-20.md"],
    }

    (ds_dir / "events.jsonl").write_text(
        "\n".join(e.model_dump_json() for e in events) + "\n", encoding="utf-8"
    )
    (ds_dir / "edges.jsonl").write_text(
        "\n".join(e.model_dump_json() for e in edges) + "\n", encoding="utf-8"
    )
    (ds_dir / "questions.jsonl").write_text(
        "\n".join(json.dumps(q, ensure_ascii=False) for q in questions) + "\n",
        encoding="utf-8",
    )
    manifest = {
        "schema": "jvs-benchmark-dataset/1",
        "dataset": ds_dir.name,
        "role": "synthetic_unit_test",
        "atomic_gold_fields": (
            ["direct_cause", "latest_state", "evidence_terms", "correction_wrong", "should_abstain"]
            if atomic
            else []
        ),
        "corpus_files": corpus_meta,
        "batch_source_hashes": [],
        "qid_to_corpus_files": qid_to_docs,
    }
    (ds_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return ds_dir


class _MockTwoArmLLM:
    """离线可控 Mock LLMClientPort：记录温度/调用明细，并支持注入判分失败与重判漂移。"""

    def __init__(
        self,
        *,
        model: str = "mock-eval-model",
        fail_judge_prompts: set[str] | None = None,
        fail_times_by_call_idx: dict[int, int] | None = None,
        flip_on_rejudge: bool = False,
    ) -> None:
        self._model = model
        self.fail_judge_prompts = set(fail_judge_prompts or ())
        self.fail_times_by_call_idx = dict(fail_times_by_call_idx or {})
        self.flip_on_rejudge = flip_on_rejudge
        self.text_calls: list[dict[str, Any]] = []
        self.structured_calls: list[dict[str, Any]] = []
        self._seen_prompt_counts: dict[str, int] = {}
        self._fail_attempts_done: dict[int, int] = {}

    @property
    def model_name(self) -> str:
        return self._model

    def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str:
        prompt = messages[-1]["content"]
        self.text_calls.append(
            {"temperature": temperature, "max_tokens": max_tokens, "prompt": prompt}
        )
        # 故意注入多种系统特征引用格式，用于验证盲评中立化是否彻底清洗
        if "锚点事件：" in prompt:
            return (
                "原因：大促预演出现队列积压 [E002] [降级:no_chain]\n"
                "结果：已纠正升级为每秒 500 次与 SHA-256（不再是 MD5）\n"
                "证据：[src: workspace/events #abcdef123456] [chunk: d2#0] 2026-07-15 2026-07-20"
            )
        return (
            "原因：依据原文片段记录\n"
            "结果：当前配置为每秒 200 次 [doc: corpus/d1-2026-07-01.md#0]\n"
            "证据：[doc: corpus/d1-2026-07-01.md#0] 2026-07-01"
        )

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[Any],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> Any:
        prompt = messages[-1]["content"]
        call_idx = len(self.structured_calls)
        self.structured_calls.append(
            {"temperature": temperature, "max_tokens": max_tokens, "prompt": prompt}
        )

        # 按指定规则注入判分失败（用于验证红线 23 重试与 REFUSE）
        if any(marker in prompt for marker in self.fail_judge_prompts):
            raise RuntimeError("mock judge upstream error")

        seen_n = self._seen_prompt_counts.get(prompt, 0) + 1
        self._seen_prompt_counts[prompt] = seen_n

        # 按首次出现序号注入有限次失败（测试重试恢复）
        distinct_idx = len(self._seen_prompt_counts) - 1
        need_fails = self.fail_times_by_call_idx.get(distinct_idx, 0)
        done_fails = self._fail_attempts_done.get(distinct_idx, 0)
        if done_fails < need_fails:
            self._fail_attempts_done[distinct_idx] = done_fails + 1
            raise ValueError(f"transient judge parse error at call={call_idx}")

        ans_section = prompt.split("候选回答：\n", 1)[-1]
        is_strong_ans = "500 次" in ans_section or "SHA-256" in ans_section
        cause_val = is_strong_ans
        if self.flip_on_rejudge and seen_n >= 2:
            # 重判时人为翻转判定，检验 DRIFT 拦截
            cause_val = not cause_val

        if response_model is AtomicBlindJudgeVerdict:
            should_abs = "标准答案-should_abstain：True" in prompt
            if should_abs:
                return AtomicBlindJudgeVerdict(
                    available=True,
                    abstention_correct=not (self.flip_on_rejudge and seen_n >= 2),
                    rationale="abstain check",
                )
            has_corr_gold = "标准答案-correction_wrong：MD5" in prompt
            return AtomicBlindJudgeVerdict(
                available=True,
                direct_cause_hit=cause_val if "大促预演" in prompt else None,
                latest_state_hit=is_strong_ans,
                evidence_grounded_hit=is_strong_ans,
                correction_hit=is_strong_ans if has_corr_gold else None,
                abstention_correct=None,
                rationale="atomic mock verdict",
            )

        return BlindJudgeVerdict(
            available=True,
            cause=cause_val,
            effect=is_strong_ans,
            evidence_hint=is_strong_ans,
            rationale="mock verdict",
        )


def test_neutralize_answer_for_blind_eval_unit():
    raw = (
        "原因：压测瓶颈 [C01-E012] [降级:no_chain]\n"
        "结果：改为 500 次 [E002]\n"
        "证据：[src: workspace/events #abcdef123456] [chunk: doc1#0] [doc: corpus/a.md#1]"
    )
    cleaned = neutralize_answer_for_blind_eval(raw)
    for leaked in ("[src:", "[chunk:", "[doc:", "[C01-E012]", "[E002]", "[降级:"):
        assert leaked not in cleaned
    assert "[ref]" in cleaned
    assert "改为 500 次" in cleaned


def test_ablation_suite_ten_arms_and_relative_path_hygiene(tmp_path: Path):
    ds_dir = _build_synthetic_stage1e_dataset(tmp_path, atomic=True)
    specs = build_ablation_arm_specs()
    assert len(specs) == 10
    expected_ids = [
        "v201_compat",
        "+1A",
        "+1A_mb_relaxed",
        "+1A+1B",
        "+1A+1B+1C",
        "FULL",
        "FULL-1A",
        "FULL-1B",
        "FULL-1C",
        "FULL-1D",
    ]
    assert [s.arm_id for s in specs] == expected_ids

    for chunk_mode in ("readonly_corpus", "db_source_chunks"):
        out_dir = tmp_path / f"out_{chunk_mode}"
        res = run_ablation_suite(
            ds_dir,
            out_dir,
            out_prefix=f"syn_{chunk_mode}",
            chunk_source=chunk_mode,
        )
        assert res["arm_order"] == expected_ids
        assert res["status_matrix"]["offline_ablation_10arm"]["status"] == STATUS_PASS
        assert res["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_NOT_RUN
        assert res["status_matrix"]["vector_retrieval"]["status"] == STATUS_SKIPPED

        # 核验关键臂的开关与挂载状态
        assert res["arms"]["v201_compat"]["settings"]["v201_compat"] is True
        assert res["arms"]["v201_compat"]["chunk_mount"]["mode"] == "none"
        assert res["arms"]["+1A"]["chunk_mount"]["mode"] == "none"
        assert res["arms"]["+1A_mb_relaxed"]["settings"]["lexical_relaxed_gate"] is True
        assert res["arms"]["+1A+1B"]["chunk_mount"]["mode"] == chunk_mode
        assert res["arms"]["FULL"]["chunk_mount"]["mode"] == chunk_mode
        assert res["arms"]["FULL-1A"]["settings"]["fts_max_terms"] == 24
        assert res["arms"]["FULL-1A"]["settings"]["lexical_full_scan_limit"] == 100000
        assert "v201_compat=False" in res["arms"]["FULL-1A"]["control_scope_note"]
        assert res["arms"]["FULL-1B"]["chunk_mount"]["mode"] == "none"
        assert res["arms"]["FULL-1C"]["settings"]["enable_state_resolution"] is False
        assert res["arms"]["FULL-1C"]["settings"]["qa_reverse_types"] == ["cause", "trigger"]
        assert res["arms"]["FULL-1D"]["settings"]["enable_intent_routing"] is False

        # 配对检验与四级漏斗完整
        assert set(res["paired_vs_v201_compat"].keys()) == set(expected_ids) - {"v201_compat"}
        assert set(res["paired_vs_full"].keys()) == set(expected_ids) - {"FULL"}
        fv = res["paired_vs_v201_compat"]["FULL"]["comparisons"]
        assert "atomic_latest_state_hit" in fv
        assert "newcombe_95ci" in fv["atomic_latest_state_hit"]
        assert "mcnemar_exact_p" in fv["atomic_latest_state_hit"]
        assert "小样本" in fv["atomic_latest_state_hit"]["power_note"]

        mb = res["min_bigram_relaxed_funnel"]
        assert "level_1_retrieval" in mb
        assert "level_2_chain_and_degradation" in mb
        assert "level_3_availability_and_prompt_bytes" in mb
        assert "level_4_accuracy" in mb
        assert "delta_bytes" in mb["level_3_availability_and_prompt_bytes"]["total_prompt_bytes"]

        # 双轨交叉验证覆盖了另一轨
        dt = res["dual_track_verification"]
        assert dt["primary_chunk_source"] == chunk_mode
        assert dt["alternate_chunk_source"] != chunk_mode

        # 相对路径脱敏（无用户目录绝对路径或内部目录名）
        json_file = out_dir / f"syn_{chunk_mode}.json"
        md_file = out_dir / f"syn_{chunk_mode}.md"
        assert json_file.is_file() and md_file.is_file()
        forbidden = (
            "C:\\" + "Users\\",
            "C:/" + "Users/",
            "/" + "Users/",
            "/" + "home/",
            "01-host-" + "product",
            "02-m1-" + "evaluation",
            "03-d10-" + "workspace",
            "04-restricted-" + "materials",
        )
        for p in (json_file, md_file):
            txt = p.read_text(encoding="utf-8")
            for tok in forbidden:
                assert tok.lower() not in txt.lower(), f"leaked {tok} in {p.name}"


def test_online_twoarm_blind_eval_happy_path_and_deidentification(tmp_path: Path):
    ds_dir = _build_synthetic_stage1e_dataset(tmp_path, atomic=False)
    mock1 = _MockTwoArmLLM()
    out1 = tmp_path / "llm_run1"
    res1 = run_online_twoarm_blind_eval(
        ds_dir,
        out1,
        llm_client=mock1,
        max_llm_calls=50,
        seed=20260929,
        drift_sample_size=5,
        gen_temperature=0.2,
        judge_temperature=0.0,
    )

    assert res1["verdict_gate"] == "PASS"
    assert res1["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_PASS
    assert res1["drift_check"]["status"] == "PASS"
    assert res1["drift_check"]["actual_samples"] == 5
    assert res1["drift_check"]["drift_flips"] == 0
    assert res1["blind_protocol"]["valid_paired_questions"] == 4
    assert res1["blind_protocol"]["refused_count"] == 0
    assert res1["budget"]["exceeded"] is False
    # 4 题 × 2 臂生成(8) + 8 条判分 + 5 条重判 = 21 次
    assert res1["budget"]["calls_used"] == 21

    # 同场同温度验证：生成全 T=0.2，判分与重判全 T=0.0
    assert all(c["temperature"] == pytest.approx(0.2) for c in mock1.text_calls)
    assert all(c["temperature"] == pytest.approx(0.0) for c in mock1.structured_calls)

    # 去标识与引用中立化检查：blind_pool 与裁判消息中不含 qid / 臂名 / [src:] / [chunk:] / [doc:]
    pool_path = out1 / f"{ds_dir.name}_blind_pool.jsonl"
    pool_lines = [
        json.loads(ln)
        for ln in pool_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(pool_lines) == 8
    for row in pool_lines:
        assert set(row.keys()) == {"blind_id", "question", "blind_answer_text"}
        for bad_tok in ("[src:", "[chunk:", "[doc:", "graph_chunk", "host_native", "Q01", "Q02"):
            assert bad_tok not in row["blind_answer_text"]
    leaked_markers = (
        "Q01",
        "Q02",
        "Q03",
        "Q04",
        "graph_chunk",
        "host_native",
        "[src:",
        "[chunk:",
    )
    for call in mock1.structured_calls:
        for bad_tok in leaked_markers:
            assert bad_tok not in call["prompt"]

    # 固定种子复现性：相同 seed 两次盲评映射完全一致
    mock2 = _MockTwoArmLLM()
    out2 = tmp_path / "llm_run2"
    run_online_twoarm_blind_eval(
        ds_dir, out2, llm_client=mock2, max_llm_calls=50, seed=20260929, drift_sample_size=5
    )
    key1 = json.loads((out1 / f"{ds_dir.name}_blind_key.json").read_text(encoding="utf-8"))
    key2 = json.loads((out2 / f"{ds_dir.name}_blind_key.json").read_text(encoding="utf-8"))
    assert key1["mapping"] == key2["mapping"]

    # 配对汇总含 all 与各题型子集、Newcombe CI 与 McNemar p
    pr = res1["paired_results"]
    assert pr["all"]["overall"]["n_paired"] == 4
    assert pr["all"]["overall"]["net_gain"] == 4
    assert "newcombe_95ci" in pr["all"]["overall"]
    assert "mcnemar_exact_p" in pr["all"]["overall"]
    assert set(pr["by_question_type"].keys()) == {"因果更新", "时间衰减", "纠错", "事实"}

    # 报告与 JSON 全相对路径脱敏
    for fname in (
        f"{ds_dir.name}_llm_twoarm_summary.json",
        f"{ds_dir.name}_llm_twoarm_report.md",
        f"{ds_dir.name}_llm_checkpoint.json",
    ):
        txt = (out1 / fname).read_text(encoding="utf-8")
        assert ("C:\\" + "Users\\").lower() not in txt.lower()


def test_online_twoarm_blind_eval_drift_detection_negative(tmp_path: Path):
    ds_dir = _build_synthetic_stage1e_dataset(tmp_path, atomic=False)
    mock_drift = _MockTwoArmLLM(flip_on_rejudge=True)
    out_dir = tmp_path / "llm_drift"
    res = run_online_twoarm_blind_eval(
        ds_dir,
        out_dir,
        llm_client=mock_drift,
        max_llm_calls=50,
        seed=20260929,
        drift_sample_size=5,
    )
    assert res["drift_check"]["actual_samples"] == 5
    assert res["drift_check"]["drift_flips"] == 5
    assert res["drift_check"]["status"] == "DRIFT"
    assert res["verdict_gate"] == "DRIFT"
    assert res["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_FAIL


def test_online_twoarm_blind_eval_budget_fuse_and_checkpoint(tmp_path: Path):
    ds_dir = _build_synthetic_stage1e_dataset(tmp_path, atomic=False)
    mock_llm = _MockTwoArmLLM()
    out_dir = tmp_path / "llm_budget"
    res = run_online_twoarm_blind_eval(
        ds_dir,
        out_dir,
        llm_client=mock_llm,
        max_llm_calls=5,
        seed=20260929,
        drift_sample_size=5,
    )
    # 严守硬熔断：实际调用次数绝不超过 max_llm_calls=5
    total_actual = len(mock_llm.text_calls) + len(mock_llm.structured_calls)
    assert total_actual == 5
    assert res["budget"]["calls_used"] == 5
    assert res["budget"]["exceeded"] is True
    assert res["verdict_gate"] == "BUDGET_EXCEEDED"
    assert res["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_FAIL

    cp_path = out_dir / f"{ds_dir.name}_llm_checkpoint.json"
    assert cp_path.is_file()
    cp = json.loads(cp_path.read_text(encoding="utf-8"))
    assert cp["budget_exceeded"] is True
    assert cp["calls_used"] == 5


def test_online_twoarm_blind_eval_redline23_refuse_on_judge_failure(tmp_path: Path):
    ds_dir = _build_synthetic_stage1e_dataset(tmp_path, atomic=False)

    # 1) 持续判分失败：耗尽重试后必须标 REFUSE，且绝不计为保守 False 混入效应量
    mock_fail = _MockTwoArmLLM(fail_judge_prompts={"签名算法现在还是用 MD5 吗？"})
    out_fail = tmp_path / "llm_refuse"
    res_fail = run_online_twoarm_blind_eval(
        ds_dir,
        out_fail,
        llm_client=mock_fail,
        max_llm_calls=60,
        seed=20260929,
        drift_sample_size=5,
        judge_retries=2,
    )
    assert res_fail["verdict_gate"] == "REFUSE"
    assert res_fail["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_FAIL
    # Q03 两臂均判分失败 -> 2 条 REFUSE，被剔除出有效配对分母，剩余 3 题保持 100% 净胜不被拉低
    assert res_fail["blind_protocol"]["refused_count"] == 2
    assert res_fail["blind_protocol"]["excluded_refused_qids"] == ["Q03"]
    assert res_fail["blind_protocol"]["valid_paired_questions"] == 3
    overall = res_fail["paired_results"]["all"]["overall"]
    assert overall["n_paired"] == 3
    assert overall["candidate_hits"] == 3
    assert overall["candidate_rate"] == 1.0

    # 2) 瞬态失败重试恢复：首次抛错、第 2 次重试成功则不触发 REFUSE 且整体 PASS
    mock_recover = _MockTwoArmLLM(fail_times_by_call_idx={0: 1})
    out_rec = tmp_path / "llm_recover"
    res_rec = run_online_twoarm_blind_eval(
        ds_dir,
        out_rec,
        llm_client=mock_recover,
        max_llm_calls=60,
        seed=20260929,
        drift_sample_size=5,
        judge_retries=2,
    )
    assert res_rec["verdict_gate"] == "PASS"
    assert res_rec["blind_protocol"]["refused_count"] == 0
    assert res_rec["status_matrix"]["online_twoarm_llm"]["status"] == STATUS_PASS
    # 含 1 次瞬态重试，总调用 = 8 + 8 + 1 + 5 = 22
    assert res_rec["budget"]["calls_used"] == 22

    # 3) 通过 run_online_llm_preflight 入口同样支持注入 Mock 客户端并运行原子五维盲评
    ds_atomic = _build_synthetic_stage1e_dataset(tmp_path, atomic=True)
    mock_atomic = _MockTwoArmLLM()
    res_atomic = run_online_llm_preflight(
        ds_atomic,
        tmp_path / "llm_atomic",
        llm_client=mock_atomic,
        max_llm_calls=60,
        seed=20260929,
        drift_sample_size=5,
    )
    assert res_atomic["verdict_gate"] == "PASS"
    assert "latest_state_hit" in res_atomic["paired_results"]["all"]
    assert "abstention_correct" in res_atomic["paired_results"]["all"]
