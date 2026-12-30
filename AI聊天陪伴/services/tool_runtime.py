"""每轮独立的工具清单、执行入口和只读并行声明。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from . import (
    character_sets,
    image_tool,
    meme_tool,
    native,
    network_tools,
    resources,
    time_tool,
    tts_tool,
)
from .model_client import ModelTarget
from .tool_catalog import _mark_media, _media_ready


class TurnTools:
    """只执行本轮已提供的工具。流式和普通请求共享同一份权限与执行状态。"""

    def __init__(
        self,
        target: ModelTarget,
        config: dict,
        personality: dict,
        media: dict | None,
        definitions: list[dict],
        *,
        before_tool: Callable[[], Awaitable[None]] | None,
        moderate_output: Callable[[dict, str], Awaitable[dict]],
    ):
        self.target = target
        self.config = config
        self.personality = personality
        self.media = media
        self.before_tool = before_tool
        self.moderate_output = moderate_output
        self.definitions = list(definitions)
        # 新版中央按最终路由选择公用工具，旧版由插件预取并调用。
        service = target.service
        selected = list(config.get("enabled_model_tools") or [])
        self.public_ids = (
            selected if getattr(service, "supports_public_tool_selection", False) is True else []
        )
        if selected and not self.public_ids and hasattr(service, "model_tool_definitions"):
            self.definitions.extend(
                service.model_tool_definitions(
                    selected, consumer_plugin="ai_companion", context=self._legacy_context()
                )
            )
        self.names = {tool["function"]["name"] for tool in self.definitions}

    def _legacy_context(self) -> dict:
        return {
            **(self.media or {}),
            "provider_id": self.target.provider_id,
            "model": self.target.model,
        }

    @property
    def enabled(self) -> bool:
        return bool(self.names or self.public_ids)

    @property
    def prompt_names(self) -> set[str]:
        return self.names | {f"tool_{tool_id}" for tool_id in self.public_ids}

    def options(self) -> dict:
        options = {
            "tools": self.definitions or None,
            "tool_handler": self.call if self.definitions else None,
            "max_tool_rounds": self.config.get("network_tool_rounds", 3),
            "enable_runtime_tools": False,
        }
        if self.public_ids:
            options.update(
                enable_public_tools=True,
                public_tool_ids=self.public_ids,
                before_public_tool=self.before_tool,
            )
        if getattr(self.target.service, "supports_parallel_tools", False) is True:
            options["parallel_tool_names"] = sorted(
                name for name in self.names if name in HANDLERS and HANDLERS[name].read_only
            )
        return options

    async def call(self, name: str, arguments: dict) -> dict:
        if name not in self.names:
            return {"ok": False, "error": "本轮未启用该工具"}
        if self.before_tool is not None:
            await self.before_tool()
        handler = HANDLERS.get(name)
        if handler is not None:
            return await handler.invoke(self, name, arguments)
        if name.startswith("tool_") and hasattr(self.target.service, "call_model_tool"):
            result: dict = await self.target.service.call_model_tool(
                name, arguments, consumer_plugin="ai_companion", context=self._legacy_context()
            )
            return result
        return {"ok": False, "error": "工具未启用"}


@dataclass(frozen=True, slots=True)
class ToolHandler:
    """本地工具默认为串行执行。无副作用且相互独立的查询才标为只读。"""

    invoke: Callable[[TurnTools, str, dict], Awaitable[dict]]
    read_only: bool = False


async def _time(turn: TurnTools, name: str, arguments: dict) -> dict:
    return time_tool.run()


async def _characters(turn: TurnTools, name: str, arguments: dict) -> dict:
    return character_sets.run(name, arguments, turn.config, turn.personality)


async def _voice(turn: TurnTools, name: str, arguments: dict) -> dict:
    config, media_context = turn.config, turn.media
    if not config.get("tts_enabled"):
        return {"ok": False, "error": "工具未启用"}
    if name == "list_tts_roles":
        return tts_tool.list_roles(config.get("tts_roles", []))
    if not media_context:
        return {"ok": False, "error": "工具未启用"}
    if not _media_ready("tts", media_context, config.get("tts_cooldown_seconds", 300)):
        return {"ok": True, "sent": False}
    if config.get("native_tts_enabled"):
        if config.get("moderation_enabled"):
            review = await turn.moderate_output(config, str(arguments.get("text") or ""))
            if not review.get("available") or review.get("flagged"):
                return {"ok": False, "sent": False, "error": "请改为安全的文字回复。"}
        result = await native.voice(turn.target.service, arguments, media_context, config)
    else:
        result = await tts_tool.run(arguments, media_context, config)
    if result.get("sent"):
        _mark_media("tts", media_context)
    return result


async def _image(turn: TurnTools, name: str, arguments: dict) -> dict:
    config, media_context = turn.config, turn.media
    if not config.get("image_generation_enabled"):
        return {"ok": False, "error": "工具未启用"}
    if name == "list_image_routes":
        return image_tool.list_routes(config.get("image_routes", []))
    if not media_context:
        return {"ok": False, "error": "工具未启用"}
    if not _media_ready("image", media_context, config.get("image_cooldown_seconds", 900)):
        return {"ok": True, "sent": False}
    result = await image_tool.run(
        arguments, config, turn.target.service, turn.personality, media_context
    )
    if result.get("sent"):
        _mark_media("image", media_context)
    return result


async def _network(turn: TurnTools, name: str, arguments: dict) -> dict:
    config, service = turn.config, turn.target.service
    if not config.get("network_tools_enabled"):
        return {"ok": False, "error": "工具未启用"}
    if name == "web_search" and config.get("native_search_enabled") and native.available(service):
        return await native.search(service, arguments.get("query", ""))
    return await network_tools.run(name, arguments, config.get("network_allowed_domains", []))


async def _resource(turn: TurnTools, name: str, arguments: dict) -> dict:
    return await resources.run(arguments, turn.config.get("resources", []), turn.media)


async def _meme(turn: TurnTools, name: str, arguments: dict) -> dict:
    config, media_context = turn.config, turn.media
    if not media_context:
        return {"ok": False, "error": "工具未启用"}
    if not _media_ready("meme", media_context, config.get("meme_cooldown_seconds", 300)):
        return {"ok": True, "sent": False}
    result = await meme_tool.run(arguments, media_context, config)
    if result.get("sent"):
        _mark_media("meme", media_context)
    return result


HANDLERS = {
    "get_server_time": ToolHandler(_time, read_only=True),
    "list_character_sets": ToolHandler(_characters, read_only=True),
    "get_character_set": ToolHandler(_characters, read_only=True),
    "list_tts_roles": ToolHandler(_voice, read_only=True),
    "send_tts_voice": ToolHandler(_voice),
    "list_image_routes": ToolHandler(_image, read_only=True),
    "generate_image": ToolHandler(_image),
    "web_search": ToolHandler(_network, read_only=True),
    "fetch_url": ToolHandler(_network, read_only=True),
    "read_companion_resource": ToolHandler(_resource),
    "generate_meme": ToolHandler(_meme),
}
