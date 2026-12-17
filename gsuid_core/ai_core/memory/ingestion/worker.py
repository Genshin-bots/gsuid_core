"""摄入 Worker（schema_v2.1）。

每个 scope 维护环形窗口；动态读取 memory_config 配置（默认 50 条 / 静默 480s 且 >=6 条 / 最老 3600s）
触发 Pass 1 分诊，再对 extract 聚类执行 Pass 2 五态代数。
"""

from __future__ import annotations

import re
import time
import queue as sync_queue
import asyncio
from typing import Optional
from datetime import datetime, timezone
from collections.abc import Sequence, Collection

from sqlmodel import col, select

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.ai_core.memory.config import memory_config
from gsuid_core.ai_core.memory.identity import is_human_speaker_id, ensure_speaker_entity
from gsuid_core.ai_core.memory.observer import (
    ObservationRecord,
    format_pending_line,
    get_observation_queue,
)
from gsuid_core.utils.database.write_gate import sqlite_write_gate
from gsuid_core.utils.database.base_models import async_maker
from gsuid_core.ai_core.persona_reset.guard import is_scope_frozen
from gsuid_core.ai_core.memory.database.models import AIMemThread, AIMemEpisode

_WINDOW_IDLE_MIN_RECORDS = 6
WINDOW_MAX_CHARS = 8000
_SHUTDOWN_FLUSH_TIMEOUT = 20.0
_TIMER_INTERVAL = 10.0


class _ScopeWindowBuffer:
    """单 scope 环形缓冲区（worker 与 observer 共享只读快照）。"""

    def __init__(self) -> None:
        self.records: list[ObservationRecord] = []
        self.total_chars: int = 0
        self.first_at = time.time()
        self.last_activity = self.first_at

    def push(self, record: ObservationRecord) -> None:
        if not self.records:
            self.first_at = time.time()
        self.records.append(record)
        self.total_chars += len(record.raw_content)
        self.last_activity = time.time()

    def snapshot(self) -> list[ObservationRecord]:
        return list(self.records)

    def expired_by_age(self, now: float) -> bool:
        return bool(self.records) and (now - self.first_at) >= memory_config.window_max_age_seconds

    def should_flush(self, now: float) -> bool:
        if not self.records:
            return False
        if len(self.records) >= memory_config.window_max_messages:
            return True
        if len(self.records) >= 2 and self.total_chars >= WINDOW_MAX_CHARS:
            return True
        if (
            len(self.records) >= _WINDOW_IDLE_MIN_RECORDS
            and (now - self.last_activity) >= memory_config.window_idle_seconds
        ):
            return True
        return self.expired_by_age(now)

    def drain(self) -> list[ObservationRecord]:
        records = self.records
        self.records = []
        self.total_chars = 0
        self.first_at = time.time()
        self.last_activity = self.first_at
        return records

    def requeue_front(self, records: list[ObservationRecord]) -> None:
        """将滞留的 open_lines 放回队列头部，避免同一条被连续顺延。"""
        if not records:
            return
        had_newer = bool(self.records)
        self.records = [*records, *self.records]
        self.total_chars = sum(len(r.raw_content) for r in self.records)
        if not had_newer:
            now = time.time()
            self.first_at = now
            self.last_activity = now


