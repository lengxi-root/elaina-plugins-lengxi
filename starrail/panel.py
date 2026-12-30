"""框架登录保护的内嵌管理页。仅下发插件偏好，连接令牌保留在服务器上。"""

import asyncio
import os
import time
from pathlib import Path

import aiohttp
import yaml
from aiohttp import web

from core.plugin.web_pages import register_page, register_route

from .profiles import editor
from .sra_client import SRAError

_DEFAULTS = {'target': '信用点', 'group_control': True, 'group_screenshot': True, 'menu_image': True, 'refresh': 0}
_ACTIONS = {
    '状态',
    '启动',
    '停止',
    '登录码',
    '截图',
    '点击',
    '按键',
    '自动清体力',
    '刷一次',
    '领取奖励',
    '清日常',
    '副本列表',
    '配置列表',
    '运行',
    '任务日志',
    '活动记录',
}
_HEADERS = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
_BASE = '/api/ext/starrail'


def _valid(data):
    return (
        isinstance(data, dict)
        and data.keys() == _DEFAULTS.keys()
        and data['target'] in ('信用点', '经验书', '光锥经验')
        and all(type(data[key]) is bool for key in ('group_control', 'group_screenshot', 'menu_image'))
        and type(data['refresh']) is int
        and data['refresh'] in (0, 5, 10, 30)
    )


def _save(path, settings):
    temp = path.with_suffix('.tmp')
    try:
        temp.write_text(yaml.safe_dump(settings, allow_unicode=True, sort_keys=False), encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _error(message, status=400):
    return web.json_response({'success': False, 'message': message}, status=status, headers=_HEADERS)


async def _body(request, limit=2048):
    if request.content_type != 'application/json' or not 0 < (request.content_length or 0) <= limit:
        return None
    try:
        body = await request.json()
    except (LookupError, ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def setup_panel(context, run, activity, game_lock):
    path = Path(context.get_data_path('config.yaml'))
    settings = context.ensure_config(_DEFAULTS.copy())
    if not _valid(settings):
        settings = dict(_DEFAULTS, group_control=False, group_screenshot=False)
    save_lock = asyncio.Lock()

    def read(filename):
        return Path(context.get_resource_path(filename)).read_text(encoding='utf-8')

    html = read('panel.html').replace('<!-- editor -->', read('editor.html')).replace('/* tasklist */', read('tasklist.js'))
    register_page('starrail', '星铁自动化', source_name=context.name, html=html, icon='rocket')

    @register_route('POST', _BASE + '/editor')
    async def edit_config(request):
        body = await _body(request, 131072)
        if not body:
            return _error('配置请求无效或过大。')
        op = body.get('op')
        log_name = None
        if op == 'remove':
            log_name = '删除任务'
        elif op == 'run':
            log_name = '单项运行' if body.get('single') else '运行'
        started = time.monotonic()
        outcome = 'fail'
        try:
            if op in ('status', 'plan', 'index', 'load', 'names'):
                result = await editor(body)
            else:
                async with game_lock:
                    result = await editor(body)
            outcome = 'ok'
            return web.json_response({'success': True, **result}, headers=_HEADERS)
        except SRAError as exc:
            outcome = 'warn'
            return _error(str(exc), 409)
        except TimeoutError:
            return _error('助手超时，操作可能已经执行。请先重新载入。', 504)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError, RecursionError):
            return _error('无法解析配置，请检查参数和助手版本。')
        except (OSError, aiohttp.ClientError):
            return _error('无法连接助手。', 502)

        finally:
            if log_name:
                await asyncio.to_thread(activity.log, 'sra_api', log_name, outcome, time.monotonic() - started)

    @register_route('GET', _BASE + '/settings')
    async def get_settings(request):
        return web.json_response({'success': True, 'settings': settings}, headers=_HEADERS)

    @register_route('POST', _BASE + '/settings')
    async def save_settings(request):
        data = await _body(request)
        if not _valid(data):
            return _error('请检查默认副本、群聊开关与刷新间隔。')
        async with save_lock:
            try:
                await asyncio.to_thread(_save, path, data)
            except OSError:
                return _error('无法保存设置，请检查插件数据目录的写入权限。', 500)
            settings.update(data)
        return await get_settings(request)

    @register_route('POST', _BASE + '/action')
    async def action(request):
        body = await _body(request)
        if not body or set(body) - {'command', 'arg'}:
            return _error('请求格式不正确。')
        command = body.get('command')
        arg = body.get('arg', '')
        if not isinstance(command, str) or command not in _ACTIONS:
            return _error('不支持该操作。')
        if not isinstance(arg, str) or len(arg) > 80 or '\n' in arg or '\r' in arg:
            return _error('参数不正确。')
        started = time.monotonic()
        outcome = 'fail'
        try:
            result = await run(command, arg.strip(), False)
            outcome = 'ok'
            if isinstance(result, bytes):
                content_type = 'image/png' if command == '登录码' else 'image/jpeg'
                return web.Response(body=result, content_type=content_type, headers=_HEADERS)
            return web.json_response({'success': True, 'message': result}, headers=_HEADERS)
        except SRAError as exc:
            outcome = 'warn'
            return _error(str(exc), 409)
        except TimeoutError:
            return _error('助手响应超时，请先查看状态或画面，确认操作是否生效。', 504)
        except (aiohttp.ClientError, OSError, ValueError, RecursionError):
            return _error('无法读取星铁助手的响应，请检查服务或隧道。', 502)
        finally:
            if command not in ('状态', '活动记录', '配置列表', '截图', '任务日志', '副本列表'):
                await asyncio.to_thread(activity.log, 'sra_api', command, outcome, time.monotonic() - started)

    return settings
