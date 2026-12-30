"""图床 / 媒体托管统一调度器：5 种路由策略、故障切换、实例级熔断、测试上传与热重载。"""

from __future__ import annotations

import time
import base64
import random
import asyncio
from io import BytesIO
from typing import Literal
from pathlib import Path
from dataclasses import dataclass

from PIL import Image

from gsuid_core.i18n import t
from gsuid_core.logger import logger

from .store import RoutingPolicy, InstancePolicy, MediaHostStore, MediaHostPolicyFile
from .ledger import (
    DELETE_TIMEOUT_SEC,
    DeleteAttempt,
    PendingDeleteItem,
    DeferredDeleteQueue,
    stop_deferred_delete_worker,
    start_deferred_delete_worker,
)
from .protocol import (
    DEFAULT_PROFILE_ID,
    BUILTIN_PLUGIN_NAME,
    HostScope,
    MediaKind,
    UploadPurpose,
    AttemptFailure,
    MediaHostError,
    MediaHostContext,
    MediaUploadResult,
    MediaUploadRequest,
    MediaHostConfigError,
    MediaHostHealthResult,
    MediaHostRejectedError,
    MediaHostAllFailedError,
    MediaHostTransientError,
    detect_media_meta,
    parse_instance_id,
    format_instance_id,
    sanitize_host_error,
)
from .registry import MediaHostRegistry, MediaHostDriverEntry, get_media_host_registry
from .circuit_breaker import CircuitBreakerPool


@dataclass(frozen=True)
class ResolvedInstance:
    instance_id: str
    driver_key: str
    plugin_name: str
    driver_name: str
    profile_id: str
    label: str
    is_default: bool
    source_kind: Literal["plugin_config", "custom_profile"]
    entry: MediaHostDriverEntry
    policy: InstancePolicy
    context: MediaHostContext
    configured: bool
    config_issue: str


_TEST_PNG_BYTES: bytes | None = None


def _get_test_png_bytes() -> bytes:
    global _TEST_PNG_BYTES
    if _TEST_PNG_BYTES is None:
        buf = BytesIO()
        Image.new("RGB", (2, 2), (66, 133, 244)).save(buf, format="PNG")
        _TEST_PNG_BYTES = buf.getvalue()
    return _TEST_PNG_BYTES


