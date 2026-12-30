"""实例级错误熔断器池（CLOSED / OPEN / HALF_OPEN）与运行时统计。"""

from __future__ import annotations

import time
from typing import TypedDict
from dataclasses import dataclass

from .protocol import CircuitState, sanitize_host_error


class CircuitSnapshot(TypedDict):
    circuit_state: CircuitState
    consecutive_failures: int
    total_requests: int
    total_successes: int
    total_failures: int
    success_rate: float | None
    avg_latency_ms: int | None
    cooldown_remaining_sec: int
    last_error: str | None


@dataclass(frozen=True)
class CircuitConfig:
    enabled: bool = True
    failure_threshold: int = 3
    cooldown_sec: int = 60


@dataclass
class _InstanceMetrics:
    state: CircuitState = "closed"
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    probe_in_flight: bool = False
    total_requests: int = 0
    total_successes: int = 0
    total_failures: int = 0
    ewma_latency_ms: float | None = None
    last_error: str | None = None


class CircuitBreakerPool:
    """每个账户实例独立熔断，互不连坐；半开阶段仅放行 1 个探测请求防惊群。"""

    def __init__(self) -> None:
        self._items: dict[str, _InstanceMetrics] = {}

    def _ensure(self, instance_id: str) -> _InstanceMetrics:
        if instance_id not in self._items:
            self._items[instance_id] = _InstanceMetrics()
        return self._items[instance_id]

    def try_acquire(
        self,
        instance_id: str,
        cfg: CircuitConfig,
        *,
        now: float | None = None,
        force_probe: bool = False,
    ) -> tuple[bool, bool, str]:
        if not cfg.enabled:
            return True, False, ""
        ts = time.time() if now is None else now
        item = self._ensure(instance_id)
        if item.state == "closed":
            return True, False, ""
        if item.state == "open":
            if ts < item.cooldown_until and not force_probe:
                remain = max(1, int(item.cooldown_until - ts))
                return False, False, f"熔断冷却中（剩余 {remain}s）"
            item.state = "half_open"
            item.probe_in_flight = True
            return True, True, ""
        if item.probe_in_flight:
            return False, False, "半开探测进行中"
        item.probe_in_flight = True
        return True, True, ""

    def release_probe_neutral(self, instance_id: str) -> None:
        if instance_id in self._items:
            self._items[instance_id].probe_in_flight = False

    def record_success(
        self,
        instance_id: str,
        latency_ms: int,
        *,
        is_probe: bool = False,
    ) -> None:
        item = self._ensure(instance_id)
        item.total_requests += 1
        item.total_successes += 1
        item.ewma_latency_ms = (
            float(latency_ms) if item.ewma_latency_ms is None else item.ewma_latency_ms * 0.7 + latency_ms * 0.3
        )
        if is_probe or item.state == "half_open":
            item.state = "closed"
            item.cooldown_until = 0.0
            item.probe_in_flight = False
        item.consecutive_failures = 0

    def record_failure(
        self,
        instance_id: str,
        error_text: str,
        cfg: CircuitConfig,
        *,
        now: float | None = None,
        is_probe: bool = False,
    ) -> bool:
        ts = time.time() if now is None else now
        item = self._ensure(instance_id)
        item.total_requests += 1
        item.total_failures += 1
        item.consecutive_failures += 1
        item.last_error = sanitize_host_error(error_text)
        if is_probe:
            item.probe_in_flight = False
        if not cfg.enabled:
            return False
        if item.state == "half_open" or item.consecutive_failures >= max(1, cfg.failure_threshold):
            item.state = "open"
            item.cooldown_until = ts + max(5, cfg.cooldown_sec)
            item.probe_in_flight = False
            return True
        return False

    def is_open(self, instance_id: str, *, now: float | None = None) -> bool:
        if instance_id not in self._items:
            return False
        item = self._items[instance_id]
        return item.state == "open" and (time.time() if now is None else now) < item.cooldown_until

    def earliest_open_instance(self, instance_ids: list[str]) -> str | None:
        best_id: str | None = None
        best_until: float | None = None
        for iid in instance_ids:
            if iid not in self._items or self._items[iid].state != "open":
                continue
            until = self._items[iid].cooldown_until
            if best_until is None or until < best_until:
                best_until = until
                best_id = iid
        return best_id

    def reset(self, instance_id: str) -> None:
        if instance_id not in self._items:
            return
        item = self._items[instance_id]
        item.state = "closed"
        item.consecutive_failures = 0
        item.cooldown_until = 0.0
        item.probe_in_flight = False

    def reset_all(self) -> None:
        for iid in list(self._items):
            self.reset(iid)

    def remove(self, instance_id: str) -> None:
        self._items.pop(instance_id, None)

    def snapshot(self, instance_id: str, *, now: float | None = None) -> CircuitSnapshot:
        ts = time.time() if now is None else now
        if instance_id not in self._items:
            return {
                "circuit_state": "closed",
                "consecutive_failures": 0,
                "total_requests": 0,
                "total_successes": 0,
                "total_failures": 0,
                "success_rate": None,
                "avg_latency_ms": None,
                "cooldown_remaining_sec": 0,
                "last_error": None,
            }
        item = self._items[instance_id]
        state: CircuitState = item.state
        remain = 0
        if state == "open":
            if ts >= item.cooldown_until:
                state = "half_open"
            else:
                remain = max(1, int(item.cooldown_until - ts))
        rate = round(item.total_successes / item.total_requests, 4) if item.total_requests > 0 else None
        return {
            "circuit_state": state,
            "consecutive_failures": item.consecutive_failures,
            "total_requests": item.total_requests,
            "total_successes": item.total_successes,
            "total_failures": item.total_failures,
            "success_rate": rate,
            "avg_latency_ms": int(round(item.ewma_latency_ms)) if item.ewma_latency_ms is not None else None,
            "cooldown_remaining_sec": remain,
            "last_error": item.last_error,
        }
