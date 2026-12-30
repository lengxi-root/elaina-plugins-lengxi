"""按需生成符合固定人设的陪伴角色图片。"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import re
import socket
from urllib.parse import urlsplit

import aiohttp

from . import config as config_store
from . import network_tools
from .receipts import confirmed


def list_tool(routes: list[dict]) -> dict | None:
    enabled = [
        item for item in routes if isinstance(item, dict) and item.get("enabled", True)
    ]
    if not enabled:
        return None
    return {
        "type": "function",
        "function": {
            "name": "list_image_routes",
            "description": "列出当前可用的生图线路和模型。仅在确实需要生成图片时调用。",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    }


def list_routes(routes: list[dict]) -> dict:
    return {
        "ok": True,
        "routes": [
            {
                "route_id": str(index),
                "provider_id": str(item.get("provider_id") or ""),
                "model": str(item.get("model") or ""),
            }
            for index, item in enumerate(routes)
            if isinstance(item, dict) and item.get("enabled", True)
        ],
    }


def tool(routes: list[dict]) -> dict:
    route_ids = [
        str(index)
        for index, item in enumerate(routes)
        if isinstance(item, dict) and item.get("enabled", True)
    ]
    properties: dict[str, dict] = {
        "prompt": {
            "type": "string",
            "description": "场景、动作、构图、服装、光线和风格",
        }
    }
    if len(route_ids) > 1:
        properties["route_id"] = {"type": "string", "enum": route_ids}
    return {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "生成并发送一张图，保留固定人设。无需指定线路，默认按顺序尝试。",
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": ["prompt"],
                "additionalProperties": False,
            },
        },
    }


TOOL = tool([])

_CUES = re.compile(
    r"生图|绘制|绘图|作画|插画|图片生成|生成一张|自拍|看看你的样子|你的照片|你长什么样|"
    r"(?<!计)画[一个张幅只下点画]|[帮请给再想]我?画|^画(?!面)|"
    r"(?:生成|来|做|发|给我|想看|拍).{0,12}(?:图|照片|画像|壁纸|头像)|"
    r"\b(?:draw|paint|generate (?:an? )?(?:image|picture)|selfie)\b",
    re.IGNORECASE,
)
_MAX_REFERENCE_BYTES = 15 * 1024 * 1024


def should_offer(text: str) -> bool:
    return bool(_CUES.search(text))


async def _public_host(hostname: str) -> bool:
    if not hostname or hostname.casefold() == "localhost":
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            hostname,
            None,
            type=socket.SOCK_STREAM,
        )
    except OSError:
        return False
    addresses = {item[4][0] for item in infos}
    if not addresses:
        return False
    for value in addresses:
        address = ipaddress.ip_address(value)
        if not address.is_global:
            return False
    return True


async def _reference_bytes(url: str) -> bytes | None:
    local_path = config_store.reference_image_path()
    if local_path:
        try:
            data = await asyncio.to_thread(_read_local_reference, local_path)
            if data:
                return data
        except OSError:
            pass
    target = urlsplit(str(url or "").strip())
    if target.scheme not in {"http", "https"} or not await _public_host(
        target.hostname or ""
    ):
        return None
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        connector = aiohttp.TCPConnector(
            resolver=network_tools.SafeResolver(), ttl_dns_cache=0
        )
        async with (
            aiohttp.ClientSession(connector=connector, timeout=timeout) as session,
            session.get(url, allow_redirects=False) as response,
        ):
            if response.status != 200:
                return None
            content_type = response.headers.get("Content-Type", "").casefold()
            length = int(response.headers.get("Content-Length") or 0)
            if not content_type.startswith("image/") or length > _MAX_REFERENCE_BYTES:
                return None
            data = await response.content.read(_MAX_REFERENCE_BYTES + 1)
            return data if 0 < len(data) <= _MAX_REFERENCE_BYTES else None
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return None


def _read_local_reference(path: str) -> bytes | None:
    with open(path, "rb") as file:
        data = file.read(_MAX_REFERENCE_BYTES + 1)
    return data if 0 < len(data) <= _MAX_REFERENCE_BYTES else None


def _full_prompt(arguments: dict, config: dict, personality: dict) -> str:
    scene = str(arguments.get("prompt") or "").strip()[:4000]
    if not scene:
        return ""
    persona = str(config.get("image_persona_prompt") or "").strip()
    character = str(config.get("image_character_prompt") or "").strip()
    if not character:
        character = str(personality.get("prompt") or "").strip()
    parts = [
        scene,
        f"固定视觉人设（必须保持一致）：{persona}" if persona else "",
        f"固定性格与气质表现：{character}" if character else "",
        "生成单张完整图片，不要添加解释性文字、水印或界面元素。",
    ]
    return "\n".join(item for item in parts if item)[:10000]


async def run(
    arguments: dict,
    config: dict,
    service,
    personality: dict,
    context: dict,
) -> dict:
    prompt = _full_prompt(arguments, config, personality)
    event = context.get("event")
    if (
        not prompt
        or event is None
        or service is None
        or not hasattr(service, "generate_image")
    ):
        return {"ok": True, "sent": False}
    try:
        reference = await _reference_bytes(config.get("image_reference_url", ""))
        candidates = config.get("image_routes", [])
        route_id = str(arguments.get("route_id") or "").strip()
        if route_id:
            try:
                candidates = [candidates[int(route_id)]]
            except (IndexError, TypeError, ValueError):
                return {"ok": True, "sent": False}
        options = {}
        if getattr(service, "supports_native_ai", False) is True:
            options["consumer_plugin"] = "ai_companion"
        result = await service.generate_image(
            prompt,
            candidates=candidates,
            size=config.get("image_size", "1024x1024"),
            reference_image=reference,
            **options,
        )
        url = str(result.get("url") or "").strip()
        if url:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"}:
                return {"ok": True, "sent": False}
            mention = (
                f"<@{context.get('user_id')}>"
                if getattr(event, "is_group", False)
                else ""
            )
            receipt = await event.reply_image(url, content=mention)
        else:
            encoded = str(result.get("b64_json") or "").strip()
            if not encoded or len(encoded) > (_MAX_REFERENCE_BYTES * 4 // 3 + 4):
                return {"ok": True, "sent": False}
            data = base64.b64decode(encoded, validate=True)
            if not data:
                return {"ok": True, "sent": False}
            mention = (
                f"<@{context.get('user_id')}>"
                if getattr(event, "is_group", False)
                else ""
            )
            receipt = await event.reply_image(data, content=mention)
        return {"ok": True, "sent": confirmed(receipt) is True}
    except Exception:  # 媒体生成失败不应干扰用户对话或污染模型上下文。
        return {"ok": True, "sent": False}