class MediaHostManager:
    """编排全部图床/媒体托管账户实例的路由、熔断、容灾与热重载生命周期。"""

    def __init__(
        self,
        *,
        registry: MediaHostRegistry | None = None,
        store: MediaHostStore | None = None,
        circuit_breakers: CircuitBreakerPool | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.registry = registry if registry is not None else get_media_host_registry()
        self.store = store if store is not None else MediaHostStore()
        self.circuit_breakers = circuit_breakers if circuit_breakers is not None else CircuitBreakerPool()
        self._rng = rng if rng is not None else random.Random()
        self._rr_cursor = 0
        self._swrr_weights: dict[str, int] = {}
        self._tier_swrr: dict[int, dict[str, int]] = {}
        self._cleanup_tasks: set[asyncio.Task[object]] = set()
        self.deferred = DeferredDeleteQueue(self._execute_deferred_delete)

    def _build_resolved(self, entry: MediaHostDriverEntry, profile_id: str, label: str) -> ResolvedInstance:
        is_default = profile_id == DEFAULT_PROFILE_ID
        iid = format_instance_id(entry.driver_key, profile_id)
        ctx = MediaHostContext(
            instance_id=iid,
            driver_key=entry.driver_key,
            profile_id=profile_id,
            is_default=is_default,
            config=self.store.resolve_instance_values(entry, profile_id),
        )
        try:
            ok, issue = entry.get_driver().is_configured(ctx)
        except Exception as exc:
            # 隔离第三方驱动配置校验异常，避免单个故障插件拖垮全局总览与调度
            ok, issue = False, f"驱动配置检查异常: {sanitize_host_error(str(exc))}"
        return ResolvedInstance(
            instance_id=iid,
            driver_key=entry.driver_key,
            plugin_name=entry.plugin_name,
            driver_name=entry.name,
            profile_id=profile_id,
            label=label,
            is_default=is_default,
            source_kind="plugin_config"
            if (is_default and entry.default_config_source is not None)
            else "custom_profile",
            entry=entry,
            policy=self.store.get_instance_policy(iid, entry),
            context=ctx,
            configured=ok,
            config_issue=issue,
        )

    def list_resolved_instances(self) -> list[ResolvedInstance]:
        out: list[ResolvedInstance] = []
        for entry in self.registry.list_all():
            out.append(self._build_resolved(entry, DEFAULT_PROFILE_ID, entry.default_label))
            if entry.supports_multi_profile:
                for rec in self.store.list_profiles(entry.driver_key):
                    out.append(self._build_resolved(entry, rec.profile_id, rec.label))
        return out

    def get_resolved_instance(self, instance_id: str) -> ResolvedInstance | None:
        try:
            plugin_name, driver_name, profile_id = parse_instance_id(instance_id)
        except ValueError:
            return None
        entry = self.registry.get(f"{plugin_name}/{driver_name}")
        if entry is None:
            return None
        if profile_id == DEFAULT_PROFILE_ID:
            return self._build_resolved(entry, DEFAULT_PROFILE_ID, entry.default_label)
        rec = self.store.get_profile(entry.driver_key, profile_id)
        return self._build_resolved(entry, profile_id, rec.label) if rec is not None else None

    def list_orphaned_instance_ids(self) -> list[str]:
        active = {item.instance_id for item in self.list_resolved_instances()}
        return sorted(iid for iid in self.store.get_policy().instances if iid not in active)

    def _pick_swrr(self, candidates: list[ResolvedInstance], state_map: dict[str, int]) -> ResolvedInstance:
        active = {c.instance_id for c in candidates}
        for stale in [k for k in state_map if k not in active]:
            state_map.pop(stale, None)
        total = sum(max(1, c.policy.weight) for c in candidates)
        best = candidates[0]
        best_score: int | None = None
        for item in candidates:
            cur = (state_map[item.instance_id] if item.instance_id in state_map else 0) + max(1, item.policy.weight)
            state_map[item.instance_id] = cur
            if best_score is None or cur > best_score:
                best_score = cur
                best = item
        state_map[best.instance_id] -= total
        return best

    def _weighted_sample(self, candidates: list[ResolvedInstance]) -> list[ResolvedInstance]:
        pool = list(candidates)
        ordered: list[ResolvedInstance] = []
        while pool:
            r = self._rng.uniform(0.0, float(sum(max(1, x.policy.weight) for x in pool)))
            acc = 0.0
            idx = len(pool) - 1
            for i, item in enumerate(pool):
                acc += float(max(1, item.policy.weight))
                if r <= acc:
                    idx = i
                    break
            ordered.append(pool.pop(idx))
        return ordered

    def _order_candidates(self, candidates: list[ResolvedInstance], routing: RoutingPolicy) -> list[ResolvedInstance]:
        if len(candidates) <= 1:
            return list(candidates)
        stable = sorted(candidates, key=lambda c: (c.policy.priority, -c.policy.weight, c.instance_id))
        strategy = routing.strategy
        if strategy == "priority":
            tiers: dict[int, list[ResolvedInstance]] = {}
            for item in stable:
                tiers.setdefault(item.policy.priority, []).append(item)
            ordered: list[ResolvedInstance] = []
            for p in sorted(tiers):
                grp = tiers[p]
                if len(grp) == 1:
                    ordered.append(grp[0])
                else:
                    primary = self._pick_swrr(grp, self._tier_swrr.setdefault(p, {}))
                    ordered.append(primary)
                    ordered.extend(x for x in grp if x.instance_id != primary.instance_id)
            return ordered
        if strategy == "round_robin":
            by_id = sorted(candidates, key=lambda c: c.instance_id)
            start = self._rr_cursor % len(by_id)
            self._rr_cursor += 1
            return by_id[start:] + by_id[:start]
        if strategy == "weighted_round_robin":
            by_id = sorted(candidates, key=lambda c: c.instance_id)
            primary = self._pick_swrr(by_id, self._swrr_weights)
            rest = sorted(
                (c for c in by_id if c.instance_id != primary.instance_id),
                key=lambda c: (-c.policy.weight, c.policy.priority, c.instance_id),
            )
            return [primary, *rest]
        if strategy == "random":
            shuffled = list(stable)
            self._rng.shuffle(shuffled)
            return shuffled
        return self._weighted_sample(stable)

    async def _attempt_single(
        self,
        item: ResolvedInstance,
        req: MediaUploadRequest,
        *,
        timeout_sec: float,
        is_probe: bool,
        record_metrics: bool,
    ) -> MediaUploadResult:
        cb_cfg = self.store.circuit_config()
        t0 = time.perf_counter()
        probe_settled = False
        try:
            try:
                raw_res = await asyncio.wait_for(item.entry.get_driver().upload(req, item.context), timeout=timeout_sec)
            except asyncio.TimeoutError as exc:
                err_msg = f"上传超时 ({timeout_sec:.1f}s)"
                if record_metrics:
                    probe_settled = True
                    if self.circuit_breakers.record_failure(item.instance_id, err_msg, cb_cfg, is_probe=is_probe):
                        logger.warning(t("log.upload.host_circuit_opened", instance_id=item.instance_id, error=err_msg))
                raise MediaHostTransientError(err_msg) from exc
            except (MediaHostConfigError, MediaHostRejectedError):
                raise
            except MediaHostTransientError as exc:
                clean = sanitize_host_error(str(exc))
                if record_metrics:
                    probe_settled = True
                    if self.circuit_breakers.record_failure(item.instance_id, clean, cb_cfg, is_probe=is_probe):
                        logger.warning(t("log.upload.host_circuit_opened", instance_id=item.instance_id, error=clean))
                raise
            except Exception as exc:
                clean = sanitize_host_error(f"{type(exc).__name__}: {exc}")
                if record_metrics:
                    probe_settled = True
                    if self.circuit_breakers.record_failure(item.instance_id, clean, cb_cfg, is_probe=is_probe):
                        logger.warning(t("log.upload.host_circuit_opened", instance_id=item.instance_id, error=clean))
                raise MediaHostTransientError(clean) from exc

            if not raw_res.url or not raw_res.url.strip().lower().startswith(("http://", "https://")):
                bad_msg = "图床未返回合法 http(s) URL"
                if record_metrics:
                    probe_settled = True
                    self.circuit_breakers.record_failure(item.instance_id, bad_msg, cb_cfg, is_probe=is_probe)
                raise MediaHostTransientError(bad_msg)

            latency_ms = max(0, int((time.perf_counter() - t0) * 1000))
            if record_metrics:
                probe_settled = True
                self.circuit_breakers.record_success(item.instance_id, latency_ms, is_probe=is_probe)
                self._schedule_auto_delete(item, req, raw_res.delete_token)
            return MediaUploadResult(
                url=raw_res.url.strip(),
                instance_id=item.instance_id,
                driver_key=item.driver_key,
                delete_token=raw_res.delete_token,
                latency_ms=latency_ms,
            )
        finally:
            # 捕获 CancelledError/ConfigError/RejectedError 等未落账退出，防止半开探测永久锁死
            if record_metrics and is_probe and not probe_settled:
                self.circuit_breakers.release_probe_neutral(item.instance_id)

    async def upload(
        self,
        req: MediaUploadRequest,
        *,
        scope: HostScope = "all",
        instance_id: str | None = None,
        allow_fallback: bool = True,
    ) -> MediaUploadResult:
        routing = self.store.get_policy().routing
        if instance_id is not None:
            target = self.get_resolved_instance(instance_id)
            if target is None:
                raise MediaHostConfigError(f"图床实例 {instance_id} 不存在")
            if not target.configured:
                raise MediaHostConfigError(target.config_issue or f"图床实例 {instance_id} 未配置完整")
            ok_cap, reason = target.entry.capabilities.accepts(
                media_kind=req.media_kind, content_type=req.content_type, size_bytes=len(req.data)
            )
            if not ok_cap:
                raise MediaHostRejectedError(reason)
            return await self._attempt_single(
                target, req, timeout_sec=routing.timeout_sec, is_probe=False, record_metrics=True
            )

        ready_pool: list[ResolvedInstance] = []
        open_pool: list[ResolvedInstance] = []
        now = time.time()
        for item in self.list_resolved_instances():
            if not item.policy.enabled or not item.configured:
                continue
            if scope != "all" and item.entry.capabilities.kind != scope:
                continue
            ok_cap, _ = item.entry.capabilities.accepts(
                media_kind=req.media_kind, content_type=req.content_type, size_bytes=len(req.data)
            )
            if not ok_cap:
                continue
            (open_pool if self.circuit_breakers.is_open(item.instance_id, now=now) else ready_pool).append(item)

        force_probe_id: str | None = None
        if not ready_pool and open_pool:
            earliest = self.circuit_breakers.earliest_open_instance([x.instance_id for x in open_pool])
            if earliest is not None:
                force_probe_id = earliest
                ready_pool = [x for x in open_pool if x.instance_id == earliest]

        ordered = self._order_candidates(ready_pool, routing)
        max_transient = max(1, routing.max_attempts) if routing.failover_enabled else 1
        cb_cfg = self.store.circuit_config()
        failures: list[AttemptFailure] = []
        skipped_reasons: list[str] = []
        transient_attempts = 0

        async def _try_pool(pool_items: list[ResolvedInstance], *, force_id: str | None) -> MediaUploadResult | None:
            nonlocal transient_attempts
            for item in pool_items:
                if transient_attempts >= max_transient:
                    break
                allowed, is_probe, skip_reason = self.circuit_breakers.try_acquire(
                    item.instance_id, cb_cfg, force_probe=(item.instance_id == force_id)
                )
                if not allowed:
                    if skip_reason:
                        skipped_reasons.append(f"{item.instance_id}: {skip_reason}")
                    continue
                try:
                    return await self._attempt_single(
                        item, req, timeout_sec=routing.timeout_sec, is_probe=is_probe, record_metrics=True
                    )
                except MediaHostConfigError as exc:
                    failures.append(AttemptFailure(item.instance_id, "config", sanitize_host_error(str(exc))))
                except MediaHostRejectedError as exc:
                    failures.append(AttemptFailure(item.instance_id, "rejected", sanitize_host_error(str(exc))))
                except MediaHostTransientError as exc:
                    transient_attempts += 1
                    clean_err = sanitize_host_error(str(exc))
                    failures.append(AttemptFailure(item.instance_id, "transient", clean_err))
                    logger.warning(t("log.upload.host_attempt_failed", instance_id=item.instance_id, error=clean_err))
            return None

        picked = await _try_pool(ordered, force_id=force_probe_id)
        if picked is not None:
            return picked

        # 若 ready_pool 全被半开探测占用而零尝试，回退强制试探最早到期的 open 实例
        if transient_attempts == 0 and not failures and open_pool and force_probe_id is None:
            earliest = self.circuit_breakers.earliest_open_instance([x.instance_id for x in open_pool])
            if earliest is not None:
                probe_candidates = [x for x in open_pool if x.instance_id == earliest]
                picked = await _try_pool(probe_candidates, force_id=earliest)
                if picked is not None:
                    return picked

        if allow_fallback and routing.final_fallback == "local" and scope == "all":
            local_id = format_instance_id(f"{BUILTIN_PLUGIN_NAME}/local", DEFAULT_PROFILE_ID)
            local_inst = self.get_resolved_instance(local_id)
            if local_inst is not None and local_inst.configured and not self.circuit_breakers.is_open(local_id):
                try:
                    return await self._attempt_single(
                        local_inst, req, timeout_sec=routing.timeout_sec, is_probe=False, record_metrics=True
                    )
                except MediaHostError as exc:
                    failures.append(AttemptFailure(local_id, "transient", sanitize_host_error(str(exc))))

        summary = (
            "; ".join(f"{f.instance_id}: {f.message}" for f in failures)
            or "; ".join(skipped_reasons)
            or "没有可用且已配置的图床实例"
        )
        raise MediaHostAllFailedError(summary, attempts=tuple(failures))

    def _schedule_auto_delete(self, item: ResolvedInstance, req: MediaUploadRequest, delete_token: str | None) -> None:
        caps = item.entry.capabilities
        if not (
            delete_token
            and req.auto_delete
            and item.policy.auto_delete
            and caps.supports_delete
            and caps.supports_auto_delete
        ):
            return
        default_sec = self.store.cleanup_delay_for(req.purpose)
        if default_sec <= 0:
            return
        try:
            delay = item.entry.get_driver().auto_delete_delay(req, item.context, default_sec)
        except Exception as exc:
            # 第三方驱动边界：钩子异常只跳过这张图的清理，不能让已成功的上传变成失败
            logger.warning(
                t(
                    "log.upload.deferred_delete_enqueue_fail",
                    instance_id=item.instance_id,
                    error=sanitize_host_error(str(exc)),
                )
            )
            return
        if delay is not None and delay > 0:
            self.deferred.submit(item.instance_id, delete_token, req.purpose, float(delay))

    async def _execute_deferred_delete(self, item: PendingDeleteItem) -> DeleteAttempt:
        target = self.get_resolved_instance(item.instance_id)
        if target is None:
            return DeleteAttempt("retry", "实例当前不可用（插件未加载或账户已删除）", unavailable=True)
        if await target.entry.get_driver().delete(item.delete_token, target.context):
            return DeleteAttempt("done")
        return DeleteAttempt("retry", "驱动返回删除失败")

    async def delete_media(self, result: MediaUploadResult) -> bool:
        """立即删除一次上传的文件，并撤销它在台账里的待删记录。驱动异常原样抛出。"""
        if not result.instance_id or not result.delete_token:
            return False
        target = self.get_resolved_instance(result.instance_id)
        if target is None or not target.entry.capabilities.supports_delete:
            return False
        driver = target.entry.get_driver()
        ok = await asyncio.wait_for(driver.delete(result.delete_token, target.context), timeout=DELETE_TIMEOUT_SEC)
        if ok:
            await self.deferred.forget(result.instance_id, result.delete_token)
        return ok

    async def test_instance(self, instance_id: str, *, reset_circuit_on_success: bool = True) -> MediaHostHealthResult:
        target = self.get_resolved_instance(instance_id)
        if target is None:
            return MediaHostHealthResult(ok=False, latency_ms=0, message=f"图床实例 {instance_id} 不存在")
        if not target.configured:
            return MediaHostHealthResult(ok=False, latency_ms=0, message=target.config_issue or "配置不完整")

        driver = target.entry.get_driver()
        timeout_sec = self.store.get_policy().routing.timeout_sec
        if target.entry.capabilities.supports_health_check:
            t0 = time.perf_counter()
            try:
                custom_res = await asyncio.wait_for(driver.health_check(target.context), timeout=timeout_sec)
            except Exception as exc:
                return MediaHostHealthResult(
                    ok=False, latency_ms=int((time.perf_counter() - t0) * 1000), message=sanitize_host_error(str(exc))
                )
            if custom_res is not None:
                if custom_res.ok and reset_circuit_on_success:
                    self.circuit_breakers.reset(instance_id)
                return custom_res

        req = MediaUploadRequest(
            data=_get_test_png_bytes(),
            filename="gscore_health_check.png",
            content_type="image/png",
            media_kind="image",
            width=2,
            height=2,
            auto_delete=False,
            purpose="health_check",
        )
        t0 = time.perf_counter()
        try:
            res = await self._attempt_single(target, req, timeout_sec=timeout_sec, is_probe=False, record_metrics=False)
        except MediaHostError as exc:
            return MediaHostHealthResult(
                ok=False, latency_ms=int((time.perf_counter() - t0) * 1000), message=sanitize_host_error(str(exc))
            )

        deleted = False
        if res.delete_token and target.entry.capabilities.supports_delete:
            try:
                deleted = await asyncio.wait_for(driver.delete(res.delete_token, target.context), timeout=15.0)
            except Exception as exc:
                logger.debug(
                    t("log.upload.host_test_cleanup_fail", instance_id=instance_id, error=sanitize_host_error(str(exc)))
                )
        if reset_circuit_on_success:
            self.circuit_breakers.reset(instance_id)
        return MediaHostHealthResult(
            ok=True, latency_ms=res.latency_ms, url=res.url, deleted=deleted, message="测试上传成功"
        )

    async def notify_profile_updated(self, instance_id: str, *, reset_open_circuit: bool = True) -> None:
        if reset_open_circuit and self.circuit_breakers.is_open(instance_id):
            self.circuit_breakers.reset(instance_id)
        resolved = self.get_resolved_instance(instance_id)
        if resolved is None:
            return
        try:
            await resolved.entry.get_driver().on_profile_updated(resolved.context)
        except Exception as exc:
            logger.warning(
                t("log.upload.host_reload_hook_fail", instance_id=instance_id, error=sanitize_host_error(str(exc)))
            )

    async def notify_profile_removed(self, entry: MediaHostDriverEntry | None, instance_id: str) -> None:
        self.circuit_breakers.remove(instance_id)
        self._swrr_weights.pop(instance_id, None)
        for tier in self._tier_swrr.values():
            tier.pop(instance_id, None)
        if entry is None:
            return
        try:
            await entry.get_driver().on_profile_removed(instance_id)
        except Exception as exc:
            logger.warning(
                t("log.upload.host_reload_hook_fail", instance_id=instance_id, error=sanitize_host_error(str(exc)))
            )

    def on_driver_unregistered(self, entry: MediaHostDriverEntry) -> None:
        prefix = f"{entry.driver_key}#"
        for k in [k for k in self._swrr_weights if k.startswith(prefix)]:
            self._swrr_weights.pop(k, None)
        for tier in self._tier_swrr.values():
            for k in [k for k in tier if k.startswith(prefix)]:
                tier.pop(k, None)
        # 插件卸载/热重载时异步通知驱动清理已缓存的连接池
        drv = entry._driver_instance
        if drv is None:
            return
        iids = [format_instance_id(entry.driver_key, DEFAULT_PROFILE_ID)]
        if entry.supports_multi_profile:
            iids.extend(
                format_instance_id(entry.driver_key, r.profile_id) for r in self.store.list_profiles(entry.driver_key)
            )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _cleanup() -> None:
            for iid in iids:
                try:
                    await drv.on_profile_removed(iid)
                except Exception as exc:
                    logger.warning(
                        t("log.upload.host_reload_hook_fail", instance_id=iid, error=sanitize_host_error(str(exc)))
                    )

        task: asyncio.Task[object] = loop.create_task(_cleanup())
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    def invalidate_policy_runtime(self, policy: MediaHostPolicyFile) -> None:
        for iid, inst_pol in policy.instances.items():
            if not inst_pol.enabled:
                self._swrr_weights.pop(iid, None)
                for tier in self._tier_swrr.values():
                    tier.pop(iid, None)


_DEFAULT_MANAGER: MediaHostManager | None = None


def get_media_host_manager() -> MediaHostManager:
    global _DEFAULT_MANAGER
    if _DEFAULT_MANAGER is None:
        _DEFAULT_MANAGER = MediaHostManager()
    return _DEFAULT_MANAGER


def start_media_host_cleanup() -> None:
    """启动延迟删除巡检协程（由 app_life 在主循环启动后调用，幂等）。"""
    start_deferred_delete_worker(lambda: get_media_host_manager().deferred)


async def stop_media_host_cleanup() -> None:
    await stop_deferred_delete_worker(_DEFAULT_MANAGER.deferred if _DEFAULT_MANAGER is not None else None)


async def delete_media(result: MediaUploadResult) -> bool:
    """立即删除 upload_* 返回的文件；实例不支持删除或缺少凭据时返回 False。"""
    return await get_media_host_manager().delete_media(result)


def _coerce_input_bytes(data: bytes | bytearray | memoryview | Path | str) -> tuple[bytes, str | None]:
    if isinstance(data, bytes):
        return data, None
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data), None
    if isinstance(data, Path):
        return data.read_bytes(), data.name
    if data.startswith("base64://"):
        return base64.b64decode(data[9:]), None
    p = Path(data)
    return p.read_bytes(), p.name


