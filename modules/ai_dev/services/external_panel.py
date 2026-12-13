"""框架后台处理器的显式适配。每项绑定固定处理函数和参数。"""

import json
from dataclasses import dataclass, field

from core.application import get_app
from core.plugin.bot_scope import current_allowed_bots
from web.tools._market import market
from web.tools._message import handlers as messages
from web.tools._openapi import menu_panel as menu
from web.tools._stats import dependencies, log, statistics
from web.tools._updater import handlers as updates

from .external_schema import (
    APPID,
    BOOL,
    NAME,
    OBJECT,
    OPENID,
    OperationError,
    Tool,
    array,
    choices,
    integer,
    string,
    valid,
)


@dataclass
class _Inputs:
    query: dict = field(default_factory=dict)
    match_info: dict = field(default_factory=dict)
    body: dict = field(default_factory=dict)

    async def json(self):
        return self.body


def _adapt(
    interface,
    handler,
    description,
    required=None,
    optional=None,
    *,
    prepare=None,
    project=None,
    global_bots=False,
):
    method, _, _ = interface.partition(" ")

    async def call(**args):
        if global_bots and current_allowed_bots() is not None:
            raise OperationError("此操作需要框架全局机器人权限", 403)
        if "appid" in args:
            app = get_app()
            if app is None or app.get_bot(args["appid"]) is None:
                raise OperationError(
                    "机器人未启动或不在 AI 开发的机器人绑定范围内", 404
                )
        params = _Inputs()
        if method == "GET":
            params.query.update(
                {
                    key: json.dumps(value) if type(value) is bool else str(value)
                    for key, value in args.items()
                }
            )
        else:
            params.body.update(args)
        if prepare:
            prepare(params)
        response = await handler(params)
        result = json.loads(response.body)
        if (
            response.status >= 400
            or result.get("success") is False
            or "error" in result
        ):
            status = response.status if response.status >= 400 else 502
            detail = result.get("message") or result.get("error")
            if status >= 500 or not isinstance(detail, str):
                detail = "框架接口执行失败，请查看管理面板中的状态与日志"
            raise OperationError(detail[:240], status)
        return project(result) if project else result

    return Tool(call, description, required or {}, optional or {}, (interface,))


_APPID = {"appid": APPID}
_GROUP = {**_APPID, "group_id": OPENID}
_IDS = array(OPENID)
_TARGETS = {"user_openids": _IDS, "group_openids": _IDS}
_PANEL_ID = string(128, minLength=1, pattern=r"^[A-Za-z0-9_-]+$")
_PANEL = {**_APPID, "panel_id": _PANEL_ID}
_SCOPES = choices("c2c", "group", "channel", "dm")


def _framework_log_params(params):
    params.match_info["log_type"] = params.query.pop("log_type")


def _log_metadata(result):
    fields = (
        "id",
        "timestamp",
        "appid",
        "source",
        "level",
        "module_type",
        "module_name",
    )
    return {
        **result,
        "logs": [
            {key: entry[key] for key in fields if key in entry}
            for entry in result["logs"]
        ],
    }


def _update_progress(result):
    data = result.get("data") or {}
    return {
        key: data[key] for key in ("stage", "progress", "is_updating") if key in data
    }


def _version(result):
    data = result.get("data") or {}
    return {
        key: value
        for key, value in data.items()
        if key in {"version", "update_time", "commit", "short_sha", "sha"}
    }


def _mirrors(result):
    return {"mirrors": result["data"]["mirrors"]}


def _panel_batch(params):
    for change in params.body.get("changes", []):
        panel_id = change.get("panel_id")
        if panel_id not in (None, "") and not valid(panel_id, _PANEL_ID):
            raise OperationError("无效的指令面板 ID")


