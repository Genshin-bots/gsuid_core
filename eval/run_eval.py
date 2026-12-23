"""统一评测入口：``python eval/run_eval.py <benchmark> <stage> [...]``。

所有基准共用 ``eval/common/runner.py`` 的并发/断点续跑/坏答卷修复骨架；
新增基准只需实现三个钩子（加载题目 / 单题作答 / 单题判分）注册进 BENCHMARKS。

用法::

  # LongMemEval：摄入+作答（episode-RAG，System-1），再判分
  python eval/run_eval.py longmem probe --concurrency 12 [--start 0 --end 100]
  python eval/run_eval.py longmem judge --concurrency 12
  python eval/run_eval.py longmem report
  python eval/run_eval.py longmem diagnose --answers-file eval/longmemeval/results/answers_ssp_v3.json

  # BEAM：委托 eval/BEAM_official/run_beam_eval.py
  python eval/run_eval.py beam probe --conv 0
  python eval/run_eval.py beam judge --conv 0

  # CorpusQA：委托 eval/corpusqa/run_corpusqa.py（语料级统计 / 跨文档聚合）
  python eval/run_eval.py corpusqa download --scale 128k
  python eval/run_eval.py corpusqa all --scale 128k --limit 40
  python eval/run_eval.py corpusqa all --scale 1m --limit 20

  # LOFT：BEIR 检索 + RAG / GlobalQA
  python eval/run_eval.py loft all --task retrieval --dataset scifact --length 128k --limit 20
  python eval/run_eval.py loft all --task rag --dataset nq --length 128k --limit 20
"""

from __future__ import annotations

import os
import sys
import time
import asyncio
import argparse
import subprocess
from typing import Any, Dict, List, TypedDict

import httpx

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from eval.common import (  # noqa: E402
    DEFAULT_BASE_URL,
    dump_json,
    load_json,
    load_eval_data,
    call_replay_ready,
    call_batch_observe,
    call_replay_observe,
    judge_single_answer,
    call_chat_with_history,
    call_clear_user_global,
    extract_text_from_response,
)
from eval.common.runner import run_items, summarize_by  # noqa: E402
from eval.common.http_client import ReplayObserveStats, parse_replay_stats  # noqa: E402


class _ProdProgressRecord(TypedDict):
    question_id: str
    status: str
    msg: str
    stats: ReplayObserveStats


def _fmt_question_date(raw: str) -> str:
    """把 LongMemEval 的 ``question_date``（``2023/05/30 (Tue) 23:40``）规整为可读当前时间串。

    temporal-reasoning 类问题（"多少天前/几周前"）必须让作答模型知道"今天"，否则无从计算——
    标准 LongMemEval 协议本就把提问时间作为输入。此前未注入，是系统性低估时序推理的根因。
    """
    raw = str(raw or "").strip()
    if not raw:
        return ""
    # 去掉 "(Tue)" 这类星期注记
    return " ".join(p for p in raw.split() if not p.startswith("("))


LM_DIR = os.path.join(_PROJECT_ROOT, "eval", "longmemeval")
LM_RESULTS = os.path.join(LM_DIR, "results")
LM_ANSWERS = os.path.join(LM_RESULTS, "answers_runner.json")
LM_JUDGE = os.path.join(LM_RESULTS, "judge_runner.json")
LM_DOMAIN_ORDER = (
    "single-session-preference",
    "single-session-user",
    "single-session-assistant",
    "knowledge-update",
    "multi-session",
    "temporal-reasoning",
)


def _lm_paths(args: argparse.Namespace) -> tuple[str, str]:
    """答卷 / 判分文件路径，可用 --answers-file / --judge-file 覆盖（子集实验隔离用）。"""
    ans = getattr(args, "answers_file", None) or LM_ANSWERS
    jdg = getattr(args, "judge_file", None) or LM_JUDGE
    return ans, jdg


# --- LongMemEval ---


