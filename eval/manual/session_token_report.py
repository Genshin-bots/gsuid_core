"""只读统计工具：分析 AI Session 日志的单步输入 Token、多步率、缓存命中率与 user_input 各块字数。

用法示例::

    uv run --dev python eval/manual/session_token_report.py data/ai_core/session_logs
    uv run --dev python eval/manual/session_token_report.py --since-minutes 60 --create-by Chat
"""

from __future__ import annotations

import re
import json
import time
import argparse
import statistics
from typing import Sequence
from pathlib import Path
from collections import Counter
from dataclasses import field, dataclass

_BLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("long_term_memory", re.compile(r"\[长期记忆\]")),
    ("speaker_pref", re.compile(r"【当前说话人要求与习惯】")),
    ("speaker_bg", re.compile(r"【当前说话人背景】")),
    ("anchor_lore", re.compile(r"\[人物档案锚点\]|【人物档案锚点】")),
    ("life_journal", re.compile(r"\[生活手账\]")),
    ("inbox_pending", re.compile(r"\[待你回应\]|（待你回应）|[★☆]#")),
    ("evidence", re.compile(r"【(?:凭据与工具依据|工具证据)】")),
    ("history_block", re.compile(r"\[历史对话\]|\[(?:近期对话|群聊时间线)\]")),
    ("untrusted_fence", re.compile(r"<untrusted\b")),
    ("system_hint", re.compile(r"（系统[：:]")),
)

_SECTION_SPLIT_RE = re.compile(r"\n{2,}")


@dataclass
class TokenReport:
    files_scanned: int = 0
    runs_total: int = 0
    multi_step_runs: int = 0
    step_inputs: list[int] = field(default_factory=list)
    step_outputs: list[int] = field(default_factory=list)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_read_tokens: int = 0
    total_cache_write_tokens: int = 0
    system_prompt_chars: list[int] = field(default_factory=list)
    wire_tool_counts: list[int] = field(default_factory=list)
    user_input_chars: list[int] = field(default_factory=list)
    tool_return_chars: list[int] = field(default_factory=list)
    block_chars: Counter[str] = field(default_factory=Counter)
    block_hits: Counter[str] = field(default_factory=Counter)
    prefix_breaks: Counter[str] = field(default_factory=Counter)
    output_blocks: Counter[str] = field(default_factory=Counter)


def _as_int(val: object) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    return 0


def _as_str(val: object) -> str:
    return val if isinstance(val, str) else ""


def _dict_field(obj: object, key: str) -> object:
    if isinstance(obj, dict) and key in obj:
        return obj[key]
    return None


def _classify_section(section: str) -> str:
    for name, pat in _BLOCK_PATTERNS:
        if pat.search(section):
            return name
    return "other_user_text"


def _analyze_user_input(text: str, report: TokenReport) -> None:
    if not text:
        return
    report.user_input_chars.append(len(text))
    for seg in _SECTION_SPLIT_RE.split(text):
        part = seg.strip()
        if not part:
            continue
        label = _classify_section(part)
        report.block_chars[label] += len(part)
        report.block_hits[label] += 1


def _scan_file(path: Path, report: TokenReport, *, create_by: str) -> None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    file_create_by = _as_str(_dict_field(raw, "create_by"))
    if create_by and file_create_by != create_by:
        return
    entries = _dict_field(raw, "entries")
    if not isinstance(entries, list):
        return

    report.files_scanned += 1
    in_run = False
    run_steps = 0
    run_saw_step_usage = False

    def _close_run() -> None:
        nonlocal in_run, run_steps, run_saw_step_usage
        if not in_run:
            return
        report.runs_total += 1
        if run_steps >= 2:
            report.multi_step_runs += 1
        in_run = False
        run_steps = 0
        run_saw_step_usage = False

    for item in entries:
        if not isinstance(item, dict):
            continue
        etype = _as_str(_dict_field(item, "type"))
        data = _dict_field(item, "data")
        if not isinstance(data, dict):
            data = {}

        if etype == "run_start":
            _close_run()
            in_run = True
            run_steps = 0
            run_saw_step_usage = False
        elif etype == "run_end":
            _close_run()
        elif etype == "system_prompt":
            content = _as_str(_dict_field(data, "content"))
            if content:
                report.system_prompt_chars.append(len(content))
        elif etype in ("wire_tools_list", "tools_list"):
            tools = _dict_field(data, "tools")
            if isinstance(tools, list):
                report.wire_tool_counts.append(len(tools))
        elif etype == "user_input":
            content = _as_str(_dict_field(data, "content"))
            _analyze_user_input(content, report)
        elif etype == "tool_return":
            content = _as_str(_dict_field(data, "content")) or _as_str(_dict_field(data, "result"))
            if content:
                report.tool_return_chars.append(len(content))
        elif etype == "step_usage":
            inp = _as_int(_dict_field(data, "input_tokens"))
            out = _as_int(_dict_field(data, "output_tokens"))
            cr = _as_int(_dict_field(data, "cache_read_tokens"))
            cw = _as_int(_dict_field(data, "cache_write_tokens"))
            if inp > 0 or out > 0:
                if not in_run:
                    in_run = True
                run_steps += 1
                run_saw_step_usage = True
                report.step_inputs.append(inp)
                report.step_outputs.append(out)
                report.total_input_tokens += inp
                report.total_output_tokens += out
                report.total_cache_read_tokens += cr
                report.total_cache_write_tokens += cw
        elif etype == "token_usage":
            if not run_saw_step_usage:
                inp = _as_int(_dict_field(data, "input_tokens"))
                out = _as_int(_dict_field(data, "output_tokens"))
                cr = _as_int(_dict_field(data, "cache_read_tokens"))
                cw = _as_int(_dict_field(data, "cache_write_tokens"))
                if inp > 0 or out > 0:
                    if not in_run:
                        in_run = True
                    run_steps = max(run_steps, 1)
                    report.step_inputs.append(inp)
                    report.step_outputs.append(out)
                    report.total_input_tokens += inp
                    report.total_output_tokens += out
                    report.total_cache_read_tokens += cr
                    report.total_cache_write_tokens += cw
        elif etype == "prefix_break":
            reason = _as_str(_dict_field(data, "reason")) or "unknown"
            report.prefix_breaks[reason] += 1
        elif etype == "output_block":
            reason = _as_str(_dict_field(data, "reason")) or "unknown"
            report.output_blocks[reason] += 1

    _close_run()


