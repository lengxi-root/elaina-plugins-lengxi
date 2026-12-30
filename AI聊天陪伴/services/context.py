"""为每轮请求选择最近的消息，后台渐进更新旧对话摘要。"""

from __future__ import annotations

import asyncio
import logging
import weakref
from functools import partial

from ..storage import repository as store
from . import central

_epochs: weakref.WeakValueDictionary[str, asyncio.Event] = weakref.WeakValueDictionary()
_pending: dict[str, asyncio.Task] = {}
_waiting: dict[str, tuple[int, dict]] = {}
_log = logging.getLogger(__name__)


def tokens(text: str) -> int:
    """沿用中文按字、ASCII 按约四个字符估算的方式。"""
    ascii_count = len(text) if text.isascii() else sum(ch.isascii() for ch in text)
    return max(1, len(text) - ascii_count + (ascii_count + 3) // 4)


def _recent(rows: list[dict], budget: int) -> list[dict]:
    start = len(rows)
    for row in reversed(rows):
        budget -= 4 + tokens(row["content"])
        if budget < 0:
            break
        start -= 1
    if start and start < len(rows) and rows[start]["role"] == "assistant":
        start += 1
    return rows[start:]


def window(scope: str, text: str, config: dict) -> tuple[list[dict], str, int]:
    """只限制旧消息和摘要。本轮用户输入完整保留且只出现一次。"""
    limit = config.get("context_token_limit", 131072)
    reserve = min(limit // 2, max(2048, config.get("max_tokens", 8192) + 1024))
    budget = min(
        config.get("history_token_budget", 4096), max(0, limit - reserve - tokens(text))
    )
    summary, _, rows = store.context_rows(
        scope, config.get("context_expire_seconds", 86400), budget // 5 + 2
    )
    summary = summary[: min(1200, budget // 3)]
    remaining = budget - tokens(summary) if summary else budget
    recent = _recent(rows, remaining)
    before_id = 0
    if len(recent) < len(rows):
        # 留下半个窗口的近期消息，避免每增长一条消息就发一次摘要请求。
        keep = _recent(rows, remaining // 2)
        before_id = keep[0]["id"] if keep else rows[-1]["id"] + 1
    messages = [{"role": item["role"], "content": item["content"]} for item in recent]
    messages.append({"role": "user", "content": text})
    return messages, summary, before_id


async def _summarize(scope: str, before_id: int, config: dict) -> None:
    try:
        expiry = config.get("context_expire_seconds", 86400)
        # 批处理可能比历史有效期更长。旧批次失效后仅重新读取仍有效的记录。
        for _ in range(2):
            summary, through, rows = await asyncio.to_thread(
                store.context_rows, scope, expiry, 512, before_id=before_id,
            )
            budget = min(8192, config.get("context_token_limit", 131072) // 2)
            batch: list[dict] = []
            for row in rows:
                cost = 4 + tokens(row["content"])
                if cost > budget:
                    if not batch:
                        n = (budget - 16) // 2
                        content = row["content"]
                        batch.append({**row, "content": content[:n] + "…[省略]…" + content[-n:]})
                    break
                budget -= cost
                batch.append(row)
            if not batch:
                return
            updated = await central.compress_context(config, batch, summary)
            if not updated or await asyncio.to_thread(
                store.advance_summary, scope, through, batch[-1]["id"], updated,
                first_id=batch[0]["id"], expire_seconds=expiry,
            ):
                return
    except Exception as error:
        _log.warning("后台会话摘要未更新，保留原始消息：%s", str(error)[:200])


def _drain() -> None:
    for scope in list(_waiting):
        before_id, config = _waiting[scope]
        limit = 32 if config.get("native_batch_enabled") else 2
        if scope in _pending or len(_pending) >= limit:
            continue
        del _waiting[scope]
        task = asyncio.create_task(_summarize(scope, before_id, config))
        _pending[scope] = task
        task.add_done_callback(partial(_finished, scope))


def _finished(scope: str, task: asyncio.Task) -> None:
    if _pending.get(scope) is task:
        _pending.pop(scope)
        _drain()


def schedule(scope: str, before_id: int, config: dict) -> None:
    if before_id:
        # 同一用户只保留最新待处理范围，正在运行的任务结束后继续推进。
        _waiting[scope] = (before_id, config)
        _drain()


def pending_count() -> int:
    return len(_waiting) + len(_pending)


def invalidation(scope: str) -> asyncio.Event:
    """同一会话的排队和在途请求共享清空信号，避免每个流式分片都查询数据库。"""
    return _epochs.setdefault(scope, asyncio.Event())


def discard(scope: str = "") -> None:
    for key, signal in list(_epochs.items()):
        if not scope or key == scope:
            signal.set()
            _epochs.pop(key, None)
    for key in list(_waiting):
        if not scope or key == scope:
            del _waiting[key]
    for key, task in list(_pending.items()):
        if not scope or key == scope:
            task.cancel()


async def stop() -> None:
    tasks = list(_pending.values())
    discard()
    await asyncio.gather(*tasks, return_exceptions=True)
    _pending.clear()