TOOLS = {
    "framework_dependencies": _adapt(
        "GET /api/system/dependencies",
        dependencies.handle_dependencies,
        "查询框架声明依赖和已安装版本",
    ),
    "framework_logs": _adapt(
        "GET /api/logs/{log_type}",
        log.handle_get_logs,
        "分页查询框架或错误日志的时间、来源和等级",
        {"log_type": choices("framework", "error")},
        {"page": integer(1, 1000), "size": integer(1, 100)},
        prepare=_framework_log_params,
        project=_log_metadata,
    ),
    "panel_login_statistics": _adapt(
        "GET /api/logs/login",
        log.handle_get_login_logs,
        "查询后台登录审计的汇总数量",
        project=lambda result: result["stats"],
    ),
    "refresh_group_info": _adapt(
        "POST /api/message/group-info/refresh",
        messages.handle_refresh_group_info,
        "同步指定机器人的群资料",
        _GROUP,
    ),
    "get_group_refresh_status": _adapt(
        "GET /api/message/group-info/auto-refresh",
        messages.handle_group_info_auto_refresh_status,
        "查询群资料自动刷新状态",
        global_bots=True,
    ),
    "set_group_refresh_enabled": _adapt(
        "POST /api/message/group-info/auto-refresh",
        messages.handle_group_info_auto_refresh,
        "开启、暂停或重新开始群资料自动刷新",
        {"enabled": BOOL},
        {"action": choices("resume", "restart")},
        global_bots=True,
    ),
    "get_group_roles": _adapt(
        "POST /api/message/group-roles",
        messages.handle_get_group_roles,
        "查询指定群的成员角色和机器人管理员状态",
        _GROUP,
        {"user_ids": _IDS},
    ),
    "list_user_groups": _adapt(
        "POST /api/message/user-groups",
        messages.handle_get_user_groups,
        "查询指定机器人记录的用户所在群",
        {**_APPID, "user_id": OPENID},
    ),
    "list_group_members": _adapt(
        "POST /api/message/group-members",
        messages.handle_get_group_members,
        "查询指定群的已记录成员",
        _GROUP,
    ),
    "mute_group_member": _adapt(
        "POST /api/message/group-member/mute",
        messages.handle_set_group_member_mute,
        "通过有权限的机器人禁言指定群成员",
        {**_GROUP, "user_id": OPENID, "minutes": integer(1, 43200)},
    ),
    "statistics_dates": _adapt(
        "GET /api/statistics/dates",
        statistics.handle_get_available_dates,
        "获取统计界面当前可选日期",
    ),
    "market_list": _adapt(
        "GET /api/market/list",
        market.handle_market_list,
        "搜索框架配置的插件市场目录",
        optional={
            "search": string(100),
            "category": string(100),
            "refresh": choices("1", "0"),
        },
    ),
    "market_categories": _adapt(
        "GET /api/market/categories",
        market.handle_market_categories,
        "获取插件市场分类",
    ),
    "market_detail": _adapt(
        "POST /api/market/detail",
        market.handle_market_detail,
        "根据目录名称读取插件市场条目",
        {"name": NAME},
    ),
    "market_refresh": _adapt(
        "POST /api/market/refresh",
        market.handle_market_refresh,
        "刷新框架的插件市场目录缓存",
    ),
    "framework_version": _adapt(
        "GET /api/update/version",
        updates.handle_get_current_version,
        "读取已安装框架版本",
        project=_version,
    ),
    "framework_changelog": _adapt(
        "GET /api/update/changelog",
        updates.handle_get_changelog,
        "查询框架官方更新日志",
    ),
    "check_framework_update": _adapt(
        "GET /api/update/check", updates.handle_check_update, "查询框架官方仓库可用更新"
    ),
    "start_framework_update": _adapt(
        "POST /api/update/start",
        updates.handle_start_update,
        "备份后从已校验的框架官方提交更新，可选择完成后重启",
        optional={
            "version": string(40, pattern=r"^(?:latest|main|[A-Fa-f0-9]{7,40})$"),
            "auto_restart": BOOL,
        },
    ),
    "framework_update_progress": _adapt(
        "GET /api/update/progress",
        updates.handle_get_update_progress,
        "查询框架更新阶段和进度",
        project=_update_progress,
    ),
    "list_update_mirrors": _adapt(
        "GET /api/update/mirrors",
        updates.handle_get_mirrors,
        "查看框架内置的更新下载镜像",
        project=_mirrors,
    ),
    "get_qq_menu": _adapt(
        "GET /api/openapi/menu-panel/menu",
        menu.handle_get_menu,
        "获取已绑定机器人的 QQ 全局菜单",
        _APPID,
    ),
    "set_qq_menu": _adapt(
        "PUT /api/openapi/menu-panel/menu",
        menu.handle_update_menu,
        "覆盖 QQ 全局菜单，menu 为 null 时清除",
        {**_APPID, "menu": {"type": ["object", "null"]}},
    ),
    "list_qq_panels": _adapt(
        "GET /api/openapi/menu-panel/panels",
        menu.handle_get_panels,
        "分页查询 QQ 指令面板",
        {**_APPID, "scope": _SCOPES},
        {"cursor": string(512), "limit": integer(1, 50)},
    ),
    "create_qq_panel": _adapt(
        "POST /api/openapi/menu-panel/panels",
        menu.handle_create_panel,
        "创建 QQ 指令面板",
        {**_APPID, "scope": _SCOPES, "panel": OBJECT},
        {"target_type": choices("all", "specific"), **_TARGETS},
    ),
    "get_qq_panel": _adapt(
        "GET /api/openapi/menu-panel/panel",
        menu.handle_get_panel,
        "查询指定 QQ 指令面板",
        _PANEL,
    ),
    "update_qq_panel": _adapt(
        "PUT /api/openapi/menu-panel/panel",
        menu.handle_update_panel,
        "覆盖指定 QQ 指令面板",
        {**_PANEL, "panel": OBJECT},
    ),
    "delete_qq_panel": _adapt(
        "DELETE /api/openapi/menu-panel/panel",
        menu.handle_delete_panel,
        "删除指定 QQ 指令面板",
        _PANEL,
    ),
    "update_qq_panel_targets": _adapt(
        "PUT /api/openapi/menu-panel/targets",
        menu.handle_update_targets,
        "增加或移除 QQ 指令面板的关联用户或群",
        {**_PANEL, "op": choices("add", "del")},
        _TARGETS,
    ),
    "export_qq_menu_panels": _adapt(
        "GET /api/openapi/menu-panel/config/export",
        menu.handle_export_config,
        "导出指定 QQ 机器人的菜单和面板配置",
        _APPID,
    ),
    "import_qq_menu_panels": _adapt(
        "POST /api/openapi/menu-panel/config/import",
        menu.handle_import_config,
        "导入 QQ 菜单面板配置",
        {**_APPID, "config": OBJECT},
    ),
    "save_qq_panel_changes": _adapt(
        "PUT /api/openapi/menu-panel/panels/save",
        menu.handle_save_panels,
        "提交多项 QQ 指令面板增删改",
        _APPID,
        {
            "scope": _SCOPES,
            "changes": array(OBJECT, 25),
            "deleted_panel_ids": array(_PANEL_ID, 25),
        },
        prepare=_panel_batch,
    ),
}
