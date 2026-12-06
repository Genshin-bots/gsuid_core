import asyncio
import datetime
from copy import deepcopy
from typing import Set, Dict, List, Tuple, Optional, Sequence, TypedDict

from sqlalchemy.exc import SQLAlchemyError

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import get_res_path
from gsuid_core.utils.database.write_gate import WriteGateTimeout
from gsuid_core.utils.database.base_models import DatabaseWriteTimeout
from gsuid_core.utils.database.global_val_models import (
    DataType,
    BotTraffic,
    CoreTraffic,
    CoreDataSummary,
    CoreDataAnalysis,
)

global_val_path = get_res_path(["GsCore", "global"])

# TimeoutError 是 OSError 子类，无需单列
_DB_IO_ERRORS = (SQLAlchemyError, DatabaseWriteTimeout, WriteGateTimeout, OSError)


class PlatformVal(TypedDict):
    receive: int
    send: int
    command: int
    image: int
    user_count: int
    group_count: int
    group: Dict[str, Dict[str, int]]
    user: Dict[str, Dict[str, int]]


GlobalVal = Dict[str, PlatformVal]
BotVal = Dict[str, GlobalVal]
BotKey = Tuple[str, str]
AnalysisDirtyKey = Tuple[DataType, str, str]
SummaryFingerprint = Tuple[datetime.date, int, int, int, int, int, int]
TrafficFingerprint = Tuple[datetime.date, float, int, float, float, float, float, str]

platform_val: PlatformVal = {
    "receive": 0,
    "send": 0,
    "command": 0,
    "image": 0,
    "user_count": 0,
    "group_count": 0,
    "group": {},
    "user": {},
}


def _empty_bot_traffic() -> BotTraffic:
    return {
        "req": 0,
        "max_qps": 0,
        "total_count": 0,
        "total_time": 0.0,
        "max_runtime": 0.0,
        "max_wait_time": 0.0,
        "max_time": 0.0,
        "max_runtime_func": "",
    }


bot_val: BotVal = {}
bot_dirty: Dict[str, Dict[str, Set[AnalysisDirtyKey]]] = {}
bot_summary_saved: Dict[str, Dict[str, SummaryFingerprint]] = {}
bot_loaded: Set[BotKey] = set()
bot_load_failed: Set[BotKey] = set()
_bot_skip_warned: Set[BotKey] = set()
_load_ok: bool = False
_load_fail_logged: bool = False

bot_traffic: BotTraffic = _empty_bot_traffic()
_traffic_load_ok: bool = False
_traffic_load_fail_logged: bool = False
_traffic_skip_warned: bool = False
_traffic_saved: Optional[TrafficFingerprint] = None

_GV_LOCK: Optional[asyncio.Lock] = None
_GV_LOCK_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _get_gv_lock() -> asyncio.Lock:
    """锁绑在当前事件循环上，避免多轮 asyncio.run 复用失效锁。"""
    global _GV_LOCK, _GV_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _GV_LOCK is None or _GV_LOCK_LOOP is not loop:
        _GV_LOCK = asyncio.Lock()
        _GV_LOCK_LOOP = loop
    return _GV_LOCK


def _traffic_fingerprint(target_date: datetime.date, traffic: BotTraffic) -> TrafficFingerprint:
    return (
        target_date,
        traffic["max_qps"],
        int(traffic["total_count"]),
        traffic["total_time"],
        traffic["max_time"],
        traffic["max_runtime"],
        traffic["max_wait_time"],
        traffic["max_runtime_func"],
    )


