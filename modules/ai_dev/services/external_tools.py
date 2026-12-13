"""外部会话可调用的框架管理操作。"""

import asyncio
import base64
import contextlib
import os
import re
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

from core.base.config import cfg
from core.message.response import extract_message_id, extract_reference_id
from core.message.sender import MSG_TYPE_MARKDOWN, MSG_TYPE_TEXT
from core.plugin.bot_scope import (
    current_allowed_bots,
    current_plugin_scope,
    use_plugin_scope,
)

from ..runtime import LEGACY_PLUGIN_NAME, MODULE_NAME
from .external_panel import TOOLS as PANEL_TOOLS
from .external_schema import (
    APPID,
    BOOL,
    DATE,
    NAME,
    OPENID,
    OperationError,
    Tool,
    array,
    choices,
    integer,
    string,
)


_SETTINGS = {
    "web.framework_name": (str, "Elaina"),
    "web.pc_title_suffix": (str, "仪表盘"),
    "web.login_title_suffix": (str, "面板"),
    "statistics.enabled": (bool, True),
    "statistics.schedule_hour": (int, 4),
    "statistics.schedule_minute": (int, 0),
    "logging.wal_mode": (bool, True),
    "logging.record_raw_message": (bool, True),
    "logging.insert_interval": (int, 2),
    "logging.batch_size": (int, 0),
    "logging.retention_days": (int, 5),
}

_SETTING_LIMITS = {
    "statistics.schedule_hour": (0, 23),
    "statistics.schedule_minute": (0, 59),
    "logging.insert_interval": (0, 3600),
    "logging.batch_size": (0, 100000),
    "logging.retention_days": (0, 3650),
}

_BOT_SETTINGS = (
    "message.use_markdown",
    "message.button_enter_to_send",
    "message.interaction_explicit_only",
    "message.send_default_response",
    "message.send_error_response",
    "message.suppress_bot_system_reply",
    "non_at_message.enabled",
    "non_at_message.ignore_at_other_bot",
    "non_at_message.ignore_at_other_user",
    "non_at_message.ignore_bot_sender",
    "non_at_message.quiet_at_self",
    "non_at_message.strip_bot_name_at",
    "maintenance.enabled",
    "welcome.group_welcome",
    "welcome.new_user_welcome",
    "welcome.friend_add_message",
    "blacklist.reply",
)


def _app():
    from core.application import get_app

    app = get_app()
    if app is None:
        raise OperationError("框架未就绪", 503)
    return app


async def _framework_status():
    app = _app()
    return {
        "status": "running",
        "running_bots": len(app._bots),
        "loaded_plugins": len(app.plugin_manager.plugins),
        "handlers": app.plugin_manager.handler_count,
        "running_modules": sum(
            item["enabled"] for item in app.module_manager.list_modules()
        ),
    }


async def _framework_metrics():
    import psutil
    from core.base.metrics import snapshot

    process = psutil.Process()
    return {
        "memory_bytes": process.memory_info().rss,
        "threads": process.num_threads(),
        "metrics": snapshot(),
    }


async def _update_environment():
    from web.tools._updater.mirror import is_docker

    return {"docker": is_docker(), "writable": os.access(_app()._base_dir, os.W_OK)}


async def _recent_logs(log_type, appid=None):
    from web.api import _query_recent_log

    if log_type in {"message", "lifecycle"}:
        if appid is None:
            raise OperationError("消息和群事件日志需要指定 appid")
        _running_bot(appid)
    elif appid is not None:
        raise OperationError("框架全局日志不接受 appid")
    records = await asyncio.to_thread(_query_recent_log, log_type, appid or "")
    fields = (
        "id",
        "timestamp",
        "appid",
        "level",
        "source",
        "module_type",
        "module_name",
        "type",
        "direction",
    )
    return {
        "log_type": log_type,
        "logs": [
            {key: row[key] for key in fields if key in row} for row in records[-50:]
        ],
    }


async def _get_web_page_list():
    from core.plugin.web_pages import get_pages

    return {
        "pages": [
            {key: page[key] for key in ("key", "label", "source", "source_name")}
            for page in get_pages()
        ]
    }


async def _list_bots():
    from web.tools._bots import running_bot_payload

    running = _app()._bots
    bots = []
    for config in cfg.get_bot_configs():
        if not config.get("appid") or not config.get("secret"):
            continue
        appid = str(config["appid"])
        instance = running.get(appid)
        status = running_bot_payload(appid, instance) if instance else {}
        bots.append(
            {
                "appid": appid,
                "name": status.get("name", appid),
                "enabled": bool(config.get("enabled", True)),
                "running": instance is not None,
                "connection_status": status.get("connection_status", "未启动"),
            }
        )
    return {"bots": bots}


async def _set_bot_enabled(appid, enabled):
    config = cfg.get_bot_config(appid)
    if not config or not config.get("secret"):
        raise OperationError("机器人不存在或不在 AI 开发的机器人绑定范围内", 404)
    registry = _app().bot_registry
    if registry is None:
        raise OperationError("机器人管理器未就绪", 503)
    if not await asyncio.to_thread(cfg.set_bot_setting, appid, "enabled", enabled):
        raise OperationError("机器人不存在或不在 AI 开发的机器人绑定范围内", 404)
    # 校验目标时保留插件绑定；全局同步任务必须看到所有已配置的机器人。
    with use_plugin_scope(None):
        try:
            await registry._sync(report_appid=appid)
        except RuntimeError:
            raise OperationError(
                "配置已保存，机器人同步未完成，请查询机器人状态", 503
            ) from None
    return {"appid": appid, "enabled": enabled}


def _running_bot(appid):
    bot = _app().get_bot(appid)
    if bot is None:
        raise OperationError("机器人未启动或不在 AI 开发的机器人绑定范围内", 404)
    return bot


