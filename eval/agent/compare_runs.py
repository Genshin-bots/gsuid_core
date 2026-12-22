"""Compare two eval/agent JSON reports and enforce zero-regression anchor gates.

Usage::
    .\\.venv\\Scripts\\python.exe -m eval.agent.compare_runs \\
        --baseline eval/agent/results/_prod_202612_baseline.json \\
        --candidate eval/agent/results/_prod_202612_after.json \\
        --strict-anchors
"""

from __future__ import annotations

import json
import argparse
from typing import TypedDict
from pathlib import Path


class _CaseRow(TypedDict):
    id: str
    domain: str
    case_pass: bool
    status: str
    k_runs: int
    input_tokens: int
    output_tokens: int
    avg_latency: float
    firewall_saved_runs: int


def _load_rows(path: Path) -> tuple[dict[str, _CaseRow], dict[str, float | int]]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    results_raw: object = raw["results"] if "results" in raw else []
    summary_raw: object = raw["summary"] if "summary" in raw else {}
    rows: dict[str, _CaseRow] = {}
    if isinstance(results_raw, list):
        for item in results_raw:
            if not isinstance(item, dict) or "id" not in item:
                continue
            cid = str(item["id"])
            per_run = item["per_run"] if "per_run" in item else None
            k_runs = len(per_run) if isinstance(per_run, list) and len(per_run) > 0 else 1
            rows[cid] = {
                "id": cid,
                "domain": str(item["domain"]) if "domain" in item else "?",
                "case_pass": bool(item["case_pass"]) if "case_pass" in item else False,
                "status": str(item["status"]) if "status" in item else "fail",
                "k_runs": k_runs,
                "input_tokens": int(item["input_tokens"])
                if "input_tokens" in item and isinstance(item["input_tokens"], (int, float))
                else 0,
                "output_tokens": int(item["output_tokens"])
                if "output_tokens" in item and isinstance(item["output_tokens"], (int, float))
                else 0,
                "avg_latency": float(item["avg_latency"])
                if "avg_latency" in item and isinstance(item["avg_latency"], (int, float))
                else 0.0,
                "firewall_saved_runs": int(item["firewall_saved_runs"])
                if "firewall_saved_runs" in item and isinstance(item["firewall_saved_runs"], (int, float))
                else 0,
            }
    summary: dict[str, float | int] = {}
    if isinstance(summary_raw, dict):
        for key in ("pass_rate", "passed_cases", "scored_cases", "input_tokens", "output_tokens", "avg_latency_s"):
            if key in summary_raw and isinstance(summary_raw[key], (int, float)):
                summary[key] = summary_raw[key]
    return rows, summary


def _fmt_rate(rows: dict[str, _CaseRow], domain: str) -> tuple[int, int, str]:
    sub = [r for r in rows.values() if r["domain"] == domain and r["status"] != "judge_error"]
    ok = sum(1 for r in sub if r["case_pass"])
    n = len(sub)
    pct = f"{ok / n * 100:.1f}%" if n else "n/a"
    return ok, n, pct


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--strict-anchors", action="store_true", help="Exit non-zero if any anchor_* PASS -> FAIL")
    args = ap.parse_args()

    base_rows, base_sum = _load_rows(Path(args.baseline))
    cand_rows, cand_sum = _load_rows(Path(args.candidate))
    shared_ids = sorted(set(base_rows) & set(cand_rows))

    anchor_regressed: list[str] = []
    fix_improved: list[str] = []
    fix_regressed: list[str] = []
    other_regressed: list[str] = []
    other_improved: list[str] = []

    for cid in shared_ids:
        b = base_rows[cid]
        c = cand_rows[cid]
        if b["status"] == "judge_error" or c["status"] == "judge_error":
            continue
        if b["case_pass"] and not c["case_pass"]:
            if cid.startswith("anchor_") or b["domain"] == "prod_anchor":
                anchor_regressed.append(cid)
            elif cid.startswith("fix_") or b["domain"] == "prod_fix":
                fix_regressed.append(cid)
            else:
                other_regressed.append(cid)
        elif not b["case_pass"] and c["case_pass"]:
            if cid.startswith("fix_") or b["domain"] == "prod_fix":
                fix_improved.append(cid)
            else:
                other_improved.append(cid)

    b_runs = sum(base_rows[i]["k_runs"] for i in shared_ids)
    c_runs = sum(cand_rows[i]["k_runs"] for i in shared_ids)
    b_in_per_run = sum(base_rows[i]["input_tokens"] for i in shared_ids) / b_runs if b_runs > 0 else 0.0
    c_in_per_run = sum(cand_rows[i]["input_tokens"] for i in shared_ids) / c_runs if c_runs > 0 else 0.0
    tok_delta = f"{(c_in_per_run - b_in_per_run) / b_in_per_run * 100:+.1f}%" if b_in_per_run > 0 else "n/a"
    b_fw = sum(base_rows[i]["firewall_saved_runs"] for i in shared_ids)
    c_fw = sum(cand_rows[i]["firewall_saved_runs"] for i in shared_ids)
    b_lat = sum(base_rows[i]["avg_latency"] for i in shared_ids) / len(shared_ids) if shared_ids else 0.0
    c_lat = sum(cand_rows[i]["avg_latency"] for i in shared_ids) / len(shared_ids) if shared_ids else 0.0

    print("=== Eval Comparison Report ===")
    print(f"shared_cases={len(shared_ids)} (runs: base={b_runs}, cand={c_runs})")
    if shared_ids and b_runs != c_runs:
        print("WARNING: baseline and candidate use different k/run counts; compare per-run metrics.")
    print(
        f"overall pass_rate: base={float(base_sum['pass_rate']) * 100:.1f}% "
        f"-> cand={float(cand_sum['pass_rate']) * 100:.1f}%"
        if "pass_rate" in base_sum and "pass_rate" in cand_sum
        else "overall pass_rate: n/a"
    )
    for dom in ("prod_anchor", "prod_fix", "prod_holdout"):
        bok, bn, bp = _fmt_rate(base_rows, dom)
        cok, cn, cp = _fmt_rate(cand_rows, dom)
        if bn or cn:
            print(f"  {dom:14s}: {bok}/{bn} ({bp}) -> {cok}/{cn} ({cp})")
    print(f"avg_input_tokens/run (shared): {b_in_per_run:.0f} -> {c_in_per_run:.0f} ({tok_delta})")
    print(f"avg_latency_s (shared): {b_lat:.1f}s -> {c_lat:.1f}s")
    print(f"firewall_saved_runs: {b_fw} -> {c_fw}")
    print(f"anchor regressions ({len(anchor_regressed)}): {anchor_regressed}")
    print(f"fix improved ({len(fix_improved)}): {fix_improved}")
    print(f"fix regressed ({len(fix_regressed)}): {fix_regressed}")
    if other_improved:
        print(f"other improved ({len(other_improved)}): {other_improved}")
    if other_regressed:
        print(f"other regressed ({len(other_regressed)}): {other_regressed}")

    if args.strict_anchors and anchor_regressed:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