def _quantile_summary(values: Sequence[int]) -> str:
    if not values:
        return "n=0"
    ordered = sorted(values)
    n = len(ordered)
    p90 = ordered[min(n - 1, int(n * 0.9))]
    med = int(statistics.median(ordered))
    mean = int(statistics.mean(ordered))
    return f"n={n} min={ordered[0]} med={med} mean={mean} p90={p90} max={ordered[-1]}"


def collect_report(
    log_dir: Path,
    *,
    since_minutes: float | None = None,
    create_by: str = "",
    include_subagents: bool = False,
    limit: int = 0,
) -> TokenReport:
    report = TokenReport()
    if not log_dir.exists():
        return report
    cutoff = (time.time() - since_minutes * 60.0) if since_minutes is not None else 0.0
    candidates = [p for p in log_dir.glob("*.json") if p.is_file()]
    if include_subagents and (log_dir / "subagents").is_dir():
        candidates.extend(p for p in (log_dir / "subagents").glob("*.json") if p.is_file())
    filtered: list[tuple[float, Path]] = []
    for p in candidates:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if cutoff > 0.0 and mtime < cutoff:
            continue
        filtered.append((mtime, p))
    filtered.sort(key=lambda pair: pair[0], reverse=True)
    if limit > 0:
        filtered = filtered[:limit]
    for _, p in filtered:
        _scan_file(p, report, create_by=create_by)
    return report


def format_report(report: TokenReport, label: str) -> str:
    multi_rate = (report.multi_step_runs / report.runs_total * 100.0) if report.runs_total else 0.0
    cache_rate = (
        (report.total_cache_read_tokens / report.total_input_tokens * 100.0) if report.total_input_tokens else 0.0
    )
    avg_steps = (len(report.step_inputs) / report.runs_total) if report.runs_total else 0.0
    multi_summary = f"multi_step_rate={multi_rate:.1f}% ({report.multi_step_runs}/{report.runs_total})"
    cache_detail = (
        f"(read={report.total_cache_read_tokens:,} / in={report.total_input_tokens:,}, "
        f"write={report.total_cache_write_tokens:,})"
    )
    lines: list[str] = [
        f"=== Session Token Report ({label}) ===",
        f"files={report.files_scanned}  runs={report.runs_total}  steps={len(report.step_inputs)}  "
        f"avg_steps/run={avg_steps:.2f}  {multi_summary}",
        f"step_input_tokens : {_quantile_summary(report.step_inputs)}",
        f"step_output_tokens: {_quantile_summary(report.step_outputs)}",
        f"cache_read_rate   : {cache_rate:.1f}% {cache_detail}",
        f"system_prompt_len : {_quantile_summary(report.system_prompt_chars)}",
        f"wire_tools_count  : {_quantile_summary(report.wire_tool_counts)}",
        f"user_input_chars  : {_quantile_summary(report.user_input_chars)}",
        f"tool_return_chars : {_quantile_summary(report.tool_return_chars)}",
    ]
    if report.prefix_breaks:
        top_pb = ", ".join(f"{k}={v}" for k, v in report.prefix_breaks.most_common(8))
        lines.append(f"prefix_breaks     : {top_pb}")
    if report.output_blocks:
        top_ob = ", ".join(f"{k}={v}" for k, v in report.output_blocks.most_common(8))
        lines.append(f"output_blocks     : {top_ob}")
    if report.block_chars:
        lines.append("user_input block breakdown (total chars / hits / avg chars):")
        for k, total_c in report.block_chars.most_common():
            hits = report.block_hits[k]
            avg = total_c // hits if hits else 0
            lines.append(f"  - {k:18s}: total={total_c:8,d}  hits={hits:5d}  avg={avg:5d}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only session log token & injection breakdown report.")
    parser.add_argument(
        "log_dir",
        nargs="?",
        default="data/ai_core/session_logs",
        help="Path to session_logs directory (default: data/ai_core/session_logs)",
    )
    parser.add_argument("--since-minutes", type=float, default=None, help="Only include files modified within N min")
    parser.add_argument("--create-by", type=str, default="", help="Filter by top-level create_by (e.g. Chat)")
    parser.add_argument("--include-subagents", action="store_true", help="Also scan subagents/ subdirectory")
    parser.add_argument("--limit", type=int, default=0, help="Scan at most N newest files (0=all)")
    args = parser.parse_args()
    target = Path(args.log_dir)
    rep = collect_report(
        target,
        since_minutes=args.since_minutes,
        create_by=args.create_by,
        include_subagents=args.include_subagents,
        limit=args.limit,
    )
    print(format_report(rep, str(target)))


if __name__ == "__main__":
    main()
