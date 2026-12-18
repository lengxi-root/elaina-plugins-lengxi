"""QQ 单聊的自动建议与流式投递。群聊和频道继续使用普通回复。"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable

from . import central, safety

_log = logging.getLogger(__name__)
_SUGGEST_TIMEOUT = 4.0


def _parse_prompts(raw: str, question: str, blocked_words: list[str]) -> list[dict] | None:
    """只投递三条互不重复、可直接作为普通消息发送的短句。"""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        # 部分模型会忽略 JSON 格式要求，改用三行编号列表。
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) != 3:
            return None
        items = []
        for index, line in enumerate(lines, 1):
            match = re.fullmatch(rf"{index}[.、)）．]\s*(.+)", line)
            if not match:
                return None
            items.append(match[1])
    if isinstance(items, dict):
        items = items.get("suggestions")
    if not isinstance(items, list):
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


class DirectReply:
    def __init__(self, event, config: dict, question: str):
        self.event = event
        self.config = config
        self.question = question
        self.started = False
        self.messages: list[dict] = [{"role": "user", "content": question}]
        self._reviewed_prompts: list[dict] | None = None
        self.stream_send = (
            getattr(event, "reply_stream", None)
            if config.get("direct_stream_enabled")
            else None
        )
        self.suggest = config.get("direct_suggest_enabled", True)
        if self.suggest and self.stream_send:
            # 老框架不接受流式建议，改用兼容 QQ 原生载荷的普通单聊回复。
            params = inspect.signature(self.stream_send).parameters
            if "suggest_prompt" not in params and not any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                self.stream_send = None

    async def _prompts(self, answer: str) -> list[dict] | None:
        if not self.suggest or not answer.strip():
            return None
        try:
            async with asyncio.timeout(_SUGGEST_TIMEOUT):
                raw = await central.generate_suggestions(self.config, self.messages, answer)
            words = (
                self.config.get("blocked_words", [])
                if self.config.get("moderation_enabled")
                else []
            )
            prompts = _parse_prompts(raw, self.question, words)
            if not prompts:
                _log.debug("私聊推荐未返回三条有效短句")
            return prompts
        except Exception as exc:
            _log.warning("跳过本轮私聊推荐 (%s)", type(exc).__name__)
            return None

    async def review(self, answer: str, check: Callable[[str], Awaitable[dict]]) -> dict:
        """推荐和正文共用一次输出审核。合并审核拒绝时单独复核正文。"""
        prompts = await self._prompts(answer)
        if prompts:
            draft = answer + "\n[可点击的用户接话选项]\n" + "\n".join(p["text"] for p in prompts)
            result = await check(draft)
            if not result.get("flagged"):
                if result.get("available"):
                    self._reviewed_prompts = prompts
                return result
        return await check(answer)

    async def send(self, answer: str) -> None:
        """本地资料、工具结果和需要全文审核的答复只在完成后投递。"""
        options: dict = {}
        if self.config.get("moderation_enabled"):
            if self._reviewed_prompts:
                options["suggest_prompt"] = self._reviewed_prompts
        elif self.suggest:
            if self.stream_send:
                options["suggest_prompt"] = self._prompts
            elif prompts := await self._prompts(answer):
                options["suggest_prompt"] = prompts
        self.started = True
        if self.stream_send:
            await self.stream_send(answer, **options)
        else:
            await self.event.reply(answer, **options)

    async def stream(self, events: AsyncIterator[dict]) -> str:
        """只转发可见增量，最后交给历史和记忆的文字与 QQ 收到的正文一致。"""
        if self.stream_send is None:
            raise DeliveryError("此单聊没有可用的流式接口")
        pieces: list[str] = []
        interrupted = False

        async def chunks() -> AsyncIterator[str]:
            nonlocal interrupted
            pending = ""
            try:
                async for item in events:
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
                        yield part
            except Exception as exc:
                if not self.started:
                    raise
                # 还有未闭合的 QQ 消息，结束当前流，不再切换模型或写入残缺历史。
                interrupted = True
                _log.warning("模型输出中断 (%s)", type(exc).__name__)
                yield "\n（回复中断了，请稍后再试。）"

        async def prompts(answer: str):
            return None if interrupted else await self._prompts(answer)

        options = {"suggest_prompt": prompts} if self.suggest else {}
        await self.stream_send(chunks(), **options)
        if interrupted:
            raise DeliveryError("流式回复中断")
        return "".join(pieces)
