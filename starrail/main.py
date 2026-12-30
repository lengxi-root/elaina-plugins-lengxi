"""ElainaBot_v2 星铁自动化。移植来源与修改说明见 NOTICE.md。"""

import asyncio
import time
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp

from core.message.event import C2C_MESSAGE_CREATE, GROUP_AT_MESSAGE_CREATE, GROUP_MESSAGE_CREATE
from core.plugin.decorators import handler

from .activity_logger import ActivityLogger
from .automation import TARGETS_TEXT
from .menu import menu_image, menu_text
from .panel import setup_panel
from .qq_tasks import TASK_COMMANDS, qq_scope, task_command
from .sra_client import SRAError, execute, log_count

if TYPE_CHECKING:
    from core.plugin.context import PluginContext

    ctx: PluginContext
else:
    from core.plugin.context import ctx

__plugin_meta__ = {
    'name': '星铁自动化',
    'version': '1.2.3',
    'description': '主人群聊、私聊控制云星铁。发送「星铁自动化菜单」查看全部指令。',
    'author': 'MiaoR1Zibing / ElainaBot_v2 移植',
    'license': 'AGPL-3.0-only',
}

_activity = ActivityLogger(Path(ctx.data_dir), 'starrail')
_lock = asyncio.Lock()
_ALIASES = {
    '帮助': '自动化菜单',
    'help': '自动化菜单',
    'status': '状态',
    'run': '运行',
    'stop': '停止',
    'configs': '配置列表',
    'logs': '任务日志',
    'activity': '活动记录',
}
_WITH_ARG = ('点击', '按键', '自动清体力', '刷一次', '清日常', '运行', '任务日志', '活动记录', *TASK_COMMANDS)


async def _reply_image(event, data):
    try:
        result = await event.reply_image(data)
    except (TimeoutError, OSError, aiohttp.ClientError, RuntimeError, ValueError):
        return False
    if isinstance(result, dict):
        return not (result.get('err_code') or result.get('code') or result.get('success') is False)
    return bool(result)


async def _run(command, arg, group, scope=None):
    if arg and command not in _WITH_ARG:
        raise SRAError('该指令无需参数。发送「星铁自动化菜单」查看用法。')
    if group and not _settings['group_control']:
        raise SRAError('群聊操作已关闭，请私聊机器人。')
    if group and command == '截图' and not _settings['group_screenshot']:
        raise SRAError('群聊截图已关闭，请在私聊中查看画面。')
    if command == '自动化菜单':
        target = _settings['target']
        if _settings['menu_image']:
            return await asyncio.to_thread(menu_image, target) or menu_text(target)
        return menu_text(target)
    if not arg and command in ('自动清体力', '刷一次', '清日常'):
        arg = _settings['target']
    if command == '副本列表':
        return TARGETS_TEXT.format(target=_settings['target'])
    if command == '活动记录':
        return await asyncio.to_thread(_activity.get_summary, log_count(arg))
    if _lock.locked():
        raise SRAError('上一个请求尚未完成，请稍后再试。')
    async with _lock:
        if command in TASK_COMMANDS:
            return await task_command(command, arg, scope)
        return await execute(command, arg, group=group)


_settings = setup_panel(ctx, _run, _activity, _lock)


@handler(
    r'^/?(?:星铁[ \t]*(自动化菜单|帮助|状态|启动|登录码|截图|点击|按键|停止|自动清体力|刷一次|领取奖励|清日常|副本列表|配置列表|任务列表|删除任务|确认删除|运行|任务日志|活动记录)'
    r'|sra[ \t]+(help|status|run|stop|configs|logs|activity))(?:[ \t]+([^\r\n]{1,80}))?$',
    name='星铁自动化',
    desc='发送「星铁自动化菜单」查看指令，仅主人可用',
    event_types=(GROUP_AT_MESSAGE_CREATE, GROUP_MESSAGE_CREATE, C2C_MESSAGE_CREATE),
    owner_only=True,
    priority=100,
    block=True,
)
async def starrail(event, match):
    chinese, english, arg = match.groups('')
    command = _ALIASES.get(chinese or english, chinese)
    started = time.monotonic()
    outcome = 'fail'
    try:
        try:
            scope = qq_scope(event) if command in TASK_COMMANDS else None
            result = await _run(command, arg.strip(), event.is_group, scope=scope)
            outcome = 'ok'
        except SRAError as exc:
            result = str(exc)
            outcome = 'warn'
        except TimeoutError:
            result = '助手响应超时，操作可能已执行，请先查看状态或截图。'
        except (aiohttp.ClientError, OSError):
            result = '无法连接星铁助手，请检查助手服务和 SSH 隧道。'
        except (ValueError, RecursionError):
            result = '助手返回的数据无法识别。'
        if isinstance(result, bytes):
            if await _reply_image(event, result):
                return
            outcome = 'warn'
            result = menu_text(_settings['target']) if command == '自动化菜单' else '图片发送失败，请稍后重试。'
        await event.reply(result, msg_type=0)
    finally:
        await asyncio.to_thread(_activity.log, 'command', command, outcome, time.monotonic() - started)
