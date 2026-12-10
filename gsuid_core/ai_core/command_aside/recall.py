"""同一条命令回执的建议。第二次起直接读这里，不再读源码。"""

from __future__ import annotations

import re
import json
import time
from typing import TypedDict
from threading import Lock

from gsuid_core.data_store import AI_CORE_PATH, get_res_path

_LOCK = Lock()
_MAX_RECALL_ITEMS = 200
_RECALL_TTL_SECONDS = 7 * 86400.0
_LEGACY_PLACEHOLDER = "图片过大，未放入会话"
_ARG_SPECIFIC_MISS_MARKERS = ("未找到", "找不到", "不存在", "未匹配", "无结果", "not found")


class RecallItem(TypedDict):
    plugin: str
    trigger_id: str
    receipt: str
    advice: str
    updated_at: float
    persona_name: str
    session_id: str


def _path():
    return get_res_path(AI_CORE_PATH) / "aside_recall.json"


def skeleton_receipt(text: str) -> str:
    # 去除数字、ID、URL、变量并提取稳定骨架，避免同插件下参数污染
    s = text.strip()
    s = re.sub(r"https?://\S+", "{URL}", s)
    s = re.sub(r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?::\d+)?", "{IP}", s)
    s = re.sub(r"【[^】\n]{3,60}】", "{VAR}", s)
    s = re.sub(r"[「『][^」』\n]{2,30}[」』]", "{PARAM}", s)
    s = re.sub(r"[\[（(][^\]）)\n]{2,30}[\]）)]", "{PARAM}", s)
    s = re.sub(r"\b\d{2,}\b", "{NUM}", s)
    return " ".join(s.split())[:600]


def _arg_scope_key(receipt: str, user_args: str) -> str:
    """对象未找到类回执按参数隔离键，避免把针对某参数的建议复用给其他参数。"""
    args = " ".join(user_args.strip().casefold().split())[:120]
    if not args:
        return ""
    folded = receipt.casefold()
    if any(m in folded for m in _ARG_SPECIFIC_MISS_MARKERS):
        return args
    return ""


def _key(
    plugin: str,
    trigger_id: str,
    receipt: str,
    persona_name: str = "",
    *,
    user_args: str = "",
    session_id: str = "",
) -> str:
    pfx = f"{persona_name}::" if persona_name else ""
    sess = f"sess:{session_id}\n" if session_id else ""
    arg_key = _arg_scope_key(receipt, user_args)
    suffix = f"\narg:{arg_key}" if arg_key else ""
    return f"{pfx}{sess}{plugin}\n{trigger_id}\n{skeleton_receipt(receipt)}{suffix}"


def _legacy_whitespace_key(plugin: str, receipt: str) -> str:
    # 旧文件的键是空白折叠，不是骨架
    return f"{plugin}\n{' '.join(receipt.split())[:800]}"


def _is_polluted(receipt: str, advice: str) -> bool:
    from gsuid_core.ai_core.agent_errors import is_agent_error_text

    if _LEGACY_PLACEHOLDER in receipt or _LEGACY_PLACEHOLDER in advice:
        return True
    if is_agent_error_text(advice) or "执行出错" in advice:
        return True
    return False


