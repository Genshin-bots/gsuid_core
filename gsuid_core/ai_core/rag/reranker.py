"""Reranker模块 - 支持本地 fastembed 与远程兼容 API 重排序"""

import os
import sys
import math
import asyncio
import threading
from typing import List, Mapping, Optional, Protocol

import httpx2

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.gate import require_ai_enabled
from gsuid_core.ai_core.rag.qmodels import ScoredPoint
from gsuid_core.ai_core.configs.ai_config import rerank_model_config

from .base import RERANK_MODELS_CACHE, is_enable_ai, is_enable_rerank


def _sigmoid(x: float) -> float:
    """数值稳定 sigmoid，将本地 cross-encoder 原始 logits 归一到 [0, 1] 与远程 Reranker 对齐。"""
    if x >= 0.0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


class RerankerProvider(Protocol):
    """Reranker 提供方统一接口。"""

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        """返回与 documents 顺序一致的 [0, 1] 相关性分数。"""
        ...


_LOCAL_RERANK_MAX_CHARS = 360


def _local_cpu_threads() -> int:
    """读取容器/进程亲和核数，避免容器内按宿主机总核数超配 ONNX 线程。"""
    if sys.platform == "linux":
        avail = len(os.sched_getaffinity(0))
    else:
        avail = os.cpu_count() or 4
    return max(1, min(8, avail))


class LocalRerankerProvider:
    """本地 fastembed Reranker 提供方。"""

    def __init__(self, model_name: str):
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        threads = _local_cpu_threads()
        self.model_name = (model_name or "").strip()
        logger.info(t("log.rag.reranker_local_name", model_name=model_name))
        self._lock = threading.Lock()
        self._model = TextCrossEncoder(
            model_name=model_name,
            cache_dir=str(RERANK_MODELS_CACHE),
            threads=threads,
            local_files_only=True,
        )
        logger.info(t("log.rag.reranker_local"))

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        require_ai_enabled("rerank")
        # 序列化本地 ONNX 跨编码器推理并控长，防止并发抢核导致 60s 超时熔断。
        trimmed = [doc[:_LOCAL_RERANK_MAX_CHARS] for doc in documents]
        with self._lock:
            return [_sigmoid(float(score)) for score in self._model.rerank(query, trimmed)]


class RemoteRerankerProvider:
    """OpenAI/Cohere/Jina/SiliconFlow 等兼容 rerank API 的远程提供方。"""

    def __init__(self, base_url: str, api_key: str, model_name: str):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model_name = model_name
        logger.info(t("log.rag.reranker_remote_configured_name", model_name=model_name, p0=self._base_url))

    def _build_url(self) -> str:
        """构造 rerank endpoint，兼容用户填写 base URL 或完整 /rerank endpoint。"""
        if self._base_url.endswith("/rerank"):
            return self._base_url
        return f"{self._base_url}/rerank"

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        require_ai_enabled("rerank")
        if not documents:
            return []

        url = self._build_url()
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._model_name,
            "query": query,
            "documents": documents,
            "top_n": len(documents),
            "return_documents": False,
        }

        response = httpx2.post(url, json=payload, headers=headers, timeout=60.0)
        response.raise_for_status()
        data = response.json()

        return self._parse_scores(data, len(documents))

    @staticmethod
    def _parse_scores(data: Mapping[str, object], document_count: int) -> list[float]:
        """解析常见 rerank API 响应，返回与输入文档顺序一致的分数。"""
        scores = [0.0] * document_count
        raw_results = (
            data["results"] if ("results" in data and data["results"]) else (data["data"] if "data" in data else [])
        )
        if not isinstance(raw_results, list):
            raise ValueError(t("远程 Rerank API 响应中缺少 results/data 列表"))

        for fallback_index, item in enumerate(raw_results):
            if not isinstance(item, dict):
                continue
            raw_index = (
                item["index"]
                if "index" in item
                else (item["document_index"] if "document_index" in item else fallback_index)
            )
            raw_score = (
                item["relevance_score"]
                if "relevance_score" in item
                else (item["score"] if "score" in item else (item["rank_score"] if "rank_score" in item else 0.0))
            )
            if (
                isinstance(raw_index, bool)
                or isinstance(raw_score, bool)
                or not isinstance(raw_index, (int, float, str))
                or not isinstance(raw_score, (int, float, str))
            ):
                continue
            try:
                index = int(raw_index)
                score = float(raw_score)
            except ValueError:
                continue
            if 0 <= index < document_count:
                scores[index] = score

        return scores