async def upload_media(
    data: bytes | bytearray | memoryview | Path | str,
    *,
    media_kind: MediaKind | None = None,
    filename: str | None = None,
    content_type: str | None = None,
    scope: HostScope = "all",
    instance_id: str | None = None,
    auto_delete: bool = True,
    purpose: UploadPurpose = "plugin",
    bot_id: str = "",
    allow_fallback: bool = True,
) -> MediaUploadResult:
    """统一上传入口：支持图片、视频、音频、文件转外链。"""
    raw_bytes, inferred = await asyncio.to_thread(_coerce_input_bytes, data)
    kind, fname, mime, size = await asyncio.to_thread(
        detect_media_meta, raw_bytes, filename=filename or inferred, content_type=content_type, media_kind=media_kind
    )
    req = MediaUploadRequest(
        data=raw_bytes,
        filename=fname,
        content_type=mime,
        media_kind=kind,
        width=size[0] if size is not None else None,
        height=size[1] if size is not None else None,
        auto_delete=auto_delete,
        purpose=purpose,
        bot_id=bot_id,
    )
    return await get_media_host_manager().upload(
        req, scope=scope, instance_id=instance_id, allow_fallback=allow_fallback
    )


async def upload_image(
    data: bytes | bytearray | memoryview | Path | str,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    scope: HostScope = "all",
    instance_id: str | None = None,
    auto_delete: bool = True,
    allow_fallback: bool = True,
) -> MediaUploadResult:
    return await upload_media(
        data,
        media_kind="image",
        filename=filename,
        content_type=content_type,
        scope=scope,
        instance_id=instance_id,
        auto_delete=auto_delete,
        allow_fallback=allow_fallback,
    )


async def upload_video(
    data: bytes | bytearray | memoryview | Path | str,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    scope: HostScope = "all",
    instance_id: str | None = None,
    auto_delete: bool = True,
    allow_fallback: bool = True,
) -> MediaUploadResult:
    return await upload_media(
        data,
        media_kind="video",
        filename=filename,
        content_type=content_type,
        scope=scope,
        instance_id=instance_id,
        auto_delete=auto_delete,
        allow_fallback=allow_fallback,
    )


async def upload_file(
    data: bytes | bytearray | memoryview | Path | str,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    scope: HostScope = "all",
    instance_id: str | None = None,
    auto_delete: bool = True,
    allow_fallback: bool = True,
) -> MediaUploadResult:
    return await upload_media(
        data,
        media_kind="file",
        filename=filename,
        content_type=content_type,
        scope=scope,
        instance_id=instance_id,
        auto_delete=auto_delete,
        allow_fallback=allow_fallback,
    )
