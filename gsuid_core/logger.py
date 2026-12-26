import os
import re
import sys
import json
import time
import zlib
import asyncio
import logging
import datetime
import threading
from copy import deepcopy
from typing import Any, Set, Dict, List, Deque, Optional, Protocol, Sequence, TypedDict, NotRequired, AsyncGenerator
from pathlib import Path
from functools import wraps
from collections import deque
from dataclasses import dataclass
from logging.handlers import TimedRotatingFileHandler

import msgspec
import structlog
from colorama import Fore, Style, init
from structlog.dev import Column, ConsoleRenderer, KeyValueColumnFormatter
from structlog.types import EventDict, Processor, WrappedLogger
from structlog.processors import CallsiteParameter, CallsiteParameterAdder

from gsuid_core.i18n import LOG_MODULE_EMOJI, t, starts_with_emoji
from gsuid_core.config import core_config
from gsuid_core.models import (
    Event,
    Message,
    TraceContext,
    HttpTraceDetail,
    HttpTraceContext,
    HttpTraceLogLine,
    HttpTraceListItem,
)
from gsuid_core.data_store import get_res_path, error_mark_path

# WebConsole SSE 实时日志缓冲。必须有界：无界缓冲在高吞吐下（单请求数百条长日志）能堆出
# 数 GB 堆且高水位不归还 OS。上限设计与 clean_log 的废除详见 12-developer-pitfalls §12.21。
LOG_HISTORY_MAXLEN = 2000
LOG_HISTORY_MAX_CHARS = 8_000_000  # 兜底硬顶，正常负载（总量百 KB 量级）不触发
# SSE 空闲心跳间隔（秒），需小于反向代理的读超时（nginx proxy_read_timeout 默认 60s）
SSE_KEEPALIVE_SEC = 15


@dataclass(slots=True)
class LogRecord:
    """SSE 缓冲里的一条日志：只留渲染所需字段。

    不存 EventDict 本身——那会让缓冲长期持有 Event / 消息列表等原始对象的引用（正是 RSS
    只涨不跌的来源），且字符预算也算不准（渲染后的 gevent 才是真正要推给前端的字节）。

    plugin 单独成字段（不塞进 gevent）：网页控制台会像等级一样渲染为来源 badge。
    """

    level: str
    gevent: str
    timestamp: str
    # 默认值字面量：_CORE_ORIGIN_LABEL 定义在文件后部，dataclass 默认值不能前向引用
    plugin: str = "SayuCore"


log_history: Deque[LogRecord] = deque(maxlen=LOG_HISTORY_MAXLEN)
log_history_chars: int = 0  # 缓冲内 gevent 总字符数，用于 MAX_CHARS 预算淘汰
# SSE 游标用单调事件序号：log_history 是有界 deque，写满后左侧淘汰会让绝对下标漂移，
# read_log 必须按序号（非下标）定位——否则缓冲写满 2000 条后 SSE 会永久错过新日志。
log_seq: int = 0
LOG_PATH = get_res_path() / "logs"
IS_DEBUG_LOG: bool = False

# 日志级别数值映射（用于 SSE 实时日志过滤）
LEVEL_NUM_MAP: Dict[str, int] = {
    "trace": 5,
    "debug": 10,
    "info": 20,
    "success": 25,
    "warning": 30,
    "warn": 30,
    "error": 40,
    "critical": 50,
    "fatal": 50,
}


class DailyNamedFileHandler(TimedRotatingFileHandler):
    """
    一个会自动使用 YYYY-MM-DD.log 作为文件名的日志处理器。
    """

    # 父类 stream 未显式标注，子类声明 Optional 以安全赋 None
    stream: Optional[Any]

    def __init__(self, log_dir, backupCount=0, encoding="utf-8"):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self.base_filename_template = "{date}.log"
        filename = self._get_dated_filename()

        super().__init__(
            filename=filename,
            when="midnight",
            interval=1,
            backupCount=backupCount,
            encoding=encoding,
        )

    def _get_dated_filename(self):
        """根据当前日期生成完整的文件路径。"""
        date_str = datetime.datetime.now().strftime("%Y-%m-%d")
        return str(self.log_dir / self.base_filename_template.format(date=date_str))

    def doRollover(self):
        """在午夜执行轮转。"""
        if self.stream:
            self.stream.close()
            self.stream = None

        self.baseFilename = self._get_dated_filename()

        # self._cleanup_logs()

        if not self.delay:
            self.stream = self._open()


class CollectLogHandler(logging.Handler):
    """
    专门用于触发格式化处理器链以收集日志的 Handler。
    不输出到任何流，仅让 log_to_history 等处理器将日志写入内存缓冲区，
    供 SSE 实时日志流消费。
    """

    def emit(self, record: logging.LogRecord) -> None:
        self.format(record)


# ── 追踪日志条目 ──
@dataclass
class TraceLogEntry:
    timestamp: str
    level: str
    event: str


_MAX_EVENT_LEN: int = 4096
_MAX_TRACE_LOGS: int = 5000