def _lm_load(args: argparse.Namespace) -> List[Dict[str, Any]]:
    from eval.longmemeval.run_longmem_eval import resolve_eval_data_path

    data = load_eval_data(args.eval_data or resolve_eval_data_path())
    qtype = args.question_type
    if qtype:
        data = [q for q in data if isinstance(q, dict) and q.get("question_type") == qtype]
    s = args.start if args.start is not None else 0
    e = args.end if args.end is not None else len(data)
    return data[s:e]


async def _lm_probe(args: argparse.Namespace) -> None:
    from eval.longmemeval.run_longmem_eval import flatten_haystack_with_dates

    extract = args.extract
    system2 = args.system2
    inject_date = args.inject_date
    clear_first = args.clear_first
    skip_ingest = args.skip_ingest
    qtype = args.question_type or "*"
    # extract=True 会额外跑 LLM 实体/边抽取，一窗口一次；用 batch_observe 的 extra_payload 透传，
    # 让 System-1 检索能命中 entity/edge（而非纯 episode-RAG）。
    extra_payload = {"extract": True, "extract_concurrency": 10} if extract else None
    answers_file, _ = _lm_paths(args)
    print(
        f"[lm-probe] extract={extract} system2={system2} inject_date={inject_date} "
        f"clear_first={clear_first} skip_ingest={skip_ingest} "
        f"enable_tools={args.enable_tools} "
        f"type={qtype} persona={args.persona_name or '评测助手'} "
        f"concurrency={args.concurrency} -> {os.path.basename(answers_file)}"
    )
    items = _lm_load(args)
    async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout), trust_env=False) as client:

        async def one(q: Dict[str, Any]) -> Dict[str, Any]:
            qid = q["question_id"]
            user_id = f"{args.user_prefix}{qid}"
            if not skip_ingest:
                turns = flatten_haystack_with_dates(q.get("haystack_sessions", []), q.get("haystack_dates", []))
                # 清库再灌，避免历史遗留 / 部分 scope 污染检索（评测态每题独立 scope）
                if clear_first:
                    await call_clear_user_global(client, args.base_url, user_id, timeout=args.timeout)
                obs = await call_batch_observe(
                    client=client,
                    base_url=args.base_url,
                    user_id=user_id,
                    turns=turns,
                    flush=True,
                    timeout=args.timeout,
                    extra_payload=extra_payload,
                )
                if obs.get("status") != 0:
                    raise RuntimeError(f"batch_observe: {obs.get('msg')}")
            message = q["question"]
            clock_at = None
            if inject_date:
                clock_at = _fmt_question_date(q.get("question_date", "")) or None
            resp = await call_chat_with_history(
                client=client,
                base_url=args.base_url,
                user_id=user_id,
                message=message,
                history=[],
                timeout=args.timeout,
                enable_observer=False,
                enable_system2=system2,
                enable_tools=args.enable_tools,
                persona_name=args.persona_name or "评测助手",
                clock_at=clock_at,
            )
            status = resp.get("status_code", -1)
            answer = extract_text_from_response(resp.get("data")) if status == 200 else f"[ERROR] status_code={status}"
            return {
                "question_id": qid,
                "question_type": q.get("question_type", "unknown"),
                "question": q["question"],
                "standard_answer": q.get("answer", ""),
                "agent_answer": answer,
                "memory": resp.get("memory"),
                "status_code": status,
            }

        await run_items(
            items,
            one,
            answers_file,
            concurrency=args.concurrency,
            resume=True,
            repair=True,
            label="lm-probe",
        )


