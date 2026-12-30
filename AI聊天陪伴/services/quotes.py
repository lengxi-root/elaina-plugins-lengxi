"""解析 QQ 引用。仅在平台没有附上原文时查询当前会话的消息日志。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from html import unescape
from urllib.parse import unquote

_log = logging.getLogger(__name__)
_REF = re.compile(r"(?:^|[?&])ref_msg_idx=([^&]+)")
_IMAGE_LABELS = ("[图片]", "[动画表情]")


@dataclass
class Quote:
    text: str
    urls: list[str]
    missing_image: bool = False


def _items(value) -> list[dict]:
    return [i for i in value if isinstance(i, dict)] if isinstance(value, list) else []


def _raw(event) -> dict:
    raw = getattr(event, "raw", None)
    if isinstance(raw, dict):
        return raw["d"] if isinstance(raw.get("d"), dict) else raw
    return {}


def _reference(event) -> tuple[str, str]:
    # msg_idx / event.message_reference_id 指向本条消息，只有 ref_msg_idx 指向原消息。
    raw = _raw(event)
    scene = getattr(event, "message_scene", None) or raw.get("message_scene")
    ext = scene.get("ext", []) if isinstance(scene, dict) else []
    if isinstance(ext, str):
        ext = [ext]
    for item in ext if isinstance(ext, list) else []:
        if isinstance(item, str) and (match := _REF.search(item)):
            return unquote(match[1]), ""
    ref = raw.get("message_reference") or getattr(event, "message_reference", None)
    msg_id = str(ref.get("message_id") or "") if isinstance(ref, dict) else ""
    if msg_id.startswith("REFIDX_"):
        return msg_id, ""
    return "", msg_id


def _elements(event) -> list[dict]:
    return _items(
        getattr(event, "msg_elements", None) or _raw(event).get("msg_elements")
    )


def has_quote(event) -> bool:
    return bool(
        any(_reference(event))
        or _raw(event).get("referenced_message")
        or any(str(i.get("message_type")) == "103" for i in _elements(event))
    )


def _images(part: dict, depth: int = 0) -> list[str]:
    urls = [
        unescape(str(a["url"]).strip())
        for a in _items(part.get("attachments"))
        if str(a.get("content_type")).lower().startswith("image/") and a.get("url")
    ]
    if depth < 6:
        for key in ("msg_elements", "msg_nodes"):
            for item in _items(part.get(key)):
                urls.extend(_images(item, depth + 1))
        if isinstance(part.get("parallel_message"), dict):
            urls.extend(_images(part["parallel_message"], depth + 1))
    return urls


def current_images(event) -> list[str]:
    primary = str(getattr(event, "image_url", "") or "").strip()
    part = {"attachments": getattr(event, "attachments", None)}
    if not has_quote(event):
        part["msg_elements"] = _elements(event)
        part["parallel_message"] = getattr(event, "parallel_message", None)
    urls = ([primary] if primary else []) + _images(part)
    return list(dict.fromkeys(urls))[:8]


def _parse(parts: list[dict]) -> Quote:
    urls = list(dict.fromkeys(url for p in parts for url in _images(p)))[:8]
    text = "\n".join(p["content"] for p in parts if isinstance(p.get("content"), str))
    text = re.sub(r"<@!?[\w-]+>", "", text)
    text = re.sub(r"(\[(?:图片|语音|视频|文件)\])https?://[^\s<>]+", r"\1", text)
    media_urls = [
        unescape(str(item[key]))
        for part in parts for item in _items(part.get("attachments"))
        for key in ("voice_wav_url", "url") if item.get(key)
    ]
    for url in [*urls, *media_urls]:
        text = text.replace(url, "").replace(url.replace("&", "&amp;"), "")
    missing = not urls and (
        any(label in text for label in _IMAGE_LABELS)
        or any(str(p.get("message_type")) == "7" for p in parts)
    )
    text = text.replace("<>", "").strip()
    if text in _IMAGE_LABELS:
        text = ""
    if len(text) > 4096:
        text = text[:4096] + "…[引用过长，已截断]"
    return Quote(text, urls, missing)


def _lookup(event, ref: str, msg_id: str) -> Quote | None:
    from core.application import get_app

    appid = getattr(event, "appid", "")
    app = get_app()
    bot = app.get_bot(appid) if app and appid else None
    if not bot:
        return None
    group = bool(getattr(event, "is_group", False))
    chat_id = getattr(event, "group_id" if group else "user_id", "")
    if not chat_id or (not group and not getattr(event, "is_direct", False)):
        return None
    field = "reference_id" if ref else "message_id"
    scope = "group_id = ?" if group else "user_id = ? AND COALESCE(group_id, '') = ''"
    sql = (
        f"SELECT content, raw_message FROM log WHERE {field} = ? AND {scope} "
        "ORDER BY id DESC LIMIT 1"
    )
    for offset in range(3):
        day = (date.today() - timedelta(days=offset)).isoformat()
        rows = bot.log_service.query("message", sql, (ref or msg_id, chat_id), date=day)
        if not rows:
            continue
        row = rows[0]
        try:
            raw = json.loads(row.get("raw_message") or "{}")
        except (ValueError, TypeError):
            raw = {}
        data = raw.get("d", raw) if isinstance(raw, dict) else {}
        data = data if isinstance(data, dict) else {}
        # 只取原消息一层，避免继续跟踪其引用，或传递日志中的鉴权字段。
        return _parse(
            [
                {
                    "content": data.get("content") or row.get("content", ""),
                    "attachments": data.get("attachments"),
                }
            ]
        )
    return None


async def resolve(event) -> Quote | None:
    if not has_quote(event):
        return None
    ref, msg_id = _reference(event)
    parts = _elements(event)
    original = _raw(event).get("referenced_message")
    if isinstance(original, dict):
        parts = [original]
    elif ref and any(p.get("msg_idx") for p in parts):
        parts = [p for p in parts if unquote(str(p.get("msg_idx"))) == ref]
    parallel = getattr(event, "parallel_message", None) or _raw(event).get(
        "parallel_message"
    )
    nodes = _items(parallel.get("msg_nodes")) if isinstance(parallel, dict) else []
    quote = _parse(parts)
    if not quote.urls and nodes and (not quote.text or quote.missing_image):
        alt = _parse(nodes)
        if alt.urls or not quote.text:
            quote = alt
    if (ref or msg_id) and (quote.missing_image or not (quote.urls or quote.text)):
        try:
            found = await asyncio.to_thread(_lookup, event, ref, msg_id)
            if found and (found.urls or found.text):
                return found
        except Exception as exc:
            _log.warning("查询引用消息失败 (%s)", type(exc).__name__)
    return quote