def _merge_traffic_row(row: CoreTraffic) -> None:
    """将数据库基线合并进当前内存流量，保留加载前已累计的实时增量。"""
    if row.max_qps > bot_traffic["max_qps"]:
        bot_traffic["max_qps"] = row.max_qps
    if row.max_time > bot_traffic["max_time"]:
        bot_traffic["max_time"] = row.max_time
    if row.max_runtime > bot_traffic["max_runtime"]:
        bot_traffic["max_runtime"] = row.max_runtime
        bot_traffic["max_runtime_func"] = row.max_runtime_func
    elif not bot_traffic["max_runtime_func"]:
        bot_traffic["max_runtime_func"] = row.max_runtime_func
    if row.max_wait_time > bot_traffic["max_wait_time"]:
        bot_traffic["max_wait_time"] = row.max_wait_time
    bot_traffic["total_count"] += row.total_count
    bot_traffic["total_time"] += row.total_time


async def _load_bot_max_qps_unlocked(target_date: datetime.date, *, retry: bool = False) -> bool:
    global _traffic_load_ok, _traffic_load_fail_logged, _traffic_skip_warned, _traffic_saved
    if _traffic_load_ok:
        return True
    start_msg = t("log.global_val.start_load")
    if retry:
        logger.debug(start_msg)
    else:
        logger.info(start_msg)
    try:
        traffic: Optional[Sequence[CoreTraffic]] = await CoreTraffic.select_rows(date=target_date)
    except _DB_IO_ERRORS as e:
        fail_msg = t("log.global_val.traffic_load_fail", e=e)
        if _traffic_load_fail_logged:
            logger.debug(fail_msg)
        else:
            _traffic_load_fail_logged = True
            logger.error(fail_msg)
        return False
    if traffic:
        row = traffic[0]
        base_fp: TrafficFingerprint = (
            target_date,
            row.max_qps,
            int(row.total_count),
            row.total_time,
            row.max_time,
            row.max_runtime,
            row.max_wait_time,
            row.max_runtime_func,
        )
        _merge_traffic_row(row)
        _traffic_saved = base_fp
    else:
        _traffic_saved = _traffic_fingerprint(target_date, _empty_bot_traffic())
    _traffic_load_fail_logged = False
    _traffic_skip_warned = False
    _traffic_load_ok = True
    logger.success(t("log.global_val.bot_traffic_load_done", bot_traffic=bot_traffic))
    return True


async def load_bot_max_qps() -> bool:
    async with _get_gv_lock():
        return await _load_bot_max_qps_unlocked(datetime.date.today())


async def _save_bot_max_qps_unlocked(day: int = 0) -> bool:
    global _traffic_skip_warned, _traffic_saved
    target_date = datetime.date.today() - datetime.timedelta(days=day)
    if not _traffic_load_ok:
        # day=0 为当日落库，day=1 为 00:00 日切落昨日库；两者内存增量均对应 target_date
        if day not in (0, 1) or not await _load_bot_max_qps_unlocked(target_date, retry=True):
            skip_msg = t("log.global_val.traffic_save_skip_unloaded")
            if _traffic_skip_warned:
                logger.debug(skip_msg)
            else:
                _traffic_skip_warned = True
                logger.warning(skip_msg)
            return False

    fp = _traffic_fingerprint(target_date, bot_traffic)
    if _traffic_saved == fp:
        return True

    logger.debug(t("log.global_val.bot_traffic_start_save", bot_traffic=bot_traffic))
    try:
        await CoreTraffic.batch_insert_data_with_update(
            [
                CoreTraffic(
                    max_qps=bot_traffic["max_qps"],
                    total_count=int(bot_traffic["total_count"]),
                    total_time=bot_traffic["total_time"],
                    max_time=bot_traffic["max_time"],
                    max_runtime=bot_traffic["max_runtime"],
                    max_wait_time=bot_traffic["max_wait_time"],
                    max_runtime_func=bot_traffic["max_runtime_func"],
                    date=target_date,
                )
            ],
            ["max_qps", "total_count", "total_time", "max_time", "max_runtime", "max_wait_time", "max_runtime_func"],
            ["date"],
        )
    except _DB_IO_ERRORS as e:
        logger.error(t("log.global_val.traffic_save_fail", e=e))
        return False
    _traffic_saved = fp
    logger.debug(t("log.global_val.save_done"))
    return True