async def _get_bot_statistics(appid):
    bot = _running_bot(appid)
    summary = await asyncio.to_thread(bot.log_service.message_statistics)
    return {
        key: summary[key]
        for key in (
            "total_messages",
            "private_messages",
            "received_messages",
            "sent_messages",
            "active_users",
            "active_groups",
            "pending",
        )
    }


async def _send_qq_message(
    appid,
    target_type,
    target_id,
    text,
    message_id=None,
    format="text",
    event_id=None,
    quote_message_id=None,
):
    if target_type not in {"group", "private"} or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,128}", target_id
    ):
        raise OperationError("目标必须是 group 或 private，并提供有效的 QQ OpenID")
    if not text.strip() or len(text) > 2000:
        raise OperationError("消息必须包含 1–2000 个字符")
    bot = _running_bot(appid)
    send = (
        bot.sender.send_to_group if target_type == "group" else bot.sender.send_to_user
    )
    mode = MSG_TYPE_MARKDOWN if format == "markdown" else MSG_TYPE_TEXT
    options = await _send_options(
        bot, target_type, target_id, message_id, event_id, quote_message_id
    )
    ok, data, _ = await send(target_id, text, msg_type=mode, **options)
    return _send_result(ok, data)


def _send_result(ok, data):
    if not ok:
        raise OperationError("QQ 拒绝了消息，请在框架面板查看发送日志", 502)
    return {
        "sent": True,
        "message_id": extract_message_id(data) or None,
        "reference_id": extract_reference_id(data) or None,
    }


async def _send_options(
    bot, target_type, target_id, message_id, event_id, quote_message_id
):
    if message_id and event_id:
        raise OperationError("消息回复 ID 和事件 ID 只能提供一个")
    options = {"msg_id": message_id, "event_id": event_id}
    if quote_message_id:
        chat_type = "group" if target_type == "group" else "user"
        await bot.log_service._flush_type("message")
        row = await asyncio.to_thread(
            _find_qq_message,
            bot,
            chat_type,
            target_id,
            quote_message_id,
            by_reference=quote_message_id.startswith("REFIDX_"),
        )
        ref = row.get("reference_id") if row and not row["recalled"] else None
        if not ref:
            raise OperationError("当前会话找不到可引用的消息", 404)
        options["message_reference_id"] = ref
    return options


async def _send_qq_image(
    appid,
    target_type,
    target_id,
    image,
    text="",
    message_id=None,
    event_id=None,
    quote_message_id=None,
):
    from web.tools._message.media import _send_text_with_image

    try:
        data = base64.b64decode(image, validate=True)
    except ValueError:
        raise OperationError("图片必须为标准 base64 文本") from None
    if not (
        data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a"))
        or data.startswith(b"RIFF")
        and data[8:12] == b"WEBP"
    ):
        raise OperationError("仅支持 PNG、JPEG、GIF 或 WebP 图片")
    bot = _running_bot(appid)
    options = await _send_options(
        bot, target_type, target_id, message_id, event_id, quote_message_id
    )
    target = _message_target(target_type, target_id)
    ok, result, payload = await _send_text_with_image(
        bot.sender, text, data, **target, **options
    )
    return _finish_rich_message(
        bot, target, ok, result, payload, f"[图片] {text}".rstrip()
    )


def _message_target(target_type, target_id):
    return {"group_id" if target_type == "group" else "user_id": target_id}


def _finish_rich_message(bot, target, ok, data, payload, display):
    from web.tools._message.media import _media_endpoints

    result = _send_result(ok, data)
    _, endpoint = _media_endpoints(target.get("group_id"), target.get("user_id"))
    with contextlib.suppress(Exception):
        bot.sender._log_push(endpoint, payload, display, data)
    return result


async def _send_qq_attachment(
    appid,
    target_type,
    target_id,
    file_type,
    file_name,
    content,
    message_id=None,
    event_id=None,
    quote_message_id=None,
):
    from web.tools._message.media import _send_media_bytes

    try:
        data = base64.b64decode(content, validate=True)
    except ValueError:
        raise OperationError("附件必须为标准 base64 文本") from None
    if not data:
        raise OperationError("附件内容为空")
    bot = _running_bot(appid)
    options = await _send_options(
        bot, target_type, target_id, message_id, event_id, quote_message_id
    )
    kind = {"video": 2, "audio": 3, "file": 4}[file_type]
    target = _message_target(target_type, target_id)
    ok, result, payload = await _send_media_bytes(
        bot.sender, data, file_type=kind, file_name=file_name, **target, **options
    )
    return _finish_rich_message(
        bot, target, ok, result, payload, f"[{file_type}] {file_name}"
    )


async def _get_robot_info(appid):
    from web.tools._bots import running_bot_payload

    bot = _running_bot(appid)
    data = running_bot_payload(appid, bot)
    return {
        key: data[key]
        for key in (
            "appid",
            "name",
            "robot_qq",
            "connection_type",
            "connection_status",
            "connected",
        )
    }


