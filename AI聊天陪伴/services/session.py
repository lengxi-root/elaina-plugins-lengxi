"""会话和个人资料的作用域、锁、人格缓存与本地读取。"""

from __future__ import annotations

import asyncio
import weakref

from core.base.cache import ExpiringCache

from ..storage import repository as store
from . import affinity, config, learning

_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_personality_cache = ExpiringCache(4096, adaptive=True)


def lock_for(scope: str) -> asyncio.Lock:
    return _locks.setdefault(scope, asyncio.Lock())


def clear_runtime_state() -> None:
    _locks.clear()
    _personality_cache.clear()


def group_trigger_scope(event) -> str:
    appid = str(getattr(event, "appid", "") or "default")
    return f"group-trigger:{appid}:{event.group_id}"


def user_memory_scope(event) -> str:
    appid = str(getattr(event, "appid", "") or "default")
    return f"user:{appid}:{event.user_id}"


def user_context_scope(event) -> str:
    """为同一用户的私聊与群聊返回共用的私有上下文。"""
    appid = str(getattr(event, "appid", "") or "default")
    return f"userchat:{appid}:{event.user_id}"


async def personality_for(event, current: dict) -> dict | None:
    scope = user_context_scope(event)
    personality_id = _personality_cache.get(scope)
    if personality_id is None:
        loaded = await asyncio.to_thread(store.get_personality, scope)
        # 查库期间用户可能已经切换人格。
        personality_id = _personality_cache.get(scope)
        if personality_id is None:
            personality_id = loaded
            _personality_cache.put(scope, personality_id, 600)
    return config.active_personality(current, personality_id) or config.active_personality(current)


def personal_context(event, current: dict, personality: dict, text: str) -> tuple:
    """一次线程调度读取个人资料，语音偏好与好感度复用同一状态。"""
    memory_scope = user_memory_scope(event)
    group = learning.group_data_scope(event) if getattr(event, "is_group", False) else ""
    revision = store.learning_revision(memory_scope) if current.get("reflection_enabled") else 0
    state = {}
    blocks = []
    if current.get("affinity_enabled") or (current.get("tts_enabled") and not group):
        state = store.get_user_state(memory_scope)
    if current.get("affinity_enabled"):
        blocks.append(affinity.injection_text(state, store.get_portrait(memory_scope)))
    blocks.extend(
        learning.injection_blocks(
            current, str(personality.get("_id") or ""), group, memory_scope, text=text
        )
    )
    memories = []
    if current.get("memory_enabled"):
        rows = store.memories([memory_scope], current.get("memory_items_limit", 30))
        # 数据库按手动优先、时间倒序选取后反转。先保留完整的高优先级条目。
        remaining = 1600
        for row in reversed(rows):
            line = "- " + row["content"]
            if len(line) <= remaining:
                memories.append(line)
                remaining -= len(line) + 1
    return (
        revision,
        state,
        "\n".join(reversed(memories)),
        "\n".join(filter(None, blocks)),
    )