async def save_bot_max_qps(day: int = 0) -> bool:
    async with _get_gv_lock():
        return await _save_bot_max_qps_unlocked(day)


def _merge_nested_counts(
    left: Dict[str, Dict[str, int]],
    right: Dict[str, Dict[str, int]],
) -> Dict[str, Dict[str, int]]:
    merged: Dict[str, Dict[str, int]] = {tid: dict(cmds) for tid, cmds in left.items()}
    for tid, cmds in right.items():
        if tid not in merged:
            merged[tid] = dict(cmds)
            continue
        target = merged[tid]
        for cmd, count in cmds.items():
            target[cmd] = (target[cmd] if cmd in target else 0) + count
    return merged


def merge_dict(dict1: PlatformVal, dict2: PlatformVal) -> PlatformVal:
    return {
        "receive": dict1["receive"] + dict2["receive"],
        "send": dict1["send"] + dict2["send"],
        "command": dict1["command"] + dict2["command"],
        "image": dict1["image"] + dict2["image"],
        "user_count": dict1["user_count"] + dict2["user_count"],
        "group_count": dict1["group_count"] + dict2["group_count"],
        "group": _merge_nested_counts(dict1["group"], dict2["group"]),
        "user": _merge_nested_counts(dict1["user"], dict2["user"]),
    }


def _merge_bot_delta(base: PlatformVal, delta: PlatformVal) -> PlatformVal:
    """同 Bot 的 DB 基线与重启后增量合并，user/group 计数保持下界不重复相加。"""
    merged = merge_dict(base, delta)
    merged["user_count"] = max(base["user_count"], len(merged["user"]))
    merged["group_count"] = max(base["group_count"], len(merged["group"]))
    return merged


def mark_command_dirty(
    bot_id: str,
    bot_self_id: str,
    data_type: DataType,
    target_id: str,
    command_name: str,
) -> None:
    if bot_id not in bot_dirty:
        bot_dirty[bot_id] = {}
    if bot_self_id not in bot_dirty[bot_id]:
        bot_dirty[bot_id][bot_self_id] = set()
    bot_dirty[bot_id][bot_self_id].add((data_type, target_id, command_name))


def clear_runtime_global_val() -> None:
    global _load_fail_logged
    bot_val.clear()
    bot_dirty.clear()
    bot_summary_saved.clear()
    bot_loaded.clear()
    bot_load_failed.clear()
    _bot_skip_warned.clear()
    _load_fail_logged = False


def _effective_counts(local_val: PlatformVal) -> Tuple[int, int]:
    return (
        max(local_val["user_count"], len(local_val["user"])),
        max(local_val["group_count"], len(local_val["group"])),
    )


def _summary_fingerprint(target_date: datetime.date, local_val: PlatformVal) -> SummaryFingerprint:
    user_count, group_count = _effective_counts(local_val)
    return (
        target_date,
        local_val["receive"],
        local_val["send"],
        local_val["command"],
        local_val["image"],
        user_count,
        group_count,
    )


def _set_summary_saved(bot_id: str, bot_self_id: str, fingerprint: SummaryFingerprint) -> None:
    if bot_id not in bot_summary_saved:
        bot_summary_saved[bot_id] = {}
    bot_summary_saved[bot_id][bot_self_id] = fingerprint


def _analysis_rows_from_dirty(
    local_val: PlatformVal,
    dirty: Set[AnalysisDirtyKey],
    bot_id: str,
    bot_self_id: str,
    day: datetime.date,
) -> List[CoreDataAnalysis]:
    rows: List[CoreDataAnalysis] = []
    for data_type, target_id, command_name in dirty:
        if data_type == DataType.USER:
            bucket = local_val["user"]
        elif data_type == DataType.GROUP:
            bucket = local_val["group"]
        else:
            continue
        if target_id not in bucket:
            continue
        counts = bucket[target_id]
        if command_name not in counts:
            continue
        rows.append(
            CoreDataAnalysis(
                data_type=data_type,
                target_id=target_id,
                command_name=command_name,
                command_count=counts[command_name],
                date=day,
                bot_id=bot_id,
                bot_self_id=bot_self_id,
            )
        )
    return rows


