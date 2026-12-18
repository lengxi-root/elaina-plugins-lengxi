"""QQ 单聊的自动建议与流式投递。群聊和频道继续使用普通回复。"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import AsyncIterator

from . import safety

_log = logging.getLogger(__name__)


def suggestions(question: str, answer: str, *, image: bool, quote: bool) -> list[str]:
    """只从本地短句中选取，不把用户原话、指令或外部文本变成可点击消息。"""
    topic = question + "\n" + answer
    if image:
        choices = ["你是怎么看出来的？", "说说你最在意的细节"]
    elif quote:
        choices = ["这句话是什么语气？", "我怎么回复比较好？"]
    elif re.search(r"晚安|睡觉|好梦|明天见", topic):
        choices = ["再陪我聊一会儿吧", "讲个睡前小故事吧"]
    elif re.search(r"安慰|烦恼|压力|心情|委屈|难过|孤独|好累|抱抱|不开心", topic):
        choices = ["听我再说一会儿吧", "陪我想想办法吧"]
    elif re.search(r"写一|帮我写|写个|文案|润色|改写|取名|起名|标题|措辞", question):
        choices = ["换个风格试试吧", "能再简短一点吗？"]
    elif re.search(r"故事|接着说|继续讲|后来呢", question):
        choices = ["后来发生了什么？", "换个结局试试吧"]
    elif re.search(r"生日|家乡|故乡|旅行|魔女|旅途|旅程|冒险", topic):
        choices = ["讲讲你的旅行吧", "你最想去哪里？"]
    elif re.search(r"建议|计划|办法|步骤|安排|怎么做|怎么办", topic):
        choices = ["我可以从哪一步开始？", "还有别的办法吗？"]
    elif re.search(r"为什么|怎么|什么|如何|解释|原因|区别|意思", question):
        choices = ["能举个例子吗？", "再详细讲讲吧"]
    else:
        choices = ["再聊聊这个吧", "你今天过得怎么样？"]
    return [choice for choice in choices if choice != question.strip()]


class DeliveryError(RuntimeError):
    """平台投递失败或已有部分输出，不再整条重发。"""


class DirectReply:
    def __init__(self, event, config: dict, question: str):
        self.event = event
        self.config = config
        self.question = question
        self.started = False
        self.has_images = False
        self.has_quote = False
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

    def _prompts(self, answer: str) -> list[dict] | None:
        if not self.suggest:
            return None
        words = (
            self.config.get("blocked_words", [])
            if self.config.get("moderation_enabled")
            else []
        )
        return [
            {"text": prompt}
            for prompt in suggestions(
                self.question, answer, image=self.has_images, quote=self.has_quote
            )
            if not safety.find_blocked(prompt, words)
        ] or None

    async def send(self, answer: str) -> None:
        """本地资料、工具结果和需要全文审核的答复只在完成后投递。"""
        prompts = self._prompts(answer)
        options = {"suggest_prompt": prompts} if prompts else {}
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
            return None if interrupted else self._prompts(answer)

        options = {"suggest_prompt": prompts} if self.suggest else {}
        await self.stream_send(chunks(), **options)
        if interrupted:
            raise DeliveryError("流式回复中断")
        return "".join(pieces)