def _chat_page(bot, cache_root, chat_type, search, page, page_size):
    from web.tools._message.chat_index import chat_snapshot
    from web.tools._message.query import _chat_rows

    store = bot.log_service
    today = date.today().isoformat()
    with chat_snapshot(
        store._resolve_db_path("message", today),
        cache_root,
        chat_type,
        search.lower(),
        lambda ids: _bot_nicknames(store, ids),
        store._resolve_db_path("data"),
    ) as snapshot:
        if not snapshot:
            return [], 0, 1, False
        conn, source, params, indexing = snapshot
        total = conn.execute("SELECT count(*)" + source, params).fetchone()[0]
        page = min(page, max((total + page_size - 1) // page_size, 1))
        rows = conn.execute(
            "SELECT c.chat_id,c.last_time,c.last_id,c.msg_count"
            + source
            + " ORDER BY c.last_time DESC,c.last_id DESC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        )
        return list(_chat_rows(rows, bot.appid, bot, today)), total, page, indexing


async def _get_chats(appid, chat_type, search="", page=1, page_size=50):
    bot = _running_bot(appid)
    flushed = await bot.log_service._flush_type("message")
    cache_root = Path(_app()._base_dir) / "data" / "web" / "message_chats"
    items, total, page, indexing = await asyncio.to_thread(
        _chat_page, bot, cache_root, chat_type, search, page, page_size
    )
    return {
        "chats": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "indexing": indexing or not flushed,
    }


async def _get_chat_history(
    appid, chat_type, chat_id, cursor="", before_date="", limit=60
):
    from web.tools._message.history import query_page

    bot = _running_bot(appid)
    flushed = await bot.log_service._flush_type("message")
    try:
        rows, next_cursor, oldest, more = await asyncio.to_thread(
            query_page,
            chat_type,
            chat_id,
            appid,
            cursor=cursor,
            before_date=before_date,
            limit=limit,
            include_raw=False,
        )
    except (ValueError, OverflowError):
        raise OperationError("无效的历史日期或分页游标") from None
    return {
        "messages": [_message_view(row, row["_date"], row["_kind"]) for row in rows],
        "last_msg_id": await asyncio.to_thread(_last_reply_id, bot, chat_type, chat_id)
        if not cursor and not before_date
        else "",
        "next_cursor": next_cursor,
        "oldest_date": oldest,
        "has_more": more,
        "pending": not flushed,
    }


def _message_view(row, day, kind="message"):
    fields = (
        "id",
        "timestamp",
        "user_id",
        "direction",
        "content",
        "message_id",
        "reference_id",
        "recalled",
        "type",
    )
    return {
        "kind": kind,
        "date": day,
        **{key: row[key] for key in fields if key in row},
    }


def _last_reply_id(bot, chat_type, chat_id):
    from web.tools._message.history import _chat_where, _read

    where, params = _chat_where(chat_type, chat_id)
    rows = _read(
        bot,
        "message",
        date.today().isoformat(),
        f"SELECT message_id FROM log WHERE {where} AND direction!='send' AND message_id!='' AND COALESCE(raw_message,'')!='[recalled]' ORDER BY id DESC LIMIT 1",
        params,
    )
    return rows[0]["message_id"] if rows else ""


def _message_date(day):
    try:
        result = date.fromisoformat(day) if day else date.today()
    except ValueError:
        raise OperationError("不是有效的日历日期") from None
    if result > date.today():
        raise OperationError("消息日期不能晚于今天")
    return result


def _find_qq_message(
    bot, chat_type, chat_id, message_id, day=None, *, by_reference=False
):
    from web.tools._message.history import _COLS, _chat_where, _read

    start = _message_date(day)
    where, params = _chat_where(chat_type, chat_id)
    column = "reference_id" if by_reference else "message_id"
    sql = (
        f"SELECT {_COLS} FROM log WHERE {where} AND {column}=? ORDER BY id DESC LIMIT 1"
    )
    for offset in range(1 if day else 31):
        current = (start - timedelta(days=offset)).isoformat()
        rows = _read(
            bot, "message", current, sql, (*params, message_id), include_raw=False
        )
        if rows:
            return _message_view(rows[0], current)
    return None


async def _get_qq_message(appid, chat_type, chat_id, message_id, date=None):
    bot = _running_bot(appid)
    flushed = await bot.log_service._flush_type("message")
    row = await asyncio.to_thread(
        _find_qq_message, bot, chat_type, chat_id, message_id, date
    )
    if row is None:
        if not flushed:
            raise OperationError("消息记录尚未写入，请稍后查询", 503)
        raise OperationError("在该会话的查询日期内找不到这条消息", 404)
    return {"message": row}


def _search_messages(bot, chat_type, chat_id, keyword, day, page, page_size):
    from web.tools._message.history import _COLS, _chat_where, _read

    where, params = _chat_where(chat_type, chat_id)
    sql = f"SELECT {_COLS} FROM log WHERE {where} AND instr(lower(content),lower(?))>0 ORDER BY timestamp DESC,id DESC LIMIT ? OFFSET ?"
    rows = _read(
        bot,
        "message",
        day,
        sql,
        (*params, keyword, page_size + 1, (page - 1) * page_size),
        include_raw=False,
    )
    return {
        "messages": [_message_view(row, day) for row in rows[:page_size]],
        "date": day,
        "page": page,
        "has_more": len(rows) > page_size,
    }


async def _search_chat_messages(
    appid, chat_type, chat_id, keyword, date=None, page=1, page_size=50
):
    bot = _running_bot(appid)
    day = _message_date(date).isoformat()
    if not keyword.strip():
        raise OperationError("搜索关键词不能为空")
    await bot.log_service._flush_type("message")
    return await asyncio.to_thread(
        _search_messages, bot, chat_type, chat_id, keyword, day, page, page_size
    )


def _mark_history_recalled(bot, chat_type, chat_id, message_id, day):
    from web.tools._message.history import _chat_where

    store = bot.log_service
    path = store._resolve_db_path("message", day)
    if not Path(path).is_file():
        return False
    where, params = _chat_where(chat_type, chat_id)
    with store._transaction(path, "message") as conn:
        row = conn.execute(
            f"UPDATE log SET raw_message='[recalled]' WHERE {where} AND message_id=?",
            (*params, message_id),
        )
        return row.rowcount > 0


async def _recall_qq_message(appid, chat_type, chat_id, message_id, date=None):
    bot = _running_bot(appid)
    if date:
        _message_date(date)
    row = None
    with contextlib.suppress(Exception):
        await bot.log_service._flush_type("message")
        row = await asyncio.to_thread(
            _find_qq_message, bot, chat_type, chat_id, message_id, date
        )
    if row and row["recalled"]:
        return {"recalled": True, "message_id": message_id, "history_updated": True}
    prefix = "groups" if chat_type == "group" else "users"
    remote_id = chat_id
    if chat_type == "user" and cfg.get_bot_setting(
        appid, "identity.use_union_id_for_group", False
    ):
        remote_id = await bot.log_service.resolve_c2c_openid(chat_id)
    ok, _ = await bot.sender.delete(
        f"/v2/{prefix}/{quote(remote_id, safe='')}/messages/{quote(message_id, safe='')}"
    )
    if not ok:
        raise OperationError("QQ 未接受撤回请求，请检查机器人权限和消息状态", 502)
    updated = False
    with contextlib.suppress(Exception):
        if row is None:
            await bot.log_service._flush_type("message")
            row = await asyncio.to_thread(
                _find_qq_message, bot, chat_type, chat_id, message_id, date
            )
        if row:
            updated = await bot.log_service._run_io(
                _mark_history_recalled, bot, chat_type, chat_id, message_id, row["date"]
            )
    return {"recalled": True, "message_id": message_id, "history_updated": updated}


def _bot_nicknames(store, user_ids):
    if not user_ids:
        return {}
    marks = ",".join("?" for _ in user_ids)
    rows = store.query_data(
        f"SELECT user_id,name FROM users WHERE user_id IN ({marks})", tuple(user_ids)
    )
    return {row["user_id"]: row["name"] for row in rows if row.get("name")}


async def _get_nicknames(appid, user_ids):
    bot = _running_bot(appid)
    return {
        "nicknames": await asyncio.to_thread(_bot_nicknames, bot.log_service, user_ids)
    }


async def _get_statistics(appid, view="core", day=None, days=None):
    from web.tools._stats import gather

    _running_bot(appid)
    views = {
        "overview": gather._gather_stats,
        "core": gather._gather_core,
        "summary": gather._gather_summary,
        "active": gather._gather_active,
        "top": gather._gather_top,
        "events": gather._gather_events,
    }
    if (day and view not in views) or (days is not None and view != "chart"):
        raise OperationError("该统计视图不支持所选日期参数")
    if view == "totals":
        return await asyncio.to_thread(gather._gather_totals, appid)
    if view == "hourly":
        return await asyncio.to_thread(gather._gather_hourly_statistics_sync, appid)
    if view == "chart":
        return await asyncio.to_thread(gather._gather_chart_sync, days or 7, appid)
    try:
        parsed = date.fromisoformat(day) if day else date.today()
    except ValueError:
        raise OperationError("不是有效的日历日期") from None
    if parsed > date.today():
        raise OperationError("统计日期不能晚于今天")
    return await asyncio.to_thread(
        views[view],
        "" if view == "overview" and day is None else parsed.isoformat(),
        appid,
    )


_DATA_TABLES = {
    "users": ("user_id", "name", "state"),
    "members": ("user_id",),
    "groups_users": (
        "group_id",
        "group_name",
        "group_member_num",
        "in_group",
        "is_admin",
    ),
    "group_members": ("group_id", "user_id", "member_role", "last_active"),
}


async def _list_bot_data_tables(appid):
    _running_bot(appid)
    return {"tables": _DATA_TABLES}


async def _query_bot_data(appid, table, page=1, page_size=50, lookup=None, search=None):
    bot = _running_bot(appid)
    fields = _DATA_TABLES[table]
    conditions, params = [], []
    if lookup is not None:
        conditions.append(f"{fields[0]} = ?")
        params.append(lookup)
    if search:
        searchable = tuple(
            key
            for key in fields
            if key in ("user_id", "name", "group_id", "group_name", "member_role")
        )
        conditions.append(
            "("
            + " OR ".join(f"instr(lower({key}), lower(?)) > 0" for key in searchable)
            + ")"
        )
        params.extend([search] * len(searchable))
    condition = " WHERE " + " AND ".join(conditions) if conditions else ""
    column_order = ", ".join(fields[:2] if table == "group_members" else fields[:1])
    query = f"SELECT {', '.join(fields)} FROM {table}{condition} ORDER BY {column_order} LIMIT ? OFFSET ?"
    rows = await asyncio.to_thread(
        bot.log_service.query_data,
        query,
        (*params, page_size + 1, (page - 1) * page_size),
    )
    return {
        "table": table,
        "rows": rows[:page_size],
        "page": page,
        "has_more": len(rows) > page_size,
    }


def _delete_row(store, table, keys):
    path = store._resolve_db_path("data")
    if not Path(path).is_file():
        return 0
    fields = _DATA_TABLES[table][: len(keys)]
    with store._transaction(path, "data") as conn:
        where = " AND ".join(f"{field}=?" for field in fields)
        return conn.execute(f"DELETE FROM {table} WHERE {where}", keys).rowcount


async def _delete_bot_data_row(appid, table, lookup, member_id=None):
    bot = _running_bot(appid)
    if (table == "group_members") != (member_id is not None):
        raise OperationError("群成员表需要群 OpenID 和成员 OpenID，其余表只需主键")
    keys = (lookup, member_id) if member_id is not None else (lookup,)
    return {
        "deleted": await bot.log_service._run_io(
            _delete_row, bot.log_service, table, keys
        )
    }


async def _get_group_remark(appid, group_id):
    from web.tools._message.handlers import _load_remarks, _remark_name, _remark_qq

    await _known_group(appid, group_id)
    entry = _load_remarks().get(group_id)
    return {
        "group_id": group_id,
        "remark": _remark_name(entry),
        "group_qq": _remark_qq(entry),
    }


async def _known_group(appid, group_id):
    bot = _running_bot(appid)
    rows = await asyncio.to_thread(
        bot.log_service.query_data,
        "SELECT group_id FROM groups_users WHERE group_id=?",
        (group_id,),
    )
    if not rows:
        raise OperationError("该机器人没有此群的记录", 404)


async def _set_group_remark(appid, group_id, remark="", group_qq=""):
    from web.tools._message.handlers import _load_remarks, _save_remarks

    await _known_group(appid, group_id)
    remarks = dict(_load_remarks())
    if remark or group_qq:
        remarks[group_id] = {"name": remark, "qq": group_qq}
    else:
        remarks.pop(group_id, None)
    _save_remarks(remarks)
    return {"group_id": group_id, "remark": remark, "group_qq": group_qq}


def _plugin_path(manager, name):
    if (
        not name
        or name.startswith((".", "_"))
        or any(char in name for char in "/\\:\0")
    ):
        raise OperationError("插件名必须是单层目录名")
    root = Path(manager._dir).resolve()
    path = root / name
    resolved = path.resolve()
    if (
        resolved != path
        or resolved.name != name
        or not path.is_dir()
        or not any(manager._find_sources(path))
    ):
        raise OperationError("框架内未安装此插件", 404)
    return path


async def _list_plugins():
    manager = _app().plugin_manager
    loaded = manager.plugins
    root = Path(manager._dir).resolve()
    names = set(loaded)
    if root.is_dir():
        names.update(
            entry.name for entry in root.iterdir() if _installed_plugin(manager, entry)
        )
    return {
        "plugins": [
            {
                "name": name,
                "loaded": name in loaded,
                "enabled": name in loaded and loaded[name].enabled,
            }
            for name in sorted(names)
        ]
    }


async def _list_handlers():
    return {"handlers": _app().plugin_manager.get_command_list()}


def _installed_plugin(manager, path):
    return (
        not path.name.startswith((".", "_"))
        and path.is_dir()
        and path.resolve() == path
        and any(manager._find_sources(path))
    )


def _managed_plugin(name):
    manager = _app().plugin_manager
    path = _plugin_path(manager, name)
    scope = current_plugin_scope()
    if name.casefold() == LEGACY_PLUGIN_NAME or (scope and name == scope[1]):
        raise OperationError("请在管理面板处理旧版 AI 开发插件", 403)
    return manager, path


async def _get_plugin_details(name):
    manager = _app().plugin_manager
    folder = _plugin_path(manager, name)
    entry = manager._find_large_entry(folder)
    files = []
    for source in folder.rglob("*.py"):
        parts = source.relative_to(folder).parts
        if source.resolve() != source or any(
            part.startswith((".", "_")) or part == "data" for part in parts
        ):
            continue
        relative = "/".join(parts)
        files.append(
            {
                "file": relative,
                "enabled": not manager.is_plugin_disabled(f"{name}/{relative[:-3]}"),
            }
        )
        if len(files) == 200:
            break
    plugin = manager.plugins.get(name)
    return {
        "name": name,
        "loaded": plugin is not None,
        "enabled": bool(plugin and plugin.enabled),
        "entry": Path(entry).name if entry else None,
        "files": files,
    }


async def _list_plugin_config_files(name):
    manager = _app().plugin_manager
    folder = _plugin_path(manager, name)
    files = []
    for root in (folder / "config", folder / "data"):
        if root.resolve() != root or not root.is_dir():
            continue
        for path in root.iterdir():
            if (
                path.is_file()
                and path.resolve() == path
                and path.suffix in {".yaml", ".yml", ".json", ".toml", ".ini"}
            ):
                files.append(path.relative_to(folder).as_posix())
    return {"name": name, "config_files": sorted(files)}


async def _set_plugin_file_enabled(name, file, enabled):
    manager, folder = _managed_plugin(name)
    parts = file.split("/")
    if any(
        not re.fullmatch(r"[\w -][\w. -]*", part)
        or part.startswith("_")
        or part == "data"
        for part in parts
    ):
        raise OperationError("文件必须是插件目录内的 Python 源文件")
    path = folder.joinpath(*parts)
    if path.suffix != ".py" or path.resolve() != path or not path.is_file():
        raise OperationError("插件文件不存在", 404)
    if str(path) == manager._find_large_entry(folder):
        return await _set_plugin_enabled(name, enabled)
    (manager.enable_plugin if enabled else manager.disable_plugin)(
        f"{name}/{file[:-3]}"
    )
    if name in manager.plugins or (enabled and not manager.is_load_disabled(name)):
        await manager.reload(name, strict=True)
    return {"name": name, "file": file, "enabled": enabled}


async def _get_plugin_bot_bindings():
    return {"plugin_bots": _app().plugin_manager.get_plugin_bots()}


async def _set_plugin_bot_binding(name, appids):
    manager, _ = _managed_plugin(name)
    if current_allowed_bots() is not None:
        raise OperationError("修改绑定需要框架全局机器人权限", 403)
    if any(not cfg.get_bot_config(appid) for appid in appids):
        raise OperationError("机器人必须已配置")
    bindings = manager.get_plugin_bots()
    if appids:
        bindings[name] = list(dict.fromkeys(appids))
    else:
        bindings.pop(name, None)
    manager.set_plugin_bots(bindings)
    return {"name": name, "appids": bindings.get(name, [])}


async def _set_plugin_enabled(name, enabled):
    manager, path = _managed_plugin(name)
    if enabled:
        manager.enable_plugin(name)
        entry = manager._find_large_entry(path)
        if entry:
            manager.enable_plugin(f"{name}/{Path(entry).stem}")
        if name not in manager.plugins and not await manager.reload(name, strict=True):
            raise OperationError("插件启用未完成，请在框架面板查看状态", 409)
    else:
        manager.disable_plugin(name)
        await manager.unload(name)
    return {"name": name, "enabled": enabled}


async def _reload_plugin(name):
    manager, _ = _managed_plugin(name)
    plugin = manager.plugins.get(name)
    if plugin is None or not plugin.enabled:
        raise OperationError("仅支持重载已经启用的插件", 409)
    if not await manager.reload(name, strict=True):
        raise OperationError("插件重载未完成，请在框架面板查看状态", 409)
    return {"name": name, "reloaded": True}


async def _list_modules():
    return {
        "modules": [
            {
                key: item[key]
                for key in (
                    "name",
                    "display_name",
                    "version",
                    "enabled",
                    "persist_enabled",
                )
            }
            for item in _app().module_manager.list_modules()
        ]
    }


async def _set_module_enabled(name, enabled):
    manager = _managed_module(name)
    # 模块生命周期沿用模块自身的上下文，不继承调用方插件的机器人绑定。
    with use_plugin_scope(None):
        if enabled and not await manager.enable(name, _persist=False):
            raise OperationError("模块启用失败，请在框架面板查看日志", 409)
        if not enabled:
            await manager.disable(name, _persist=False)
    if not manager.set_module_enabled_persist(name, enabled):
        raise OperationError("模块运行状态已修改，保存开关失败", 503)
    return {"name": name, "enabled": enabled}


async def _reload_module(name):
    manager = _managed_module(name)
    if not manager.is_enabled(name):
        raise OperationError("模块未启用", 409)
    with use_plugin_scope(None):
        if not await manager.reload(name):
            raise OperationError("模块重载失败，请在框架面板查看日志", 409)
    return {"name": name, "reloaded": True}


def _managed_module(name):
    if name.casefold() == MODULE_NAME.casefold():
        raise OperationError("请在管理面板管理 AI 开发模块自身", 403)
    manager = _app().module_manager
    if not any(item["name"] == name for item in manager.list_modules()):
        raise OperationError("框架内未安装此模块", 404)
    return manager


async def _uninstall_extension(name, extension_type):
    import json
    from web.tools._market.install import TYPE_MODULE, _uninstall_directory
    from web.tools._zipsafe import extension_install_lock

    if extension_type == "plugin":
        _, path = _managed_plugin(name)
        if name in {"system", "alone"}:
            raise OperationError("该目录包含系统插件或多个独立插件", 403)
    else:
        manager = _managed_module(name)
        root = Path(manager._dir).resolve()
        path = root / name
        if path.parent != root or not path.is_dir() or path.resolve() != path:
            raise OperationError("模块目录不在框架安装位置", 403)
    kind = TYPE_MODULE if extension_type == "module" else "plugin"
    async with extension_install_lock(path):
        if path.resolve() != path or any(
            (path / item).resolve() != path / item for item in ("data", "config")
        ):
            raise OperationError("扩展的程序或数据目录包含外部路径", 403)
        with use_plugin_scope(None):
            response = await _uninstall_directory(
                kind, name, str(path), f"{extension_type}/{name}", keep_data=True
            )
    if not json.loads(response.body).get("success"):
        raise OperationError("卸载未完成，请查看管理面板状态", 409)
    if extension_type == "module":
        saved = manager.set_module_enabled_persist(name, False)
        manager.forget_stopped(name)
        if not saved:
            raise OperationError("模块已卸载，保存开关失败", 503)
    return {"name": name, "type": extension_type, "uninstalled": True}


def _configured_bot(appid):
    config = cfg.get_bot_config(appid)
    if not config or not config.get("secret"):
        raise OperationError("机器人不存在或不在 AI 开发的机器人绑定范围内", 404)
    return config


async def _get_bot_settings(appid):
    _configured_bot(appid)
    values = {key: cfg.get_bot_setting(appid, key) for key in _BOT_SETTINGS}
    return {
        "appid": appid,
        "settings": {
            key: value for key, value in values.items() if type(value) is bool
        },
    }


async def _set_bot_setting(appid, key, value):
    _configured_bot(appid)
    if key not in _BOT_SETTINGS:
        raise OperationError("配置项未开放")
    if not await asyncio.to_thread(cfg.set_bot_setting, appid, key, value):
        raise OperationError("机器人不存在或不在 AI 开发的机器人绑定范围内", 404)
    return {"appid": appid, "key": key, "value": value}


async def _get_framework_settings():
    values = {}
    for key, (kind, default) in _SETTINGS.items():
        value = cfg.get("settings", key, default)
        values[key] = value if type(value) is kind else default
    return {"settings": values}


async def _set_framework_setting(key, value):
    if key not in _SETTINGS or type(value) is not _SETTINGS[key][0]:
        raise OperationError("配置项未开放或值类型不正确")
    if isinstance(value, str) and (
        len(value) > 80
        or "${" in value
        or any(char in "<>&" or ord(char) < 32 for char in value)
    ):
        raise OperationError("标题须为不含标记或变量引用的单行文本，最多 80 个字符")
    if key in _SETTING_LIMITS:
        low, high = _SETTING_LIMITS[key]
        if not low <= value <= high:
            raise OperationError(f"配置值必须在 {low}–{high} 之间")
    await asyncio.to_thread(cfg.set_value, "settings", key, value)
    return {
        "key": key,
        "value": value,
        "restart_required": key.startswith(("statistics.schedule_", "logging.")),
    }


async def _restart_framework():
    app = _app()
    if app._stop_event is None or app._stop_event.is_set():
        raise OperationError("框架当前无法重启", 409)
    app._restart_requested = True
    app._stop_event.set()
    return {"restart_requested": True}


_APPID = {"appid": APPID}
_NAME = {"name": NAME}
_PAGE = {"page": integer(1, 1000), "page_size": integer(1, 100)}
_TARGET = {**_APPID, "target_type": choices("group", "private"), "target_id": OPENID}
_CHAT = {**_APPID, "chat_type": choices("group", "user")}
_GROUP = {**_APPID, "group_id": OPENID}
_BOT_TABLE = {**_APPID, "table": choices(*_DATA_TABLES)}
_REPLY_ID = string(256, minLength=1)
_RECALL_ID = string(256, minLength=1, pattern=r"^(?!(?:\.|\.\.)$)[A-Za-z0-9_+.=-]+$")
_SEND_OPTIONS = {
    "message_id": _REPLY_ID,
    "event_id": _REPLY_ID,
    "quote_message_id": _REPLY_ID,
}
_CHAT_ID = {**_CHAT, "chat_id": OPENID}
_ALIASES = ("GET /api/statistics",) + tuple(
    f"GET /api/statistics/{name}"
    for name in (
        "core",
        "summary",
        "active",
        "top",
        "events",
        "totals",
        "hourly",
        "chart",
    )
)

_TOOLS = {
    "framework_status": Tool(
        _framework_status,
        "查看框架与组件运行数量",
        interfaces=("GET /health", "GET /api/system/info"),
    ),
    "framework_metrics": Tool(
        _framework_metrics,
        "读取框架进程资源和运行指标",
        interfaces=("GET /api/system/info",),
    ),
    "recent_logs": Tool(
        _recent_logs,
        "读取最近框架、消息或群事件日志的时间与类别等元数据",
        {"log_type": choices("framework", "error", "console", "message", "lifecycle")},
        _APPID,
        ("GET /api/logs/recent",),
    ),
    "list_web_pages": Tool(
        _get_web_page_list,
        "查看框架已登记的插件面板",
        interfaces=("GET /api/web-pages",),
    ),
    "list_bots": Tool(
        _list_bots,
        "列出机器人及其连接状态",
        interfaces=("GET /api/bots", "GET /api/openapi/menu-panel/bots"),
    ),
    "get_robot_info": Tool(
        _get_robot_info,
        "查询已连接机器人的基本资料",
        _APPID,
        interfaces=("GET /api/robot/info",),
    ),
    "get_bot_statistics": Tool(
        _get_bot_statistics, "读取指定机器人今日消息与活跃数量", _APPID
    ),
    "get_statistics": Tool(
        _get_statistics,
        "查询指定机器人的统计概览、活跃、排行、事件、总量或趋势",
        _APPID,
        {
            "view": choices(
                "overview",
                "core",
                "summary",
                "active",
                "top",
                "events",
                "totals",
                "hourly",
                "chart",
            ),
            "day": DATE,
            "days": integer(1, 30),
        },
        _ALIASES,
    ),
    "set_bot_enabled": Tool(
        _set_bot_enabled,
        "启用或停用已配置的机器人",
        {**_APPID, "enabled": BOOL},
        interfaces=("POST /api/bots/toggle",),
    ),
    "get_bot_settings": Tool(
        _get_bot_settings,
        "查看已配置机器人的可管理消息和行为选项",
        _APPID,
        interfaces=("GET /api/config",),
    ),
    "set_bot_setting": Tool(
        _set_bot_setting,
        "调整单个机器人的消息和行为开关",
        {**_APPID, "key": choices(*_BOT_SETTINGS), "value": BOOL},
        interfaces=("POST /api/config/save",),
    ),
    "send_qq_message": Tool(
        _send_qq_message,
        "主动发送或回复一条 QQ 文本或 Markdown 消息",
        {**_TARGET, "text": string(2000, minLength=1)},
        {**_SEND_OPTIONS, "format": choices("text", "markdown")},
        ("POST /api/message/send",),
    ),
    "send_qq_image": Tool(
        _send_qq_image,
        "发送一张标准 base64 编码的图片，可附文字或用于回复",
        {**_TARGET, "image": string(699052, minLength=4)},
        {**_SEND_OPTIONS, "text": string(2000)},
        ("POST /api/message/send",),
    ),
    "send_qq_attachment": Tool(
        _send_qq_attachment,
        "发送标准 base64 编码的视频、语音或文件",
        {
            **_TARGET,
            "file_type": choices("video", "audio", "file"),
            "file_name": string(128, minLength=1, pattern=r"^[^/\\\x00-\x1f]+$"),
            "content": string(699052, minLength=4),
        },
        _SEND_OPTIONS,
        ("POST /api/message/send",),
    ),
    "recall_qq_message": Tool(
        _recall_qq_message,
        "使用 QQ 消息 ID 撤回指定会话的一条消息",
        {**_CHAT_ID, "message_id": _RECALL_ID},
        {"date": DATE},
        ("POST /api/message/recall",),
    ),
    "list_chats": Tool(
        _get_chats,
        "分页查询指定机器人索引中的 QQ 会话",
        _CHAT,
        {**_PAGE, "search": string(100)},
        ("POST /api/message/chats",),
    ),
    "get_chat_history": Tool(
        _get_chat_history,
        "分页查询群聊或私聊的消息与会话事件",
        _CHAT_ID,
        {"cursor": string(2048), "before_date": DATE, "limit": integer(1, 100)},
        ("POST /api/message/history",),
    ),
    "get_qq_message": Tool(
        _get_qq_message,
        "按 QQ 消息 ID 查一条本地记录，未指定日期时查最近 31 天",
        {**_CHAT_ID, "message_id": _REPLY_ID},
        {"date": DATE},
        ("POST /api/message/history",),
    ),
    "search_chat_messages": Tool(
        _search_chat_messages,
        "在指定聊天及日期内按正文搜索，默认今天",
        {**_CHAT_ID, "keyword": string(200, minLength=1)},
        {"date": DATE, **_PAGE},
        ("POST /api/message/history",),
    ),
    "get_nicknames": Tool(
        _get_nicknames,
        "查询指定机器人已记录的一批用户昵称",
        {**_APPID, "user_ids": array(OPENID)},
        interfaces=("POST /api/message/nickname", "POST /api/message/nicknames"),
    ),
    "get_group_remark": Tool(
        _get_group_remark,
        "查看指定群的备注及群号",
        _GROUP,
        interfaces=("GET /api/message/remarks",),
    ),
    "set_group_remark": Tool(
        _set_group_remark,
        "更新群备注，两项均留空时清除",
        _GROUP,
        {"remark": string(120), "group_qq": string(32, pattern=r"^[0-9]*$")},
        ("POST /api/message/remarks", "POST /api/message/remarks/delete"),
    ),
    "list_plugins": Tool(
        _list_plugins,
        "查看已安装插件及其运行状态",
        interfaces=(
            "GET /api/plugins/scan",
            "GET /api/plugins/scan-dirs",
            "GET /api/plugins/folders",
            "GET /api/market/local",
        ),
    ),
    "get_plugin_details": Tool(
        _get_plugin_details,
        "查看指定插件的入口和已安装 Python 文件名",
        _NAME,
        interfaces=("GET /api/plugins/scan-dirs",),
    ),
    "list_handlers": Tool(_list_handlers, "查看已注册的插件指令"),
    "set_plugin_enabled": Tool(
        _set_plugin_enabled,
        "启用或停用服务器已经安装的插件",
        {**_NAME, "enabled": BOOL},
        interfaces=("POST /api/plugins/toggle",),
    ),
    "set_plugin_file_enabled": Tool(
        _set_plugin_file_enabled,
        "启用或停用已安装插件的指定 .py 文件",
        {**_NAME, "file": string(240, minLength=4), "enabled": BOOL},
        interfaces=("POST /api/plugins/toggle",),
    ),
    "reload_plugin": Tool(
        _reload_plugin,
        "重载已启用的插件",
        _NAME,
        interfaces=("POST /api/plugins/reload",),
    ),
    "get_plugin_bot_bindings": Tool(
        _get_plugin_bot_bindings,
        "查询已配置的插件机器人绑定",
        interfaces=("GET /api/plugins/bots",),
    ),
    "set_plugin_bot_binding": Tool(
        _set_plugin_bot_binding,
        "设置一个已安装插件的机器人绑定，空数组清除目录级绑定",
        {**_NAME, "appids": array(APPID)},
        interfaces=("POST /api/plugins/bots",),
    ),
    "list_modules": Tool(
        _list_modules, "列出框架模块及其启用状态", interfaces=("GET /api/modules/scan",)
    ),
    "set_module_enabled": Tool(
        _set_module_enabled,
        "启用或停用服务器已经安装的模块",
        {**_NAME, "enabled": BOOL},
        interfaces=("POST /api/modules/toggle",),
    ),
    "reload_module": Tool(_reload_module, "重载已启用的模块", _NAME),
    "uninstall_extension": Tool(
        _uninstall_extension,
        "从框架卸载已安装的插件或模块，保留配置与数据目录",
        {**_NAME, "extension_type": choices("plugin", "module")},
        interfaces=("POST /api/market/uninstall",),
    ),
    "get_framework_settings": Tool(
        _get_framework_settings, "读取开放的框架配置项", interfaces=("GET /api/config",)
    ),
    "set_framework_setting": Tool(
        _set_framework_setting,
        "修改 get_framework_settings 返回的配置项",
        {
            "key": choices(*_SETTINGS),
            "value": {"type": ["string", "integer", "boolean"]},
        },
        interfaces=("POST /api/config/save",),
    ),
    "list_bot_data_tables": Tool(
        _list_bot_data_tables,
        "查看可读取的框架机器人数据表以及对外字段",
        _APPID,
        interfaces=("GET /api/database/list", "POST /api/database/tables"),
    ),
    "query_bot_data": Tool(
        _query_bot_data,
        "分页查询或搜索指定机器人的用户、好友、群、成员资料",
        _BOT_TABLE,
        {**_PAGE, "lookup": OPENID, "search": string(100)},
        ("POST /api/database/query", "POST /api/database/search"),
    ),
    "restart_framework": Tool(
        _restart_framework,
        "请求框架重启，重启后本次授权失效",
        interfaces=("POST /api/bot/restart",),
    ),
    "list_plugin_config_files": Tool(
        _list_plugin_config_files,
        "列出已安装插件的配置文件名称",
        _NAME,
        interfaces=("POST /api/plugins/config-files",),
    ),
    "delete_bot_data_row": Tool(
        _delete_bot_data_row,
        "按精确主键删除已绑定机器人的一条资料记录",
        {**_BOT_TABLE, "lookup": OPENID},
        {"member_id": OPENID},
        ("POST /api/database/delete",),
    ),
    "framework_update_environment": Tool(
        _update_environment,
        "查询框架部署类型与更新目录可写状态",
        interfaces=("GET /api/update/environment",),
    ),
    **PANEL_TOOLS,
}


def tool_schemas():
    return [tool.schema(name) for name, tool in _TOOLS.items()]


def resolve_call(name, args):
    if not isinstance(name, str) or name not in _TOOLS:
        raise OperationError("该工具未对外开放", 404)
    tool = _TOOLS[name]
    tool.validate(args)
    return tool.handler


_RESTRICTED_PREFIXES = (
    ("/api/auth/", "框架管理面板登录与会话管理"),
    ("/api/logs/", "面板登录审计与访问控制"),
    ("/api/plugins/", "插件源码、上传与原始配置文件管理"),
    ("/api/modules/", "模块程序包上传"),
    ("/api/config", "原始配置、凭据与扫码授权"),
    ("/api/update/", "更新镜像管理、测速与本地程序包上传"),
    ("/api/market/", "来源由调用方指定的程序包或源码管理"),
    ("/api/openapi/menu-panel/", "可通过对应的菜单和面板工具逐项完成"),
    ("/api/openapi/", "QQ 开放平台账号授权、第三方管理和通用代理"),
    ("/api/database/", "原始数据库挂载、文件、SQL 与表级修改"),
    ("/api/robot/", "二维码服务转发"),
    ("/api/web-pages/", "插件 HTML 页面资源"),
    ("/api/ext/", "第三方插件路由按各自权限管理"),
    ("/ws/", "面板实时连接"),
    ("/api/sse/", "面板实时连接"),
)


def framework_interfaces():
    from web.api import get_routes

    by_route = {}
    for name, tool in _TOOLS.items():
        for interface in tool.interfaces:
            by_route.setdefault(interface, []).append(name)
    routes = {f"{route.method} {route.path}" for route in get_routes()}
    routes.add("GET /health")
    interfaces = []
    for route in sorted(routes):
        method, path = route.split(" ", 1)
        tools = by_route.get(route, [])
        entry = {"method": method, "path": path, "tools": tools}
        if not tools:
            entry["reason"] = next(
                (
                    reason
                    for prefix, reason in _RESTRICTED_PREFIXES
                    if path.startswith(prefix)
                ),
                "此版本未声明外部适配",
            )
        interfaces.append(entry)
    return interfaces
