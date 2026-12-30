"""今日密码: 三角洲行动每日密码查询"""

__plugin_meta__ = {
    "name": "三角洲今日密码",
    "author": "冷曦",
    "description": "三角洲行动每日密码查询，支持详细地图显示",
    "version": "1.0.4",
}


import asyncio
import json
import os
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import aiohttp

from core.plugin.decorators import handler, on_unload

if TYPE_CHECKING:
    from core.plugin.context import PluginContext

    ctx: PluginContext
else:
    from core.plugin.context import ctx

_API = "https://i.elaina.vin/api/三角洲/密码/"
_CONFIG_FILE = "三角洲今日密码.local.yaml"
ctx.ensure_config(
    {"api_key": ""},
    filename=_CONFIG_FILE,
    comments={"api_key": "填写 i.elaina.vin 的 API 密钥，无需添加 Bearer 前缀"},
)
_EMOJI = {
    "零号大坝": "🏞️",
    "长弓溪谷": "🏹",
    "巴克什": "🏜️",
    "航天基地": "🚀",
    "潮汐监狱": "🏢",
    "AZ3核电站": "☢️",
    "AZ3": "☢️",
}
_TIMEOUT = aiohttp.ClientTimeout(total=10)
_DIR = ctx.get_data_path("jrmm")
os.makedirs(_DIR, exist_ok=True)

# 内存缓存: (date_str, data, fetch_time)
_cache: tuple = ("", None, 0.0)
_session: aiohttp.ClientSession | None = None


async def _http():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=_TIMEOUT)
    return _session


@on_unload
async def _cleanup():
    global _session
    if _session and not _session.closed:
        await _session.close()
    _session = None


def _pw(data):
    return {
        i["name"]: i["password"]
        for i in (data or [])
        if i.get("name") and i.get("password")
    }


def _is_stale(data, ypw):
    return ypw and any(ypw.get(n) == p for n, p in _pw(data).items())


def _read_sync(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_sync(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


async def _get_data(event):
    global _cache
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    # 内存缓存命中 (同一天 & 非凌晨刷新窗口期)
    if _cache[0] == today and _cache[1] and not (now.hour == 0 and now.minute < 30):
        return _cache[1]

    # 磁盘缓存
    yesterday_path = os.path.join(
        _DIR, f"{(now - timedelta(days=1)).strftime('%Y-%m-%d')}.json"
    )
    today_path = os.path.join(_DIR, f"{today}.json")
    ypw = _pw(await asyncio.to_thread(_read_sync, yesterday_path))

    if not (now.hour == 0 and now.minute < 30):
        cached = await asyncio.to_thread(_read_sync, today_path)
        if cached and not _is_stale(cached, ypw):
            _cache = (today, cached, 0.0)
            return cached

    # 仅在需要请求接口时读取当前密钥，修改配置后无需重载插件。
    config = await ctx.read_config_async(_CONFIG_FILE)
    api_key = config.get("api_key") if isinstance(config, dict) else None
    if not isinstance(api_key, str) or not api_key.strip():
        await event.reply(
            f"<@{event.user_id}> 请联系管理员在 data/{_CONFIG_FILE} 中填写 api_key。"
        )
        return None

    try:
        s = await _http()
        # 禁止重定向，避免将自定义密钥请求头转发给其他站点。
        async with s.get(
            _API, headers={"X-API-Key": api_key.strip()}, allow_redirects=False
        ) as r:
            status = r.status
            body = await r.json(content_type=None) if status == 200 else {}
    except (TimeoutError, aiohttp.ClientError, ValueError):
        await event.reply(f"<@{event.user_id}> 获取密码失败，请稍后重试。")
        return None

    if not isinstance(body, dict):
        body = {}
    if (
        status in (401, 403)
        or str(body.get("status")) in ("401", "403")
        or body.get("code") == "key_required"
    ):
        await event.reply(
            f"<@{event.user_id}> 今日密码接口鉴权失败，请联系管理员检查 API 密钥。"
        )
        return None
    if body.get("status") != "success" or "data" not in body:
        await event.reply(f"<@{event.user_id}> 获取密码失败，请稍后重试。")
        return None
    data = body["data"]

    if _is_stale(data, ypw):
        await event.reply(f"<@{event.user_id}> 今日密码暂未出炉，预计0点20分更新")
        return None

    # 写入缓存
    _cache = (today, data, 0.0)
    if data:
        asyncio.get_event_loop().call_soon(
            lambda: asyncio.create_task(
                asyncio.to_thread(_write_sync, today_path, data)
            )
        )
    return data


def _fmt(data, detailed=False):
    if not data:
        return "📝 今日密码 📝\n\n暂无密码数据，预计0点10分前更新\n"
    parts = [f"📝 {'详细' if detailed else ''}今日密码 📝\n\n"]
    for item in data:
        name, pwd = item.get("name", ""), item.get("password", "")
        if not (name and pwd):
            continue
        parts.append(f"{_EMOJI.get(name, '')} **{name}**: {pwd}\n")
        if detailed and (loc := item.get("location")):
            parts.append(f"位置: {loc}\n")
        if detailed and (img := item.get("image")):
            parts.append(f"![三角洲 #1000px #500px]({img})")
        parts.append("\n")
    return "".join(parts)


_DETAIL_BTN = [[{"text": "🔍 查看详细地址图片", "data": "/详细今日密码"}]]


@handler(r"^(详细)?今日密码$", name="今日密码", desc="查看三角洲今日密码")
async def password_handler(event, match):
    if data := await _get_data(event):
        detailed = bool(match.group(1))
        kw = {} if detailed else {"buttons": _DETAIL_BTN}
        await event.reply(_fmt(data, detailed=detailed), **kw)
