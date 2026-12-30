"""图床延迟删除台账：上传成功后由框架持久化待删凭据，到期统一调用驱动 delete()。

- 台账落库（重启不丢），写入走后台任务，不阻塞发图链路；
- 后台协程每 10 秒巡检一次，内存里记着最早到期时间，没到期就不查库；
- 删除失败按指数退避重试，超过上限后丢弃并告警。
"""

from __future__ import annotations

import time
import asyncio
from typing import Literal, Callable, Awaitable
from dataclasses import dataclass

from sqlmodel import Field, Index, col, func, delete, select
from sqlalchemy import update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.database.base_models import BaseIDModel, with_session, with_read_session

from .protocol import sanitize_host_error

SWEEP_INTERVAL_SEC = 10.0
SWEEP_BATCH = 50
MAX_ATTEMPTS = 6
RETRY_BASE_SEC = 60.0
RETRY_MAX_SEC = 3600.0
DELETE_TIMEOUT_SEC = 15.0
# 内存里的「最早到期」提示最多信任这么久，过期后强制回库校准一次
HINT_REFRESH_SEC = 300.0


@dataclass(frozen=True)
class PendingDeleteItem:
    row_id: int
    instance_id: str
    delete_token: str
    purpose: str
    due_at: float
    attempts: int


@dataclass(frozen=True)
class DeleteAttempt:
    outcome: Literal["done", "retry"]
    message: str = ""
    unavailable: bool = False


class MediaHostPendingDelete(BaseIDModel, table=True):
    """待删除的已上传媒体（一行对应一次上传）。"""

    __table_args__ = (
        Index("ix_mediahostpendingdelete_due_at", "due_at"),
        Index("ix_mediahostpendingdelete_instance", "instance_id"),
        {"extend_existing": True},
    )

    instance_id: str = Field(default="", title="实例ID")
    delete_token: str = Field(default="", title="删除凭据")
    purpose: str = Field(default="chat_outbound", title="上传用途")
    due_at: float = Field(default=0.0, title="到期时间")
    attempts: int = Field(default=0, title="已重试次数")
    last_error: str = Field(default="", title="最近错误")
    created_at: float = Field(default=0.0, title="登记时间")

    def to_item(self) -> PendingDeleteItem:
        return PendingDeleteItem(
            row_id=int(self.id),
            instance_id=self.instance_id,
            delete_token=self.delete_token,
            purpose=self.purpose,
            due_at=float(self.due_at),
            attempts=int(self.attempts),
        )

    @classmethod
    @with_session
    async def add_entry(
        cls,
        session: AsyncSession,
        instance_id: str,
        delete_token: str,
        purpose: str,
        due_at: float,
    ) -> None:
        session.add(
            cls(
                instance_id=instance_id,
                delete_token=delete_token,
                purpose=purpose,
                due_at=due_at,
                created_at=time.time(),
            )
        )

    @classmethod
    @with_read_session
    async def list_due(cls, session: AsyncSession, now: float, limit: int) -> list[PendingDeleteItem]:
        stmt = select(cls).where(col(cls.due_at) <= now).order_by(col(cls.due_at).asc()).limit(limit)
        rows = (await session.execute(stmt)).scalars().all()
        return [row.to_item() for row in rows]

    @classmethod
    @with_read_session
    async def next_due_at(cls, session: AsyncSession) -> float | None:
        val = (await session.execute(select(func.min(col(cls.due_at))))).scalar()
        return float(val) if isinstance(val, (int, float)) else None

    @classmethod
    @with_session
    async def remove_ids(cls, session: AsyncSession, row_ids: list[int]) -> int:
        if not row_ids:
            return 0
        result = await session.execute(delete(cls).where(col(cls.id).in_(row_ids)))
        return int(result.rowcount) if isinstance(result, CursorResult) else 0

    @classmethod
    @with_session
    async def remove_token(cls, session: AsyncSession, instance_id: str, delete_token: str) -> int:
        stmt = delete(cls).where(col(cls.instance_id) == instance_id, col(cls.delete_token) == delete_token)
        result = await session.execute(stmt)
        return int(result.rowcount) if isinstance(result, CursorResult) else 0

    @classmethod
    @with_session
    async def reschedule(cls, session: AsyncSession, row_id: int, due_at: float, attempts: int, error: str) -> None:
        stmt = update(cls).where(col(cls.id) == row_id).values(due_at=due_at, attempts=attempts, last_error=error[:300])
        await session.execute(stmt)


DeleteExecutor = Callable[[PendingDeleteItem], Awaitable[DeleteAttempt]]


def retry_delay_sec(failed_times: int) -> float:
    """第 n 次失败后的退避时长：60s、120s、240s……封顶 1 小时。"""
    return min(RETRY_MAX_SEC, RETRY_BASE_SEC * (2 ** max(0, failed_times - 1)))