def _aware_ts(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def split_observe_windows(
    records: Sequence[ObservationRecord],
    *,
    max_messages: int,
    idle_seconds: int,
    max_age_seconds: int,
    idle_min_records: int = _WINDOW_IDLE_MIN_RECORDS,
    max_chars: int = 0,
) -> list[list[ObservationRecord]]:
    """按生产窗口规则切分历史回放：条数 / 字符预算 / 静默间隔 / 最长驻留，全部按记录时间戳计算。"""
    if not records:
        return []
    ordered = sorted(records, key=lambda item: _aware_ts(item.timestamp))
    windows: list[list[ObservationRecord]] = []
    current: list[ObservationRecord] = []
    current_chars = 0
    for record in ordered:
        rec_chars = len(record.raw_content)
        if current:
            gap = (_aware_ts(record.timestamp) - _aware_ts(current[-1].timestamp)).total_seconds()
            age = (_aware_ts(record.timestamp) - _aware_ts(current[0].timestamp)).total_seconds()
            char_exceeded = max_chars > 0 and len(current) >= 2 and (current_chars + rec_chars) > max_chars
            if (
                len(current) >= max(1, max_messages)
                or char_exceeded
                or (len(current) >= max(1, idle_min_records) and gap >= max(1, idle_seconds))
                or age >= max(1, max_age_seconds)
            ):
                windows.append(current)
                current = []
                current_chars = 0
        current.append(record)
        current_chars += rec_chars
    if current:
        windows.append(current)
    return windows


def _budget_scope_from_scope_key(scope_key: str) -> Optional[tuple[str, str, str]]:
    prefix, _, rest = scope_key.partition(":")
    if not rest:
        return None
    if prefix == "group":
        return (rest, "", "")
    if prefix == "user_global":
        return ("", rest, "")
    if prefix == "user_in_group":
        uid, sep, gid = rest.partition("@")
        return (gid, uid, "") if sep else ("", uid, "")
    return None


def _record_ingestion_stats(record_count: int, success: bool) -> None:
    try:
        from gsuid_core.ai_core.statistics import statistics_manager

        if success:
            statistics_manager.record_memory_ingestion(record_count)
            statistics_manager.record_memory_episode_created(record_count)
        else:
            statistics_manager.record_memory_ingestion_error(record_count)
    except (ImportError, AttributeError):
        pass


async def ingest_window(
    records: list[ObservationRecord],
    scope_key: str,
    *,
    force_settle: bool = False,
    create_episodes: bool = True,
    representative_episode_id: str = "",
    deferred_out: Optional[list[ObservationRecord]] = None,
) -> dict[str, int]:
    """单窗口两阶段摄入；``create_episodes=False`` 供评测回灌跳过重复写 Episode。"""
    if not records:
        return {"episodes": 0, "entities": 0, "edges": 0, "preferences": 0, "discarded": 0}

    from gsuid_core.ai_core.gs_agent import set_budget_scope_context, reset_budget_scope_context

    _bscope = _budget_scope_from_scope_key(scope_key)
    _btoken = set_budget_scope_context(_bscope) if _bscope is not None else None
    try:
        return await _ingest_window_inner(
            records,
            scope_key,
            force_settle=force_settle,
            create_episodes=create_episodes,
            representative_episode_id=representative_episode_id,
            deferred_out=deferred_out,
        )
    finally:
        if _btoken is not None:
            reset_budget_scope_context(_btoken)


def filter_group_scope_records(
    scope_key: str,
    records: list[ObservationRecord],
) -> list[ObservationRecord]:
    """个人凭据出站行只落该用户 scope，不进群级事实抽取输入（§4.7）。"""
    if not scope_key.startswith("group:"):
        return records
    return [r for r in records if not r.personal_credential]


async def _touch_thread_activity(
    thread_id: str,
    human_uids: set[str],
    latest_ts: datetime,
    *,
    inc_episodes: int = 1,
) -> None:
    """更新故事线参与人、片段计数与活跃时间，并将 dormant 故事线重新激活。"""
    if not thread_id:
        return
    async with sqlite_write_gate, async_maker() as session:
        row = (await session.execute(select(AIMemThread).where(col(AIMemThread.id) == thread_id))).scalar_one_or_none()
        if row is None:
            return
        merged = list(row.get_participant_uids())
        for uid in sorted(human_uids):
            if uid and uid not in merged:
                merged.append(uid)
        row.set_participant_uids(merged)
        was_existing = row.episode_count > 0
        if inc_episodes > 0:
            row.episode_count = max(0, row.episode_count) + inc_episodes
        if row.status == "dormant":
            row.status = "active"
        row_last = row.last_at if row.last_at.tzinfo is not None else row.last_at.replace(tzinfo=timezone.utc)
        cand = latest_ts if latest_ts.tzinfo is not None else latest_ts.replace(tzinfo=timezone.utc)
        if was_existing:
            row.mention_count = max(1, row.mention_count) + 1
            if (cand - row_last).total_seconds() >= memory_config.session_gap_seconds:
                row.n_sessions = max(1, row.n_sessions) + 1
        else:
            row.mention_count = max(1, row.mention_count)
            row.n_sessions = max(1, row.n_sessions)
        if not was_existing or cand > row_last:
            row.last_at = cand
        row.last_mentioned_at = datetime.now(timezone.utc)
        session.add(row)
        await session.commit()


async def _ensure_cluster_speakers(scope_key: str, cluster_records: list[ObservationRecord]) -> None:
    """对窗口内真实人类发言人幂等同步唯一 speaker 实体（带 CoreUser 头像与名片）。"""
    if not scope_key.startswith(("group:", "user_global:")):
        return
    seen: set[str] = set()
    for rec in cluster_records:
        if rec.is_assistant_context or not is_human_speaker_id(rec.speaker_id):
            continue
        if rec.speaker_id in seen:
            continue
        seen.add(rec.speaker_id)
        await ensure_speaker_entity(
            scope_key=scope_key,
            user_id=rec.speaker_id,
            display_name=rec.speaker_name,
            persona_name=rec.persona_name,
            sync_vector=False,
        )


async def _ingest_window_inner(
    records: list[ObservationRecord],
    scope_key: str,
    *,
    force_settle: bool,
    create_episodes: bool,
    representative_episode_id: str = "",
    deferred_out: Optional[list[ObservationRecord]] = None,
) -> dict[str, int]:
    from gsuid_core.message_history import get_history_manager
    from gsuid_core.ai_core.memory.ingestion.algebra import extract_cluster
    from gsuid_core.ai_core.memory.ingestion.window_router import route_window

    stats = {"episodes": 0, "entities": 0, "edges": 0, "preferences": 0, "discarded": 0}
    _hm = get_history_manager()
    records = filter_group_scope_records(scope_key, records)
    if not records:
        return stats

    _img_tag_re = re.compile(r"\[图片\s+(img_[0-9a-f]{8,32})\]")
    for rec in records:
        if not rec.command_hit and rec.message_id and _hm.is_command_hit(rec.message_id):
            rec.command_hit = True
        if rec.command_hit:
            rec.raw_content = "[用户调用了 bot 功能]"
            continue
        found_ids = _img_tag_re.findall(rec.raw_content)
        if found_ids:
            digests = _hm.lookup_visual_digests(
                group_id=rec.group_id,
                user_id=rec.speaker_id,
                image_ids=found_ids,
            )
            if digests:
                rec.raw_content = _img_tag_re.sub(
                    lambda m, _d=digests: f"[图片 {m.group(1)}: {_d[m.group(1)]}]" if m.group(1) in _d else m.group(0),
                    rec.raw_content,
                )

    threads = await AIMemThread.list_active_or_dormant(scope_key, limit=15)
    route = await route_window(scope_key, records, threads, force_settle=force_settle)
    # 路由要等 LLM；期间若该 scope 进入人格重置冻结，整窗丢弃不落库。
    if is_scope_frozen(scope_key):
        return stats

    # 只对首次顺延的 open_lines 回放队列；defer_count >= 1 或 force_settle 时必须当轮落库。
    defer_indices: set[int] = set()
    if deferred_out is not None and not force_settle:
        for i in route["open_lines"]:
            if 0 <= i < len(records) and records[i].defer_count < 1:
                defer_indices.add(i)
    settled_indices: set[int] = set()

    for cluster in route["clusters"]:
        if is_scope_frozen(scope_key):
            return stats
        lines = [i for i in cluster["lines"] if 0 <= i < len(records) and i not in defer_indices]
        if not lines:
            continue
        settled_indices.update(lines)
        if cluster["action"] == "discard":
            stats["discarded"] += len(lines)
            continue

        episode_id = ""
        cluster_records = [records[i] for i in sorted(lines)]
        await _ensure_cluster_speakers(scope_key, cluster_records)
        human_uids = {
            r.speaker_id for r in cluster_records if not r.is_assistant_context and is_human_speaker_id(r.speaker_id)
        }
        latest_ts = max(r.timestamp for r in cluster_records)
        existing_thread = None
        if create_episodes:
            content = "\n".join(format_pending_line(records[i]) for i in sorted(lines))
            earliest = min(r.timestamp for r in cluster_records)
            if cluster["thread_ref"] is not None and cluster["thread_ref"].startswith("T"):
                try:
                    index = int(cluster["thread_ref"][1:]) - 1
                except ValueError:
                    index = -1
                if 0 <= index < len(threads):
                    existing_thread = threads[index].id
            cluster_speakers: set[str] = {r.speaker_id for r in cluster_records if r.speaker_id}
            for r in cluster_records:
                if r.speaker_id.startswith("__assistant_"):
                    for target_uid in r.at_targets:
                        if target_uid.strip():
                            cluster_speakers.add(target_uid.strip())
            episode = await AIMemEpisode.create_episode(
                scope_key=scope_key,
                content=content,
                speaker_ids=list(cluster_speakers),
                valid_at=earliest,
                thread_id=existing_thread,
            )
            episode_id = episode.id
            stats["episodes"] += 1
            if existing_thread:
                await _touch_thread_activity(existing_thread, human_uids, latest_ts, inc_episodes=1)

        if cluster["action"] == "extract":
            if is_scope_frozen(scope_key):
                return stats
            try:
                extracted = await asyncio.wait_for(
                    extract_cluster(
                        scope_key,
                        records,
                        sorted(lines),
                        thread_ref=cluster["thread_ref"],
                        topic_title=cluster["topic_title"],
                        episode_id=episode_id or representative_episode_id,
                        threads=list(threads),
                    ),
                    timeout=180.0,
                )
                stats["entities"] += extracted["entities"]
                stats["edges"] += extracted["edges"]
                stats["preferences"] += extracted["preferences"]
                if episode_id and extracted["thread_id"]:
                    await AIMemEpisode.assign_thread(episode_id, extracted["thread_id"])
                    if extracted["thread_id"] != existing_thread:
                        await _touch_thread_activity(extracted["thread_id"], human_uids, latest_ts, inc_episodes=1)
            except (asyncio.TimeoutError, OSError, RuntimeError, ValueError) as e:
                logger.warning(i18n_t("log.memory.algebra_extract_failed", scope_key=scope_key, e=e))

    if is_scope_frozen(scope_key):
        return stats
    leftover = [i for i in range(len(records)) if i not in defer_indices and i not in settled_indices]
    if leftover and create_episodes:
        leftover_records = [records[i] for i in leftover]
        leftover_speakers: set[str] = {r.speaker_id for r in leftover_records if r.speaker_id}
        for r in leftover_records:
            if r.speaker_id.startswith("__assistant_"):
                for target_uid in r.at_targets:
                    if target_uid.strip():
                        leftover_speakers.add(target_uid.strip())
        await AIMemEpisode.create_episode(
            scope_key=scope_key,
            content="\n".join(format_pending_line(r) for r in leftover_records),
            speaker_ids=list(leftover_speakers),
            valid_at=min(r.timestamp for r in leftover_records),
            thread_id=None,
        )
        stats["episodes"] += 1

    if deferred_out is not None and defer_indices:
        for i in sorted(defer_indices):
            rec = records[i]
            rec.defer_count += 1
            deferred_out.append(rec)

    _record_ingestion_stats(len(records), success=True)
    return stats


class IngestionWorker:
    """单例后台任务：主事件循环上的窗口消费与 flush。"""

    def __init__(self) -> None:
        self._queue = get_observation_queue()
        self._windows: dict[str, _ScopeWindowBuffer] = {}
        self._flushing: set[str] = set()
        self._llm_semaphore: asyncio.Semaphore | None = None
        self._flush_lock: asyncio.Lock | None = None
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._running = False
        self._priority_flush_at: dict[str, float] = {}

    def _on_bg_flush_done(self, task: asyncio.Task[None]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(i18n_t("log.memory.flush_fail", e=exc), exc_info=exc)

    def _spawn_flush(self, scope_key: str) -> None:
        task = asyncio.create_task(self._flush(scope_key), name=f"memory_flush:{scope_key}")
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_flush_done)

    def start(self) -> None:
        if self._running:
            logger.info(i18n_t("log.memory.ingestionworker_running_skipping_duplicate"))
            return
        self._llm_semaphore = asyncio.Semaphore(memory_config.llm_semaphore_limit)
        self._flush_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._running = True
        self._task = asyncio.create_task(self._run_forever(), name="memory_ingestion_worker")

    async def _run_forever(self) -> None:
        consume_task = asyncio.create_task(self._consume_loop(), name="memory_ingestion_consume")
        timer_task = asyncio.create_task(self._timer_loop(), name="memory_ingestion_timer")
        try:
            await asyncio.gather(consume_task, timer_task)
        finally:
            self._running = False
            for task in (consume_task, timer_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(consume_task, timer_task, return_exceptions=True)
            bg_tasks = [t for t in self._bg_tasks if not t.done()]
            for task in bg_tasks:
                task.cancel()
            if bg_tasks:
                await asyncio.gather(*bg_tasks, return_exceptions=True)
            try:
                if self._windows or not self._queue.empty():
                    await asyncio.wait_for(self._flush_all_inner(), timeout=_SHUTDOWN_FLUSH_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning(
                    i18n_t(
                        "log.memory.ingestionworker_flush_shutdown_timeout",
                        _SHUTDOWN_FLUSH_TIMEOUT=_SHUTDOWN_FLUSH_TIMEOUT,
                    )
                )
            except Exception as e:
                logger.warning(i18n_t("log.memory.pre_shutdown_ingestionworker_flush", e=e), exc_info=True)

    async def _consume_loop(self) -> None:
        while self._running:
            try:
                record: ObservationRecord = self._queue.get_nowait()
                if is_scope_frozen(record.scope_key):
                    continue
                window = self._windows.setdefault(record.scope_key, _ScopeWindowBuffer())
                window.push(record)
                if len(window.records) >= memory_config.window_max_messages and record.scope_key not in self._flushing:
                    self._spawn_flush(record.scope_key)
            except sync_queue.Empty:
                if self._stop_event is not None:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=0.2)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                raise

    async def _timer_loop(self) -> None:
        while self._running:
            if self._stop_event is not None:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=_TIMER_INTERVAL)
                    break
                except asyncio.TimeoutError:
                    pass
            now = time.time()
            for scope_key, window in list(self._windows.items()):
                if scope_key in self._flushing or not window.should_flush(now):
                    continue
                self._spawn_flush(scope_key)

    async def _flush(self, scope_key: str, *, force_settle: bool = False) -> None:
        if scope_key in self._flushing:
            return
        window = self._windows[scope_key] if scope_key in self._windows else None
        if window is None:
            return
        if is_scope_frozen(scope_key):
            window.drain()
            return
        now = time.time()
        force = force_settle or window.expired_by_age(now)
        records = window.drain()
        if not records:
            return
        self._flushing.add(scope_key)
        deferred_records: list[ObservationRecord] = []
        assert self._llm_semaphore is not None
        try:
            async with self._llm_semaphore:
                max_batch = max(memory_config.window_max_messages, 50)
                batches = [records[i : i + max_batch] for i in range(0, len(records), max_batch)]
                for batch_idx, batch in enumerate(batches, 1):
                    if is_scope_frozen(scope_key):
                        break
                    batch_deferred: list[ObservationRecord] = []
                    try:
                        await ingest_window(
                            batch,
                            scope_key,
                            force_settle=force,
                            deferred_out=batch_deferred,
                        )
                        deferred_records.extend(batch_deferred)
                    except (OSError, RuntimeError, ValueError) as e:
                        logger.error(
                            i18n_t(
                                "log.memory.ingestion_batch_fail",
                                scope_key=scope_key,
                                batch_idx=batch_idx,
                                batch_total=len(batches),
                                error=str(e),
                            ),
                            exc_info=True,
                        )
                        _record_ingestion_stats(len(batch), success=False)
        finally:
            if deferred_records:
                window.requeue_front(deferred_records)
            self._flushing.discard(scope_key)

    @property
    def is_ready(self) -> bool:
        return self._running and self._llm_semaphore is not None

    async def ingest_replay_window(self, scope_key: str, records: list[ObservationRecord]) -> dict[str, int]:
        """评测回放：按生产窗口同步执行 Pass 1 + Pass 2，复用 worker 的 LLM 并发槽。"""
        if not self._running or self._llm_semaphore is None:
            raise RuntimeError("IngestionWorker 未启动")
        async with self._llm_semaphore:
            return await ingest_window(records, scope_key, force_settle=True)

    async def _flush_all_inner(self) -> None:
        assert self._flush_lock is not None
        async with self._flush_lock:
            while not self._queue.empty():
                try:
                    record = self._queue.get_nowait()
                    self._windows.setdefault(record.scope_key, _ScopeWindowBuffer()).push(record)
                except sync_queue.Empty:
                    break
            for scope_key in list(self._windows.keys()):
                await self._flush(scope_key, force_settle=True)

    async def flush_all(self, timeout: Optional[float] = 120.0) -> None:
        if not self._running or self._flush_lock is None:
            logger.warning(i18n_t("log.memory.ingestionworker_running_skipping_flush"))
            return
        logger.info(i18n_t("log.memory.forced_synchronization_data"))
        try:
            if timeout is None:
                await self._flush_all_inner()
            else:
                await asyncio.wait_for(self._flush_all_inner(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error(i18n_t("log.memory.flush_timeout_giving_waiting", timeout=timeout))
        except Exception as e:
            logger.error(i18n_t("log.memory.flush_fail", e=e), exc_info=True)

    async def stop(self) -> None:
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(i18n_t("log.memory.exception_stopping_ingestionworker", e=e), exc_info=True)
        logger.info(i18n_t("log.memory.memory_ingestionworker_stop_stopped"))

    def request_priority_flush(self, scope_key: str) -> None:
        if not self._running:
            return
        now = time.time()
        last = self._priority_flush_at[scope_key] if scope_key in self._priority_flush_at else 0.0
        if now - last < memory_config.preference_flush_settle_seconds:
            return
        self._priority_flush_at[scope_key] = now
        self._spawn_flush(scope_key)

    def peek_buffers(self, scope_keys: Collection[str]) -> list[ObservationRecord]:
        wanted = frozenset(scope_keys)
        out: list[ObservationRecord] = []
        for key, window in self._windows.items():
            if key in wanted:
                out.extend(window.snapshot())
        return out

    def drop_frozen_buffers(self) -> int:
        """人格重置：丢掉冻结 scope 的窗口与队列积压，避免删完又被写回。"""
        dropped = 0
        for key in [k for k in self._windows if is_scope_frozen(k)]:
            dropped += len(self._windows[key].records)
            del self._windows[key]
        kept: list[ObservationRecord] = []
        while True:
            try:
                record = self._queue.get_nowait()
            except sync_queue.Empty:
                break
            if is_scope_frozen(record.scope_key):
                dropped += 1
            else:
                kept.append(record)
        for record in kept:
            self._queue.put_nowait(record)
        return dropped

    async def wait_frozen_flush_idle(self, timeout: float) -> bool:
        """等冻结 scope 上正在跑的 flush 收尾（它们写完我们再删）。超时返回 False。"""
        deadline = time.monotonic() + timeout
        while any(is_scope_frozen(k) for k in self._flushing):
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.2)
        return True


async def extract_window(
    *,
    scope_key: str,
    records: list[ObservationRecord],
    episode_id: str = "",
) -> None:
    """评测/回灌入口：共用同一套 Pass 1 + Pass 2 真值源，不重复写 Episode。"""
    if not records:
        return
    await ingest_window(
        records,
        scope_key,
        force_settle=True,
        create_episodes=False,
        representative_episode_id=episode_id,
    )
