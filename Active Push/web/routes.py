"""Web 面板接口 (register_route, 复用后台登录 token 鉴权)"""

import asyncio
import json
import sqlite3

from aiohttp import web

from core.plugin.web_pages import register_route

from ..services import broadcast as push
from ..storage import repository as store

API_PREFIX = "/api/ext/broadcast"
_MODES = {"group", "private"}


def _json(data, status=200):
    return web.json_response(
        data, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False)
    )


def _ok(data=None, message=""):
    r = {"success": True}
    if data is not None:
        r["data"] = data
    if message:
        r["message"] = message
    return _json(r)


def _fail(msg, status=200):
    return _json({"success": False, "message": msg}, status=status)


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


def _mode(value):
    value = str(value or "").strip()
    return value if value in _MODES else ""


async def api_get_config(request):
    """首屏只读取编辑器所需的数据，不等待群或好友统计。"""
    cfg = await asyncio.to_thread(store.get_config)
    return _ok(
        {
            "config": cfg,
            "bots": push.list_bots(),
            "jobs": {
                mode: push.get_broadcast_status(mode) for mode in ("group", "private")
            },
        }
    )


async def _panel_data(request, *, records=False):
    mode = _mode(request.query.get("mode"))
    if not mode:
        return _fail("推送模式错误", status=400)
    appid = request.query.get("appid")
    if appid is None:
        cfg = await asyncio.to_thread(store.get_mode_config, mode)
        appid = cfg.get("push_appid", "")
    bot = push._get_bot(appid)
    if bot is None:
        return _fail("所选机器人未启动或不存在")
    try:
        if records:
            rows = await asyncio.to_thread(store.get_sent_records, push._bot_appid(bot), mode)
            return _ok(rows)
        return _ok(await asyncio.to_thread(push.get_target_counts, bot, mode))
    except RuntimeError as exc:
        return _fail(str(exc))
    except (sqlite3.Error, OSError) as exc:
        push.log.warning(f"读取{mode}推送面板数据失败: {exc}")
        return _fail("推送数据暂时不可用，请稍后重试")


async def api_get_stats(request):
    return await _panel_data(request)


async def api_get_records(request):
    return await _panel_data(request, records=True)


async def api_save_config(request):
    body = await _body(request)
    mode = _mode(body.get("mode"))
    if not mode:
        return _fail("推送模式错误", status=400)
    data = body.get("data")
    if not isinstance(data, dict):
        return _fail("数据格式错误", status=400)
    updates: dict[str, object] = {}
    if "test_target" in data:
        target_id = str(data["test_target"] or "").strip()
        if target_id and not target_id.replace("-", "").replace("_", "").isalnum():
            return _fail("测试目标 openid 格式不正确")
        updates["test_target"] = target_id
    if "push_appid" in data:
        updates["push_appid"] = str(data["push_appid"] or "").strip()
    if "send_rate" in data:
        updates["send_rate"] = data["send_rate"]
    elif "interval" in data or "concurrency" in data:
        return _fail("发送频率设置已更新，请刷新面板后重试", status=400)
    if "buttons" in data:
        btns = data["buttons"]
        if btns in (None, ""):
            btns = []
        if not isinstance(btns, list):
            return _fail("按钮配置需为 JSON 数组")
        updates["buttons"] = btns
    if "content" in data:
        updates["content"] = str(data["content"] or "")
    if "templates" in data:
        updates["templates"] = data["templates"]
    try:
        await asyncio.to_thread(store.save_config, mode, updates)
    except ValueError as error:
        return _fail(str(error), status=400)
    return _ok(message="已保存")


async def api_test_send(request):
    body = await _body(request)
    mode = _mode(body.get("mode"))
    if not mode:
        return _fail("推送模式错误", status=400)
    content = str(body.get("content") or "").strip()
    if not content:
        return _fail("消息内容不能为空")
    ok, msg = await push.send_to_test_target(mode, content, source="web")
    return _ok(message=msg) if ok else _fail(msg)


async def api_broadcast(request):
    body = await _body(request)
    mode = _mode(body.get("mode"))
    if not mode:
        return _fail("推送模式错误", status=400)
    content = str(body.get("content") or "").strip()
    if not content:
        return _fail("消息内容不能为空")
    result = push.start_broadcast(
        mode,
        content,
        source="web",
        continue_only=bool(body.get("continue_only")),
    )
    if not result.get("ok"):
        return _fail(result.get("message", "推送失败"))
    return _ok(push.get_broadcast_status(mode), message=result.get("message", ""))


async def api_broadcast_status(request):
    mode = _mode(request.query.get("mode", "group"))
    if not mode:
        return _fail("推送模式错误", status=400)
    return _ok(push.get_broadcast_status(mode))


async def api_clear_records(request):
    body = await _body(request)
    mode = _mode(body.get("mode"))
    if not mode:
        return _fail("推送模式错误", status=400)
    cfg = await asyncio.to_thread(store.get_mode_config, mode)
    bot = push._get_bot(cfg.get("push_appid", ""))
    if bot is None:
        return _fail("没有可用的机器人")
    count = await asyncio.to_thread(
        store.clear_sent_targets, push._bot_appid(bot), mode
    )
    return _ok({"deleted": count}, message=f"已删除 {count} 条已推送记录")


def register_routes():
    register_route("GET", API_PREFIX + "/config", api_get_config)
    register_route("GET", API_PREFIX + "/stats", api_get_stats)
    register_route("GET", API_PREFIX + "/records", api_get_records)
    register_route("POST", API_PREFIX + "/save", api_save_config)
    register_route("POST", API_PREFIX + "/test", api_test_send)
    register_route("POST", API_PREFIX + "/broadcast", api_broadcast)
    register_route("GET", API_PREFIX + "/broadcast/status", api_broadcast_status)
    register_route("POST", API_PREFIX + "/records/clear", api_clear_records)
