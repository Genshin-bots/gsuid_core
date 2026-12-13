"""异步 HTTP 客户端：封装 gsuid_core /api/* 调用。

评测脚本一般需要：

- :func:`call_chat_with_history`  —— 一次性传入 history + question 触发 Agent 回复；
- :func:`call_batch_observe`      —— 不走 Agent，仅把 turn 灌入记忆观测队列（BEAM-10M 专用）；
- :func:`call_clear_user_global`  —— 清空 user_global scope 的全部记忆；
- :func:`call_rebuild_hiergraph`  —— 触发分层图重建；
- :func:`call_send_msg`           —— 通过 /api/send_msg 发送私聊（用于 Judge 走 SendMsg 路径）；
- :func:`extract_text_from_response` —— 解析 Agent 返回的多种结构化文本。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional, Sequence, TypedDict

import httpx

# --- 默认值 ---

DEFAULT_BASE_URL = "http://127.0.0.1:8765"
DEFAULT_CHAT_API = "/api/chat_with_history"
DEFAULT_INBOX_API = "/api/eval/inbox_turn"
DEFAULT_SEND_API = "/api/send_msg"
DEFAULT_BATCH_OBSERVE_API = "/api/ai/memory/batch_observe"
DEFAULT_REPLAY_OBSERVE_API = "/api/ai/memory/replay_observe"
DEFAULT_TIMEOUT = 4000.0  # 单次请求超时（秒），长对话可能需要较长时间

# 服务端若设了 GSUID_LOCAL_TEST_TOKEN，gate 端点需带此头；未设则为空、不影响请求
_LOCAL_TEST_TOKEN = os.getenv("GSUID_LOCAL_TEST_TOKEN", "")


def _auth_headers() -> Dict[str, str]:
    """评测请求统一附加的请求头：有 token 才带 ``X-Local-Test-Token``。"""
    token = _LOCAL_TEST_TOKEN or os.getenv("GSUID_LOCAL_TEST_TOKEN", "")
    return {"X-Local-Test-Token": token} if token else {}


def _send_msg_headers() -> Dict[str, str]:
    """``/api/send_msg`` 需要 ``X-WS-Token``（与核心 ``WS_TOKEN`` 一致）。"""
    headers = _auth_headers()
    token = os.getenv("GSUID_WS_TOKEN") or os.getenv("WS_TOKEN") or ""
    if not token:
        from gsuid_core.config import core_config

        token = str(core_config.get_config("WS_TOKEN") or "")
    if token:
        headers["X-WS-Token"] = token
    return headers


# --- Chat API ---


async def call_chat_with_history(
    client: httpx.AsyncClient,
    base_url: str,
    user_id: str,
    message: str,
    history: List[Dict[str, str]],
    persona_name: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT,
    enable_observer: Optional[bool] = None,
    enable_system2: Optional[bool] = None,
    bot_id: str = "HTTP",
    group_id: Optional[str] = None,
    enable_tools: Optional[bool] = None,
    max_history: Optional[int] = None,
    as_judge: Optional[bool] = None,
    clock_at: Optional[str] = None,
    skip_memory: Optional[bool] = None,
    session_id: Optional[str] = None,
    images: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """调用 ``/api/chat_with_history`` 接口。

    请求体::

        {
            "user_id": ...,
            "message": ...,
            "history": [...],
            "persona_name": ...,
            "bot_id": ...,
            "group_id": ...,
            "enable_observer": ...,
            "enable_system2": ...,
        }

    返回::

        {"status_code": 200, "data": "...", "memory": "..."}
        {"status_code": -1, "data": None, "error": "timeout"}
    """
    url = f"{base_url}{DEFAULT_CHAT_API}"

    payload: Dict[str, Any] = {
        "user_id": user_id,
        "message": message,
        "history": history,
        "bot_id": bot_id,
        "group_id": group_id,
    }
    if persona_name:
        payload["persona_name"] = persona_name
    if enable_observer is not None:
        payload["enable_observer"] = enable_observer
    if enable_system2 is not None:
        payload["enable_system2"] = enable_system2
    # agent 评测专用：True → 端点 create_agent(dynamic_tools=True) 走真实工具装配。
    # 默认 None 不入 payload，记忆评测行为不变（非破坏性）。
    if enable_tools is not None:
        payload["enable_tools"] = enable_tools
    # 让端点把请求 history 真正喂进模型上下文（默认 None 不入 payload，端点仍按 0 = 原记忆评测行为）
    if max_history is not None:
        payload["max_history"] = max_history
    if as_judge is not None:
        payload["as_judge"] = as_judge
    if clock_at is not None:
        payload["clock_at"] = clock_at
    if skip_memory is not None:
        payload["skip_memory"] = skip_memory
    if session_id:
        payload["session_id"] = session_id
    if images:
        payload["images"] = list(images)

    try:
        response = await client.post(url, json=payload, headers=_auth_headers(), timeout=timeout)
        response.raise_for_status()
        return response.json()
    except httpx.TimeoutException:
        print(f"  [WARN] 请求超时 ({timeout}s): {message[:50]}...")
        return {"status_code": -1, "data": None, "error": "timeout"}
    except httpx.HTTPStatusError as e:
        print(f"  [WARN] HTTP 错误 {e.response.status_code}: {message[:50]}...")
        return {"status_code": e.response.status_code, "data": None, "error": str(e)}
    except Exception as e:
        print(f"  [WARN] 请求异常: {e}")
        return {"status_code": -1, "data": None, "error": str(e)}


async def call_eval_inbox_turn(
    client: httpx.AsyncClient,
    base_url: str,
    group_id: str,
    messages: Sequence[Mapping[str, object]],
    persona_name: Optional[str] = "早柚",
    timeout: float = DEFAULT_TIMEOUT,
    bot_id: str = "HTTP",
    session_id: Optional[str] = None,
    enable_tools: bool = True,
    enable_observer: bool = False,
    max_history: int = 50,
    clock_at: Optional[str] = None,
    skip_memory: bool = False,
) -> Dict[str, object]:
    """调用 ``/api/eval/inbox_turn`` 驱动真实群聊收件箱连发/插话/引用路径。"""
    url = f"{base_url}{DEFAULT_INBOX_API}"
    payload: Dict[str, object] = {
        "group_id": group_id,
        "bot_id": bot_id,
        "messages": [dict(m) for m in messages],
        "enable_tools": enable_tools,
        "enable_observer": enable_observer,
        "max_history": max_history,
        "skip_memory": skip_memory,
    }
    if persona_name is not None:
        payload["persona_name"] = persona_name
    if session_id:
        payload["session_id"] = session_id
    if clock_at is not None:
        payload["clock_at"] = clock_at
    try:
        response = await client.post(url, json=payload, headers=_auth_headers(), timeout=timeout)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {"status_code": -1, "data": None, "error": "invalid_json"}
    except httpx.TimeoutException:
        print(f"  [WARN] inbox_turn 请求超时 ({timeout}s): group={group_id}")
        return {"status_code": -1, "data": None, "error": "timeout"}
    except httpx.HTTPStatusError as e:
        print(f"  [WARN] inbox_turn HTTP 错误 {e.response.status_code}: group={group_id}")
        return {"status_code": e.response.status_code, "data": None, "error": str(e)}
    except Exception as e:
        print(f"  [WARN] inbox_turn 请求异常: {e}")
        return {"status_code": -1, "data": None, "error": str(e)}


async def call_send_msg(
    client: httpx.AsyncClient,
    base_url: str,
    text: str,
    user_id: str = "eval_user",
    timeout: float = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """调用 ``/api/send_msg`` 接口（用于评判阶段）。

    以私聊模式发送消息。
    """
    url = f"{base_url}{DEFAULT_SEND_API}"

    payload = {
        "bot_id": "eval",
        "bot_self_id": "eval_bot",
        "msg_id": "",
        "user_type": "direct",
        "group_id": None,
        "user_id": user_id,
        "sender": {},
        "user_pm": 3,
        "content": [{"type": "text", "data": text}],
    }

    try:
        response = await client.post(url, json=payload, headers=_send_msg_headers(), timeout=timeout)
        response.raise_for_status()
        return response.json()
    except httpx.TimeoutException:
        print(f"  [WARN] 请求超时 ({timeout}s): {text[:50]}...")
        return {"status_code": -1, "data": None, "error": "timeout"}
    except httpx.HTTPStatusError as e:
        print(f"  [WARN] HTTP 错误 {e.response.status_code}: {text[:50]}...")
        return {"status_code": e.response.status_code, "data": None, "error": str(e)}
    except Exception as e:
        print(f"  [WARN] 请求异常: {e}")
        return {"status_code": -1, "data": None, "error": str(e)}


# --- Memory API ---


async def call_batch_observe(
    client: httpx.AsyncClient,
    base_url: str,
    user_id: str,
    turns: List[Dict[str, str]],
    scope_type: str = "user_global",
    group_id: Optional[str] = None,
    flush: bool = True,
    trigger_rebuild: bool = False,
    bot_self_id: Optional[str] = None,
    timeout: float = 300.0,
    extra_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """调用 ``POST /api/ai/memory/batch_observe``。

    ``turns`` 每项形如 ``{"role": "user"|"assistant", "content": "...", "timestamp": "ISO8601 可选"}``。

    ``extra_payload``：合并进请求体的额外字段（§14 图谱评测用，如 ``extract`` /
    ``write_episodes`` / ``extract_window_chars`` 等），让评测脚本无需逐字段加参数。

    返回::

        {"status": 0, "msg": "ok", "data": {"observed": N, "dropped": 0, "scope_key": "...", "flush": true}}
        {"status": 1, "msg": "...", "data": None}
    """
    url = f"{base_url}{DEFAULT_BATCH_OBSERVE_API}"
    payload: Dict[str, Any] = {
        "user_id": user_id,
        "scope_type": scope_type,
        "group_id": group_id,
        "turns": turns,
        "flush": flush,
        "trigger_rebuild": trigger_rebuild,
    }
    if bot_self_id:
        payload["bot_self_id"] = bot_self_id
    if extra_payload:
        payload.update(extra_payload)

    try:
        response = await client.post(url, json=payload, headers=_auth_headers(), timeout=timeout)
        response.raise_for_status()
        return response.json()
    except httpx.TimeoutException:
        return {"status": 1, "msg": f"batch_observe timeout ({timeout}s)", "data": None}
    except httpx.HTTPStatusError as e:
        return {"status": 1, "msg": f"batch_observe HTTP {e.response.status_code}: {str(e)}", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"batch_observe exception: {e}", "data": None}


class ReplayObserveStats(TypedDict, total=False):
    scope_key: str
    turns: int
    windows: int
    episodes: int
    entities: int
    edges: int
    preferences: int
    discarded: int
    threads: int


class ReplayObserveResult(TypedDict):
    status: int
    msg: str
    data: Optional[ReplayObserveStats]


def parse_replay_stats(raw: object) -> ReplayObserveStats:
    """将 HTTP JSON / 进度文件里的统计 dict 收窄为 ReplayObserveStats。"""
    if not isinstance(raw, dict):
        return {}
    out: ReplayObserveStats = {}
    if "scope_key" in raw and isinstance(raw["scope_key"], str):
        out["scope_key"] = raw["scope_key"]
    if "turns" in raw and isinstance(raw["turns"], int) and not isinstance(raw["turns"], bool):
        out["turns"] = raw["turns"]
    if "windows" in raw and isinstance(raw["windows"], int) and not isinstance(raw["windows"], bool):
        out["windows"] = raw["windows"]
    if "episodes" in raw and isinstance(raw["episodes"], int) and not isinstance(raw["episodes"], bool):
        out["episodes"] = raw["episodes"]
    if "entities" in raw and isinstance(raw["entities"], int) and not isinstance(raw["entities"], bool):
        out["entities"] = raw["entities"]
    if "edges" in raw and isinstance(raw["edges"], int) and not isinstance(raw["edges"], bool):
        out["edges"] = raw["edges"]
    if "preferences" in raw and isinstance(raw["preferences"], int) and not isinstance(raw["preferences"], bool):
        out["preferences"] = raw["preferences"]
    if "discarded" in raw and isinstance(raw["discarded"], int) and not isinstance(raw["discarded"], bool):
        out["discarded"] = raw["discarded"]
    if "threads" in raw and isinstance(raw["threads"], int) and not isinstance(raw["threads"], bool):
        out["threads"] = raw["threads"]
    return out


async def call_replay_observe(
    client: httpx.AsyncClient,
    base_url: str,
    user_id: str,
    turns: List[Dict[str, str]],
    *,
    scope_type: str = "user_global",
    group_id: Optional[str] = None,
    bot_self_id: Optional[str] = None,
    persona_name: str = "评测助手",
    timeout: float = 3600.0,
) -> ReplayObserveResult:
    """调用 ``POST /api/ai/memory/replay_observe``（生产窗口链路回放）。

    与 ``call_batch_observe`` 的差别：服务端按生产窗口规则切窗，逐窗执行
    ``route_window`` + ``extract_cluster``，写窗口聚合 Episode / 实体 / 边 / 偏好 / 故事线。
    """
    url = f"{base_url}{DEFAULT_REPLAY_OBSERVE_API}"
    payload: dict[str, object] = {
        "user_id": user_id,
        "scope_type": scope_type,
        "group_id": group_id,
        "persona_name": persona_name,
        "turns": turns,
    }
    if bot_self_id:
        payload["bot_self_id"] = bot_self_id

    try:
        response = await client.post(url, json=payload, headers=_auth_headers(), timeout=timeout)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            return {"status": 1, "msg": "replay_observe invalid JSON body", "data": None}
        raw_status = body["status"] if "status" in body else 1
        raw_msg = body["msg"] if "msg" in body else ""
        raw_data = body["data"] if "data" in body else None
        return {
            "status": raw_status if isinstance(raw_status, int) else 1,
            "msg": str(raw_msg),
            "data": parse_replay_stats(raw_data) if isinstance(raw_data, dict) else None,
        }
    except httpx.TimeoutException:
        return {"status": 1, "msg": f"replay_observe timeout ({timeout}s)", "data": None}
    except httpx.HTTPStatusError as e:
        return {"status": 1, "msg": f"replay_observe HTTP {e.response.status_code}: {e}", "data": None}
    except (httpx.HTTPError, ValueError) as e:
        return {"status": 1, "msg": f"replay_observe exception: {e}", "data": None}


async def call_replay_ready(
    client: httpx.AsyncClient,
    base_url: str,
    timeout: float = 5.0,
) -> bool:
    """检查生产回放端点是否就绪（IngestionWorker 已启动）。"""
    url = f"{base_url}{DEFAULT_REPLAY_OBSERVE_API}/ready"
    try:
        response = await client.get(url, headers=_auth_headers(), timeout=timeout)
        response.raise_for_status()
        data = response.json()
        return isinstance(data, dict) and "ready" in data and data["ready"] is True
    except (httpx.HTTPError, ValueError):
        return False


async def call_clear_user_global(
    client: httpx.AsyncClient,
    base_url: str,
    user_id: str,
    timeout: float = 60.0,
) -> Dict[str, Any]:
    """调用 ``DELETE /api/ai/memory/users/{user_id}/global/clear`` 清空 user_global 记忆。"""
    url = f"{base_url}/api/ai/memory/users/{user_id}/global/clear"
    try:
        response = await client.request("DELETE", url, headers=_auth_headers(), timeout=timeout)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        return {"status": 1, "msg": f"clear_user_global 异常: {e}", "data": None}


async def call_rebuild_hiergraph(
    client: httpx.AsyncClient,
    base_url: str,
    scope_key: str,
    timeout: float = 60.0,
) -> Dict[str, Any]:
    """调用 ``POST /api/ai/memory/hiergraph/rebuild`` 触发分层图重建。

    端点把 ``scope_key`` 当 **query 参数**读取（非 body），故必须用 ``params`` 传。
    """
    url = f"{base_url}/api/ai/memory/hiergraph/rebuild"
    try:
        response = await client.post(url, params={"scope_key": scope_key}, headers=_auth_headers(), timeout=timeout)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        return {"status": 1, "msg": f"rebuild_hiergraph 异常: {e}", "data": None}


# --- 响应解析 ---


def extract_text_from_response(response_data: Any) -> str:
    """从 HTTP 响应中提取 Agent 回复文本。

    - ``/api/chat_with_history`` 返回的 ``data`` 直接是字符串；
    - ``/api/send_msg`` 返回的 ``data`` 可能是 MessageSend 格式（含 content 列表）。
    """
    if response_data is None:
        return ""

    if isinstance(response_data, str):
        return response_data.strip()

    if isinstance(response_data, dict):
        content = response_data.get("content")
        if content and isinstance(content, list):
            texts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    data = item.get("data", "")
                    if data:
                        texts.append(str(data))
            return "\n".join(texts).strip()

        if "data" in response_data:
            return extract_text_from_response(response_data["data"])

    if isinstance(response_data, list):
        texts = []
        for item in response_data:
            text = extract_text_from_response(item)
            if text:
                texts.append(text)
        return "\n".join(texts).strip()

    return str(response_data).strip()