async def _lm_ingest(args: argparse.Namespace) -> None:
    """只灌库、不作答；随后用 probe --skip-ingest 并发跑 LLM。"""
    from eval.longmemeval.run_longmem_eval import flatten_haystack_with_dates

    answers_file, _ = _lm_paths(args)
    done: set[str] = set()
    try:
        existing = await asyncio.to_thread(load_json, answers_file)
        done = {
            str(r["question_id"])
            for r in existing
            if isinstance(r, dict) and r.get("status_code") == 200 and r.get("question_id")
        }
    except (OSError, ValueError) as e:
        print(f"[lm-ingest] 读取已完成答卷失败，按全量灌库: {e}")

    items = [q for q in _lm_load(args) if str(q.get("question_id")) not in done]
    conc = max(args.ingest_concurrency, 1)
    extra_payload = {"extract": True, "extract_concurrency": 10} if args.extract else None
    print(
        f"[lm-ingest] 待灌 {len(items)} 题，已完成 {len(done)} 题，并发 {conc}，clear_first={args.clear_first}",
        flush=True,
    )
    sem = asyncio.Semaphore(conc)

    async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout), trust_env=False) as client:

        async def one(q: Dict[str, Any]) -> None:
            qid = q["question_id"]
            user_id = f"{args.user_prefix}{qid}"
            async with sem:
                turns = flatten_haystack_with_dates(q.get("haystack_sessions", []), q.get("haystack_dates", []))
                if args.clear_first:
                    await call_clear_user_global(client, args.base_url, user_id, timeout=args.timeout)
                obs = await call_batch_observe(
                    client=client,
                    base_url=args.base_url,
                    user_id=user_id,
                    turns=turns,
                    flush=True,
                    timeout=args.timeout,
                    extra_payload=extra_payload,
                )
                if obs.get("status") != 0:
                    raise RuntimeError(f"batch_observe: {obs.get('msg')}")
                print(f"[lm-ingest] {qid} done", flush=True)

        results = await asyncio.gather(*[one(q) for q in items], return_exceptions=True)
        failed = [(q["question_id"], r) for q, r in zip(items, results) if isinstance(r, Exception)]
        for qid, err in failed:
            print(f"[lm-ingest] {qid} 失败: {err}", flush=True)
        if failed:
            raise SystemExit(1)


def _prod_progress_path(args: argparse.Namespace) -> str:
    tag = f"_{args.tag}" if args.tag else ""
    return os.path.join(LM_RESULTS, f"ingest_prod_progress{tag}.json")


