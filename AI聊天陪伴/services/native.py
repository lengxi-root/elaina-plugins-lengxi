"""陪伴插件按需使用中央检索、搜索和语音。只处理已启用的能力。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
import weakref
from array import array
from collections import OrderedDict
from collections.abc import Sequence

from ..storage import repository as store
from . import safety
from .receipts import confirmed

_log = logging.getLogger(__name__)
CONSUMER = "ai_companion"
_VECTOR_TTL = 1800
_VECTOR_LIMIT = 512
_vectors: OrderedDict[tuple[str, bytes], tuple[float, array]] = OrderedDict()
_vector_route: tuple | None = None


def clear_vectors() -> None:
    global _vector_route
    _vectors.clear()
    _vector_route = None


def _embedding_route(service) -> tuple | None:
    """只比较向量模型和接口。默认接口跟随中央当前选择，不保留密钥或端点原文。"""
    try:
        operations = service.config(public=True, section="operations")
        settings = operations["native"]["embeddings"]
        provider_id = (
            settings.get("provider_id")
            or service.config(public=True, section="test")["active_provider"]
        )
        provider = next(item for item in operations["providers"] if item["id"] == provider_id)
        endpoint = hashlib.sha256(str(provider["base_url"]).encode()).digest()
        return (
            weakref.ref(service),
            provider_id,
            endpoint,
            provider.get("api_type"),
            settings.get("path"),
            settings.get("model"),
        )
    except (AttributeError, TypeError, KeyError, StopIteration):
        return None


async def _scores(service, scope: str, query: str, texts: list[str]) -> list[tuple[float, str]]:
    global _vector_route
    route = _embedding_route(service)
    if route != _vector_route:
        clear_vectors()
        _vector_route = route
    # 本地数据库决定本次可用记录。缓存只保存内容摘要及向量，问题每轮独立计算。
    keys = {(scope, hashlib.sha256(text.encode()).digest()): text for text in texts}
    now = time.monotonic()
    for key, (created, _) in list(_vectors.items()):
        if now - created >= _VECTOR_TTL or (key[0] == scope and key not in keys):
            del _vectors[key]
    if not keys:
        return []
    candidates = {}
    for key in keys:
        if key in _vectors:
            candidates[key] = _vectors[key][1]
            _vectors.move_to_end(key)
    missing = [key for key in keys if key not in candidates]
    inputs = [query, *(keys[key] for key in missing)]
    vectors = (await service.embeddings(inputs, consumer_plugin=CONSUMER))["embeddings"]
    candidates.update(zip(missing, vectors[1:], strict=True))
    scores = [(_cosine(vectors[0], candidates[key]), text) for key, text in keys.items()]
    if route is not None and route == _vector_route:
        for key in missing:
            if len(candidates[key]) <= 8192:
                _vectors[key] = (now, array("f", candidates[key]))
        while len(_vectors) > _VECTOR_LIMIT:
            _vectors.popitem(last=False)
    return scores


def available(service) -> bool:
    return getattr(service, "supports_native_ai", False) is True


def use_memory(config: dict) -> bool:
    return bool(config.get("memory_enabled") and config.get("native_memory_enabled"))


def use_knowledge(config: dict) -> bool:
    return bool(config.get("native_rag_enabled") and config.get("native_rag_collection"))


def _cosine(query: Sequence[float], document: Sequence[float]) -> float:
    denominator = math.hypot(*query) * math.hypot(*document)
    if not denominator or not math.isfinite(denominator):
        return 0
    return math.fsum(a * b for a, b in zip(query, document, strict=True)) / denominator


async def _memories(service, config: dict, scope: str, query: str, limit: int) -> str:
    # 按机器人和用户隔离。每次重读本地事实，不在中央知识库中保存个人记忆。
    rows = await asyncio.to_thread(store.memories, [scope], 100)
    texts = list(dict.fromkeys(row["content"][:600] for row in reversed(rows)))
    scores = await _scores(service, scope, query, texts)
    if not scores:
        return ""
    limit = min(limit, config.get("memory_items_limit", 30))
    scores.sort(key=lambda pair: pair[0], reverse=True)
    choices = [text for score, text in scores[: limit * 3] if score > 0]
    if choices and config.get("native_rerank_enabled"):
        try:
            ranked = await service.rerank(query, choices, top_n=limit, consumer_plugin=CONSUMER)
            indices = [item["index"] for item in ranked["results"]]
            choices = [
                choices[i] for i in indices if isinstance(i, int) and 0 <= i < len(choices)
            ] or choices
        except Exception as exc:
            _log.debug("记忆重排不可用，沿用向量顺序 (%s)", type(exc).__name__)
    return "\n".join("- " + text for text in choices[:limit])[:1600]


async def _knowledge(service, config: dict, query: str, limit: int) -> str:
    result = await service.rag_query(
        config["native_rag_collection"],
        query,
        owner=config.get("native_rag_owner") or "admin",
        consumer_plugin=CONSUMER,
        top_k=limit,
        rerank=bool(config.get("native_rerank_enabled")),
    )
    return "\n\n".join(
        str(row.get("text") or "").strip()[:1200] for row in result["results"][:limit]
    )[:3600]


async def retrieve(service, config: dict, scope: str, text: str, local: str) -> tuple[str, str]:
    """短时并发检索。每项可以独立降级，原有本地记忆始终保留。"""
    if not available(service) or not text.strip():
        return local, ""
    query = text.strip()[:1200]
    limit = config.get("native_top_k", 4)

    async def bounded(request):
        try:
            async with asyncio.timeout(6):
                return await request
        except Exception as exc:
            _log.debug("中央检索不可用 (%s)", type(exc).__name__)
            return ""

    semantic, knowledge = await asyncio.gather(
        bounded(_memories(service, config, scope, query, limit))
        if use_memory(config)
        else asyncio.sleep(0, ""),
        bounded(_knowledge(service, config, query, limit))
        if use_knowledge(config)
        else asyncio.sleep(0, ""),
    )
    if semantic:
        local = "\n".join(dict.fromkeys((semantic + "\n" + local).splitlines()))[:1600]
    return local, safety.redact_ips(knowledge)


async def search(service, query: str) -> dict:
    query = str(query or "").strip()[:200]
    if not query:
        return {"ok": False, "error": "搜索关键词不能为空"}
    try:
        async with asyncio.timeout(25):
            result = await service.web_search(query, consumer_plugin=CONSUMER)
        text = safety.redact_ips(str(result.get("text") or "").strip()[:5000])
        if text:
            return {"ok": True, "results": text}
    except Exception as exc:
        _log.debug("中央联网搜索不可用 (%s)", type(exc).__name__)
    return {"ok": False, "error": "本次搜索未获得结果，不能虚构搜索内容。"}


async def voice(service, arguments: dict, context: dict, config: dict) -> dict:
    """只有合成成功后才尝试一次 QQ 发送，不把正文转交给其他语音服务。"""
    send = getattr(context.get("event"), "reply_voice", None)
    text = str(arguments.get("text") or "").strip()[: config.get("tts_max_chars", 150)]
    failed = {"ok": False, "sent": False, "error": "语音不可用，请直接用文字回复。"}
    if not text or not callable(send) or not available(service):
        return failed
    if config.get("moderation_enabled") and safety.find_blocked(
        text, config.get("blocked_words", [])
    ):
        return failed
    try:
        settings = {"voice": config["native_tts_voice"]} if config.get("native_tts_voice") else {}
        result = await service.synthesize(text, consumer_plugin=CONSUMER, **settings)
        audio = result.get("audio")
        if isinstance(audio, bytes) and audio:
            sent = await send(
                audio, file_name="tts.wav" if result.get("format") == "wav" else "tts.mp3"
            )
            if confirmed(sent) is True:
                return {"ok": True, "sent": True}
    except Exception as exc:
        _log.warning("中央语音未发送 (%s)", type(exc).__name__)
    return failed
