"""Tests for Stage 3 engineering benchmark suite (token savings, scale latency, privacy gate)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from benchmarks import bench_privacy_gate, bench_scale_latency, bench_token_savings, run_all

_VALID_STATES = {"PASS", "FAIL", "NOT_RUN", "SKIPPED"}
_FORBIDDEN_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Users[/\\]|/Users/|/home/)"
)


def test_privacy_gate_benchmark_pass_and_zero_static_leaks() -> None:
    res = bench_privacy_gate.run_benchmark(latency_iterations=40, warmup=5)
    assert res["status"] == "PASS"
    assert res["fail_closed_missing_vocab_blocked"] is True
    assert res["totals"]["recall_pct"] == 100.0
    assert res["totals"]["fpr_pct"] == 0.0
    assert res["scan_latency_us"]["p95_us"] > 0.0


def test_scale_latency_benchmark_small_scale_indexed_only() -> None:
    res = bench_scale_latency.run_benchmark(scales=(200,), warmup=3, iterations=15)
    assert res["status"] == "PASS"
    sec = res["scales"]["200_events"]
    assert sec["fts5_trigram"]["status"] == "PASS"
    assert sec["hybrid_rrf"]["status"] == "PASS"
    assert sec["two_state_bfs_3hop"]["status"] == "PASS"
    assert sec["sqlite_vec_knn"]["status"] in {"PASS", "SKIPPED"}


def test_token_savings_benchmark_small_scales() -> None:
    res = bench_token_savings.run_benchmark(session_scales=(20, 40))
    assert res["status"] == "PASS"
    assert len(res["long_horizon_curve"]) == 2
    assert res["long_horizon_curve"][-1]["savings_full_pct"] > 50.0
    assert len(res["parameter_sensitivity"]) >= 3


def test_run_all_four_state_schema_and_no_abs_paths(tmp_path: Path) -> None:
    summary = run_all.run_all(
        out_dir=tmp_path,
        latency_iterations=10,
        privacy_iterations=20,
        session_scales=(20,),
        latency_scales=(200,),
    )
    assert summary["overall_status"] in {"PASS", "FAIL"}
    for info in summary["status_matrix"].values():
        assert info["status"] in _VALID_STATES
    assert summary["status_matrix"]["stage1e_online_twoarm_llm"]["status"] == "NOT_RUN"

    json_file = tmp_path / "benchmark_metrics.json"
    md_file = tmp_path / "BENCHMARK_REPORT.zh-CN.md"
    assert json_file.is_file()
    assert md_file.is_file()

    raw_json = json_file.read_text(encoding="utf-8")
    raw_md = md_file.read_text(encoding="utf-8")
    json.loads(raw_json)
    assert not _FORBIDDEN_PATH_RE.search(raw_json)
    assert not _FORBIDDEN_PATH_RE.search(raw_md)
