"""与中央 AI 服务的请求约定，集中处理路由、能力协商与流式兼容。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import direct, native

if TYPE_CHECKING:
    from .tool_runtime import TurnTools


def _routing(service, task_type: str) -> dict[str, str]:
    """将任务类型交给支持路由的中央服务，保留调用方指定的接口和模型。"""
    if getattr(service, "supports_model_routing", False) is True:
        return {"task_type": task_type}
    return {}


@dataclass(frozen=True, slots=True)
class ModelTarget:
    """每次调用解析一次中央服务和手动选择。空字符串沿用中央路由。"""

    service: Any
    provider_id: str
    model: str

    def options(self, task_type: str) -> dict:
        return {
            "provider_id": self.provider_id,
            "model": self.model,
            "prepare_context": False,
            **_routing(self.service, task_type),
        }

    async def text(
        self,
        task_type: str,
        consumer_plugin: str,
        system_prompt: str,
        content: str,
        *,
        temperature: float,
        max_tokens: int,
    ) -> str:
        """无工具、无额外上下文的单次请求，用于审核和后台任务。"""
        result = await self.service.complete(
            [{"role": "user", "content": content}],
            system_prompt=system_prompt,
            consumer_plugin=consumer_plugin,
            temperature=temperature,
            max_tokens=max_tokens,
            enable_runtime_tools=False,
            **self.options(task_type),
        )
        return str(result.get("text") or "")


async def send_chat(
    target: ModelTarget,
    config: dict,
    messages: list[dict],
    system_prompt: str,
    *,
    tools: TurnTools,
    has_images: bool,
    stream_reply: Callable[[AsyncIterator[dict]], Awaitable[str]] | None,
    suggestions: Callable[[dict], None] | None,
) -> str:
    """正文与推荐共享一次生成，流式读取与非流式返回各自只消费一次。"""
    service = target.service
    options = target.options("vision" if has_images else "chat")
    # 推荐要求仅随结构化参数发送，旧模块或不支持该格式的接口只生成正文。
    if getattr(service, "supports_structured_output", False) is not True:
        suggestions = None
    if suggestions is not None:
        options.update(
            response_schema=direct.SUGGEST_SCHEMA,
            response_text_field="reply",
            allow_text_fallback=True,
        )
    wait = (
        config.get("vision_model_timeout_seconds", 60)
        if has_images
        else config.get("chat_model_timeout_seconds", 30)
    )
    options.update(
        system_prompt=system_prompt,
        temperature=config.get("temperature"),
        max_tokens=config.get("max_tokens"),
    )
    tool_options = tools.options()
    # 工具流只将最终正文作为 delta 提供。旧版有工具时走完整请求，审核始终先拿到全文。
    tool_stream = getattr(service, "supports_tool_stream", False) is True
    if (
        stream_reply
        and not config.get("moderation_enabled")
        and (not tools.enabled or tool_stream)
        and callable(getattr(service, "stream_complete", None))
    ):
        if tool_stream:
            options.update(tool_options)
            # 关闭推荐时也区分工具前言和最终回复，正文字段一开始即可向 QQ 推送。
            if suggestions is None and tools.enabled and native.available(service):
                options.update(
                    response_schema=direct.REPLY_SCHEMA,
                    response_text_field="reply",
                    allow_text_fallback=True,
                )
        timed = tool_stream or getattr(service, "supports_stream_timeout", False) is True
        if timed:
            options.update(consumer_plugin="ai_companion", model_timeout=wait)
        async with (
            asyncio.timeout(None if timed else wait or None),
            aclosing(service.stream_complete(messages, **options)) as events,
        ):
            return await stream_reply(events)
    if wait and getattr(service, "supports_model_timeout", False) is True:
        options["model_timeout"] = wait
    result = await service.complete(
        messages, **options, **tool_options, consumer_plugin="ai_companion"
    )
    structured = result.get("structured")
    if suggestions is not None and isinstance(structured, dict):
        suggestions(structured)
    return str(result.get("text") or "")