def get_platform_val(bot_id: Optional[str], bot_self_id: Optional[str]) -> PlatformVal:
    if bot_id is None or bot_self_id is None:
        md = deepcopy(platform_val)
        for sub in list(bot_val.values()):
            for cur_self_val in list(sub.values()):
                md = merge_dict(cur_self_val, md)
        return md

    if bot_id not in bot_val:
        bot_val[bot_id] = {}
    if bot_self_id not in bot_val[bot_id]:
        bot_val[bot_id][bot_self_id] = deepcopy(platform_val)
    return bot_val[bot_id][bot_self_id]


async def _load_bot_summary_row(target_date: datetime.date, summary: CoreDataSummary) -> None:
    key: BotKey = (summary.bot_id, summary.bot_self_id)
    if key in bot_loaded:
        return
    try:
        datas: Optional[Sequence[CoreDataAnalysis]] = await CoreDataAnalysis.select_rows(
            date=target_date,
            bot_id=summary.bot_id,
            bot_self_id=summary.bot_self_id,
        )
    except _DB_IO_ERRORS as e:
        fail_msg = t(
            "log.global_val.bot_load_fail",
            bot_id=summary.bot_id,
            bot_self_id=summary.bot_self_id,
            e=e,
        )
        if key in bot_load_failed:
            logger.debug(fail_msg)
        else:
            bot_load_failed.add(key)
            logger.error(fail_msg)
        return

    # 明细为空（如纯聊天/无命令日）也必须回填 Summary，否则下次落库会以 0 值覆盖 DB
    loaded = await trans_database_to_val(summary, datas or ())
    if summary.bot_id not in bot_val:
        bot_val[summary.bot_id] = {}
    if summary.bot_self_id in bot_val[summary.bot_id]:
        bot_val[summary.bot_id][summary.bot_self_id] = _merge_bot_delta(
            loaded,
            bot_val[summary.bot_id][summary.bot_self_id],
        )
    else:
        bot_val[summary.bot_id][summary.bot_self_id] = loaded
        if summary.bot_id in bot_dirty and summary.bot_self_id in bot_dirty[summary.bot_id]:
            bot_dirty[summary.bot_id][summary.bot_self_id].clear()
    _set_summary_saved(summary.bot_id, summary.bot_self_id, _summary_fingerprint(target_date, loaded))
    bot_loaded.add(key)
    bot_load_failed.discard(key)
    _bot_skip_warned.discard(key)


async def _load_for_date_unlocked(target_date: datetime.date, *, retry: bool = False) -> bool:
    global _load_ok, _load_fail_logged
    start_msg = t("log.global_val.today_start_load", today=target_date)
    if retry:
        logger.debug(start_msg)
    else:
        logger.info(start_msg)
    try:
        summarys: Optional[Sequence[CoreDataSummary]] = await CoreDataSummary.select_rows(date=target_date)
    except _DB_IO_ERRORS as e:
        fail_msg = t("log.global_val.load_fail", e=e)
        if _load_fail_logged:
            logger.debug(fail_msg)
        else:
            _load_fail_logged = True
            logger.error(fail_msg)
        return False

    _load_fail_logged = False
    logger.debug(t("log.global_val.summarys_debug", summarys=summarys))
    seen_keys: Set[BotKey] = set()
    for summary in summarys or ():
        key: BotKey = (summary.bot_id, summary.bot_self_id)
        seen_keys.add(key)
        await _load_bot_summary_row(target_date, summary)

    # DB 中已不存在汇总行的失败键解除阻塞，避免永久跳过
    for stale_key in list(bot_load_failed):
        if stale_key not in seen_keys:
            bot_load_failed.discard(stale_key)
            _bot_skip_warned.discard(stale_key)

    _load_ok = True
    logger.debug(t("log.global_val.bot_val_debug", bot_val=bot_val))
    done_msg = t("log.global_val.load_done")
    if bot_load_failed:
        logger.debug(done_msg)
    else:
        logger.success(done_msg)
    return not bot_load_failed