class TraceCollector:
    """以 trace_id 为维度收集执行中命令的日志；命令一结束即落盘归档并从内存移除，
    内存中只保留正在执行中的追踪，不做内存保留。"""

    def __init__(
        self,
        max_traces: int = 1000,
        stale_running_sec: float = 3600.0,
    ):
        # 仅保存「正在执行中」的追踪；命令一结束即落盘并从内存移除，不做内存保留
        self._traces: Dict[str, List[TraceLogEntry]] = {}
        self._trace_meta: Dict[str, TraceContext] = {}
        self._max_traces = max_traces
        # running 超过该时长仍未 finalize，视为泄漏（命令异常退出未走 finally 等），可被回收
        self._stale_running_sec = stale_running_sec
        # 容量告警节流时间戳（perf_counter），避免每条命令都刷 warning
        self._last_capacity_warn: float = 0.0

    def start_trace(self, ctx: TraceContext) -> None:
        """开始一个新追踪——仅在任务实际执行时调用"""
        # 先回收，保证登记新追踪后内存不超过容量硬上限
        if len(self._traces) >= self._max_traces:
            self._evict_to_capacity()

        self._traces[ctx.trace_id] = []
        self._trace_meta[ctx.trace_id] = ctx

        trace_start_event = t(
            "log.logger.trace_start_event",
            trace_id=ctx.trace_id,
            command=ctx.command,
            user_id=ctx.user_id,
        )
        _slg = structlog.get_logger("GsCore")
        _slg.info(trace_start_event, trace_id=ctx.trace_id)

        # 写入 JSONL running 标记
        try:
            from gsuid_core.trace_archive import write_trace_meta

            write_trace_meta(ctx.trace_id, ctx, status="running", log_count=0)
        except Exception as e:
            _slg = structlog.get_logger("GsCore")
            _slg.error(
                t(
                    "log.logger.trace_jsonl_running_write",
                    trace_id=ctx.trace_id,
                    e=e,
                )
            )

    def _drop(self, trace_id: str) -> None:
        """从内存中彻底移除一个追踪（两张表一起清，避免残留）"""
        self._traces.pop(trace_id, None)
        self._trace_meta.pop(trace_id, None)

    def reclaim_stale(self) -> int:
        """回收僵死（疑似泄漏）的 running 追踪——命令异常退出未走 finally 等场景。

        正常情况下命令结束即 finalize 落盘并移除，内存里只剩在执行中的追踪；但若
        finalize 因故未被调用，对应追踪会滞留为 running。该方法由后台定时任务周期调用，
        把存活超过 stale_running_sec 的 running 追踪兜底清掉。返回回收条数。
        """
        now = time.perf_counter()
        to_drop: List[str] = []
        for tid in list(self._traces.keys()):
            meta = self._trace_meta.get(tid)
            age = now - meta.start_time if meta else float("inf")
            if age >= self._stale_running_sec:
                to_drop.append(tid)
        for tid in to_drop:
            self._drop(tid)
        return len(to_drop)

    def _evict_to_capacity(self) -> None:
        """回收追踪直到低于容量硬上限，给即将登记的新追踪留出空位。

        内存里只保存在执行中的追踪，正常远低于上限。一旦逼近上限，多半是大量命令
        异常退出未 finalize 导致的泄漏堆积。回收优先级：① running 但已僵死（疑似泄漏）
        → ② 真正在跑的追踪（绝对兜底，最旧优先）。容量是硬约束，保证内存不会无限增长。
        """
        target = self._max_traces - 1  # 留一个空位给新追踪
        if len(self._traces) <= target:
            return

        now = time.perf_counter()
        stale_running: List[str] = []  # running 但僵死（疑似泄漏）：可丢
        running_active: List[str] = []  # 真正在跑：绝对兜底才丢

        # dict 保持插入顺序，故下列各组内部均为「最旧在前」
        for tid in list(self._traces.keys()):
            meta = self._trace_meta.get(tid)
            age = now - meta.start_time if meta else float("inf")
            if age >= self._stale_running_sec:
                stale_running.append(tid)
            else:
                running_active.append(tid)

        sacrificed = 0  # 被迫牺牲的活跃追踪数（用于告警）
        for group, is_safe in ((stale_running, True), (running_active, False)):
            for tid in group:
                if len(self._traces) <= target:
                    break
                self._drop(tid)
                if not is_safe:
                    sacrificed += 1
            if len(self._traces) <= target:
                break

        if sacrificed:
            self._warn_capacity(sacrificed)

    def _warn_capacity(self, sacrificed: int) -> None:
        """容量告警（节流到最多每 60s 一条），避免高并发时刷屏"""
        now = time.perf_counter()
        if now - self._last_capacity_warn < 60.0:
            return
        self._last_capacity_warn = now
        _slg = structlog.get_logger("GsCore")
        _slg.warning(
            t(
                "log.logger.trace_max_traces_sacrificed",
                max_traces=self._max_traces,
                sacrificed=sacrificed,
            )
        )

    def collect(self, event_dict: EventDict) -> None:
        """收集一条日志到当前追踪——只存储精简字段，超长 event 截断"""
        if "trace_id" not in event_dict:
            return
        trace_id = event_dict["trace_id"]
        # 取一次列表引用：即使该追踪被并发回收（后台定时清理在其它线程触发日志期间），
        # 也只是往一个已脱钩的列表追加，不会 KeyError，也不会复活已回收的追踪。
        bucket = self._traces.get(trace_id)
        if bucket is None:
            return
        raw_event = str(event_dict["event"]) if "event" in event_dict else ""
        if len(raw_event) > _MAX_EVENT_LEN:
            raw_event = raw_event[:_MAX_EVENT_LEN] + " [truncated]"

        entry = TraceLogEntry(
            timestamp=str(event_dict["timestamp"]) if "timestamp" in event_dict else "",
            level=str(event_dict["level"]) if "level" in event_dict else "",
            event=raw_event,
        )
        bucket.append(entry)

        if len(bucket) > _MAX_TRACE_LOGS:
            truncated = bucket[:100] + bucket[-100:]
            truncated.insert(
                100,
                TraceLogEntry(
                    timestamp=bucket[100].timestamp,
                    level="warning",
                    event=f"[TraceCollector] 日志过多，已截断，原始条数={len(bucket)}",
                ),
            )
            # 仅当该追踪仍在内存中时回写，避免复活已被回收的追踪
            if trace_id in self._traces:
                self._traces[trace_id] = truncated

    def get_short_id(self, trace_id: str) -> Optional[str]:
        """从 meta 查找短码（供控制台格式化使用）"""
        meta = self._trace_meta.get(trace_id)
        return meta.short_id if meta else None

    def finalize_trace(self, trace_id: str) -> Optional[List[TraceLogEntry]]:
        """完成追踪——输出 TraceEnd 标记、JSONL 归档，然后立即从内存移除。

        命令的每条日志在执行过程中已实时写入 daily log 文件，JSONL 也记录了元数据，
        因此追踪结束后不再保留内存副本：直接落盘并 _drop。网页控制台查询已完成追踪时
        从 JSONL + daily log 重建即可。无论归档成功与否都会移除内存副本，避免追踪滞留。
        """
        meta = self._trace_meta.get(trace_id)
        if meta is None:
            # 追踪从未登记，或已被容量/僵死回收，无需处理
            return None

        logs = self._traces.get(trace_id)
        log_count = len(logs) if logs else 0
        duration_ms = int((time.perf_counter() - meta.start_time) * 1000)

        _slg = structlog.get_logger("GsCore")
        try:
            from gsuid_core.trace_archive import write_trace_meta

            write_trace_meta(trace_id, meta, status="completed", log_count=log_count, duration_ms=duration_ms)
            trace_end_event = t(
                "log.logger.trace_end_event",
                trace_id=trace_id,
                command=meta.command,
                duration_ms=duration_ms,
                log_count=log_count,
            )
            _slg.info(trace_end_event, trace_id=trace_id)
        except Exception as e:
            _slg.error(t("log.logger.trace_jsonl_archive_id", trace_id=trace_id, e=e))
        finally:
            # 无论归档成败都从内存移除，避免追踪滞留导致泄漏
            self._drop(trace_id)

        return logs

    def get_active_traces(self) -> Dict[str, Dict]:
        """获取当前正在执行中的追踪列表（内存只保留 running，已完成的已落盘并移除）"""
        return {
            tid: {
                "command": meta.command,
                "user_id": meta.user_id,
                # 对外暴露墙钟时间戳（Unix 秒），不暴露 perf_counter 单调时钟
                "start_time": meta.start_ts,
                "log_count": len(self._traces.get(tid, [])),
                "status": "running",
            }
            for tid, meta in self._trace_meta.items()
        }

    def get_trace_meta(self, trace_id: str) -> Optional[TraceContext]:
        """获取指定追踪的元数据"""
        return self._trace_meta.get(trace_id)

    def get_trace_logs(self, trace_id: str) -> Optional[List[TraceLogEntry]]:
        """获取仍活跃在内存中的追踪日志"""
        return self._traces.get(trace_id)


# ── HTTP 请求追踪 ──
_HTTP_ERROR_LEVELS: frozenset[str] = frozenset({"error", "critical", "exception"})
_HTTP_MAX_EVENT_LEN: int = 4096
_HTTP_MAX_TRACE_LOGS: int = 5000


@dataclass
class HttpTraceLogEntry:
    timestamp: str
    level: str
    event: str
    plugin: str


def _http_error_count(bucket: List[HttpTraceLogEntry]) -> int:
    n = 0
    for entry in bucket:
        if entry.level.lower() in _HTTP_ERROR_LEVELS:
            n += 1
    return n


