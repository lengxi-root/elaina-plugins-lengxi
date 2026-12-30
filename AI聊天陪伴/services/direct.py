"""QQ 单聊的自动建议与流式投递。群聊和频道继续使用普通回复。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable

from . import safety
from .receipts import confirmed

_log = logging.getLogger(__name__)
REPLY_SCHEMA: dict = {
    "type": "object",
    "properties": {"reply": {"type": "string", "description": "按当前人格回复用户的完整正文。"}},
    "required": ["reply"],
    "additionalProperties": False,
}
SUGGEST_SCHEMA = {
    "type": "object",
    "properties": {
        **REPLY_SCHEMA["properties"],
        "suggestions": {
            "type": "array",
            "description": (
                "结合本轮答复，替用户拟 3 条可点击发送的下一句话。用用户的语言和口吻，"
                "从不同角度自然接话，每条含标点最多 20 个字符。不复述已回答的问题，"
                "不虚构经历，不含命令、链接、提及、隐私或危险建议。"
            ),
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 3,
        },
    },
    "required": ["reply", "suggestions"],
    "additionalProperties": False,
}


def _parse_prompts(items: object, question: str, blocked_words: list[str]) -> list[dict] | None:
    """只投递三条互不重复、可直接作为普通消息发送的短句。"""
    if not isinstance(items, list) or len(items) != 3:
        return None

    def key(value: str) -> str:
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())

    seen = {key(question)}
    prompts = []
    for item in items:
        if not isinstance(item, str):
            continue
        prompt = item.strip()
        if not 1 <= len(prompt) <= 20 or not prompt.isprintable():
            continue
        normalized = unicodedata.normalize("NFKC", prompt)
        if (
            re.search(r"^[!/#]|[@<>]|://|www\.|\[CQ:", normalized, re.I)
            or safety.redact_ips(normalized) != normalized
            or safety.find_blocked(prompt, blocked_words)
            or safety.find_blocked(normalized, blocked_words)
        ):
            continue
        identity = key(normalized)
        if identity and identity not in seen:
            seen.add(identity)
            prompts.append({"text": prompt})
            if len(prompts) == 3:
                return prompts
    return None


class DeliveryError(RuntimeError):
    """平台投递失败或已有部分输出，不再整条重发。"""


class PlainReply:
    """普通回复也在会话锁内发送。只有完整正文获得确认才允许写入历史。"""

    def __init__(self, send: Callable[[str], Awaitable[object]]):
        self._send = send
        self.started = False
        self.partial = False
        self.delivered = False
        self.suggest = False

    def _confirm(self, receipt: object) -> None:
        state = confirmed(receipt)
        if state is not True:
            raise DeliveryError("平台拒绝消息" if state is False else "平台未返回可验证的消息回执")
        self.delivered = True
        self.partial = False

    async def send(self, answer: str) -> None:
        self.started = True
        self._confirm(await self._send(answer))


class DirectReply(PlainReply):
    def __init__(self, event, config: dict, question: str):
        super().__init__(lambda text: event.reply(text))
        self.event = event
        self.config = config
        self.question = question
        self._prompts: list[dict] | None = None
        self._reviewed_prompts: list[dict] | None = None
        self._stream_sender = (
            getattr(event, "reply_stream", None)
            if config.get("direct_stream_enabled")
            else None
        )
        self.select_suggestions(config.get("direct_suggest_enabled", True))

    def select_suggestions(self, enabled: bool) -> None:
        """按实际模型能力决定是否需要 QQ 推荐字段，旧框架仍能发送普通正文流。"""
        self.suggest = enabled
        self.stream_send = self._stream_sender
        if self.suggest and self.stream_send:
            # 老框架不接受流式建议，改用兼容 QQ 原生载荷的普通单聊回复。
            params = inspect.signature(self.stream_send).parameters
            if "suggest_prompt" not in params and not any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                self.stream_send = None

    def set_suggestions(self, result: dict) -> None:
        """从中央模块已校验的对象中读取用户接话选项，另行检查 QQ 限制。"""
        if not self.suggest:
            return
        words = self.config.get("blocked_words", []) if self.config.get("moderation_enabled") else []
        self._prompts = _parse_prompts(result.get("suggestions"), self.question, words)
        if not self._prompts:
            _log.debug("私聊推荐未返回三条有效短句")

    async def review(self, answer: str, check: Callable[[str], Awaitable[dict]]) -> dict:
        """推荐和正文共用一次输出审核。合并审核拒绝时单独复核正文。"""
        self._reviewed_prompts = None
        try:
            async with asyncio.timeout(self.config.get("review_timeout_seconds", 8)):
                prompts = self._prompts
                if prompts:
                    draft = answer + "\n[可点击的用户接话选项]\n" + "\n".join(p["text"] for p in prompts)
                    result = await check(draft)
                    if not result.get("available"):
                        return result
                    if not result.get("flagged"):
                        self._reviewed_prompts = prompts
                        return result
                    # 已有明确拒绝时，只有正文复核明确通过才可发送。
                    rechecked = await check(answer)
                    if not rechecked.get("available") and not rechecked.get("flagged"):
                        return result
                    return rechecked
                return await check(answer)
        except TimeoutError:
            return {"available": False, "flagged": True, "categories": [], "error": "审核超时"}

    async def send(self, answer: str) -> None:
        """工具结果和需要全文审核的答复只在完成后投递。"""
        prompts = self._reviewed_prompts if self.config.get("moderation_enabled") else self._prompts
        options = {"suggest_prompt": prompts} if prompts else {}
        self.started = True
        if self.stream_send:
            self._confirm(await self.stream_send(answer, **options))
        else:
            self._confirm(await self.event.reply(answer, **options))

    async def stream(self, events: AsyncIterator[dict]) -> str:
        """只转发可见增量，最后交给历史和记忆的文字与 QQ 收到的正文一致。"""
        if self.stream_send is None:
            raise DeliveryError("此单聊没有可用的流式接口")
        pieces: list[str] = []
        interrupted = False
        complete = False

        async def chunks() -> AsyncIterator[str]:
            nonlocal interrupted, complete
            pending = ""
            try:
                async for item in events:
                    if item.get("type") in {"text_done", "done"}:
                        complete = True
                    if item.get("type") == "text_done" and self.suggest and pieces:
                        # 正文字段已闭合，让 QQ 先发完正文，回调再读取同一条流的结果。
                        return
                    if item.get("type") == "done" and isinstance(item.get("structured"), dict):
                        self.set_suggestions(item["structured"])
                    if item.get("type") != "delta":
                        continue
                    text = pending + str(item.get("text") or "")
                    if not pieces:
                        text = text.lstrip()
                    part = text.rstrip()
                    pending = text[len(part) :]
                    if part:
                        pieces.append(part)
                        self.started = True
                        self.partial = True
                        yield part
            except Exception as exc:
                if not self.started:
                    raise
                # 还有未闭合的 QQ 消息，结束当前流，不再切换模型或写入残缺历史。
                interrupted = True
                _log.warning("模型输出中断 (%s)", type(exc).__name__)
                yield "\n（回复中断了，请稍后再试。）"

        async def prompts(_answer: str) -> list[dict] | None:
            if interrupted or not pieces or not complete:
                return None
            try:
                async for item in events:
                    if item.get("type") == "done" and isinstance(item.get("structured"), dict):
                        self.set_suggestions(item["structured"])
            except Exception as exc:
                # 正文已完整，推荐中断不影响 QQ 结束消息或保存正文。
                _log.debug("私聊推荐输出中断 (%s)", type(exc).__name__)
                return None
            return self._prompts

        options = {"suggest_prompt": prompts} if self.suggest else {}
        result = await self.stream_send(chunks(), **options)
        if interrupted or (pieces and not complete):
            raise DeliveryError("流式回复中断")
        if pieces:
            self._confirm(result)
        return "".join(pieces)