def _stamp(item: object, legacy_mtime: float) -> float | None:
    if not isinstance(item, dict) or "updated_at" not in item:
        return legacy_mtime
    raw = item["updated_at"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _load() -> dict[str, RecallItem]:
    path = _path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    items_raw = raw["items"] if isinstance(raw, dict) and "items" in raw else None
    items = items_raw if isinstance(items_raw, dict) else {}
    kept: dict[str, RecallItem] = {}
    now = time.time()
    legacy_mtime = path.stat().st_mtime
    for key, item in items.items():
        if not isinstance(key, str) or not isinstance(item, dict):
            continue
        plugin = item["plugin"] if "plugin" in item else None
        receipt = item["receipt"] if "receipt" in item else None
        advice = item["advice"] if "advice" in item else None
        trigger_id = item["trigger_id"] if "trigger_id" in item else ""
        persona_name = item["persona_name"] if "persona_name" in item and isinstance(item["persona_name"], str) else ""
        session_id = item["session_id"] if "session_id" in item and isinstance(item["session_id"], str) else ""
        updated_at = _stamp(item, legacy_mtime)
        if not (isinstance(plugin, str) and isinstance(receipt, str) and isinstance(advice, str) and advice.strip()):
            continue
        if not isinstance(trigger_id, str) or updated_at is None:
            continue
        if _is_polluted(receipt, advice):
            continue
        if now - updated_at > _RECALL_TTL_SECONDS:
            continue
        kept[key] = {
            "plugin": plugin,
            "trigger_id": trigger_id,
            "receipt": receipt,
            "advice": advice,
            "updated_at": updated_at,
            "persona_name": persona_name,
            "session_id": session_id,
        }
    return kept


def _save(items: dict[str, RecallItem]) -> None:
    path = _path()
    # 限制总容量，按更新时间保留最新的条目
    sorted_items = sorted(
        items.items(),
        key=lambda pair: pair[1]["updated_at"],
        reverse=True,
    )[:_MAX_RECALL_ITEMS]
    data = {"items": dict(sorted_items)}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _find_item(
    items: dict[str, RecallItem],
    plugin: str,
    receipt: str,
    trigger_id: str,
    persona_name: str = "",
    *,
    user_args: str = "",
    session_id: str = "",
) -> RecallItem | None:
    # 严格人格与会话隔离；对象未找到类按参数分键，不回退无参或跨会话旧键
    arg_key = _arg_scope_key(receipt, user_args)
    if session_id or arg_key:
        candidates = [
            _key(plugin, trigger_id, receipt, persona_name, user_args=user_args, session_id=session_id),
            _key(plugin, "", receipt, persona_name, user_args=user_args, session_id=session_id),
        ]
    elif persona_name:
        candidates = [
            _key(plugin, trigger_id, receipt, persona_name),
            _key(plugin, "", receipt, persona_name),
            f"{persona_name}::{plugin}\n{skeleton_receipt(receipt)}",
        ]
    else:
        candidates = [
            _key(plugin, trigger_id, receipt),
            _key(plugin, "", receipt),
            _legacy_whitespace_key(plugin, receipt),
            f"{plugin}\n{skeleton_receipt(receipt)}",
        ]
    for key in candidates:
        if key in items:
            item = items[key]
            if item["persona_name"] == persona_name and item["session_id"] == session_id:
                return item
    return None


def lookup_advice(
    plugin: str,
    receipt: str,
    trigger_id: str = "",
    persona_name: str = "",
    *,
    user_args: str = "",
    session_id: str = "",
) -> str:
    if not plugin or not receipt.strip():
        return ""
    with _LOCK:
        item = _find_item(
            _load(),
            plugin,
            receipt,
            trigger_id,
            persona_name=persona_name,
            user_args=user_args,
            session_id=session_id,
        )
    if item is None:
        return ""
    return item["advice"]


def save_advice(
    plugin: str,
    receipt: str,
    advice: str,
    trigger_id: str = "",
    persona_name: str = "",
    *,
    user_args: str = "",
    session_id: str = "",
) -> None:
    text = advice.strip()
    if not plugin or not receipt.strip() or not text:
        return
    if _is_polluted(receipt, text):
        return
    with _LOCK:
        items = _load()
        k = _key(plugin, trigger_id, receipt, persona_name=persona_name, user_args=user_args, session_id=session_id)
        items[k] = {
            "plugin": plugin,
            "trigger_id": trigger_id,
            "receipt": skeleton_receipt(receipt),
            "advice": text[:2000],
            "updated_at": time.time(),
            "persona_name": persona_name,
            "session_id": session_id,
        }
        _save(items)


def migrate_legacy_items(default_persona: str) -> int:
    """启动迁移：把无人格条目归入默认人格。返回改键条目数。

    ``_load()`` 已在读取时剔除污染条目，这里只对人格为空的存量条目改键，
    键名带上 ``{persona}::`` 前缀并写入 persona_name 字段。
    """
    if not default_persona:
        return 0
    with _LOCK:
        items = _load()
        moved: dict[str, RecallItem] = {}
        count = 0
        for key, item in items.items():
            if item["persona_name"]:
                moved[key] = item
                continue
            new_key = _key(
                item["plugin"],
                item["trigger_id"],
                item["receipt"],
                default_persona,
                session_id=item["session_id"],
            )
            moved[new_key] = {
                "plugin": item["plugin"],
                "trigger_id": item["trigger_id"],
                "receipt": item["receipt"],
                "advice": item["advice"],
                "updated_at": item["updated_at"],
                "persona_name": default_persona,
                "session_id": item["session_id"],
            }
            count += 1
        if count:
            _save(moved)
    return count