class HttpTraceCollector:
    """以 http_trace_id 为维度收集执行中 HTTP 请求的日志；结束即落盘并从内存移除。"""

    def __init__(
        self,
        max_traces: int = 2000,
        stale_running_sec: float = 600.0,
    ):
        self._traces: Dict[str, List[HttpTraceLogEntry]] = {}
        self._trace_meta: Dict[str, HttpTraceContext] = {}
        self._max_traces = max_traces
        self._stale_running_sec = stale_running_sec
        self._last_capacity_warn: float = 0.0

    def start_trace(self, ctx: HttpTraceContext) -> None:
        if len(self._traces) >= self._max_traces:
            self._evict_to_capacity()
        self._traces[ctx.trace_id] = []
        self._trace_meta[ctx.trace_id] = ctx
        try:
            from gsuid_core.http_trace_archive import write_http_trace_meta

            write_http_trace_meta(ctx, status="running", log_count=0)
        except Exception as e:
            _slg = structlog.get_logger("GsCore")
            _slg.error(
                t(
                    "log.logger.http_trace_jsonl_running_write",
                    trace_id=ctx.trace_id,
                    e=e,
                )
            )

    def _drop(self, trace_id: str) -> None:
        self._traces.pop(trace_id, None)
        self._trace_meta.pop(trace_id, None)

    def reclaim_stale(self) -> int:
        now = time.perf_counter()
        to_drop: List[str] = []
        for tid in list(self._traces.keys()):
            meta = self._trace_meta.get(tid)
            age = now - meta.start_time if meta else float("inf")
            if age >= self._stale_running_sec:
                to_drop.append(tid)
        for tid in to_drop:
            self._drop(tid)
        return len(to_drop)

    def _evict_to_capacity(self) -> None:
        target = self._max_traces - 1
        if len(self._traces) <= target:
            return
        now = time.perf_counter()
        stale_running: List[str] = []
        running_active: List[str] = []
        for tid in list(self._traces.keys()):
            meta = self._trace_meta.get(tid)
            age = now - meta.start_time if meta else float("inf")
            if age >= self._stale_running_sec:
                stale_running.append(tid)
            else:
                running_active.append(tid)
        sacrificed = 0
        for group, is_safe in ((stale_running, True), (running_active, False)):
            for tid in group:
                if len(self._traces) <= target:
                    break
                self._drop(tid)
                if not is_safe:
                    sacrificed += 1
            if len(self._traces) <= target:
                break
        if sacrificed:
            self._warn_capacity(sacrificed)

    def _warn_capacity(self, sacrificed: int) -> None:
        now = time.perf_counter()
        if now - self._last_capacity_warn < 60.0:
            return
        self._last_capacity_warn = now
        _slg = structlog.get_logger("GsCore")
        _slg.warning(
            t(
                "log.logger.http_trace_max_traces_sacrificed",
                max_traces=self._max_traces,
                sacrificed=sacrificed,
            )
        )

    def collect(self, event_dict: EventDict) -> None:
        if "http_trace_id" not in event_dict:
            return
        tid = event_dict["http_trace_id"]
        if not isinstance(tid, str) or not tid:
            return
        bucket = self._traces.get(tid)
        if bucket is None:
            return
        raw_event = str(event_dict["event"]) if "event" in event_dict else ""
        if len(raw_event) > _HTTP_MAX_EVENT_LEN:
            raw_event = raw_event[:_HTTP_MAX_EVENT_LEN] + " [truncated]"
        raw_plugin = event_dict["plugin"] if "plugin" in event_dict else None
        plugin = raw_plugin if isinstance(raw_plugin, str) and raw_plugin else _CORE_ORIGIN_LABEL
        entry = HttpTraceLogEntry(
            timestamp=str(event_dict["timestamp"]) if "timestamp" in event_dict else "",
            level=str(event_dict["level"]) if "level" in event_dict else "",
            event=raw_event,
            plugin=plugin,
        )
        bucket.append(entry)
        if len(bucket) > _HTTP_MAX_TRACE_LOGS:
            truncated = bucket[:100] + bucket[-100:]
            truncated.insert(
                100,
                HttpTraceLogEntry(
                    timestamp=bucket[100].timestamp,
                    level="warning",
                    event=f"[HttpTraceCollector] 日志过多，已截断，原始条数={len(bucket)}",
                    plugin=_CORE_ORIGIN_LABEL,
                ),
            )
            if tid in self._traces:
                self._traces[tid] = truncated

    def get_short_id(self, trace_id: str) -> Optional[str]:
        meta = self._trace_meta.get(trace_id)
        return meta.short_id if meta else None

    def finalize_trace(self, trace_id: str, status_code: int) -> Optional[List[HttpTraceLogEntry]]:
        meta = self._trace_meta.get(trace_id)
        if meta is None:
            return None
        logs = self._traces.get(trace_id)
        log_count = len(logs) if logs else 0
        error_count = _http_error_count(logs) if logs else 0
        duration_ms = int((time.perf_counter() - meta.start_time) * 1000)
        try:
            from gsuid_core.http_trace_archive import write_http_trace_meta

            write_http_trace_meta(
                meta,
                status="completed",
                log_count=log_count,
                duration_ms=duration_ms,
                status_code=status_code,
                error_count=error_count,
            )
        except Exception as e:
            _slg = structlog.get_logger("GsCore")
            _slg.error(t("log.logger.http_trace_jsonl_archive_id", trace_id=trace_id, e=e))
        finally:
            self._drop(trace_id)
        return logs

    def get_active_traces(self) -> Dict[str, HttpTraceListItem]:
        out: Dict[str, HttpTraceListItem] = {}
        for tid, meta in self._trace_meta.items():
            bucket = self._traces[tid] if tid in self._traces else []
            out[tid] = {
                "trace_id": tid,
                "method": meta.method,
                "path": meta.path,
                "query_redacted": meta.query_redacted,
                "client_ip": meta.client_ip,
                "user_id": meta.user_id,
                "user_name": meta.user_name,
                "start_time": meta.start_ts,
                "duration_ms": None,
                "log_count": len(bucket),
                "error_count": _http_error_count(bucket),
                "status_code": None,
                "status": "running",
            }
        return out

    def get_trace_meta(self, trace_id: str) -> Optional[HttpTraceContext]:
        return self._trace_meta.get(trace_id)

    def get_trace_logs(self, trace_id: str) -> Optional[List[HttpTraceLogEntry]]:
        return self._traces.get(trace_id)

    def memory_detail(self, trace_id: str) -> Optional[HttpTraceDetail]:
        """Running 详情；形状与 completed 相同。"""
        meta = self._trace_meta.get(trace_id)
        logs = self._traces.get(trace_id)
        if meta is None or logs is None:
            return None
        lines: List[HttpTraceLogLine] = [
            {
                "timestamp": e.timestamp,
                "level": e.level,
                "event": e.event,
                "plugin": e.plugin,
            }
            for e in logs
        ]
        detail: HttpTraceDetail = {
            "trace_id": trace_id,
            "method": meta.method,
            "path": meta.path,
            "query_redacted": meta.query_redacted,
            "client_ip": meta.client_ip,
            "user_id": meta.user_id,
            "user_name": meta.user_name,
            "start_time": meta.start_ts,
            "duration_ms": None,
            "log_count": len(logs),
            "error_count": _http_error_count(logs),
            "status_code": None,
            "status": "running",
            "client_request_id": meta.client_request_id,
            "content_length": meta.content_length,
            "response_content_type": meta.response_content_type,
            "response_preview": meta.response_preview,
            "logs": lines,
        }
        return detail


# ── 绑定 / 解绑 ──
_TRACE_CONTEXT_KEYS = ("trace_id",)
_HTTP_TRACE_CONTEXT_KEYS = ("http_trace_id",)


def bind_trace_context(ctx: TraceContext) -> None:
    """绑定追踪上下文到 structlog contextvars"""
    structlog.contextvars.bind_contextvars(trace_id=ctx.trace_id)


def clear_trace_context() -> None:
    """精确解绑 trace_id，避免误清其他模块的 contextvars"""
    structlog.contextvars.unbind_contextvars(*_TRACE_CONTEXT_KEYS)


