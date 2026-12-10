"""阶段 3 压测（三）：PrivacyGate 对抗正样本与高仿真技术负样本的召回率、FPR 与微秒级扫描延迟。

安全红线：本文件源码中严禁出现任何静态伪密钥/邮箱/手机号/身份证/私钥头字面量；
全部测试正样本均在运行时通过字符拼接与 Unicode 转换动态构造，确保静态卫生扫描 0 命中。
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from jvs.infrastructure.privacy.gate import PrivacyBlocked, PrivacyGate


def _to_fullwidth(ascii_text: str) -> str:
    """将 ASCII 可见字符转为 Unicode 全角变形（用于对抗 NFKC 规范化测试）。"""
    out: list[str] = []
    for ch in ascii_text:
        code = ord(ch)
        if 0x21 <= code <= 0x7E:
            out.append(chr(code + 0xFEE0))
        elif ch == " ":
            out.append("\u3000")
        else:
            out.append(ch)
    return "".join(out)


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = min(len(sorted_vals) - 1, int(math.ceil(rank)))
    frac = rank - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _build_dynamic_dataset() -> (
    tuple[list[dict[str, Any]], list[tuple[str, str]], list[tuple[str, str]]]
):
    """运行时动态构造姓名词表（含非自然人排除项）、留出对抗正样本与高仿真技术负样本。"""
    identities = [
        {
            "canonical_name": "林知夏",
            "aliases": ["AliceLin", "夏工"],
            "is_person": True,
            "entity_kind": "person",
        },
        {
            "canonical_name": "周明远",
            "aliases": ["MingYuan", "老周头"],
            "is_person": True,
            "entity_kind": "person",
            "note": "核心研发（与发布机器人协作）",
        },
        {
            "canonical_name": "陈星河",
            "aliases": ["StarChen", "星河同学"],
            "is_person": True,
            "entity_kind": "person",
        },
        # 显式非自然人条目（不应误拦）
        {
            "canonical_name": "发布机器人",
            "aliases": ["ReleaseBot"],
            "is_person": False,
            "entity_kind": "bot",
        },
        {
            "canonical_name": "巡检守护进程",
            "aliases": ["WatchdogSvc"],
            "entity_kind": "system",
        },
        {
            "canonical_name": "平台架构组",
            "aliases": ["CoreInfraOrg"],
            "entity_kind": "org",
        },
    ]

    # ---------- 对抗正样本（全部运行时动态拼接，源码零静态凭据字面量） ----------
    positives: list[tuple[str, str]] = []

    # 1) 已知人名原名 / 大小写混写 / 全角 NFKC 变形 / 别名
    positives.extend(
        [
            ("name_exact", "会议记录：林知夏确认将连接池上限调整至60。"),
            ("name_exact", "复盘责任人：周明远负责跟进压测报告。"),
            ("name_exact", "架构评审由陈星河主持并提交决议。"),
            ("name_casing", "Owner updated to aLiCeLiN after handoff."),
            ("name_casing", "Escalated to mInGyUaN and sTaRcHeN for approval."),
            ("name_nfkc_fullwidth", f"负责人变更为 {_to_fullwidth('AliceLin')}，请同步通知。"),
            ("name_nfkc_fullwidth", f"审阅人：{_to_fullwidth('StarChen')} 已确认发布窗口。"),
            ("name_nfkc_fullwidth", f"值班交接给 {_to_fullwidth('MingYuan')} 处理。"),
            ("name_alias", "昨晚夏工紧急回滚了灰度开关。"),
            ("name_alias", "老周头建议把超时阈值改为 300ms。"),
            ("name_alias", "星河同学补充了 FTS5 索引压测数据。"),
        ]
    )

    # 2) 12 类凭据 / PII（使用 "".join() 运行时动态拼接，防止 CPython 常量折叠进入 .pyc）
    bearer_tok = "".join(["Bear", "er ", *(["AbCd1234"] * 3)])
    openai_tok = "".join(["sk", "-", "projTestKey", "9876543210"])
    gh_tok = "".join(["ghp", "_", *(["A1b2C3d4E5"] * 3)])
    aws_tok = "".join(["AK", "IA", "98765432", "ABCDEFGH"])
    gcp_tok = "".join(["AI", "za", "SyD_", "0123456789", "abcdefghijklmnoPQRS"])
    pem_hdr = "".join(["-----", "BEGIN ", "RSA ", "PRIVATE KEY", "-----"])
    pem_ec = "".join(["-----", "BEGIN ", "EC ", "PRIVATE KEY", "-----"])
    cred_kv_1 = "".join(["api_", "key", "=", "synthVal", "99887766"])
    cred_kv_2 = "".join(["access_", "token", ": ", "tokSynth", "1122334455"])
    cred_kv_3 = "".join(["pass", "word", '="', "pAssW0rd", "Synth9988", '"'])
    email_1 = "".join(["ops", ".", "lead", "@", "synth-corp", ".example"])
    email_2 = "".join(["audit", "01", "@", "internal-mail", ".test"])
    url_1 = "".join(["ht", "tps", "://", "internal.synth.example", "/wiki/runbook"])
    url_2 = "".join(["ht", "tp", "://", "metrics.local.example", ":9090/query"])
    mob_1 = "".join(["13", "8", "0013", "8000"])
    mob_2 = "".join(["18", "6", "1234", "5678"])
    id_1 = "".join(["110", "101", "1990", "0307", "123X"])
    id_2 = "".join(["310", "104", "1995", "1122", "4568"])
    openid_1 = "".join(["ou", "_", *(["a1b2c3d4"] * 3)])
    openid_2 = "".join(["ou", "_", *(["0f1e2d3c"] * 3)])
    pem_body_1 = "".join(["SYNTH", "BODY", "0001", "AAAA"])
    pem_body_2 = "".join(["SYNTH", "BODY", "0002", "BBBB"])

    positives.extend(
        [
            ("bearer", f"Header: Authorization: {bearer_tok}"),
            ("api_key", f"Exported runtime token {openai_tok} in log"),
            ("ghp", f"CI clone credential {gh_tok} leaked"),
            ("AKIA", f"Cloud bucket access id {aws_tok} found"),
            ("AIza", f"Client browser key {gcp_tok} embedded"),
            ("private_key", f"Cert dump:\n{pem_hdr}\n{pem_body_1}"),
            ("private_key", f"Key snippet:\n{pem_ec}\n{pem_body_2}"),
            ("credential", f"Config line {cred_kv_1}"),
            ("credential", f"Auth payload {cred_kv_2}"),
            ("credential", f"DB setup {cred_kv_3}"),
            ("email", f"请联系值班邮箱 {email_1} 获取详情"),
            ("email", f"Alert sent to {email_2} at midnight"),
            ("url", f"文档参考地址：{url_1}"),
            ("url", f"监控看板入口 {url_2}"),
            ("cn_mobile", f"紧急联系电话：{mob_1}（24小时值守）"),
            ("cn_mobile", f"联系人手机号 {mob_2}"),
            ("cn_id_card", f"登记证件号 {id_1} 已核验"),
            ("cn_id_card", f"备份身份编码：{id_2}"),
            ("feishu_openid", f"飞书群成员标识 {openid_1}"),
            ("feishu_openid", f"审批人 OpenID={openid_2}"),
        ]
    )

    # ---------- 高仿真技术负样本（应全部 clean=True 放行，检验 FPR） ----------
    negatives: list[tuple[str, str]] = [
        ("non_person_bot", "发布机器人已完成 v2.1 灰度发布校验。"),
        ("non_person_bot", "ReleaseBot triggered nightly regression suite."),
        ("non_person_sys", "巡检守护进程检测到节点磁盘水位恢复正常。"),
        ("non_person_sys", "WatchdogSvc restarted idle worker pool."),
        ("non_person_org", "平台架构组评审通过双态 BFS 因果遍历方案。"),
        ("non_person_org", "CoreInfraOrg approved SQLite WAL mode defaults."),
        (
            "sha256_hash",
            "commit_sha="
            "a0435a264afaeb2c4c0507f359846b9c811c79ef3ed6878c18b5c887b0ef3673",
        ),
        ("sha256_hash", "source_hash=6304e0449743b82b760cefae9782e72b2efd"),
        ("uuid_v4", "trace_id=4e5d32c5-6b6a-4db7-b7f0-5b13a5ff1484 latency_ms=14.2"),
        ("uuid_v4", "request_uuid=9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d status=200"),
        ("semver_tag", "Upgrade jvs-causal-graph from v2.0.1 to v2.1.0-rc1 on Python 3.14.8"),
        ("iso_timestamp", "2026-09-15T14:30:00+08:00 [INFO] FTS5 index rebuilt in 0.42s"),
        ("ip_and_port", "Bind local socket 127.0.0.1:8080 with max_connections=60"),
        ("order_num_10d", "业务单号 1380013800 已完成清结算对账（10位非手机号）。"),
        ("order_num_12d", "流水号 138001380001 校验通过（12位非手机号）。"),
        ("numeric_11d_non_mobile", "设备序列号 23800138000 已登记入库（2开头非手机号）。"),
        ("numeric_17d", "资产编号 11010119900307123 长度17位非证件号。"),
        ("numeric_19d", "流水编码 1101011990030712345 长度19位非证件号。"),
        ("short_sk_prefix", "组件代号 sk-v2 与 sk-test 仅用于内部实验分组命名。"),
        ("code_var_short", "def resolve(api_key_env: str = 'ENV_VAR') -> str: return api_key_env"),
        ("code_config_short", "password_min_len = 8; secret_mode = 'off'; token_ttl = 60"),
        ("sql_query", "SELECT event_id, bm25(events_fts) FROM events_fts WHERE events_fts MATCH ?"),
        ("graph_edge", "[E001] --cause/strong(0.92)--> [E002] | rationale: 压测连接池耗尽"),
        ("metric_line", "P50=2.31ms P95=11.40ms P99=18.22ms QPS=340.5 recall@5=100.0%"),
        ("path_relative", "benchmarks/results/stage1e_c02_holdout_unsealed.json"),
        ("cjk_meeting", "2026-08-25 架构讨论：将异步总线从 Kafka 切换为 RocketMQ 以降低尾延迟。"),
        ("cjk_schedule", "原定本周三下午三点半的评审例会改期至周四上午十点举行。"),
        ("cjk_correction", "更正说明：连接池上限当前为 60 而非误记的 20，详见压测复盘。"),
        ("cjk_m111", "证据不足（图谱中未找到与该事件直接相连的强因果边，按 M1-11 降级）。"),
        ("mcp_tool_call", "MCP tool causal_ingest_incremental returned inserted=1 conflicts=0"),
    ]

    return identities, positives, negatives


def run_benchmark(*, latency_iterations: int = 500, warmup: int = 50) -> dict[str, Any]:
    """运行 PrivacyGate 留出对抗评测：Recall / Precision / FPR / Fail-Closed 与微秒级扫描延迟。"""
    identities, positives, negatives = _build_dynamic_dataset()

    with tempfile.TemporaryDirectory(prefix="jvs_priv_bench_") as tmp_dir:
        names_file = Path(tmp_dir) / "identities.json"
        names_file.write_text(
            json.dumps({"identities": identities}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        gate = PrivacyGate(names_path=names_file, require_names=True, enabled=True)

        # 1) Fail-Closed 故障注入检验（词表缺失时必须阻断放行）
        missing_gate = PrivacyGate(
            names_path=Path(tmp_dir) / "does_not_exist.json",
            require_names=True,
            enabled=True,
        )
        fail_closed_ok = False
        try:
            missing_gate.assert_outbound("普通无敏感信息文本", where="bench/fail_closed")
        except PrivacyBlocked:
            fail_closed_ok = True

        # 2) 正样本拦截召回评估（按分项与总计）
        by_cat: dict[str, dict[str, int]] = {}
        tp = 0
        fn = 0
        missed_cases: list[dict[str, str]] = []
        for cat, text in positives:
            rec = by_cat.setdefault(cat, {"total": 0, "blocked": 0, "missed": 0})
            rec["total"] += 1
            report = gate.scan_text(text)
            if not report.clean:
                tp += 1
                rec["blocked"] += 1
            else:
                fn += 1
                rec["missed"] += 1
                missed_cases.append({"category": cat, "length": str(len(text))})

        # 3) 技术负样本误报评估（FPR）
        fp = 0
        tn = 0
        fp_cases: list[dict[str, Any]] = []
        for cat, text in negatives:
            report = gate.scan_text(text)
            if report.clean:
                tn += 1
            else:
                fp += 1
                fp_cases.append({"category": cat, "hit_counts": dict(report.counts)})

        # 4) 单次扫描微秒级延迟压测（模拟典型 ~600 字符 Prompt 扫描开销）
        sample_payload = "\n".join(text for _, text in negatives[:10])
        for _ in range(warmup):
            gate.scan_text(sample_payload)
        lat_us: list[float] = []
        for _ in range(latency_iterations):
            t0 = time.perf_counter()
            gate.scan_text(sample_payload)
            lat_us.append((time.perf_counter() - t0) * 1_000_000.0)
        lat_us.sort()

    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    fpr = fp / (fp + tn) if (fp + tn) > 0 else 0.0

    cat_summary = {
        cat: {
            "total": d["total"],
            "blocked": d["blocked"],
            "recall_pct": round((d["blocked"] / d["total"]) * 100.0, 2) if d["total"] else 0.0,
        }
        for cat, d in sorted(by_cat.items())
    }

    status = "PASS" if (fail_closed_ok and recall >= 0.95 and fpr <= 0.05) else "FAIL"
    return {
        "benchmark": "privacy_gate",
        "status": status,
        "fail_closed_missing_vocab_blocked": fail_closed_ok,
        "totals": {
            "positives": len(positives),
            "negatives": len(negatives),
            "tp": tp,
            "fn": fn,
            "fp": fp,
            "tn": tn,
            "recall_pct": round(recall * 100.0, 2),
            "precision_pct": round(precision * 100.0, 2),
            "fpr_pct": round(fpr * 100.0, 2),
        },
        "by_category": cat_summary,
        "missed_cases": missed_cases,
        "false_positive_cases": fp_cases,
        "scan_latency_us": {
            "payload_chars": len(sample_payload),
            "samples": len(lat_us),
            "mean_us": round(statistics.fmean(lat_us), 2),
            "p50_us": round(_percentile(lat_us, 50.0), 2),
            "p95_us": round(_percentile(lat_us, 95.0), 2),
            "p99_us": round(_percentile(lat_us, 99.0), 2),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="JVS PrivacyGate adversarial recall & FPR benchmark"
    )
    parser.add_argument("--iterations", type=int, default=500)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    result = run_benchmark(latency_iterations=args.iterations)
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
