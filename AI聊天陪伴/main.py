"""AI 聊天陪伴：多人格、中央 LLM、按用户隔离的上下文与 Web 面板。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from collections import deque

from core.base.logger import PLUGIN, get_logger
from core.plugin.decorators import handler, on_load, on_unload
from core.plugin.web_pages import register_page, unregister_page

from .services import (
    affinity,
    attachments,
    background,
    central,
    config,
    context,
    conversation,
    direct,
    learning,
    proactive,
    safety,
    session,
)
from .services import native as native
from .services import quotes as quotes
from .services import vision as vision
from .services.session import (
    _locks,
    _personality_cache,
    group_trigger_scope,
    user_context_scope,
    user_memory_scope,
)
from .storage import repository as store
from .web import routes as webpanel

# 兼容已有的插件入口调用。
_event_text = conversation.event_text
_turn_messages = conversation._turn_messages
_check_review = conversation._check_review
_ReviewRejected = conversation.ReviewRejectedError
_personal_context = session.personal_context
_personality_for = session.personality_for

__plugin_meta__ = {
    "name": "AI 聊天陪伴",
    "author": "ElainaBot",
    "description": "支持多人格、人物集、中央 LLM、情境化语音、风格学习、好感度与主动消息的 Web 面板",
    "version": "3.0.0",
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
_last_group_reply: dict[str, float] = {}
_group_reply_times: dict[str, deque[float]] = {}
_capability_task: asyncio.Task | None = None
_ICON = (
    '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M21 15a4 4 0 0 1-4 4H8l-5 3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4z"/>'
    '<path d="M8 9h.01M12 9h.01M16 9h.01"/></svg>'
)


def _addressed_text(event, text: str) -> str:
    """在活跃群聊中标识回复对象，同时不影响私聊消息。"""
    content = str(text or "").strip()
    if not getattr(event, "is_group", False):
        return content
    mention = f"<@{event.user_id}>"
    return content if content.startswith(mention) else f"{mention} {content}"


async def _reply_to_user(event, text: str, current: dict | None = None) -> object:
    buttons = None
    if getattr(event, "is_group", False):
        buttons = (current or config.load()).get("persistent_buttons") or None
    return await event.reply(_addressed_text(event, text), buttons=buttons)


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


async def reply_for_event(
    event, text: str, current: dict | None = None, *, delivery: direct.PlainReply | None = None
) -> str:
    """纯文字先生成草稿，发送、落库和执行工具分别受审核结果约束。"""
    return await conversation.Conversation(
        event, text, current or config.load(), delivery,
        personality_for=_personality_for, personal_context=_personal_context,
    ).run()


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
    await background.stop()
    central.unregister_capabilities()
    central.clear_runtime_state()
    unregister_page(PAGE_KEY)
    await asyncio.to_thread(store.close)
    session.clear_runtime_state()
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
        "/ai memories [页码] - 查看个人长期记忆\n"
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
    scope = user_context_scope(event)
    deleted = await asyncio.to_thread(store.clear, scope)
    learning.clear_context(scope)
    context.discard(scope)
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
    learning.clear_context(user_context_scope(event))
    await _reply_to_user(event, "已记住。")


@handler(
    r"^/(?:ai|陪伴)\s+(?:memories|记忆)(?:\s+(\d{1,8}))?$",
    name="查看 AI 长期记忆",
    desc="查看当前用户保存的长期记忆",
    priority=40,
    event_types=MESSAGE_EVENTS,
    ignore_at_check=True,
    block=True,
)
async def memories_command(event, _match) -> None:
    page = max(1, int(_match.group(1) or 1)) if _match else 1
    rows, pages = await asyncio.to_thread(store.memory_page, user_memory_scope(event), page)
    if not pages:
        await _reply_to_user(event, "当前没有长期记忆。")
        return
    if page > pages:
        await _reply_to_user(event, f"记忆共 {pages} 页，请使用 /ai memories 1 至 /ai memories {pages}。")
        return

    def excerpt(value: str, limit: int) -> str:
        return value if len(value) <= limit else value[:limit] + "…"

    lines = [f"长期记忆（第 {page}/{pages} 页）"]
    for item in rows:
        source = "自动" if item["source"] == "auto" else "手动"
        line = f"ID {item['id']} [{source}] {excerpt(item['content'], 120)}"
        if item.get("evidence") and item["source"] == "auto":
            line += f"（依据：{excerpt(item['evidence'], 60)}）"
        lines.append(line)
    if page < pages:
        lines.append(f"下一页 /ai memories {page + 1}")
    await _reply_to_user(event, "\n".join(lines))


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
    if deleted or not _match.group(1):
        learning.clear_context(user_context_scope(event))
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
    if changed:
        learning.clear_context(user_context_scope(event))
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
    if not (current.get("tts_enabled") and (current.get("tts_roles") or current.get("native_tts_enabled"))):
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
    if text.startswith("/"):
        return
    current = config.load()
    if not text:
        parts = attachments.selection(event, current)
        if not parts:
            return
        text = "[语音]" if "audio" in parts else "[文档]"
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
    delivery: direct.PlainReply | None = None
    try:
        if getattr(event, "event_type", "") == "C2C_MESSAGE_CREATE":
            delivery = direct.DirectReply(event, current, text)
        else:
            delivery = direct.PlainReply(lambda answer: _reply_to_user(event, answer, current))
        reply = await reply_for_event(event, text, current, delivery=delivery)
        if reply.strip() and not (delivery and delivery.started):
            # 拦截、超时等提示不附带推荐，也不作为正常对话写入记忆。
            await _reply_to_user(event, reply, current)
    except Exception as error:
        if delivery and delivery.started:
            log.warning("回复已尝试发送，跳过重复投递 (%s)", type(error).__name__)
            return
        log.warning(f"AI 对话失败: {error}")
        await _reply_to_user(
            event, "AI 服务暂时不可用，请稍后再试，或检查中央 AI 模块配置。"
        )