def bind_http_trace_context(ctx: HttpTraceContext) -> None:
    structlog.contextvars.bind_contextvars(http_trace_id=ctx.trace_id)


def clear_http_trace_context() -> None:
    structlog.contextvars.unbind_contextvars(*_HTTP_TRACE_CONTEXT_KEYS)


def trace_collect_processor(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """将带有 trace_id / http_trace_id 的日志收集到各自 collector。"""
    if "trace_id" in event_dict:
        _collector = _get_trace_collector()
        if _collector is not None:
            _collector.collect(event_dict)
    if "http_trace_id" in event_dict:
        _http = _get_http_trace_collector()
        if _http is not None:
            _http.collect(event_dict)
    return event_dict


def format_trace_id_processor(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """在控制台日志中显示追踪短码"""
    if "trace_id" in event_dict:
        _collector = _get_trace_collector()
        if _collector is not None:
            short_id = _collector.get_short_id(event_dict["trace_id"])
            if short_id:
                original_event = event_dict["event"]
                if isinstance(original_event, str):
                    event_dict["event"] = f"[{short_id}] {original_event}"
    return event_dict


# 延迟初始化追踪收集器单例
_trace_collector_instance: Optional[TraceCollector] = None


def _get_trace_collector() -> Optional[TraceCollector]:
    return _trace_collector_instance


def _init_trace_collector() -> TraceCollector:
    global _trace_collector_instance
    if _trace_collector_instance is None:
        _trace_collector_instance = TraceCollector()
    return _trace_collector_instance


_http_trace_collector_instance: Optional[HttpTraceCollector] = None


def _get_http_trace_collector() -> Optional[HttpTraceCollector]:
    return _http_trace_collector_instance


def _init_http_trace_collector() -> HttpTraceCollector:
    global _http_trace_collector_instance
    if _http_trace_collector_instance is None:
        _http_trace_collector_instance = HttpTraceCollector()
    return _http_trace_collector_instance


class TraceCapableLogger(Protocol):
    def trace(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def debug(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def info(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def warning(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def error(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def critical(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def exception(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def success(self, event: Any, *args: Any, **kwargs: Any) -> None: ...

    def bind(self, **new_values: Any) -> "TraceCapableLogger": ...

    def new(self, **new_values: Any) -> "TraceCapableLogger": ...

    def unbind(self, *keys: str) -> "TraceCapableLogger": ...


class TraceCapableBoundLogger(structlog.stdlib.BoundLogger):
    def trace(self, event: str, *args: Any, **kwargs: Any) -> None:
        self._proxy_to_logger("trace", event, *args, **kwargs)

    def success(self, event: str, *args: Any, **kwargs: Any) -> None:
        self._proxy_to_logger("success", event, *args, **kwargs)


def _is_windows_proactor_reset(
    current_exc: BaseException | None,
    exception_text: str,
    event_text: str,
) -> bool:
    combined = f"{event_text}\n{exception_text}"
    if "_ProactorBasePipeTransport._call_connection_lost" not in combined:
        return False
    if isinstance(current_exc, ConnectionResetError):
        return True
    return "ConnectionResetError" in combined or "10054" in combined


def save_error_report_processor(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """
    自定义处理器：当日志级别为 error/critical/exception 时，
    保存 JSON 报告，但自动忽略 Ctrl+C 和 任务取消 等系统级信号。
    """
    if method_name.lower() not in ("error", "critical", "exception"):
        return event_dict

    IGNORED_EXCEPTIONS = (
        KeyboardInterrupt,
        SystemExit,
        asyncio.CancelledError,
    )

    exc_info = event_dict["exc_info"] if "exc_info" in event_dict else None
    current_exc: BaseException | None = None

    if isinstance(exc_info, tuple) and len(exc_info) >= 2 and isinstance(exc_info[1], BaseException):
        current_exc = exc_info[1]
    elif exc_info is True:
        _, raw_exc, _ = sys.exc_info()
        if isinstance(raw_exc, BaseException):
            current_exc = raw_exc
    elif isinstance(exc_info, BaseException):
        current_exc = exc_info

    if current_exc and isinstance(current_exc, IGNORED_EXCEPTIONS):
        return event_dict

    exception_text = str(event_dict["exception"]) if "exception" in event_dict else ""
    if "KeyboardInterrupt" in exception_text or "CancelledError" in exception_text:
        return event_dict

    event_text = str(event_dict["event"]) if "event" in event_dict else ""
    if "KeyboardInterrupt" in event_text or "CancelledError" in event_text:
        return event_dict

    if _is_windows_proactor_reset(current_exc, exception_text, event_text):
        return event_dict

    try:
        report_content = dict(event_dict)

        for key in ["_record", "_logger", "_from_structlog"]:
            report_content.pop(key, None)

        report_content.pop("exc_info", None)

        now_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S-%f")
        if not error_mark_path.exists():
            error_mark_path.mkdir(parents=True, exist_ok=True)

        report_file = error_mark_path / f"error_report_{now_str}.json"

        report_content["_report_timestamp"] = now_str
        report_content["_log_level"] = method_name

        def json_default(obj):
            if isinstance(obj, (datetime.datetime, datetime.date)):
                return obj.isoformat()
            if isinstance(obj, Path):
                return str(obj)
            return str(obj)

        with open(report_file, "w", encoding="utf-8") as f:
            json.dump(
                report_content,
                f,
                ensure_ascii=False,
                indent=4,
                default=json_default,
            )

    except Exception as e:
        print(f"Failed to save error report: {e}")

    return event_dict


def format_callsite_processor(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """
    一个自定义处理器，用于将调用点信息格式化并前置到事件消息中。
    """
    pathname = event_dict.pop("pathname", "?")
    lineno = event_dict.pop("lineno", "?")
    func_name = event_dict.pop("func_name", "?")

    callsite = f"[{pathname}:{lineno}:{func_name}]"

    # 将调用点信息和原始事件消息拼接起来
    # 我们在调用点字符串和原事件之间加了一个空格
    original_event = event_dict.get("event", "")
    event_dict["event"] = f"{Fore.YELLOW}{callsite}{Style.RESET_ALL} {original_event}"

    return event_dict


def reduce_message(messages: List[Message]):
    mes = deepcopy(messages)
    for message in mes:
        # 处理 message 可能是 dict 或 Message 对象的情况
        if isinstance(message, dict):
            data = message.get("data")
        else:
            data = getattr(message, "data", None)

        if data:
            dd = str(data)
            if len(dd) >= 500:
                try:
                    truncated = dd[:100]
                    if isinstance(message, dict):
                        message["data"] = truncated
                    else:
                        message.data = truncated
                except Exception:
                    pass
    return mes


def _shorten_b64(value: Optional[str]) -> Optional[str]:
    """超长字符串(文件/图片 base64)只保留长度提示，避免整段写入日志。"""
    if isinstance(value, str) and len(value) > 256:
        return f"<{len(value)} chars omitted>"
    return value


def auto_exc_info_processor(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """error/critical/exception 级别且当前处于 except 块内时，自动补上 exc_info。

    解决 ``logger.error(t("...: {e}", e=e))`` 只捕获 str(e) 而丢失完整 traceback 的问题：
    调用方无需显式传 exc_info=True，只要日志调用发生在 except 块内，堆栈就会被自动采集，
    终端 ConsoleRenderer / 文件 format_exc_info / 网页控制台 log_to_history 均可消费。
    已有 exc_info 键时不覆盖（调用方显式传入优先）。
    """
    if method_name in ("error", "critical", "exception") and "exc_info" not in event_dict:
        exc_info = sys.exc_info()
        if exc_info[0] is not None:
            event_dict["exc_info"] = exc_info
    return event_dict


def reduce_event_dict(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """防止 Event / 超长字段被完整写入日志(file + console + collect 三个 sink 通用)。

    文件上传触发器(on_file)下 ``get_command`` 返回的 Event 里 ``file`` 存着整份
    base64，``logger.info("[命令触发]", command=message)`` 会把它原样落盘。这里统一裁剪。
    """
    for key, value in list(event_dict.items()):
        if isinstance(value, Event):
            try:
                event_dict[key] = msgspec.structs.replace(
                    value,
                    task_event=None,
                    content=reduce_message(value.content),
                    file=_shorten_b64(value.file),
                    image=_shorten_b64(value.image),
                )
            except Exception:
                event_dict[key] = f"<Event uid={value.user_id} gid={value.group_id} cmd={value.command!r}>"
        elif isinstance(value, str) and len(value) > 4096:
            event_dict[key] = value[:256] + f"…<{len(value)} chars truncated>"
    return event_dict


def format_event_for_console(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    event: Optional[Event] = deepcopy(event_dict.get("event_payload"))
    if isinstance(event, Event):
        # 使用 colorama 的颜色代码重新构建主事件消息
        event_dict["event"] = (
            f"{Style.BRIGHT}{Fore.CYAN}[Receive]{Style.RESET_ALL} "
            f"bot_id={event.bot_id}, "
            f"bot_self_id={event.bot_self_id}, "
            f"msg_id={event.msg_id}, "
            f"user_type={event.user_type}, "
            f"group_id={event.group_id}, "
            f"user_id={event.user_id}, "
            f"user_pm={event.user_pm}, "
            f"content={reduce_message(event.content)}, "
        )
        event_dict.pop("event_payload")

    messages: Optional[List[Message]] = event_dict.get("messages")
    if isinstance(messages, List):
        event_dict["messages"] = reduce_message(messages)

    return event_dict


def colorize_brackets_processor(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """给 event 正文里原有的 [Tag] 上柔和彩色（品红系），不碰 level/插件列。"""
    event = event_dict.get("event", "")
    if isinstance(event, str):
        tag_style = Style.BRIGHT + Fore.LIGHTMAGENTA_EX
        event_dict["event"] = re.sub(
            r"(\[.*?\])",
            lambda match: f"{tag_style}{match.group(1)}{Style.RESET_ALL}",
            event,
        )
    return event_dict


# --- 控制台标签：等级 [info] / 来源 {SayuCore|Plugin} / hl_plugin 正文标记 ---

_CORE_ORIGIN_LABEL = "SayuCore"
_CORE_ORIGIN_ALIASES: frozenset = frozenset({"core", "sayucore", "SayuCore", "gscore", "GsCore"})
_LEVEL_PAD_NAMES: tuple[str, ...] = (
    "trace",
    "debug",
    "info",
    "success",
    "warning",
    "error",
    "critical",
)
_LEVEL_PAD_WIDTH: int = max(len(n) for n in _LEVEL_PAD_NAMES)
_PLUGIN_PAD_WIDTH: int = 18

_LEVEL_FORE: Dict[str, str] = {
    "trace": Fore.MAGENTA,
    "debug": Fore.CYAN,
    "info": Fore.BLUE,
    "success": Style.BRIGHT + Fore.GREEN,
    "warning": Fore.YELLOW,
    "warn": Fore.YELLOW,
    "error": Fore.RED,
    "critical": Style.BRIGHT + Fore.RED,
    "exception": Fore.RED,
    "fatal": Style.BRIGHT + Fore.RED,
    "notset": Style.DIM + Fore.WHITE,
}

_PLUGIN_FORE_PALETTE: tuple[str, ...] = (
    Fore.CYAN,
    Fore.BLUE,
    Fore.GREEN,
    Fore.MAGENTA,
    Fore.YELLOW,
    Fore.LIGHTCYAN_EX,
    Fore.LIGHTBLUE_EX,
    Fore.LIGHTGREEN_EX,
    Fore.LIGHTMAGENTA_EX,
    Fore.LIGHTYELLOW_EX,
    Style.BRIGHT + Fore.CYAN,
    Style.BRIGHT + Fore.GREEN,
)
_CORE_FORE = Style.DIM + Fore.WHITE
_PLUGIN_MARK_RE = re.compile(r"⟦([^⟧]+)⟧")
_PLUGIN_FROM_PATH_CACHE: Dict[str, str] = {}
_PLUGIN_DIR_MARKERS: frozenset = frozenset({"plugins", "buildin_plugins"})


def _normalize_origin_label(name: str) -> str:
    raw = (name or "").strip()
    if not raw:
        return _CORE_ORIGIN_LABEL
    if raw in _CORE_ORIGIN_ALIASES or raw.lower() in {"core", "sayucore", "gscore"}:
        return _CORE_ORIGIN_LABEL
    return raw


def _pad_label(text: str, width: Optional[int]) -> str:
    if width is None or width <= 0:
        return text
    if len(text) > width:
        return text[: max(1, width - 1)] + "…"
    return f"{text:<{width}}"


def _plugin_fore(name: str) -> str:
    label = _normalize_origin_label(name)
    if label == _CORE_ORIGIN_LABEL:
        return _CORE_FORE
    idx = zlib.crc32(label.encode("utf-8")) % len(_PLUGIN_FORE_PALETTE)
    return _PLUGIN_FORE_PALETTE[idx]


def _render_console_tag(
    text: str,
    *,
    kind: str,
    pad_width: Optional[int] = None,
    color: Optional[str] = None,
) -> str:
    label = _normalize_origin_label(text) if kind == "plugin" else ((text or "").strip() or "info")
    body = _pad_label(label, pad_width)
    if color is None:
        if kind == "level":
            color = _LEVEL_FORE.get(label, Fore.WHITE)
        else:
            color = _plugin_fore(label)
    if kind == "level":
        return f"[{color}{body}{Style.RESET_ALL}]"
    return f"{{{color}{body}{Style.RESET_ALL}}}"


def format_plugin_name_badge(name: str, *, pad_width: Optional[int] = None) -> str:
    return _render_console_tag(_normalize_origin_label(name), kind="plugin", pad_width=pad_width)


def format_origin_badge(name: str) -> str:
    return format_plugin_name_badge(_normalize_origin_label(name), pad_width=_PLUGIN_PAD_WIDTH)


def hl_plugin(name: str) -> str:
    """插件名高亮标记，供日志参数使用。"""
    return f"⟦{name}⟧"


def strip_plugin_marks(text: str) -> str:
    return _PLUGIN_MARK_RE.sub(r"\1", text)


def highlight_plugin_processor(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    event = event_dict.get("event", "")
    if isinstance(event, str) and "⟦" in event:
        event_dict["event"] = _PLUGIN_MARK_RE.sub(
            lambda m: format_plugin_name_badge(m.group(1)),
            event,
        )
    return event_dict


def resolve_plugin_from_pathname(pathname: str) -> str:
    """路径 → 插件名：plugins/<name> 或 buildin_plugins/<name>；否则 SayuCore。"""
    cached = _PLUGIN_FROM_PATH_CACHE.get(pathname)
    if cached is not None:
        return cached
    plugin = _CORE_ORIGIN_LABEL
    try:
        parts = Path(pathname).parts
    except Exception:
        _PLUGIN_FROM_PATH_CACHE[pathname] = _CORE_ORIGIN_LABEL
        return _CORE_ORIGIN_LABEL
    for i, part in enumerate(parts):
        if part not in _PLUGIN_DIR_MARKERS or i + 1 >= len(parts):
            continue
        name = parts[i + 1]
        if name == "__pycache__":
            break
        if name.endswith(".py"):
            name = name[:-3]
        if name:
            plugin = name
        break
    _PLUGIN_FROM_PATH_CACHE[pathname] = plugin
    return plugin


def add_plugin_origin_processor(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    pathname = event_dict.get("pathname")
    if not isinstance(pathname, str) or not pathname:
        event_dict.pop("pathname", None)
        event_dict["plugin"] = _CORE_ORIGIN_LABEL
        return event_dict
    event_dict["plugin"] = resolve_plugin_from_pathname(pathname)
    if not IS_DEBUG_LOG:
        event_dict.pop("pathname", None)
    return event_dict


def emoji_for_origin(plugin_name: str) -> str:
    """按来源插件名取 emoji；框架本体用 core，未知插件默认 🔌。"""
    label = _normalize_origin_label(plugin_name)
    if label == _CORE_ORIGIN_LABEL:
        return LOG_MODULE_EMOJI.get("core") or "🌱"
    key = label.lower().replace("-", "_").replace(" ", "_")
    return LOG_MODULE_EMOJI.get(key) or LOG_MODULE_EMOJI.get("plugin") or "🔌"


def ensure_event_emoji_processor(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """所有 logger 正文统一补前导 emoji（不依赖 t()）。

    - 已有前导 emoji → 不动（含 ``t("log.*")`` 已装配的）
    - 优先用 ``plugin`` 来源列（plugins / buildin_plugins 解析结果）
    - 无来源时回落 misc
    挂在 shared 链，控制台 / 文件 / SSE 一致。
    """
    event = event_dict.get("event")
    if not isinstance(event, str) or not event.strip():
        return event_dict
    if starts_with_emoji(event):
        return event_dict
    plugin = event_dict.get("plugin")
    if isinstance(plugin, str) and plugin.strip():
        emoji = emoji_for_origin(plugin)
    else:
        emoji = LOG_MODULE_EMOJI.get("misc") or "ℹ️"
    event_dict["event"] = f"{emoji} {event}"
    return event_dict


def _format_level_badge(key: str, value: object) -> str:
    # 参数名须与 structlog ColumnFormatter 协议一致（key/value），勿改成 _key
    _ = key
    return _render_console_tag(str(value), kind="level", pad_width=_LEVEL_PAD_WIDTH)


def _format_plugin_badge(key: str, value: object) -> str:
    _ = key
    return format_origin_badge("" if value is None else str(value))


def _console_value_repr(val: object) -> str:
    return val if isinstance(val, str) else repr(val)


def _build_console_renderer() -> ConsoleRenderer:
    reset = Style.RESET_ALL
    logger_name_formatter = KeyValueColumnFormatter(
        key_style=None,
        value_style=Style.BRIGHT + Fore.BLUE,
        reset_style=reset,
        value_repr=str,
        prefix="[",
        postfix="]",
    )
    return ConsoleRenderer(
        # 禁 RichTracebackFormatter：同步读源码 + Pygments 高亮会把事件循环冻住 2s+
        exception_formatter=structlog.dev.plain_traceback,
        columns=[
            Column(
                "timestamp",
                KeyValueColumnFormatter(
                    key_style=None,
                    value_style=Style.DIM,
                    reset_style=reset,
                    value_repr=str,
                ),
            ),
            Column("level", _format_level_badge),
            Column("plugin", _format_plugin_badge),
            Column(
                "event",
                KeyValueColumnFormatter(
                    key_style=None,
                    value_style=Style.BRIGHT,
                    reset_style=reset,
                    value_repr=str,
                    width=30,
                ),
            ),
            Column("logger", logger_name_formatter),
            Column("logger_name", logger_name_formatter),
            Column(
                "",
                KeyValueColumnFormatter(
                    key_style=Fore.CYAN,
                    value_style=Fore.MAGENTA,
                    reset_style=reset,
                    value_repr=_console_value_repr,
                ),
            ),
        ],
    )


# 写入 SSE gevent 时跳过的键：结构字段走独立列 / 不需要进正文
_HISTORY_SKIP_KEYS: frozenset = frozenset(
    {
        "event",
        "timestamp",
        "level",
        "plugin",  # 独立 SSE 字段 + 控制台 badge
        "pathname",  # 内部路径，前端不需要
        "lineno",
        "func_name",
        "trace_id",
        "http_trace_id",
    }
)


def log_to_history(
    logger: WrappedLogger,
    method_name: str,
    event_dict: EventDict,
) -> EventDict:
    """把当前日志渲染成一条 LogRecord 压入 SSE 缓冲（collect 链专用，不改动 event_dict）。

    event / level / timestamp 三键由 shared_processors 的 add_log_level、TimeStamper 保证存在；
    plugin 由 add_plugin_origin_processor 写入，经独立字段推给前端控制台。
    """
    raw_plugin = event_dict.get("plugin")
    plugin = _normalize_origin_label(raw_plugin if isinstance(raw_plugin, str) else "")
    extra = ", ".join(f"{k}={event_dict[k]}" for k in event_dict if k not in _HISTORY_SKIP_KEYS)
    gevent = strip_plugin_marks(str(event_dict["event"]))
    if extra:
        gevent += f"\n{strip_plugin_marks(extra)}"

    _history_append(
        LogRecord(
            level=str(event_dict["level"]),
            gevent=gevent,
            timestamp=str(event_dict["timestamp"]),
            plugin=plugin,
        )
    )
    return event_dict


def _history_popleft() -> None:
    """淘汰最旧一条并同步字符账（左侧淘汰不动 log_seq，read_log 的 oldest 天然兼容）。"""
    global log_history_chars
    log_history_chars -= len(log_history.popleft().gevent)


def _history_append(record: LogRecord) -> None:
    """把一条日志压入 SSE 缓冲，并维持条数 / 字符数双上限。

    全程同步无 await，故 log_history / log_history_chars / log_seq 三者对 read_log 永远
    是一致快照；log_seq 只增不减（read_log 的游标是单调序号，序号回退会让在线连接静默）。
    """
    global log_seq, log_history_chars

    # deque 写满时先显式 popleft：交给 maxlen 静默淘汰会漏记账，字符数只增不减
    if len(log_history) == LOG_HISTORY_MAXLEN:
        _history_popleft()

    log_history.append(record)
    log_history_chars += len(record.gevent)
    log_seq += 1

    # 字符预算兜底（正常负载不触发）。至少保留一条：免得单条就超预算的日志把缓冲淘空，
    # 那会让控制台回放变空——正是我们要根除的"一片空白"。
    while log_history_chars > LOG_HISTORY_MAX_CHARS and len(log_history) > 1:
        _history_popleft()


def handle_exception(exc_type, exc_value, exc_traceback):
    """
    一个自定义函数，用于处理所有未捕獲的异常。
    """
    # 如果是用户手动中断 (Ctrl+C)，我们遵循默认行为，不记录为严重错误
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return

    # 记录未捕获异常信息至日志。
    logger.critical(t("log.logger.unhandled_exception"), exc_info=(exc_type, exc_value, exc_traceback))


def setup_logging():
    """配置日志，使其同时向文件和控制台输出不同格式的日志。"""
    init(autoreset=True)

    TRACE_LEVEL: int = 5
    TRACE_LEVEL_NAME: str = "TRACE"
    logging.addLevelName(TRACE_LEVEL, TRACE_LEVEL_NAME)

    def trace(self: logging.Logger, message: str, *args: Any, **kws: Any) -> None:
        if self.isEnabledFor(TRACE_LEVEL):
            self._log(TRACE_LEVEL, message, args, **kws)

    setattr(logging.Logger, TRACE_LEVEL_NAME.lower(), trace)

    SUCCESS_LEVEL: int = 25
    SUCCESS_LEVEL_NAME: str = "SUCCESS"
    logging.addLevelName(SUCCESS_LEVEL, SUCCESS_LEVEL_NAME)

    def success(self: logging.Logger, message: str, *args: Any, **kws: Any) -> None:
        if self.isEnabledFor(SUCCESS_LEVEL):
            self._log(SUCCESS_LEVEL, message, args, **kws)

    setattr(logging.Logger, SUCCESS_LEVEL_NAME.lower(), success)

    # 从配置读取
    log_config = core_config.get_config("log")
    LEVEL: str = log_config.get("level", "INFO").upper()
    logger_list: List[str] = log_config.get("output", ["stdout", "stderr", "file"])

    # 处理器链共享基础部分：pathname→plugin 与 emoji 统一装配，三端保持一致。
    _callsite_params = {CallsiteParameter.PATHNAME}
    if IS_DEBUG_LOG:
        _callsite_params = {
            CallsiteParameter.PATHNAME,
            CallsiteParameter.LINENO,
            CallsiteParameter.FUNC_NAME,
        }
    shared_processors: List[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        auto_exc_info_processor,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.TimeStamper(fmt="%m-%d %H:%M:%S", utc=False),
        reduce_event_dict,
        CallsiteParameterAdder(
            _callsite_params,
            additional_ignores=["gsuid_core.logger"],
        ),
        add_plugin_origin_processor,
        ensure_event_emoji_processor,
    ]

    def _strip_plugin_marks_processor(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
        event = event_dict.get("event")
        if isinstance(event, str) and "⟦" in event:
            event_dict["event"] = strip_plugin_marks(event)
        return event_dict

    # --- 文件处理链 ---
    file_processors: Sequence[Processor] = shared_processors + [
        structlog.dev.set_exc_info,
        structlog.processors.format_exc_info,
        save_error_report_processor,
        _strip_plugin_marks_processor,
        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
        structlog.processors.JSONRenderer(ensure_ascii=False),
    ]

    # --- 控制台处理链（来源列 / 着色；plugin 已在 shared 写入）---
    console_processors: Sequence[Processor] = shared_processors + [
        format_trace_id_processor,
        colorize_brackets_processor,
        highlight_plugin_processor,
        format_event_for_console,
        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
        _build_console_renderer(),
    ]

    if IS_DEBUG_LOG:
        console_processors.insert(-1, format_callsite_processor)

    # --- 配置 logging ---
    root_logger = logging.getLogger()
    root_logger.handlers = []  # 等效于 loguru.logger.remove()
    root_logger.setLevel(logging.INFO)  # 设置根级别

    my_app_logger = logging.getLogger("GsCore")
    my_app_logger.setLevel(5)  # TRACE 级别，确保全级别日志都能被收集

    # --- 内存收集 handler（全级别，用于 SSE 实时日志）---
    collect_processors: Sequence[Processor] = shared_processors + [
        trace_collect_processor,
        structlog.processors.format_exc_info,
        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
        log_to_history,
        structlog.processors.JSONRenderer(ensure_ascii=False),
    ]
    collect_handler = CollectLogHandler(level=5)
    collect_handler.setFormatter(structlog.stdlib.ProcessorFormatter(processors=collect_processors))
    my_app_logger.addHandler(collect_handler)

    # a. 配置 stdout handler
    if "stdout" in logger_list:
        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setLevel(LEVEL)
        stdout_handler.setFormatter(structlog.stdlib.ProcessorFormatter(processors=console_processors))
        root_logger.addHandler(stdout_handler)

    # c. 配置文件 handler (每日轮转；独立插件子进程跳过打开本地文件句柄防 Windows 轮转锁)
    _is_worker_proc = "GSCORE_WORKER_PLUGIN_NAME" in os.environ and bool(os.environ["GSCORE_WORKER_PLUGIN_NAME"])
    if "file" in logger_list and not _is_worker_proc:
        file_handler = DailyNamedFileHandler(
            log_dir=LOG_PATH,
            backupCount=0,
            encoding="utf-8",
        )
        file_handler.setLevel(LEVEL)
        file_handler.setFormatter(structlog.stdlib.ProcessorFormatter(processors=file_processors))
        root_logger.addHandler(file_handler)

    # --- 最后配置 structlog ---
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        context_class=dict,
        wrapper_class=TraceCapableBoundLogger,
        cache_logger_on_first_use=True,
    )

    sys.excepthook = handle_exception

    logging.getLogger("websockets").setLevel(logging.INFO)
    logging.getLogger("PIL").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)

    logging.getLogger("nonebot").setLevel(logging.INFO)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("casbin").setLevel(logging.WARNING)

    for logger_name in [
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
    ]:
        uvicorn_sub_logger = logging.getLogger(logger_name)
        uvicorn_sub_logger.handlers.clear()
        uvicorn_sub_logger.propagate = True

    """
    uvicorn_logger = logging.getLogger("uvicorn")
    uvicorn_logger.setLevel(LEVEL)

    for handler in root_logger.handlers:
        uvicorn_logger.addHandler(handler)
    # 防止日志重复记录（如果父日志器已处理）
    uvicorn_logger.propagate = False
    """


setup_logging()
logger: TraceCapableLogger = structlog.get_logger("GsCore")


def disable_file_handlers_for_worker() -> None:
    """独立插件子进程兜底清理本地文件日志句柄（正常启动已由环境变量在 setup_logging 阶段跳过）。"""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, logging.FileHandler):
            root.removeHandler(handler)
            try:
                handler.close()
            except OSError as exc:
                sys.stderr.write(f"[WorkerLog] close file handler failed: {exc}\n")


# 初始化追踪收集器（在 setup_logging 和 logger 就绪后）
trace_collector = _init_trace_collector()
http_trace_collector = _init_http_trace_collector()


async def read_log(
    levels: Optional[List[str]] = None,
    last_event_id: Optional[str] = None,
) -> AsyncGenerator[str, None]:
    """
    SSE 实时日志生成器。

    Args:
        levels: 允许的日志级别列表，如 ["DEBUG", "INFO", "ERROR"]。
               为空时不过滤，推送所有已缓冲的日志。
        last_event_id: 上次收到的 SSE ``id:``（即 log_seq 序号）。有值则从该序号之后续传，
               避免把整个缓冲重放一遍——前端 allLogsRef 重连时不清空，重放即刷屏重复。
               无值（首次连接 / 刷新）才从缓冲最旧一条回放，好让页面立刻有历史可看。
    """
    # 将允许的级别统一转为小写 set，便于快速匹配
    allowed_levels: Optional[Set[str]] = set(ld.lower() for ld in levels) if levels else None
    # 按单调序号推进（非 deque 下标）：deque 有界，写满后左侧淘汰会使下标漂移，用下标会
    # 在缓冲写满 2000 条后永久错过新日志。cursor 落后到被淘汰区间时跳到最旧可用一条。
    cursor = log_seq - len(log_history)  # 默认：从当前缓冲最旧一条开始回放
    # 仅认本进程序号区间内的 id，脏值或重启后退回从最旧记录开始回放。
    if last_event_id is not None and last_event_id.isdecimal():
        lid = int(last_event_id)  # isdecimal 保证非负且 int() 不会抛
        if lid < log_seq:
            cursor = lid + 1

    last_sent = time.monotonic()
    while True:
        # 快照 seq 与 size，避免挂起期间左侧淘汰改变 deque 长度导致下标越界。
        seq = log_seq
        size = len(log_history)
        oldest = seq - size
        if cursor < oldest:
            cursor = oldest  # 落后到已淘汰区间，跳到最旧可用一条
        if cursor < seq:
            record = log_history[size - (seq - cursor)]
            ev_id = cursor  # 这条日志的单调序号，随 SSE id: 回传给浏览器
            cursor += 1
            level_str = record.level.lower()
            if allowed_levels is not None and level_str not in allowed_levels:
                continue  # 被级别过滤：不产出字节，故意不刷新 last_sent（否则心跳会饿死）
            log_data = {
                "level": level_str.upper(),
                "message": record.gevent,
                "message_type": "html",
                "timestamp": record.timestamp,
                # 来源插件（plugins/buildin_plugins 解析或 SayuCore）；前端渲染为 badge
                "plugin": getattr(record, "plugin", None) or _CORE_ORIGIN_LABEL,
            }
            yield f"id: {ev_id}\ndata: {json.dumps(log_data)}\n\n"
            last_sent = time.monotonic()
            continue

        await asyncio.sleep(1)
        # 心跳按上次流出字节计时，超时发送 SSE 注释行（: keepalive）防止反代掐断。
        if time.monotonic() - last_sent >= SSE_KEEPALIVE_SEC:
            yield ": keepalive\n\n"
            last_sent = time.monotonic()


async def clean_log() -> None:
    """已废弃的空实现，仅为兼容外部 import 而保留，勿再挂 task。

    原实现每 480s 清空 log_history，会抹掉网页控制台的回放积压（重挂载即一片空白）。缓冲现
    由 LOG_HISTORY_MAXLEN + LOG_HISTORY_MAX_CHARS 在 append 时淘汰保证有界，无需周期清空。
    """
    return


async def clean_trace_collector():
    """后台定时回收 TraceCollector 中僵死（疑似泄漏）的 running 追踪。

    正常情况下命令结束即落盘并移除，内存里只剩在执行中的追踪；该任务由 app 生命周期
    启动，按 stale_running_sec 兜底清理异常退出导致未 finalize 而滞留的 running 追踪，
    避免内存随时间缓慢增长。
    """
    while True:
        await asyncio.sleep(300)
        try:
            collector = _get_trace_collector()
            if collector is not None:
                dropped = collector.reclaim_stale()
                if dropped:
                    logger.debug(t("log.logger.trace_scheduled_reclamation_removed_delete", dropped=dropped))
            http_collector = _get_http_trace_collector()
            if http_collector is not None:
                dropped_http = http_collector.reclaim_stale()
                if dropped_http:
                    logger.debug(
                        t(
                            "log.logger.http_trace_scheduled_reclamation_removed_delete",
                            dropped=dropped_http,
                        )
                    )
        except Exception as e:
            logger.warning(t("log.logger.tracecollector_exception", e=e))


def handle_exceptions(async_function):
    @wraps(async_function)
    async def wrapper(*args, **kwargs):
        try:
            return await async_function(*args, **kwargs)
        except Exception as e:
            logger.exception(t("log.logger.exception_handler", name=async_function.__name__, error=str(e)))
            return None

    return wrapper


class LogEntry(TypedDict):
    """单条已解析的历史日志条目。

    id / 时间 / 日志等级 / 内容 四个键由 get_parse_logs 解析时必然写入；
    来源、_date 为可选键，由调用方（如日志 API）按需补充。
    """

    id: int
    时间: str
    日志等级: str
    内容: object
    来源: NotRequired[str]
    _date: NotRequired[str]


@dataclass
class _LogFileCache:
    mtime: float
    size: int
    entries: list[LogEntry]
    parsed_offset: int


_MAX_CACHED_LOG_FILES = 16
_LOG_PARSE_CACHE: dict[str, _LogFileCache] = {}
_LOG_PARSE_LOCKS: dict[str, threading.Lock] = {}
_LOG_PARSE_LOCKS_GUARD = threading.Lock()


def _log_file_lock(key: str) -> threading.Lock:
    with _LOG_PARSE_LOCKS_GUARD:
        if key not in _LOG_PARSE_LOCKS:
            _LOG_PARSE_LOCKS[key] = threading.Lock()
        return _LOG_PARSE_LOCKS[key]


def _trim_log_parse_cache(keep_key: str) -> None:
    if len(_LOG_PARSE_CACHE) <= _MAX_CACHED_LOG_FILES:
        return
    for old_key in list(_LOG_PARSE_CACHE.keys()):
        if old_key == keep_key:
            continue
        del _LOG_PARSE_CACHE[old_key]
        if len(_LOG_PARSE_CACHE) <= _MAX_CACHED_LOG_FILES:
            return


def _entry_from_log_line(line: str, entry_id: int) -> LogEntry | None:
    try:
        raw = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    ts_obj = raw["timestamp"] if "timestamp" in raw else ""
    level_obj = raw["level"] if "level" in raw else "info"
    event_obj = raw["event"] if "event" in raw else ""
    ts = ts_obj if isinstance(ts_obj, str) else str(ts_obj)
    level = level_obj if isinstance(level_obj, str) else str(level_obj)
    return {
        "id": entry_id,
        "时间": ts,
        "日志等级": level.upper(),
        "内容": event_obj,
    }


def parse_history_logs_sync(log_file_path: Path) -> list[LogEntry]:
    """Parse a daily JSONL log. Process-wide cache; append-only files re-read the tail.

    Returned list is shared — callers must not mutate entries.
    """
    if not log_file_path.is_file():
        return []
    try:
        key = str(log_file_path.resolve())
        stat = log_file_path.stat()
    except OSError:
        return []

    lock = _log_file_lock(key)
    with lock:
        cached = _LOG_PARSE_CACHE[key] if key in _LOG_PARSE_CACHE else None
        if cached is not None and cached.size == stat.st_size and cached.mtime == stat.st_mtime:
            return cached.entries

        entries: list[LogEntry] = []
        start_offset = 0
        next_id = 1
        if cached is not None and 0 < cached.parsed_offset <= stat.st_size:
            entries = list(cached.entries)
            start_offset = cached.parsed_offset
            next_id = len(entries) + 1

        try:
            with open(log_file_path, "r", encoding="utf-8") as file:
                file.seek(start_offset)
                chunk = file.read()
        except OSError:
            return entries

        complete = chunk
        incomplete_len = 0
        if chunk and not chunk.endswith(("\n", "\r")):
            last_nl = max(chunk.rfind("\n"), chunk.rfind("\r"))
            if last_nl >= 0:
                complete = chunk[: last_nl + 1]
                incomplete_len = len(chunk) - last_nl - 1
            else:
                complete = ""
                incomplete_len = len(chunk)

        for line in complete.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            entry = _entry_from_log_line(stripped, next_id)
            if entry is None:
                continue
            entries.append(entry)
            next_id += 1

        parsed_offset = stat.st_size - incomplete_len
        _LOG_PARSE_CACHE[key] = _LogFileCache(stat.st_mtime, stat.st_size, entries, parsed_offset)
        _trim_log_parse_cache(key)
        return entries


async def get_parse_logs(log_file_path: Path) -> list[LogEntry]:
    return await asyncio.to_thread(parse_history_logs_sync, log_file_path)


class HistoryLogData:
    """Compatibility wrapper; parse cache is process-wide in parse_history_logs_sync."""

    def __init__(self) -> None:
        self.log_list: Dict[str, List[LogEntry]] = {}

    async def get_parse_logs(self, log_file_path: Path) -> List[LogEntry]:
        return await get_parse_logs(log_file_path)


def get_all_log_path() -> list[Path]:
    if not LOG_PATH.exists():
        return []
    return [file for file in LOG_PATH.iterdir() if file.is_file() and file.suffix == ".log"]