async def load_all_global_val() -> bool:
    async with _get_gv_lock():
        return await _load_for_date_unlocked(datetime.date.today())


async def _save_global_val_unlocked(bot_id: str, bot_self_id: str, target_date: datetime.date) -> None:
    if not bot_self_id:
        logger.warning(t("log.global_val.bot_self_id_save_fail"))
        return

    key: BotKey = (bot_id, bot_self_id)
    if not _load_ok or key in bot_load_failed:
        skip_msg = t("log.global_val.skip_save_unloaded", bot_id=bot_id, bot_self_id=bot_self_id)
        if key in _bot_skip_warned:
            logger.debug(skip_msg)
        else:
            _bot_skip_warned.add(key)
            logger.warning(skip_msg)
        return
    _bot_skip_warned.discard(key)
    bot_loaded.add(key)

    local_val = get_platform_val(bot_id, bot_self_id)
    logger.debug(t("log.global_val.local_val_debug", local_val=local_val))
    await _save_global_val_to_database(local_val, bot_id, bot_self_id, target_date)


async def _save_all_global_val_unlocked(day: int = 0) -> None:
    target_date = datetime.date.today() - datetime.timedelta(days=day)
    # day=0 为当日落库，day=1 为 00:00 日切落昨日库；两者内存增量均对应 target_date
    if day in (0, 1) and (not _load_ok or bot_load_failed):
        await _load_for_date_unlocked(target_date, retry=True)

    logger.debug(t("log.global_val.day_start_save", day=day))
    targets: List[BotKey] = [
        (bot_id, bot_self_id) for bot_id, sub in list(bot_val.items()) for bot_self_id in list(sub)
    ]
    for bot_id, bot_self_id in targets:
        try:
            await _save_global_val_unlocked(bot_id, bot_self_id, target_date)
        except _DB_IO_ERRORS as e:
            logger.error(t("log.global_val.bot_save_fail", bot_id=bot_id, bot_self_id=bot_self_id, e=e))
    logger.debug(t("log.global_val.save_done_2"))


async def save_all_global_val(day: int = 0) -> None:
    async with _get_gv_lock():
        await _save_all_global_val_unlocked(day)


async def rollover_global_val() -> None:
    """日切原子操作：先按昨日落库，再清空运行态并开启新日可写基线。"""
    global _load_ok, _traffic_load_ok, _traffic_load_fail_logged, _traffic_skip_warned, _traffic_saved
    async with _get_gv_lock():
        await _save_all_global_val_unlocked(day=1)
        clear_runtime_global_val()
        _load_ok = True
        await _save_bot_max_qps_unlocked(day=1)
        bot_traffic.update(_empty_bot_traffic())
        _traffic_saved = _traffic_fingerprint(datetime.date.today(), bot_traffic)
        _traffic_load_fail_logged = False
        _traffic_skip_warned = False
        _traffic_load_ok = True


async def trans_database_to_val(summary: CoreDataSummary, datas: Sequence[CoreDataAnalysis]) -> PlatformVal:
    pv: PlatformVal = deepcopy(platform_val)

    pv["command"] = summary.command
    pv["image"] = summary.image
    pv["receive"] = summary.receive
    pv["send"] = summary.send
    for data in datas:
        if data.data_type == DataType.USER:
            bucket = pv["user"]
        elif data.data_type == DataType.GROUP:
            bucket = pv["group"]
        else:
            continue
        target_id = data.target_id
        if target_id not in bucket:
            bucket[target_id] = {}
        bucket[target_id][data.command_name] = data.command_count
    pv["user_count"] = max(summary.user_count, len(pv["user"]))
    pv["group_count"] = max(summary.group_count, len(pv["group"]))
    return pv