class DeferredDeleteQueue:
    """延迟删除队列：登记、巡检、重试与丢弃。真正的删除由 executor 调驱动完成。"""

    def __init__(self, executor: DeleteExecutor) -> None:
        self._executor = executor
        self._pending_writes: set[asyncio.Task[None]] = set()
        self._next_due: float | None = None
        self._hint_ready = False
        self._hint_at = 0.0
        self._write_seq = 0

    def submit(self, instance_id: str, delete_token: str, purpose: str, delay_sec: float) -> None:
        """登记一条待删记录；写库放后台，发图链路不等数据库。"""
        due = time.time() + max(0.0, delay_sec)
        task = asyncio.get_running_loop().create_task(self._write(instance_id, delete_token, purpose, due))
        self._pending_writes.add(task)
        task.add_done_callback(self._pending_writes.discard)

    async def _write(self, instance_id: str, delete_token: str, purpose: str, due: float) -> None:
        try:
            await MediaHostPendingDelete.add_entry(instance_id, delete_token, purpose, due)
        except Exception as exc:
            # 台账写失败只影响这一张图的自动清理，绝不能反噬已成功的发送
            logger.warning(
                t(
                    "log.upload.deferred_delete_enqueue_fail",
                    instance_id=instance_id,
                    error=sanitize_host_error(str(exc)),
                )
            )
            return
        self._write_seq += 1
        if self._hint_ready:
            self._next_due = due if self._next_due is None else min(self._next_due, due)

    async def drain(self) -> None:
        """等待所有后台登记写完（关停前调用，避免丢最后几条）。"""
        while self._pending_writes:
            await asyncio.gather(*list(self._pending_writes))

    async def forget(self, instance_id: str, delete_token: str) -> int:
        return await MediaHostPendingDelete.remove_token(instance_id, delete_token)

    async def sweep(self, now: float | None = None) -> int:
        """处理所有到期记录，返回成功删除的条数。"""
        ts = time.time() if now is None else now
        hint_fresh = self._hint_ready and ts - self._hint_at < HINT_REFRESH_SEC
        if hint_fresh and (self._next_due is None or ts < self._next_due):
            return 0

        seq = self._write_seq
        done_ids: list[int] = []
        for item in await MediaHostPendingDelete.list_due(ts, SWEEP_BATCH):
            attempt = await self._run_one(item)
            if attempt.outcome == "done":
                done_ids.append(item.row_id)
                continue
            await self._handle_failure(item, attempt, ts)
        await MediaHostPendingDelete.remove_ids(done_ids)

        next_due = await MediaHostPendingDelete.next_due_at()
        # 查库期间有新登记时提示可能已过时，下一轮再回库校准
        if self._write_seq == seq:
            self._next_due = next_due
            self._hint_ready = True
            self._hint_at = ts
        else:
            self._hint_ready = False
        return len(done_ids)

    async def _run_one(self, item: PendingDeleteItem) -> DeleteAttempt:
        try:
            return await asyncio.wait_for(self._executor(item), timeout=DELETE_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            return DeleteAttempt("retry", f"删除超时 ({DELETE_TIMEOUT_SEC:.0f}s)")
        except Exception as exc:
            # 第三方驱动边界：异常一律记为可重试失败，不能打断整批巡检
            return DeleteAttempt("retry", sanitize_host_error(f"{type(exc).__name__}: {exc}"))

    async def _handle_failure(self, item: PendingDeleteItem, attempt: DeleteAttempt, now: float) -> None:
        failed_times = item.attempts + 1
        if failed_times < MAX_ATTEMPTS:
            await MediaHostPendingDelete.reschedule(
                item.row_id, now + retry_delay_sec(failed_times), failed_times, attempt.message
            )
            return
        await MediaHostPendingDelete.remove_ids([item.row_id])
        # 实例不可用（插件未加载 / 账户已删）不是驱动故障，只记 info
        log = logger.info if attempt.unavailable else logger.warning
        log(t("log.upload.deferred_delete_dropped", instance_id=item.instance_id, error=attempt.message))


_WORKER: asyncio.Task[None] | None = None


async def _worker_loop(get_queue: Callable[[], DeferredDeleteQueue]) -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SEC)
        try:
            await get_queue().sweep()
        except Exception as exc:
            # 巡检协程必须常驻：数据库短暂不可用时下一轮自动恢复
            logger.warning(t("log.upload.deferred_delete_sweep_fail", error=sanitize_host_error(str(exc))))


def start_deferred_delete_worker(get_queue: Callable[[], DeferredDeleteQueue]) -> None:
    global _WORKER
    if _WORKER is not None and not _WORKER.done():
        return
    _WORKER = asyncio.get_running_loop().create_task(_worker_loop(get_queue))


async def stop_deferred_delete_worker(queue: DeferredDeleteQueue | None) -> None:
    global _WORKER
    worker, _WORKER = _WORKER, None
    if worker is not None and not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    if queue is not None:
        await queue.drain()
