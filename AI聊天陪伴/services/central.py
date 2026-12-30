"""中央 AI 服务入口，负责服务发现、选模与组合本轮需要的能力。"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable

from . import affinity as affinity
from . import background as background
from . import character_sets as character_sets
from . import direct as direct
from . import image_tool as image_tool
from . import meme_tool as meme_tool
from . import model_tasks, native, prompts, tool_catalog
from . import network_tools as network_tools
from . import resources as resources
from . import safety as safety
from . import time_tool as time_tool
from . import tts_tool as tts_tool
from .model_client import ModelTarget, send_chat
from .model_client import _routing as _routing
from .tool_catalog import _media_used, _prefetch, _tool_query, _tools, _tts_turn_hint
from .tool_runtime import TurnTools

# 兼容原有导入，具体实现由提示词和工具模块维护。
_elaina_dialogue = prompts._elaina_dialogue
_is_elaina = prompts._is_elaina
_persona_prompt = prompts._persona_prompt
_system_prompt = prompts._system_prompt
_mark_media = tool_catalog._mark_media
_media_ready = tool_catalog._media_ready
_message_text = tool_catalog._message_text

_registered_service = None
_provider_cache: tuple[float, list[dict], str] | None = None
_CONTEXT_ERROR_MARKERS = (
    "context length",
    "context window",
    "maximum context",
    "max context",
    "token limit",
    "too many tokens",
    "prompt is too long",
    "上下文",
    "超出.*token",
)


def is_context_overflow_error(error: BaseException) -> bool:
    """识别不同 OpenAI 兼容服务对真实上下文窗口溢出的报错。"""
    text = str(error or "").casefold()
    return any(
        marker.casefold() in text for marker in _CONTEXT_ERROR_MARKERS if ".*" not in marker
    ) or ("超出" in text and "token" in text)


def _raw_service():
    try:
        from core.application import get_app
    except ImportError:
        return None
    app = get_app()
    manager = getattr(app, "module_manager", None) if app else None
    if manager is None:
        return None
    service = manager.get("ai_llm")
    if service is not None:
        return service
    for item in manager.list_modules():
        if str(item.get("display_name") or "").strip() == "AI LLM 服务":
            return manager.get(str(item.get("name") or ""))
    return None


def get_service():
    global _provider_cache
    service = _raw_service()
    if service is not _registered_service:
        _provider_cache = None
    if service is not None and service is not _registered_service:
        _register_on(service)
    return service


def _register_on(service) -> list[dict]:
    global _registered_service
    if service is None:
        return []
    _registered_service = service
    return []


def register_capabilities() -> list[dict]:
    return _register_on(_raw_service())


def unregister_capabilities() -> None:
    global _registered_service
    service = _registered_service or _raw_service()
    if service is not None and hasattr(service, "unregister_plugin_capabilities"):
        service.unregister_plugin_capabilities("ai_companion")
    _registered_service = None


def available() -> bool:
    service = get_service()
    if service is None:
        return False
    if hasattr(service, "available"):
        return bool(service.available())
    config = service.config()
    return bool(config.get("enabled")) and any(
        item.get("enabled") and item.get("base_url") and (item.get("model") or item.get("models"))
        for item in config.get("providers", [])
    )


def status() -> dict:
    service = get_service()
    if service is None:
        return {
            "installed": False,
            "enabled": False,
            "message": "请前往插件市场下载 AI LLM 模块",
        }
    config = service.config()
    if not config.get("enabled"):
        return {"installed": True, "enabled": False, "message": "中央 AI LLM 未启用"}
    if not available():
        return {
            "installed": True,
            "enabled": True,
            "message": "中央 AI LLM 没有可用接口或模型",
        }
    return {"installed": True, "enabled": True, "message": "中央 AI LLM 已就绪"}


def public_config() -> dict:
    service = get_service()
    return service.config(public=True) if service else {}


def invalidate_catalog() -> None:
    global _provider_cache
    _provider_cache = None


def _enabled_providers() -> tuple[list[dict], str]:
    """短时间复用中央目录；一条消息通常会连续调用多次选择解析。"""
    global _provider_cache
    now = time.monotonic()
    if _provider_cache is not None and now - _provider_cache[0] < 5:
        return _provider_cache[1], _provider_cache[2]
    service = get_service()
    if service is None:
        return [], ""
    # 选择模型时只需要接口目录，不扫描公共工具或技能。
    catalog = (
        service.config(public=True, section="providers")
        if getattr(service, "supports_model_timeout", False) is True
        else service.config(public=True)
    )
    providers = [item for item in catalog.get("providers", []) if item.get("enabled")]
    active = str(catalog.get("active_provider") or "")
    if providers and not any(item.get("id") == active for item in providers):
        active = str(providers[0].get("id") or "")
    _provider_cache = (now, providers, active)
    return providers, active


def _provider_models(provider: dict) -> list[str]:
    """按配置的优先级返回可用模型列表。"""
    disabled = {str(item) for item in provider.get("disabled_models", [])}
    values = [
        *(provider.get("model_priority") or []),
        *(provider.get("models") or []),
        provider.get("model"),
    ]
    return list(
        dict.fromkeys(
            str(item).strip()
            for item in values
            if str(item or "").strip() and str(item).strip() not in disabled
        )
    )


async def refresh_models(provider_id: str = "") -> dict:
    """通过中央大语言模型服务刷新已启用提供方的模型列表。"""
    service = get_service()
    if service is None:
        raise RuntimeError(status()["message"])
    providers = [
        item
        for item in service.config().get("providers", [])
        if item.get("enabled") and (not provider_id or item.get("id") == provider_id)
    ]
    refreshed = {}
    errors = {}
    if provider_id and not providers:
        # 刷新前原接口已移除时仍把最新目录交给面板，不能让选择器卡在旧值。
        errors[provider_id] = "所选接口不存在或未启用，已重新载入模型目录"
    for provider in providers:
        target_id = str(provider.get("id") or "")
        try:
            refreshed[target_id] = await service.fetch_models(target_id)
        except Exception as error:  # noqa: BLE001 - 将各提供方错误返回面板
            errors[target_id] = str(error)[:300]
    invalidate_catalog()
    catalog = service.config(public=True)
    return {
        "active_provider": catalog.get("active_provider", ""),
        "providers": catalog.get("providers", []),
        "refreshed": refreshed,
        "errors": errors,
    }


async def set_default_model(provider_id: str, model: str) -> list[dict]:
    """在中央服务中持久化已启用提供方的默认模型。"""
    service = get_service()
    if service is None:
        raise RuntimeError(status()["message"])
    catalog = (
        service.config(public=True, section="providers")
        if getattr(service, "supports_provider_revisions", False) is True
        else service.config()
    )
    providers = catalog.get("providers", [])
    provider = next((item for item in providers if item.get("id") == provider_id), None)
    if provider is None or not provider.get("enabled"):
        raise ValueError("所选接口不存在或未启用")
    if model not in _provider_models(provider):
        raise ValueError("所选模型不在该接口的可用目录中")
    if catalog.get("revisions"):
        # 只修改目标接口的默认模型。中央模块在配置锁内核对接口版本并合并。
        changes = {
            "provider": {"id": provider_id, "model": model, "base_url": provider["base_url"]},
            "revisions": catalog["revisions"],
        }
    else:
        # 旧版中央模块只支持整表保存。
        provider["model"] = model
        changes = {"providers": providers}
    result = await service.save(changes, section="providers")
    invalidate_catalog()
    updated: list[dict] = result.get("providers", [])
    return updated


def resolve_selection(provider_id: str = "", model: str = "") -> tuple[str, str]:
    providers, active = _enabled_providers()
    if provider_id:
        provider = next((item for item in providers if item.get("id") == provider_id), None)
        if provider is None:
            return "", ""
        return str(provider["id"]), model if model in set(_provider_models(provider)) else ""
    if model:
        matches = [item for item in providers if model in _provider_models(item)]
        if matches:
            if any(item["id"] == active for item in matches):
                return "", model
            chosen = min(matches, key=lambda item: (-int(item.get("priority", 0)), item["id"]))
            return str(chosen["id"]), model
    return "", ""


def reflection_selection(config: dict) -> tuple[str, str]:
    """解析反思链路使用的接口与模型；未单独配置时回落到聊天模型。"""
    provider_id = str(config.get("reflection_provider_id") or "").strip()
    model = str(config.get("reflection_model") or "").strip()
    if provider_id or model:
        resolved_provider, resolved_model = resolve_selection(provider_id, model)
        if resolved_provider or resolved_model:
            return resolved_provider, resolved_model
    return resolve_selection(
        str(config.get("provider_id") or ""), str(config.get("model_preference") or "")
    )


def clear_runtime_state() -> None:
    """释放插件卸载时的向量缓存和媒体冷却状态。"""
    native.clear_vectors()
    _media_used.clear()
    invalidate_catalog()


def _target(service, config: dict, *, reflection: bool = False) -> ModelTarget:
    selection = (
        reflection_selection(config)
        if reflection
        else resolve_selection(
            str(config.get("provider_id") or ""), str(config.get("model_preference") or "")
        )
    )
    return ModelTarget(service, *selection)


def _require_target(config: dict, *, reflection: bool = False) -> ModelTarget:
    service = get_service()
    if service is None:
        raise RuntimeError(status()["message"])
    return _target(service, config, reflection=reflection)


async def _moderate_text(config: dict, text: str, source: str, *, draft: str | None = None) -> dict:
    """通过独立的结构化 AI 审核调用对不可信文本分类。"""
    if not config.get("moderation_enabled"):
        return {"available": False, "flagged": False, "categories": []}
    service = get_service()
    if service is None:
        return {"available": False, "flagged": False, "categories": []}
    return await model_tasks.moderate_text(
        _target(service, config), config, text, source, draft=draft
    )


async def moderate_input(config: dict, text: str) -> dict:
    return await _moderate_text(config, text, "user_input")


async def moderate_output(config: dict, text: str) -> dict:
    return await _moderate_text(config, text, "assistant_output")


async def moderate_exchange(config: dict, text: str, draft: str) -> dict:
    return await _moderate_text(config, text, "user_input", draft=draft)


async def gentle_safety_reply(
    config: dict,
    personality: dict | None = None,
    context: list[dict] | None = None,
    source: str = "user_input",
) -> str:
    """按当前人格和既有语境生成简短、温和的安全提醒。"""
    service = get_service()
    target = _target(service, config) if service is not None else None
    return await model_tasks.gentle_safety_reply(target, config, personality, context, source)


async def compress_context(
    config: dict,
    messages: list[dict],
    existing_summary: str = "",
) -> str:
    """将一段旧会话并入已有摘要。"""
    return await model_tasks.compress_context(
        _require_target(config), config, messages, existing_summary
    )


async def aux_text(
    config: dict,
    *,
    system_prompt: str,
    payload,
    consumer_plugin: str,
    temperature: float = 0.2,
    max_tokens: int = 800,
) -> str:
    """反思链路的通用辅助调用：无工具、不准备上下文、按次解析接口与模型。"""
    return await model_tasks.aux_text(
        _require_target(config, reflection=True),
        config,
        system_prompt=system_prompt,
        payload=payload,
        consumer_plugin=consumer_plugin,
        temperature=temperature,
        max_tokens=max_tokens,
    )


async def generate_proactive(
    config: dict,
    personality: dict,
    *,
    instruction: str,
    context_text: str = "",
) -> str:
    """生成一条主动消息：使用聊天模型与当前人格，保持一句自然的开场。"""
    return await model_tasks.generate_proactive(
        _require_target(config),
        config,
        personality,
        instruction=instruction,
        context_text=context_text,
    )


async def complete(
    config: dict,
    personality: dict,
    messages: list[dict],
    memory_text: str = "",
    media_context: dict | None = None,
    context_summary: str = "",
    humanize_block: str = "",
    before_tool: Callable[[], Awaitable[None]] | None = None,
    voice_state: dict | None = None,
    stream_reply: Callable[[AsyncIterator[dict]], Awaitable[str]] | None = None,
    suggestions: Callable[[dict], None] | None = None,
) -> str:
    """选择本轮工具、准备提示并交给统一的模型请求入口。"""
    target = _require_target(config)
    media = media_context or {}
    latest_text, previous_text = tool_catalog.user_texts(messages, media)
    tts_hint = await _tts_turn_hint(config, latest_text, media_context, voice_state)
    tools = _tools(
        config,
        latest_text,
        media_context,
        personality,
        tts_hint=tts_hint,
        previous_text=previous_text,
    )
    tools, local_facts = _prefetch(
        config, personality, _tool_query(latest_text, previous_text), tools
    )
    turn_tools = TurnTools(
        target,
        config,
        personality,
        media_context,
        tools,
        before_tool=before_tool,
        moderate_output=moderate_output,
    )
    messages, system_prompt = prompts.prepare_chat(
        config,
        personality,
        messages,
        memory_text=memory_text,
        context_summary=context_summary,
        humanize_block=humanize_block,
        media=media,
        latest_text=latest_text,
        local_facts=local_facts,
        tool_names=turn_tools.prompt_names,
        tts_hint=tts_hint,
    )
    return await send_chat(
        target,
        config,
        messages,
        system_prompt,
        tools=turn_tools,
        has_images=bool(media.get("has_images")),
        stream_reply=stream_reply,
        suggestions=suggestions,
    )