async def save_global_val(bot_id: str, bot_self_id: str, day: int = 0) -> None:
    async with _get_gv_lock():
        target_date = datetime.date.today() - datetime.timedelta(days=day)
        if day in (0, 1) and (not _load_ok or (bot_id, bot_self_id) in bot_load_failed):
            await _load_for_date_unlocked(target_date, retry=True)
        await _save_global_val_unlocked(bot_id, bot_self_id, target_date)


async def _save_global_val_to_database(
    local_val: PlatformVal,
    bot_id: str,
    bot_self_id: str,
    today_datetime: datetime.date,
) -> None:
    if bot_id not in bot_dirty:
        bot_dirty[bot_id] = {}
    if bot_self_id not in bot_dirty[bot_id]:
        bot_dirty[bot_id][bot_self_id] = set()
    dirty = bot_dirty[bot_id][bot_self_id]
    snapshot = set(dirty)
    dirty.clear()
    fingerprint = _summary_fingerprint(today_datetime, local_val)
    user_count, group_count = _effective_counts(local_val)
    last = None
    if bot_id in bot_summary_saved and bot_self_id in bot_summary_saved[bot_id]:
        last = bot_summary_saved[bot_id][bot_self_id]
    saved = False
    try:
        rows = _analysis_rows_from_dirty(local_val, snapshot, bot_id, bot_self_id, today_datetime)
        if rows:
            await CoreDataAnalysis.upsert_command_counts(rows)
        if last != fingerprint:
            await CoreDataSummary.batch_insert_data_with_update(
                [
                    CoreDataSummary(
                        receive=local_val["receive"],
                        send=local_val["send"],
                        command=local_val["command"],
                        image=local_val["image"],
                        user_count=user_count,
                        group_count=group_count,
                        date=today_datetime,
                        bot_id=bot_id,
                        bot_self_id=bot_self_id,
                    )
                ],
                ["receive", "send", "command", "image", "user_count", "group_count"],
                ["date", "bot_id", "bot_self_id"],
            )
            _set_summary_saved(bot_id, bot_self_id, fingerprint)
        saved = True
    finally:
        if not saved:
            dirty |= snapshot


async def get_global_val(
    bot_id: Optional[str],
    bot_self_id: Optional[str],
    day: Optional[int] = None,
) -> PlatformVal:
    if bot_self_id is None or bot_id is None:
        pv = deepcopy(platform_val)
        today = datetime.date.today()
        target_date = today - datetime.timedelta(days=day) if day else today
        summarys: Optional[Sequence[CoreDataSummary]] = await CoreDataSummary.select_rows(date=target_date)

        for summary in summarys or ():
            datas: Optional[Sequence[CoreDataAnalysis]] = await CoreDataAnalysis.select_rows(
                date=summary.date,
                bot_id=summary.bot_id,
                bot_self_id=summary.bot_self_id,
            )
            vl = await trans_database_to_val(summary, datas or ())
            pv = merge_dict(vl, pv)

        return pv

    if day is None or day == 0:
        return get_platform_val(bot_id, bot_self_id)
    today = datetime.date.today()
    endday = today - datetime.timedelta(days=day)
    return await get_sp_val(bot_id, bot_self_id, endday)


async def get_sp_val(
    bot_id: Optional[str],
    bot_self_id: Optional[str],
    date: datetime.date,
) -> PlatformVal:
    pv = deepcopy(platform_val)
    if bot_id is None and bot_self_id is None:
        return pv

    summary = await CoreDataSummary.base_select_data(
        bot_id=bot_id,
        bot_self_id=bot_self_id,
        date=date,
    )
    if summary:
        datas = await CoreDataAnalysis.select_rows(
            bot_id=bot_id,
            bot_self_id=bot_self_id,
            date=date,
        )
        pv = await trans_database_to_val(summary, datas or ())

    return pv