async def _lm_ingest_prod(args: argparse.Namespace) -> None:
    """按生产 observer 窗口链路灌库：窗口聚合 Episode + Pass 1/2（实体/边/偏好/故事线）。"""
    from eval.longmemeval.run_longmem_eval import flatten_haystack_with_dates

    items = _lm_load(args)
    progress_file = _prod_progress_path(args)
    records_by_id: dict[str, _ProdProgressRecord] = {}
    done: set[str] = set()
    if await asyncio.to_thread(os.path.isfile, progress_file):
        raw = await asyncio.to_thread(load_json, progress_file)
        if isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict) or "question_id" not in entry:
                    continue
                qid = str(entry["question_id"])
                status_str = str(entry["status"]) if "status" in entry else "fail"
                msg_str = str(entry["msg"]) if "msg" in entry else ""
                raw_stats: ReplayObserveStats = parse_replay_stats(entry["stats"]) if "stats" in entry else {}
                records_by_id[qid] = {
                    "question_id": qid,
                    "status": status_str,
                    "msg": msg_str,
                    "stats": raw_stats,
                }
                if status_str == "ok":
                    done.add(qid)
    todo = [q for q in items if "question_id" in q and str(q["question_id"]) not in done]
    conc = max(args.ingest_concurrency, 1)
    print(
        f"[lm-ingest-prod] 待灌 {len(todo)} 题，已完成 {len(done)} 题，并发 {conc}",
        flush=True,
    )
    sem = asyncio.Semaphore(conc)
    write_lock = asyncio.Lock()
    failures: list[tuple[str, str]] = []

    async with httpx.AsyncClient(timeout=httpx.Timeout(max(args.timeout, 3600.0)), trust_env=False) as client:
        ready_deadline = time.monotonic() + 300.0
        while not await call_replay_ready(client, args.base_url):
            if time.monotonic() >= ready_deadline:
                print("[lm-ingest-prod] IngestionWorker 未就绪，退出", flush=True)
                raise SystemExit(1)
            await asyncio.sleep(2.0)

        async def one(q: dict[str, object]) -> None:
            qid = str(q["question_id"])
            user_id = f"{args.user_prefix}{qid}"
            sessions = (
                q["haystack_sessions"] if "haystack_sessions" in q and isinstance(q["haystack_sessions"], list) else []
            )
            dates = q["haystack_dates"] if "haystack_dates" in q and isinstance(q["haystack_dates"], list) else []
            async with sem:
                turns = flatten_haystack_with_dates(sessions, dates)
                if not turns:
                    status = 1
                    msg = "empty haystack turns"
                    stats: ReplayObserveStats = {}
                else:
                    clear_err = ""
                    if args.clear_first:
                        clear_resp = await call_clear_user_global(client, args.base_url, user_id, timeout=180.0)
                        clear_status = clear_resp["status"] if "status" in clear_resp else 1
                        if clear_status != 0:
                            clear_msg = clear_resp["msg"] if "msg" in clear_resp else "unknown"
                            clear_err = f"clear_user_global failed: {clear_msg}"
                    if clear_err:
                        status = 1
                        msg = clear_err
                        stats = {}
                    else:
                        resp = await call_replay_observe(
                            client=client,
                            base_url=args.base_url,
                            user_id=user_id,
                            turns=turns,
                            persona_name=args.persona_name or "评测助手",
                            timeout=max(args.timeout, 3600.0),
                        )
                        status = resp["status"]
                        msg = resp["msg"]
                        stats = resp["data"] if resp["data"] is not None else {}
                        if (
                            status == 0
                            and stats
                            and (stats["entities"] if "entities" in stats else 0) == 0
                            and (stats["edges"] if "edges" in stats else 0) == 0
                            and (stats["threads"] if "threads" in stats else 0) == 0
                        ):
                            status = 1
                            msg = "zero-structure extraction (likely quota exhausted)"
                rec: _ProdProgressRecord = {
                    "question_id": qid,
                    "status": "ok" if status == 0 else "fail",
                    "msg": msg,
                    "stats": stats,
                }
                async with write_lock:
                    records_by_id[qid] = rec
                    snapshot = list(records_by_id.values())
                    await asyncio.to_thread(dump_json, progress_file, snapshot)
                    if status == 0:
                        w = stats["windows"] if "windows" in stats else 0
                        ep = stats["episodes"] if "episodes" in stats else 0
                        en = stats["entities"] if "entities" in stats else 0
                        ed = stats["edges"] if "edges" in stats else 0
                        pr = stats["preferences"] if "preferences" in stats else 0
                        th = stats["threads"] if "threads" in stats else 0
                        print(
                            f"[lm-ingest-prod] {qid} done windows={w} episodes={ep} "
                            f"entities={en} edges={ed} prefs={pr} threads={th}",
                            flush=True,
                        )
                    else:
                        failures.append((qid, msg or "unknown"))
                        print(f"[lm-ingest-prod] {qid} 失败: {msg}", flush=True)

        results = await asyncio.gather(*[one(q) for q in todo], return_exceptions=True)
        for q, result in zip(todo, results):
            if isinstance(result, Exception):
                qid = str(q["question_id"])
                failures.append((qid, repr(result)))
                print(f"[lm-ingest-prod] {qid} 异常: {result}", flush=True)

    if failures:
        print(f"[lm-ingest-prod] 失败 {len(failures)} 题", flush=True)
        raise SystemExit(1)
    print("[lm-ingest-prod] 全部完成", flush=True)


