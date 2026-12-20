"""AI 聊天陪伴：多人格、中央 LLM、按用户隔离的上下文与 Web 面板。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import re
import time
import weakref
from collections import deque

from core.base.cache import ExpiringCache
from core.base.logger import PLUGIN, get_logger
from core.plugin.decorators import handler, on_load, on_unload
from core.plugin.web_pages import register_page, unregister_page

from .services import affinity, central, config, context, direct, learning, proactive, quotes, safety, vision
from .storage import repository as store
from .web import routes as webpanel

__plugin_meta__ = {
    "name": "AI 聊天陪伴",
    "author": "ElainaBot",
    "description": "支持多人格、人物集、中央 LLM、情境化语音、风格学习、好感度与主动消息的 Web 面板",
    "version": "2.7.3",
    "github": "https://github.com/lengxi-plugins/elaina",
    "license": "MIT",
}

log = get_logger(PLUGIN, "AI聊天陪伴")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PAGE_KEY = "ai-companion"
MESSAGE_EVENTS = [
    "GROUP_AT_MESSAGE_CREATE",
    "GROUP_MESSAGE_CREATE",
    "C2C_MESSAGE_CREATE",
    "DIRECT_MESSAGE_CREATE",
]
_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_last_group_reply: dict[str, float] = {}
_group_reply_times: dict[str, deque[float]] = {}
_personality_cache = ExpiringCache(4096, adaptive=True)
_capability_task: asyncio.Task | None = None
_ICON = (
    '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M21 15a4 4 0 0 1-4 4H8l-5 3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4z"/>'
    '<path d="M8 9h.01M12 9h.01M16 9h.01"/></svg>'
)


def _event_text(event) -> str:
    """返回不带平台图片标记的可读文本；纯图片消息使用明确的占位语句。"""
    text = str(getattr(event, "content", "") or "").strip()
    image_urls = quotes.current_images(event)
    for url in image_urls:
        text = text.replace(f"<{url}>", "")
        text = text.replace(f"<{url.replace('&', '&amp;')}>", "")
    text = text.strip()
    if not text and quotes.has_quote(event):
        return "请看看我引用的这条消息。"
    return text or ("请看看这张图片。" if image_urls else "")


def _turn_messages(
    history: list[dict], text: str, quote: quotes.Quote | None,
    images: list[str], quoted_count: int,
) -> list[dict]:
    """只替换本轮 user 消息。引用与图片不写回历史或用户资料。"""
    if not quote and not images:
        return history
    if quote:
        source = quote.text or ("[图片]" if quoted_count else "[原消息不可用]")
        if quote.missing_image:
            source += "（引用的图片不可用）"
        if images:
            source += f"（前 {quoted_count} 张来自引用，另有 {len(images) - quoted_count} 张随提问发送）"
        text = f"【引用原文】\n{source}\n【本次提问】\n{text}"
    latest: dict = {"role": "user", "content": text}
    if images:
        latest["content"] = [
            {"type": "text", "text": text},
            *({"type": "image_url", "image_url": {"url": url}} for url in images),
        ]
    return [*history[:-1], latest]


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


def _addressed_text(event, text: str) -> str:
    """在活跃群聊中标识回复对象，同时不影响私聊消息。"""
    content = str(text or "").strip()
    if not getattr(event, "is_group", False):
        return content
    mention = f"<@{event.user_id}>"
    return content if content.startswith(mention) else f"{mention} {content}"


async def _reply_to_user(event, text: str, current: dict | None = None) -> None:
    buttons = None
    if getattr(event, "is_group", False):
        buttons = (current or config.load()).get("persistent_buttons") or None
    await event.reply(_addressed_text(event, text), buttons=buttons)


async def _personality_for(event, current: dict) -> dict | None:
    scope = user_context_scope(event)
    personality_id = _personality_cache.get(scope)
    if personality_id is None:
        loaded = await asyncio.to_thread(store.get_personality, scope)
        # 查库期间用户可能已经切换人格。
        personality_id = _personality_cache.get(scope)
        if personality_id is None:
            personality_id = loaded
            _personality_cache.put(scope, personality_id, 600)
    return config.active_personality(
        current, personality_id
    ) or config.active_personality(current)


def _personal_context(event, current: dict, personality: dict, text: str) -> tuple:
    """一次线程调度读取个人资料，语音偏好与好感度复用同一状态。"""
    memory_scope = user_memory_scope(event)
    group = (
        learning.group_data_scope(event) if getattr(event, "is_group", False) else ""
    )
    revision = (
        store.learning_revision(memory_scope)
        if current.get("reflection_enabled")
        else 0
    )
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


class _ReviewRejected(Exception):
    """在工具执行前或草稿发送前终止本轮。"""


def _check_review(result: dict) -> None:
    if result.get("flagged"):
        log.warning("AI 对话未通过审核：%s", result.get("error") or "内容拦截")
        raise _ReviewRejected
    if not result.get("available"):
        log.warning("AI 内容审核不可用，已跳过本次审核: %s", result.get("error", ""))


async def _input_rejected(current: dict, text: str) -> bool:
    if not current.get("moderation_enabled"):
        return False
    result = await central.moderate_input(current, text)
    if result.get("flagged"):
        log.warning("用户输入被内容安全审核拦截")
        return True
    if not result.get("available"):
        log.warning("AI 输入审核不可用，已跳过本次审核: %s", result.get("error", ""))
    return False


async def _gentle_blocked_response(
    event, current: dict, source: str = "user_input"
) -> str:
    """根据当前人格和既有上下文生成温和提醒；被拦截原文不进入上下文。"""
    personality = await _personality_for(event, current)
    context = await asyncio.to_thread(
        store.history,
        user_context_scope(event),
        6,
        current.get("context_expire_seconds", 86400),
    )
    return await central.gentle_safety_reply(current, personality, context, source)


def _profile_answer(personality: dict, text: str, history: list[dict]) -> str:
    """只匹配管理员维护的完整资料问题。复合问题、追问和额外要求交给模型。"""
    entries = personality.get("profile_answers")
    if not entries:
        return ""
    query = text.strip()
    name = str(personality.get("name") or "").strip()
    if name and query.startswith(name):
        query = query[len(name):].lstrip(" ，,、")
    query = re.sub(r"^(?:请问一下|请问|我想知道)[，, ]*", "", query)
    query = query.rstrip(" ?？。!！~～")
    if not query:
        return ""
    for entry in entries.splitlines():
        questions, _, replies = entry.partition("=")
        if not any(query == question.strip() for question in questions.split("|")):
            continue
        recent = {msg["content"] for msg in history[-12:] if msg["role"] == "assistant"}
        choices = [
            part.strip() for part in replies.split("|")
            if part.strip() and part.strip() not in recent
        ]
        return random.choice(choices) if choices else ""
    return ""


async def reply_for_event(
    event, text: str, current: dict | None = None, *, delivery: direct.DirectReply | None = None
) -> str:
    """纯文字先生成草稿，发送、落库和执行工具分别受审核结果约束。"""
    started = time.monotonic()
    current = current or config.load()
    moderate = bool(current.get("moderation_enabled"))
    quote = await quotes.resolve(event)
    review_input = f"{quote.text}\n{text}" if quote and quote.text else text
    if moderate and safety.find_blocked(review_input, current["blocked_words"]):
        return current["blocked_response"]
    own_urls = quotes.current_images(event)
    if quote and not (quote.text or quote.urls or own_urls):
        if quote.missing_image:
            return "引用里只剩下图片占位符了。把原图再发给我看看吧。"
        return "我没能读到你引用的原消息，可以把原文或图片再发一次吗？"
    if not central.available():
        raise RuntimeError(central.status()["message"])
    scope = user_context_scope(event)
    lock = _locks.setdefault(scope, asyncio.Lock())
    async with lock:
        acquired = time.monotonic()
        quoted_urls = quote.urls if quote else []
        urls = list(dict.fromkeys(quoted_urls + own_urls))[:8]
        reviewed = not moderate
        tool_started = False

        async def ensure_input_reviewed() -> None:
            nonlocal reviewed
            if not reviewed:
                _check_review(await central.moderate_input(current, review_input))
                reviewed = True

        async def before_tool() -> None:
            nonlocal tool_started
            await ensure_input_reviewed()
            tool_started = True

        try:
            if urls or not current.get("batch_review_enabled", True):
                await ensure_input_reviewed()
            personality = await _personality_for(event, current)
            if personality is None:
                raise RuntimeError("没有可用人格")

            def snapshot():
                return (
                    context.window(scope, text, current),
                    _personal_context(event, current, personality, text),
                )

            (window, personal), images = await asyncio.gather(
                asyncio.to_thread(snapshot), vision.download_images(urls)
            )
            history, summary, before_id = window
            revision, voice_state, memory_text, humanize_block = personal
            messages = _turn_messages(history, text, quote, images, len(quoted_urls))
            media_context = {
                "user_id": str(event.user_id),
                "appid": str(getattr(event, "appid", "") or ""),
                "self_id": str(getattr(event, "self_id", "") or ""),
                "event": event,
                "scope": scope,
                "user_text": text,
                "has_quote": bool(quote),
                "has_images": bool(images),
            }
            stream_reply = None
            if delivery:
                delivery.messages = messages
                if delivery.stream_send and not moderate:
                    stream_reply = delivery.stream

            async def generate(request: list[dict], previous: str) -> str:
                return await central.complete(
                    current,
                    personality,
                    request,
                    memory_text,
                    media_context=media_context,
                    context_summary=previous,
                    humanize_block=humanize_block,
                    voice_state=voice_state,
                    before_tool=before_tool,
                    stream_reply=stream_reply,
                )

            ready = time.monotonic()
            reply = "" if urls or quote else _profile_answer(personality, text, history)
            try:
                if not reply:
                    reply = await generate(messages, summary)
            except Exception as error:
                # 已有工具执行时重试可能重复发送语音、图片或执行外部操作。
                if (
                    tool_started
                    or (delivery and delivery.started)
                    or not central.is_context_overflow_error(error)
                    or (len(messages) == 1 and not summary)
                ):
                    raise
                log.warning("模型上下文超限，保留完整当前消息重试")
                reply = await generate(messages[-1:], "")
            generated = time.monotonic()
            reply, blocked = safety.safe_output(
                reply,
                current["blocked_words"],
                current["blocked_response"],
                enabled=moderate,
            )
            if blocked:
                raise _ReviewRejected
            if not reply:
                raise RuntimeError("模型没有返回可发送的最终答复")
            if moderate:
                async def check_draft(draft: str) -> dict:
                    if reviewed:
                        return await central.moderate_output(current, draft)
                    return await central.moderate_exchange(current, review_input, draft)

                review = (
                    await delivery.review(reply, check_draft)
                    if delivery and delivery.suggest
                    else await check_draft(reply)
                )
                _check_review(review)
        except _ReviewRejected:
            return current["blocked_response"]
        except vision.ImageInputError as error:
            log.warning("图片读取失败: %s", error)
            return "我没能读到图片，可能链接已经失效或图片太大了。能把原图裁小一点再发吗？"
        except TimeoutError as error:
            log.warning("AI 对话等待超时: %s", error)
            if delivery and delivery.started:
                raise direct.DeliveryError("流式消息发送超时") from error
            if tool_started:
                return "后续回复超时了，已经执行的操作不会自动重来。"
            if urls:
                return "这次看图等得太久了，我还没拿到结果。把想问的部分裁出来再发给我试试吧。"
            return "这次等得有点久，我没能及时答上来。过一会儿再试试吧。"

        log.debug(
            "AI 对话耗时(ms) 排队 %.0f，准备及预审 %.0f，模型及工具 %.0f，发送前审核 %.0f",
            (acquired - started) * 1000,
            (ready - acquired) * 1000,
            (generated - ready) * 1000,
            (time.monotonic() - generated) * 1000,
        )
        if delivery and not delivery.started:
            await delivery.send(reply)
        await asyncio.to_thread(
            store.append_exchange,
            scope,
            text,
            reply,
            private=not getattr(event, "is_group", False),
        )
        context.schedule(scope, before_id, current)
        learning.enqueue_exchange(
            scope,
            user_memory_scope(event),
            learning.group_data_scope(event)
            if getattr(event, "is_group", False)
            else "",
            str(personality.get("_id") or ""),
            text,
            reply,
            current,
            memory_revision=revision,
        )
        return reply


def _is_relevant_group_message(text: str, current: dict) -> bool:
    folded = str(text or "").strip().casefold()
    if not folded:
        return False
    if any(
        keyword in folded for keyword in current.get("group_relevance_keywords", [])
    ):
        return True
    return folded.endswith(("?", "？")) or any(
        folded.startswith(prefix)
        for prefix in ("有没有", "能不能", "请问", "求助", "大家觉得")
    )


def _should_random_reply(scope: str, text: str, current: dict) -> bool:
    if not _is_relevant_group_message(text, current):
        return False
    probability = current["group_reply_probability"]
    if probability <= 0 or random.random() * 100 >= probability:
        return False
    now = time.monotonic()
    if now - _last_group_reply.get(scope, 0) < current["group_reply_cooldown_seconds"]:
        return False
    lock = _locks.get(scope)
    if lock is not None and lock.locked():
        return False
    recent = _group_reply_times.setdefault(scope, deque())
    while recent and now - recent[0] >= 3600:
        recent.popleft()
    if len(recent) >= current.get("group_reply_hourly_limit", 6):
        return False
    _last_group_reply[scope] = now
    recent.append(now)
    return True


@on_load
async def initialize() -> None:
    global _capability_task
    await asyncio.to_thread(config.init, DATA_DIR)
    await asyncio.to_thread(store.connect, DATA_DIR)
    current = config.load()
    await asyncio.to_thread(store.prune_expired, current["context_expire_seconds"])
    webpanel.register_routes()
    register_page(
        key=PAGE_KEY,
        label="AI 陪伴",
        source="plugin",
        source_name="AI聊天陪伴",
        icon=_ICON,
        html_file=os.path.join(BASE_DIR, "assets", "panel.html"),
    )
    injected = central.register_capabilities()
    if injected:
        log.info("已向中央 AI LLM 注入 %s 个 AI 陪伴能力", len(injected))
    if _capability_task is None or _capability_task.done():
        _capability_task = asyncio.create_task(_watch_ai_service())
    await learning.start()
    await proactive.start()
    log.info("AI 聊天陪伴插件已加载")


@on_unload
async def cleanup() -> None:
    global _capability_task
    if _capability_task is not None:
        _capability_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _capability_task
        _capability_task = None
    await proactive.stop()
    await learning.stop()
    await context.stop()
    central.unregister_capabilities()
    central.clear_runtime_state()
    unregister_page(PAGE_KEY)
    await asyncio.to_thread(store.close)
    _locks.clear()
    _personality_cache.clear()
    _last_group_reply.clear()
    _group_reply_times.clear()


def _prune_group_replies() -> None:
    cutoff = time.monotonic() - max(3600, config.get_value("group_reply_cooldown_seconds", 0))
    for scope in list(_group_reply_times):
        if _last_group_reply.get(scope, 0) <= cutoff:
            _group_reply_times.pop(scope, None)
            _last_group_reply.pop(scope, None)


async def _watch_ai_service() -> None:
    next_prune = time.monotonic() + 300
    while True:
        central.get_service()
        if time.monotonic() >= next_prune:
            next_prune = time.monotonic() + 300
            try:
                _prune_group_replies()
                await asyncio.to_thread(store.prune_expired, config.get_value("context_expire_seconds", 86400))
                await asyncio.to_thread(store.prune_auto_memories, config.get_value("auto_memory_retention_days", 90))
            except Exception as error:
                log.warning("清理到期对话和记忆失败: %s", error)
        await asyncio.sleep(5)


@handler(
    r"^/(?:ai|陪伴)\s*$",
    name="AI 陪伴帮助",
    desc="查看 AI 陪伴命令",
    priority=40,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def help_command(event, _match) -> None:
    current = config.load()
    personality = await _personality_for(event, current)
    personality_id = str(
        (personality or {}).get("_id") or current.get("active_personality") or ""
    )
    active_sets = current.get("active_character_sets", {})
    active_set_id = (
        active_sets.get(personality_id, "") if isinstance(active_sets, dict) else ""
    )
    character_set = current.get("character_sets", {}).get(active_set_id, {})
    character_set_name = (
        character_set.get("name", "未使用")
        if character_set.get("enabled", True)
        else "未使用"
    )
    personalities = "、".join(
        f"{key}({value['name']})" for key, value in current["personalities"].items()
    )
    status_lines = []
    if current.get("affinity_enabled") and current.get("reflection_enabled"):
        state = await asyncio.to_thread(store.get_user_state, user_memory_scope(event))
        status_text = affinity.status_text(state)
        if status_text:
            status_lines.append(status_text)
    learning_text = learning.learning_summary(current)
    if learning_text:
        status_lines.append(learning_text)
    status_block = "".join(f"\n{line}" for line in status_lines)
    await _reply_to_user(
        event,
        "【AI 聊天陪伴】\n"
        "直接 @我 或私聊即可对话\n"
        "全量群聊可按面板设置的概率自动参与对话\n"
        "/ai clear - 清空当前会话\n"
        "/ai personality <ID> - 切换人格\n"
        "人物集由 Web 面板配置，可填写人物经历和人物关系\n"
        "/ai remember <内容> - 保存个人长期记忆\n"
        "/ai memories - 查看个人长期记忆\n"
        "/ai forget [ID] - 删除一条或清空长期记忆\n"
        "/ai correct <ID> <内容> - 纠正一条记忆\n"
        "/ai styles - 查看对你生效的风格\n"
        "/ai feedback <风格ID> <原因> - 停止对你使用该风格\n"
        "/ai voice [on|off] - 语音偏好：问候闲聊时更自然地发语音\n"
        "当前接口：由中央 AI 模块管理\n"
        f"当前人格：{personality['name'] if personality else '未配置'}\n"
        f"当前人格人物集：{character_set_name}\n"
        f"可用人格：{personalities}"
        + status_block,
    )


@handler(
    r"^/(?:ai|陪伴)\s+(?:clear|清空)$",
    name="清空 AI 上下文",
    desc="清空当前用户的独立上下文",
    priority=40,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def clear_command(event, _match) -> None:
    deleted = await asyncio.to_thread(store.clear, user_context_scope(event))
    await _reply_to_user(event, f"你的独立上下文已清空（{deleted} 条消息）。")


@handler(
    r"^/(?:ai|陪伴)\s+(?:personality|人格)\s+([\w-]+)$",
    name="切换 AI 人格",
    desc="切换当前会话的 AI 人格",
    priority=40,
    owner_only=True,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def personality_command(event, match) -> None:
    personality_id = match.group(1)
    current = config.load()
    personality = current["personalities"].get(personality_id)
    if personality is None:
        await _reply_to_user(event, "人格不存在。发送 /ai 查看可用人格。")
        return
    scope = user_context_scope(event)
    await asyncio.to_thread(store.set_personality, scope, personality_id)
    _personality_cache.put(scope, personality_id, 600)
    await _reply_to_user(event, f"你的陪伴人格已切换为「{personality['name']}」。")


@handler(
    r"^/(?:ai|陪伴)\s+(?:remember|记住)\s+([\s\S]+)$",
    name="保存 AI 长期记忆",
    desc="保存当前用户明确指定的长期记忆",
    priority=40,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def remember_command(event, match) -> None:
    current = config.load()
    if not current.get("memory_enabled"):
        await _reply_to_user(event, "长期记忆当前未启用。")
        return
    content = str(match.group(1) or "").strip()
    if current.get("moderation_enabled") and safety.find_blocked(
        content, current["blocked_words"]
    ):
        await _reply_to_user(event, await _gentle_blocked_response(event, current))
        return
    if await _input_rejected(current, content):
        await _reply_to_user(event, await _gentle_blocked_response(event, current))
        return
    await asyncio.to_thread(
        store.add_memory,
        user_memory_scope(event),
        content,
        current.get("memory_items_limit", 30),
    )
    await _reply_to_user(event, "已记住。")


@handler(
    r"^/(?:ai|陪伴)\s+(?:memories|记忆)$",
    name="查看 AI 长期记忆",
    desc="查看当前用户保存的长期记忆",
    priority=40,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def memories_command(event, _match) -> None:
    items = await asyncio.to_thread(store.memories, [user_memory_scope(event)], 30)
    text = "\n".join(
        f"ID {item['id']} [{('自动' if item['source'] == 'auto' else '手动')}] {item['content']}"
        + (f"（依据：{item['evidence']}）" if item.get("evidence") and item["source"] == "auto" else "")
        for item in items
    )
    await _reply_to_user(
        event, "已保存的长期记忆：\n" + text if text else "当前没有长期记忆。"
    )


@handler(
    r"^/(?:ai|陪伴)\s+(?:forget|忘记)(?:\s+(\d+))?\s*$",
    name="清空 AI 长期记忆",
    desc="清空当前用户保存的长期记忆",
    priority=40,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def forget_command(event, _match) -> None:
    scope = user_memory_scope(event)
    if _match.group(1):
        deleted = await asyncio.to_thread(store.forget_memory, scope, int(_match.group(1)))
    else:
        deleted = await asyncio.to_thread(store.clear_memories, scope)
    await _reply_to_user(event, f"已清空 {deleted} 条长期记忆。")


@handler(
    r"(?s)^/(?:ai|陪伴)\s+(?:correct|纠正)\s+(\d+)\s+(.+)$",
    name="纠正 AI 记忆", desc="纠正个人记忆", priority=40,
    event_types=MESSAGE_EVENTS, ignore_at_check=True, block=True,
)
async def correct_command(event, match) -> None:
    current = config.load()
    text = str(match.group(2)).strip()
    if (current.get("moderation_enabled") and safety.find_blocked(text, current["blocked_words"])) or await _input_rejected(current, text):
        await _reply_to_user(event, await _gentle_blocked_response(event, current))
        return
    changed = await asyncio.to_thread(store.correct_memory, user_memory_scope(event), int(match.group(1)), text)
    await _reply_to_user(event, "已纠正，这条记忆不会再被自动覆盖。" if changed else "未找到这条个人记忆，请先用 /ai memories 查看 ID。")


@handler(
    r"^/(?:ai|陪伴)\s+(?:styles|风格)\s*$", name="查看 AI 风格", desc="查看对你生效的风格",
    priority=40, event_types=MESSAGE_EVENTS, ignore_at_check=True, block=True,
)
async def styles_command(event, _match) -> None:
    personality = await _personality_for(event, config.load())
    rows = await asyncio.to_thread(store.styles_for_user, str((personality or {}).get("_id") or ""), user_memory_scope(event), 8)
    text = "\n".join(f"ID {row['id']}: {row['rule']}" for row in rows)
    await _reply_to_user(event, text + "\n用 /ai feedback <ID> <原因> 停止对你使用某条风格。" if text else "目前没有对你生效的已学风格。")


@handler(
    r"(?s)^/(?:ai|陪伴)\s+(?:feedback|反馈)\s+(\d+)\s+(.+)$",
    name="反馈 AI 风格", desc="停止对自己使用某条风格", priority=40,
    event_types=MESSAGE_EVENTS, ignore_at_check=True, block=True,
)
async def feedback_command(event, match) -> None:
    personality = await _personality_for(event, config.load())
    changed = await asyncio.to_thread(store.reject_style, user_memory_scope(event),
                                     str((personality or {}).get("_id") or ""), int(match.group(1)), match.group(2))
    await _reply_to_user(event, "记下了，之后不会再对你使用这条风格。" if changed else "当前人格没有这条风格，请用 /ai styles 查看。")


@handler(
    r"^/(?:ai|陪伴)\s+(?:voice|语音)(?:\s+(on|off|开启|关闭))?\s*$",
    name="AI 语音偏好",
    desc="查看或设置个人语音偏好",
    priority=40,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def voice_command(event, match) -> None:
    current = config.load()
    if not (current.get("tts_enabled") and current.get("tts_roles")):
        await _reply_to_user(event, "语音功能当前未启用，请先在面板配置 TTS。")
        return
    scope = user_memory_scope(event)
    action = str(match.group(1) or "").strip().casefold()
    if action in ("on", "开启"):
        await asyncio.to_thread(store.set_voice_pref, scope, True)
        await _reply_to_user(
            event,
            "已开启语音偏好。之后问候、闲聊和情感回应时我会更容易用语音回复"
            "（仍受冷却限制，查资料等信息型回答会用文字）。",
        )
        return
    if action in ("off", "关闭"):
        await asyncio.to_thread(store.set_voice_pref, scope, False)
        await _reply_to_user(event, "已关闭语音偏好。")
        return
    state = await asyncio.to_thread(store.get_user_state, scope)
    if state.get("voice_pref"):
        await _reply_to_user(event, "语音偏好：已开启。发送 /ai voice off 关闭。")
    else:
        await _reply_to_user(
            event, "语音偏好：未开启。发送 /ai voice on 开启，之后我会更自然地用语音和你说话。"
        )


@handler(
    r"(?s)^(.*)$",
    name="AI 自然对话",
    desc="使用当前人格和接口回复群聊/私聊",
    priority=-50,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    fallback=lambda _event: config.get_value("fallback_reply", True),
)
async def chat_message(event, _match) -> None:
    if getattr(event, "is_bot", False) or not config.get_value("enabled", True):
        return
    text = _event_text(event)
    if not text or text.startswith("/"):
        return
    current = config.load()
    is_full_group_event = getattr(event, "event_type", "") == "GROUP_MESSAGE_CREATE"
    if event.is_group and is_full_group_event:
        # 黑话采样要在回复门控之前，覆盖所有全量群消息。
        with contextlib.suppress(Exception):
            learning.observe_group_message(event, text, current)
    if event.is_group:
        if not current["group_enabled"]:
            return
        # 平台已将 GROUP_AT_MESSAGE_CREATE 过滤为发给本机器人的消息；
        # 只有完整群消息事件才包含可用的提及元数据。
        if is_full_group_event and not getattr(event, "is_at_self", False):
            if not current["group_auto_reply"]:
                return
            if not _should_random_reply(group_trigger_scope(event), text, current):
                return
    elif event.is_direct:
        if not current["direct_enabled"]:
            return
    else:
        return
    delivery = None
    try:
        if getattr(event, "event_type", "") == "C2C_MESSAGE_CREATE":
            delivery = direct.DirectReply(event, current, text)
        reply = await reply_for_event(event, text, current, delivery=delivery)
        if reply.strip() and not (delivery and delivery.started):
            # 拦截、超时等提示不附带推荐，也不作为正常对话写入记忆。
            await _reply_to_user(event, reply, current)
    except Exception as error:
        if delivery and delivery.started:
            log.warning("单聊回复已开始发送，跳过重复投递 (%s)", type(error).__name__)
            return
        log.warning(f"AI 对话失败: {error}")
        await _reply_to_user(
            event, "AI 服务暂时不可用，请稍后再试，或检查中央 AI 模块配置。"
        )
