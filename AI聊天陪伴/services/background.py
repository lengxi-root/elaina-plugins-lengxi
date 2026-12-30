"""合并相近的后台摘要与反思请求。每项独立对话，按随机 ID 分发结果。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid

from . import native

_log = logging.getLogger(__name__)
_groups: dict[tuple, list] = {}
_jobs: set[asyncio.Task] = set()


async def submit(
    service,
    config: dict,
    provider: str,
    model: str,
    prompt: str,
    content: str,
    temperature: float,
    max_tokens: int,
) -> str | None:
    """返回成功内容。空串允许普通补算，None 表示已取消或结果不明，禁止重放。"""
    if not config.get("native_batch_enabled") or not native.available(service):
        return ""
    # 原有 provider、model 只属于实时任务。批处理默认由中央 native.batch 选模。
    key = (id(service), config.get("native_batch_provider_id", ""), config.get("native_batch_model", ""))
    if key not in _groups:
        _groups[key] = []
        job = asyncio.create_task(_dispatch(service, key))
        _jobs.add(job)
        job.add_done_callback(_jobs.discard)
    result: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
    _groups[key].append(
        (
            {
                "custom_id": uuid.uuid4().hex,
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": content},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            },
            result,
        )
    )
    return await result


_TERMINAL = {"completed", "expired", "failed", "cancelled", "canceled"}


async def _read_batch(fetch, batch_id: str, options: dict) -> dict:
    """状态和结果均为只读。短暂网络波动时只重试读取，不重新提交或立即取消。"""
    for attempt in range(3):
        try:
            result: dict = await fetch(batch_id, **options)
            return result
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(0.25 * (attempt + 1))
    raise RuntimeError("批处理结果不可用")


async def _dispatch(service, key: tuple) -> None:
    pending = _groups[key]
    answers = {}
    batch_id = ""
    terminal = False
    fallback: str | None = ""
    options = {"provider_id": key[1], "model": key[2], "consumer_plugin": "ai_companion_background"}
    try:
        await asyncio.sleep(0.4)
        _groups.pop(key, None)
        requests = [row for row, future in pending if not future.cancelled()]
        if not requests:
            return
        async with asyncio.timeout(86400):
            status = await service.batch_submit(requests, **options)
            batch_id = status["id"]
            # 有上游任务号后，先对账再决定是否允许补算。
            fallback = None
            options["provider_id"] = status.get("provider_id") or key[1]
            options["model"] = status.get("model") or key[2]
            while status["status"] not in _TERMINAL:
                await asyncio.sleep(30)
                status = await _read_batch(service.batch_status, batch_id, options)
            terminal = True
            results = await _read_batch(service.batch_results, batch_id, options)
            cancelled = status["status"] in {"cancelled", "canceled"}
            for row in results["results"]:
                text = str(row.get("text") or "").strip()
                if text and not row.get("error"):
                    answers[row["custom_id"]] = text
                elif not cancelled and row.get("error"):
                    answers[row["custom_id"]] = ""
            if not cancelled:
                # 超期的缺失项未完成。校验失败可按输入行定位，任务级错误不重放。
                errors = results.get("errors") or status.get("errors") or []
                if isinstance(errors, dict):
                    errors = errors.get("data") or [errors]
                if status["status"] == "expired" or (status["status"] == "completed" and not errors):
                    fallback = ""
                for error in errors:
                    line = error.get("line")
                    if isinstance(line, int) and 1 <= line <= len(requests):
                        answers.setdefault(requests[line - 1]["custom_id"], "")
    except asyncio.CancelledError:
        fallback = None
        raise
    except Exception as exc:
        action = "已提交，跳过自动重放" if batch_id else "提交失败，改用普通辅助调用"
        _log.warning("后台批处理%s (%s)", action, type(exc).__name__)
    finally:
        if _groups.get(key) is pending:
            _groups.pop(key, None)
        if batch_id and not terminal:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(5):
                    status = await service.batch_cancel(batch_id, **options)
                    if status.get("status") in _TERMINAL:
                        await _read_batch(service.batch_results, batch_id, options)
        for row, future in pending:
            if not future.done():
                future.set_result(answers.get(row["custom_id"], fallback))


async def stop() -> None:
    jobs = list(_jobs)
    for job in jobs:
        job.cancel()
    await asyncio.gather(*jobs, return_exceptions=True)
    # 任务可能在第一次运行前已被取消，尚未进入 _dispatch 的 finally。
    for pending in _groups.values():
        for _, future in pending:
            if not future.done():
                future.set_result(None)
    _groups.clear()
    _jobs.clear()