async def _lm_judge(args: argparse.Namespace) -> None:
    answers_file, judge_file = _lm_paths(args)
    answers = load_json(answers_file)
    ok = [a for a in answers if a.get("status_code") == 200]
    print(f"[lm-judge] 有效答卷 {len(ok)}/{len(answers)} <- {os.path.basename(answers_file)}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout), trust_env=False) as client:

        async def one(a: Dict[str, Any]) -> Dict[str, Any]:
            j = await judge_single_answer(
                client=client,
                base_url=args.base_url,
                question=a.get("question", ""),
                standard_answer=a.get("standard_answer", ""),
                agent_answer=a.get("agent_answer", ""),
                timeout=args.timeout,
                question_id=str(a.get("question_id", "")),
                question_type=str(a.get("question_type", "")),
                prompt_style="longmemeval",
            )
            return {
                "question_id": a["question_id"],
                "question_type": a.get("question_type", "unknown"),
                "judge": {"passed": bool(j.get("correct")), "reason": j.get("reason", "")},
            }

        await run_items(
            ok,
            one,
            judge_file,
            concurrency=args.concurrency,
            resume=True,
            repair=True,
            label="lm-judge",
        )
    _lm_report(judge_file)


def _lm_report(judge_file: str = LM_JUDGE) -> None:
    if not os.path.isfile(judge_file):
        print("[lm-report] 无判分文件")
        return
    records = load_json(judge_file)
    stats = summarize_by(records, type_field="question_type")
    total = stats.pop("__all__")
    print("\n===== LongMemEval 结果 =====")
    for cat, s in sorted(stats.items()):
        print(f"  {cat:28s} {s['passed']}/{s['total']} ({s['passed'] / max(s['total'], 1) * 100:.1f}%)")
    print(f"  TOTAL: {total['passed']}/{total['total']} ({total['passed'] / max(total['total'], 1) * 100:.2f}%)")
    summary_name = "summary_runner.json"
    if judge_file != LM_JUDGE:
        summary_name = "summary_" + os.path.splitext(os.path.basename(judge_file))[0] + ".json"
    dump_json(os.path.join(LM_RESULTS, summary_name), {"stats": stats, "total": total})


def _lm_diagnose(args: argparse.Namespace) -> None:
    """对照答卷/判分，并可选查库里金标词是否落在该题 scope。"""
    import re
    import sqlite3

    answers_file, judge_file = _lm_paths(args)
    if not os.path.isfile(answers_file):
        print(f"[lm-diagnose] 无答卷 {answers_file}")
        return
    answers = load_json(answers_file)
    judges = {r["question_id"]: r for r in (load_json(judge_file) if os.path.isfile(judge_file) else [])}
    passed = 0
    total = 0
    db = os.path.join(_PROJECT_ROOT, "data", "GsData.db")
    conn: sqlite3.Connection | None = sqlite3.connect(db) if os.path.isfile(db) else None
    tok_re = re.compile(r"[A-Za-z]{4,}|[0-9]{3,}|[一-鿿]{2,}")
    print(f"[lm-diagnose] answers={os.path.basename(answers_file)} judge={os.path.basename(judge_file)}")
    for a in answers:
        qid = str(a.get("question_id") or "")
        rec = judges[qid] if qid in judges else {}
        judge = rec["judge"] if "judge" in rec and isinstance(rec["judge"], dict) else {}
        ok = bool(judge["passed"]) if "passed" in judge else False
        total += 1
        if ok:
            passed += 1
        gold = str(a.get("standard_answer") or "")
        ans = str(a.get("agent_answer") or "").replace("\n", " / ")
        mark = "PASS" if ok else "FAIL"
        print(f"\n{mark} {qid}  {(a.get('question') or '')[:80]}")
        print(f"  GOLD {gold[:140].replace(chr(10), ' / ')}")
        print(f"  ANS  {ans[:160]}")
        if conn is None or not qid:
            continue
        scope = f"user_global:eval_{qid}"
        n_ep = conn.execute("SELECT COUNT(*) FROM aimemepisode WHERE scope_key=?", (scope,)).fetchone()
        ep_n = int(n_ep[0]) if n_ep else 0
        kws = []
        seen: set[str] = set()
        for m in tok_re.finditer(gold):
            w = m.group(0)
            key = w.lower()
            if key in seen or len(w) < 4:
                continue
            seen.add(key)
            kws.append(w)
            if len(kws) >= 6:
                break
        hits = []
        for kw in kws:
            row = conn.execute(
                "SELECT COUNT(*) FROM aimemepisode WHERE scope_key=? AND content LIKE ?",
                (scope, f"%{kw}%"),
            ).fetchone()
            hits.append(f"{kw}={int(row[0]) if row else 0}")
        print(f"  DB   episodes={ep_n}  {', '.join(hits)}")
    if conn is not None:
        conn.close()
    print(f"\n===== diagnose {passed}/{total} ({passed / max(total, 1) * 100:.1f}%) =====")


def _domain_files(qtype: str, tag: str | None) -> tuple[str, str]:
    slug = qtype.replace("-", "_")
    suffix = f"_{tag}" if tag else ""
    return (
        os.path.join(LM_RESULTS, f"answers_{slug}{suffix}.json"),
        os.path.join(LM_RESULTS, f"judge_{slug}{suffix}.json"),
    )


async def _lm_run_domains(args: argparse.Namespace) -> None:
    """按域 probe+judge。生产 Chat：tools + 目录卡 + clock_at + skip-ingest。"""
    types = (args.question_type,) if args.question_type else LM_DOMAIN_ORDER
    tag = args.tag if args.tag else None
    args.skip_ingest = True
    args.inject_date = True
    args.enable_tools = True
    args.concurrency = 1
    for qtype in types:
        args.question_type = qtype
        args.answers_file, args.judge_file = _domain_files(qtype, tag)
        print(f"\n===== domain {qtype} =====", flush=True)
        args.timeout = 4000.0
        await _lm_probe(args)
        args.timeout = 180.0
        await _lm_judge(args)
    print("\n===== run-domains done =====", flush=True)


def _lm_answer_is_infra(answer: dict[str, object]) -> bool:
    """传输/进程故障，不是内容 FAIL。内容错题不得被 mark-fails 重跑。"""
    status = answer["status_code"] if "status_code" in answer else 200
    if isinstance(status, int) and status not in (200, 0):
        return True
    raw = answer["agent_answer"] if "agent_answer" in answer else ""
    text = raw if isinstance(raw, str) else str(raw)
    if not text.strip():
        return True
    if text.startswith("[ERROR]"):
        return True
    low = text.lower()
    if "connecterror" in low or "all connection" in low:
        return True
    return "session_log_not_found" in low


def _lm_mark_fails(args: argparse.Namespace) -> None:
    """只把传输/空答失败改成 [ERROR] rerun，内容 FAIL 保留。"""
    tag = args.tag if args.tag else None
    if args.answers_file or args.judge_file:
        pairs = [_lm_paths(args)]
    else:
        types = (args.question_type,) if args.question_type else LM_DOMAIN_ORDER
        pairs = [_domain_files(qtype, tag) for qtype in types]
    total_fail = 0
    for ans_path, jdg_path in pairs:
        if not os.path.isfile(ans_path) or not os.path.isfile(jdg_path):
            print(f"[mark-fails] skip missing {os.path.basename(ans_path)}")
            continue
        answers = load_json(ans_path)
        judges = load_json(jdg_path)
        answers_by_id: dict[str, dict[str, object]] = {}
        for a in answers:
            if isinstance(a, dict) and "question_id" in a:
                answers_by_id[str(a["question_id"])] = a
        fail_ids: set[str] = set()
        for it in judges:
            if not isinstance(it, dict) or "question_id" not in it:
                continue
            judge = it["judge"] if "judge" in it else None
            if not isinstance(judge, dict):
                continue
            passed = bool(judge["passed"]) if "passed" in judge else False
            if passed:
                continue
            qid = str(it["question_id"])
            ans = answers_by_id[qid] if qid in answers_by_id else None
            if ans is None or _lm_answer_is_infra(ans):
                fail_ids.add(qid)
        n_ans = 0
        for a in answers:
            if not isinstance(a, dict) or "question_id" not in a:
                continue
            if str(a["question_id"]) not in fail_ids:
                continue
            a["agent_answer"] = "[ERROR] rerun"
            a["status_code"] = -1
            n_ans += 1
        dump_json(ans_path, answers)
        kept = [
            j for j in judges if isinstance(j, dict) and "question_id" in j and str(j["question_id"]) not in fail_ids
        ]
        dump_json(jdg_path, kept)
        total_fail += len(fail_ids)
        print(f"[mark-fails] {os.path.basename(ans_path)}: marked {n_ans} infra fails, kept {len(kept)} judges")
    print(f"[mark-fails] total infra fails marked {total_fail}")


# --- BEAM（委托既有脚本，保持状态文件/CLI 兼容） ---


_DELEGATED_SCRIPTS = {
    "beam": os.path.join("eval", "BEAM_official", "run_beam_eval.py"),
    "corpusqa": os.path.join("eval", "corpusqa", "run_corpusqa.py"),
    "loft": os.path.join("eval", "loft", "run_loft.py"),
}


def delegated_command(argv: list[str]) -> list[str] | None:
    """beam / corpusqa / loft 原样把子命令参数转给脚本，不套 LongMem 默认值。"""
    if len(argv) < 3 or argv[1] not in _DELEGATED_SCRIPTS:
        return None
    script = os.path.join(_PROJECT_ROOT, _DELEGATED_SCRIPTS[argv[1]])
    return [sys.executable, script, argv[2], *argv[3:]]


# --- CLI ---


def main() -> int:
    forwarded = delegated_command(sys.argv)
    if forwarded is not None:
        print("[delegate]", " ".join(forwarded))
        return subprocess.call(forwarded, cwd=_PROJECT_ROOT)
    p = argparse.ArgumentParser(description="统一评测入口")
    p.add_argument("benchmark", choices=["longmem", "beam", "corpusqa", "loft"])
    p.add_argument(
        "stage",
        help="longmem: ingest/ingest-prod/probe/judge/report/diagnose/run-domains/mark-fails; beam: 透传",
    )
    p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p.add_argument("--eval-data", default=None)
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--concurrency", type=int, default=12)
    p.add_argument(
        "--extract", action="store_true", help="probe: 摄入时跑 LLM 实体/边抽取（System-1 图检索，非纯 episode-RAG）"
    )
    p.add_argument("--system2", action="store_true", help="probe: 作答时启用 System-2 分层图遍历")
    p.add_argument(
        "--inject-date", action="store_true", help="probe: 把 question_date 作为 clock_at 传入（时序推理必需）"
    )
    p.add_argument("--clear-first", action="store_true", help="probe: 每题摄入前清空该 scope，避免历史遗留污染")
    p.add_argument("--answers-file", default=None, help="覆盖答卷文件路径（子集实验隔离用）")
    p.add_argument("--judge-file", default=None, help="覆盖判分文件路径（子集实验隔离用）")
    p.add_argument(
        "--question-type",
        default=None,
        help="probe/load: 只跑该 question_type（如 single-session-preference）",
    )
    p.add_argument(
        "--skip-ingest",
        action="store_true",
        help="probe: 跳过 clear/batch_observe，复用库里已摄入记忆只重作答",
    )
    p.add_argument(
        "--ingest-concurrency",
        type=int,
        default=1,
        help="ingest: 并发灌库数；本地 CPU 嵌入建议 1，>1 只会分走 ONNX 线程",
    )
    p.add_argument(
        "--persona-name",
        default="评测助手",
        help="probe/ingest-prod: 作答或回放人格（默认评测助手：必须作答、禁止静音）",
    )
    p.add_argument(
        "--enable-tools",
        action="store_true",
        help="probe: 装配真实工具（含 search_cognition），对齐生产 Chat",
    )
    p.add_argument("--tag", default=None, help="run-domains/mark-fails: 答卷文件后缀，如 prod7")
    p.add_argument(
        "--user-prefix",
        default="eval_",
        help="probe: 每题 user_global scope 前缀，默认 eval_；并行评测用独立前缀避免清库写锁",
    )
    args, _extra = p.parse_known_args()

    if args.benchmark in _DELEGATED_SCRIPTS:
        print(f"未知 stage: {args.stage}")
        return 2
    if args.stage == "probe":
        asyncio.run(_lm_probe(args))
    elif args.stage == "ingest":
        asyncio.run(_lm_ingest(args))
    elif args.stage == "ingest-prod":
        asyncio.run(_lm_ingest_prod(args))
    elif args.stage == "judge":
        asyncio.run(_lm_judge(args))
    elif args.stage == "report":
        _, judge_file = _lm_paths(args)
        _lm_report(judge_file)
    elif args.stage == "diagnose":
        _lm_diagnose(args)
    elif args.stage == "run-domains":
        asyncio.run(_lm_run_domains(args))
    elif args.stage == "mark-fails":
        _lm_mark_fails(args)
    else:
        print(f"未知 stage: {args.stage}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