# 已知本地 cross-encoder 模型的 (logit_shift, temperature) 温标校准表；
# bge-reranker-base 的最小映射值约 0.149，设 min_edge_rerank_score 需 >0.15 才过滤非负分。
_LOCAL_RERANK_CALIBRATION: dict[str, tuple[float, float]] = {
    "baai/bge-reranker-base": (6.5, 4.2),
    "bge-reranker-base": (6.5, 4.2),
}


def calibrate_rerank_score(
    score: float,
    *,
    reranker: Optional[RerankerProvider] = None,
    model_name: str = "",
) -> float:
    """按本地模型表做温标校准；未知本地模型、远程 API 或未加载时保持原值。"""
    clamped = max(0.0, min(1.0, float(score)))
    name = model_name.strip().lower()
    if not name:
        active = reranker if reranker is not None else _reranker
        if not isinstance(active, LocalRerankerProvider):
            return clamped
        name = active.model_name.strip().lower()
    params = _LOCAL_RERANK_CALIBRATION[name] if name in _LOCAL_RERANK_CALIBRATION else None
    if params is None:
        return clamped
    shift, temp = params
    p = max(1e-6, min(1.0 - 1e-6, clamped))
    logit = math.log(p / (1.0 - p))
    return _sigmoid((logit + shift) / temp)


# Reranker实例（延迟加载）
_reranker: Optional[RerankerProvider] = None


def get_reranker() -> Optional[RerankerProvider]:
    """获取Reranker实例（懒加载）。"""
    global _reranker

    if not is_enable_ai():
        return None

    if not is_enable_rerank():
        logger.info(t("log.rag.reranker_rerank_feature_enabled_skip"))
        return None

    if _reranker is None:
        try:
            from gsuid_core.ai_core.configs.ai_config import ai_config

            provider = ai_config.get_config("rerank_provider").data
            model_name = rerank_model_config.get_config("rerank_model_name").data
            if provider == "local":
                _reranker = LocalRerankerProvider(model_name)
            elif provider == "openai":
                base_url = rerank_model_config.get_config("base_url").data
                api_key_list = rerank_model_config.get_config("api_key").data
                if not api_key_list:
                    raise ValueError(t("Rerank API 密钥不能为空，请在配置中至少设置一个 api_key"))
                api_key = api_key_list[0]
                _reranker = RemoteRerankerProvider(base_url, api_key, model_name)
            else:
                raise ValueError(t("不支持的 Reranker 提供方: {provider}", provider=provider))
        except Exception as e:
            logger.exception(t("log.rag.reranker_fail_load_failed", e=e))
            _reranker = None

    return _reranker


def reset_reranker() -> None:
    """重置 Reranker 单例（用于配置热重载）。"""
    global _reranker
    _reranker = None


async def rerank_results(
    query: str,
    results: List[ScoredPoint],
    top_k: int = 5,
) -> List[ScoredPoint]:
    """对RAG查询结果进行重排序。"""
    if not results:
        return []

    reranker = get_reranker()
    if reranker is None:
        logger.debug(t("log.rag.reranker_feature_enabled_skipping_skip"))
        return results[:top_k]

    try:
        is_local = isinstance(reranker, LocalRerankerProvider)
        candidates = results[: max(16, top_k * 2)] if is_local else results
        documents: List[str] = []
        valid_results: List[ScoredPoint] = []

        for r in candidates:
            if r.payload is None:
                continue
            title = r.payload["title"] if "title" in r.payload else ""
            content = r.payload["content"] if "content" in r.payload else ""
            if not isinstance(title, str):
                title = ""
            if not isinstance(content, str):
                content = ""
            doc = f"{title}\n{content}" if title else content
            if doc.strip():
                documents.append(doc)
                valid_results.append(r)

        if not documents:
            logger.debug(t("log.rag.reranker_valid_document_content_skip"))
            return results[:top_k]

        logger.info(t("log.rag.reranker_reranking_results", p0=len(documents)))

        scores = await asyncio.to_thread(reranker.rerank, query, documents)
        if len(scores) != len(valid_results):
            logger.warning(t("log.rag.reranker_score_match_document_skip"))
            return results[:top_k]

        scored_results = list(zip(scores, valid_results))
        scored_results.sort(key=lambda x: x[0], reverse=True)
        reranked_results = [r for _, r in scored_results[:top_k]]

        logger.info(t("log.rag.reranker_reranking_top_results", p0=len(reranked_results)))
        logger.debug(t("log.rag.reranker_results_reranking", p0=[r for r in reranked_results]))

        return reranked_results

    except Exception as e:
        logger.exception(t("log.rag.reranker_reranking_original_results", e=e))
        return results[:top_k]
