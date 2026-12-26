"""SRA 2.28.1 的受限客户端。对应上游 sra_client.py，修改说明见 NOTICE.md。"""

import asyncio
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

import aiohttp

from .automation import build_task

_BASE = 'http://127.0.0.1:5073/api'
_TOKEN_FILE = '/etc/elaina-sra/token'
_STATUS = {'idle': '空闲', 'running': '运行中', 'completed': '已完成', 'failed': '失败', 'stopped': '已停止'}
TASKS = {
    'startGame': ('启动游戏', 'StartGameTask'),
    'trailblazePower': ('开拓力', 'TrailblazePowerTask'),
    'receiveRewards': ('领取奖励', 'ReceiveRewardsTask'),
    'cosmicStrife': ('旷宇纷争', 'CosmicStrifeTask'),
    'missionAccomplished': ('完成后操作', 'MissionAccomplishTask'),
}
COSMIC_MODES = {'divergentUniverse.enabled': '差分宇宙', 'currencyWars.enabled': '货币战争'}
BUSY = '已有任务在运行，本次请求未排队。请等当前任务结束后再运行整套配置。'
_AUTOMATION = ('自动清体力', '刷一次', '领取奖励', '清日常')
_KEYS = {key: key for key in 'wasdfmv1234'}
# SRA BrowserOperator 仅转换 Esc 和功能键，回车和空格使用 WebDriver 键值。
_KEYS.update(esc='esc', enter='\ue007', space='\ue00d')
_QR = '/cloudgame/qrcode'
_SCREEN = '/backend/screenshot'
_CONFIG = re.compile(r'[\w .()（）-]{1,64}')


class SRAError(Exception):
    """只允许把这里构造的提示发往 QQ。"""


def _token():
    token = os.environ.get('SRA_ACCESS_TOKEN', '').strip()
    if not token:
        try:
            token = Path(os.environ.get('SRA_TOKEN_FILE') or _TOKEN_FILE).read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError):
            token = ''
    if not re.fullmatch(r'[!-~]{1,1024}', token):
        raise SRAError('请在机器人服务器上配置 SRA 令牌。')
    return token


async def _request(client, route, payload=None, *, method=None):
    if method is None:
        method = 'GET' if payload is None else 'POST'
    async with client.request(method, _BASE + route, json=payload, allow_redirects=False) as response:
        if response.status in (401, 403):
            raise SRAError('SRA 认证失败，请核对访问令牌。')
        if response.status == 409 and route.startswith('/configs/'):
            raise SRAError('配置名已存在，请刷新列表后重试。')
        if response.status == 409:
            raise SRAError(BUSY)
        if response.status == 429:
            raise SRAError('SRA 请求过于频繁，请稍后再试。')
        if response.status == 404 and route == _QR:
            return None
        if response.status != 200:
            raise SRAError('助手暂时无法处理该请求，请检查服务和游戏状态。')

        limit = 4 * 1024 * 1024 if route in (_QR, _SCREEN) else 512 * 1024
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(body) + len(chunk) > limit:
                raise SRAError('SRA 响应过大，已停止接收。')
            body.extend(chunk)
        if route == _SCREEN:
            if response.content_type != 'image/jpeg' or not body.startswith(b'\xff\xd8\xff') or not body.endswith(b'\xff\xd9'):
                raise SRAError('未取得画面，请先启动云星铁并登录。')
            return bytes(body)
        if route == _QR:
            if response.content_type != 'image/png' or not body.startswith(b'\x89PNG\r\n\x1a\n'):
                raise SRAError('登录码暂不可用。')
            return bytes(body)
        result = json.loads(body)
        if not isinstance(result, dict) or result.get('success') is not True:
            if route == '/task/stop' and isinstance(result, dict) and result.get('message') == 'No task is running':
                raise SRAError('没有正在运行的任务。')
            raise SRAError('助手未能执行该操作，请查看「星铁状态」。')
        return result.get('data')


def log_count(arg):
    if not arg:
        return 10
    if not re.fullmatch(r'[1-9]|1[0-9]|20', arg):
        raise SRAError('条数应为 1 到 20 之间的整数。')
    return int(arg)


def _logs(lines, count, token):
    if not isinstance(lines, list):
        raise SRAError('无法识别助手日志。')
    out = []
    for line in lines[-count:]:
        if not isinstance(line, str):
            continue
        # 仅保留带时间和级别的任务日志，过滤凭据、链接、账号和异常堆栈。
        m = re.fullmatch(r'(\d\d:\d\d:\d\d) *\| *([A-Z]+) *\| *([^\r\n]+)', line)
        if not m:
            continue
        time, level, msg = m.groups()
        if token in msg or re.search(
            r'账号|帐号|密码|令牌|验证码|登录码|二维码|密钥|手机号|cookie|authorization|bearer|password|token|secret|api.?key|://|[\\/]|@',
            msg,
            re.I,
        ):
            msg = '［敏感信息已隐藏］'
        msg = re.sub(r'_api_[\da-f]{32}', '临时配置', msg)
        msg = re.sub(r'\d{6,}|[A-Za-z0-9_=-]{32,}', '***', msg)
        out.append(f'{time} {level[:7]} {msg[:60]}')
    return ('最近的助手日志\n' + '\n'.join(out)) if out else '暂无可显示的任务日志。'


def _operator(command, arg):
    if command == '点击':
        m = re.fullmatch(r'([0-9]{1,4})[ \t]+([0-9]{1,3})', arg)
        if not m or int(m[1]) >= 1280 or int(m[2]) >= 720:
            raise SRAError('示例「星铁点击 640 360」。横坐标 0–1279，纵坐标 0–719。')
        return {'method': 'click_point', 'params': {'mode': 'rel', 'x': int(m[1]) / 1280, 'y': int(m[2]) / 720}}
    key = _KEYS.get(arg.lower())
    if key is None:
        raise SRAError('支持 W A S D F M V ESC ENTER SPACE 和数字 1–4，每次一个按键。')
    return {'method': 'press_key', 'params': {'key': key}}


def enabled_tasks(data):
    return [key for key in TASKS if isinstance(data.get(key), dict) and data[key].get('enabled') is True]


def task_label(key, data):
    if key == 'cosmicStrife':
        modes = [title for flag, title in COSMIC_MODES.items() if data[key].get(flag)]
        if modes:
            return ' + '.join(modes)
    return TASKS[key][0]


def task_summary(data):
    keys = enabled_tasks(data)
    if not keys:
        raise SRAError('此配置没有启用任何任务，请先在自动化配置中启用任务并保存。')
    summary = ' → '.join(task_label(k, data) for k in keys)
    return summary + ('（仅启动，不会自动清体力或领奖）' if keys == ['startGame'] else '')


def _known_task(unit):
    if not isinstance(unit, str):
        return ''
    return next((title for title, task in TASKS.values() if unit in (title, task)), '')


async def task_status(client):
    """只返回白名单内的状态。单项模式会重置 unit，必要时用本次启动后的固定日志标志判断。"""
    data = await _request(client, '/task/status')
    status = data.get('status') if isinstance(data, dict) else None
    if not isinstance(status, str) or status not in _STATUS:
        raise SRAError('无法识别助手任务状态。')
    mode = data.get('mode')
    configs = data.get('configs')
    if mode == 'run' and isinstance(configs, list) and len(configs) == 1 and str(configs[0]).startswith('_api_'):
        mode = 'quick'
    label = {'single': '单项', 'run': '配置', 'quick': '快捷'}.get(mode, '助手') + '任务'
    task = _known_task(data.get('unit'))
    stage = ''
    if status == 'running' and mode == 'single' and not task:
        # 如果日志已轮换或丢失，不把之前的场次误报为本次任务。
        try:
            logs = await _request(client, '/backend/logs?count=100')
            markers = {'启动游戏任务开始': '启动游戏', '前往生存索引页面': '开拓力', '领取奖励': '领取奖励', '执行任务：旷宇纷争': '旷宇纷争'}
            steps = {
                '正在排队': '等待云游戏排队',
                '等待战斗结束': '等待战斗结束',
                '开始战斗': '战斗中',
                '使用扫码登录云游戏': '正在登录',
                '登录成功': '正在进入游戏',
            }
            recent = None
            for line in logs if isinstance(logs, list) else []:
                if not isinstance(line, str):
                    continue
                msg = line.split('|', 2)[-1].strip()
                if msg == 'TaskManager thread started':
                    recent = []
                elif recent is not None:
                    recent.append(msg)
            for msg in recent or []:
                if not task:
                    task = next((title for prefix, title in markers.items() if msg.startswith(prefix)), '')
                stage = next((text for prefix, text in steps.items() if msg.startswith(prefix)), stage)
        except (SRAError, aiohttp.ClientError, TimeoutError, ValueError):
            pass
    progress = data.get('progress')
    suffix = ''
    if mode == 'run' and status == 'running' and isinstance(progress, list) and len(progress) == 2 and all(type(n) is int for n in progress):
        position, total = progress
        if 0 <= position < total:
            suffix = f' · 第 {position + 1}/{total} 项'
    message = label + _STATUS[status] + suffix
    if task and status == 'running':
        message += ' · ' + task
    if stage:
        message += ' · ' + stage
    note = ''
    if mode == 'single' and status in ('running', 'completed'):
        note = '单项只执行一次任务，不会接着跑整套配置。'
    return dict(status=status, mode=mode if mode in ('run', 'single', 'quick') else '', message=message, note=note)


async def _configs(client, command, arg):
    names = await _request(client, '/configs')
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise SRAError('无法识别助手的配置列表。')
    visible = [n for n in names if _CONFIG.fullmatch(n) and n.strip(' .') == n and not n.startswith('_api_')]
    if not visible:
        raise SRAError('没有可用配置。')
    if command == '配置列表':
        return '星铁配置\n' + '\n'.join(f'{i}. {name}' for i, name in enumerate(visible, 1))[:1400]
    if arg.lower() == 'all':
        if visible != names:
            raise SRAError('存在临时配置或无法识别的配置，请按名称或序号单独运行。')
        payload = {}
    else:
        name = arg or 'Default'
        if re.fullmatch('[0-9]+', name):
            if len(name) > 6 or not 1 <= int(name) <= len(visible):
                raise SRAError('序号超出范围，请查看「星铁配置列表」。')
            name = visible[int(name) - 1]
        if name not in visible:
            raise SRAError('找不到该配置，请查看「星铁配置列表」。')
        config = await _request(client, '/configs/' + quote(name, safe=''))
        plan = task_summary(config)
        payload = {'configName': name}
    await _request(client, '/task/run', payload)
    return f'已提交配置「{name}」\n{plan}' if payload else '已提交全部配置。'


async def _execute(client, command, arg, group, token):
    if command == '状态':
        state = await task_status(client)
        return state['message'] + '。' + state['note'] + '用「星铁截图」查看画面。'
    if command == '任务日志':
        count = log_count(arg)
        return _logs(await _request(client, f'/backend/logs?count={count}'), count, token)
    if command == '配置列表':
        return await _configs(client, command, arg)
    if command == '停止':
        await _request(client, '/task/stop', {})
        return '已请求停止助手任务和扩展，云游戏可能仍在线。'

    # 同一个 Operator API 也能控制桌面。每次操作都核实云游戏开关。
    settings = await _request(client, '/settings')
    general = settings.get('general') if isinstance(settings, dict) else None
    if not isinstance(general, dict) or general.get('cloudGame.enabled') is not True:
        raise SRAError('未确认 SRA 云游戏模式已开启，已取消操作。')
    if command == '运行':
        return await _configs(client, command, arg)
    if command == '启动':
        await _request(client, '/task/single', {'taskName': 'StartGameTask', 'configName': 'Default'})
        return '已提交单项「启动游戏」。此项结束后不会继续执行其他任务。需要扫码时请私聊发送「星铁登录码」。'
    if command == '登录码':
        qr = await _request(client, _QR)
        if not qr:
            raise SRAError('暂无登录码。请先发送「星铁启动」，等待几秒再获取。')
        return qr
    if command == '截图':
        screen = await _request(client, _SCREEN)
        if group and await _request(client, _QR) is not None:
            raise SRAError('检测到登录码，请私聊获取画面。')
        return screen
    if command in ('点击', '按键'):
        if await _request(client, '/operator/call', _operator(command, arg)) is not True:
            raise SRAError('未能完成操作，请检查游戏画面。')
        return f'已发送{command}。'
    if command in _AUTOMATION:
        if general.get('isRetryOnTaskFailure') is not False:
            raise SRAError('请先关闭助手的失败自动重启和重试，再执行快捷任务。')
        target = arg or '信用点'
        try:
            payload = build_task(command, target)
        except ValueError as exc:
            raise SRAError('材料可选信用点、经验书、光锥经验。') from exc
        await _request(client, '/task/run', payload)
        description = command if command == '领取奖励' else f'{command}（{target}，不补充体力）'
        return f'已提交「{description}」。请用「星铁状态」查看进度。'
    raise SRAError('请发送「星铁自动化菜单」查看用法。')


async def execute(command, arg, *, group):
    if group and command in ('登录码', '任务日志'):
        raise SRAError('该指令仅限主人私聊使用。')
    token = await asyncio.to_thread(_token)
    async with aiohttp.ClientSession(headers={'X-Access-Token': token}, timeout=aiohttp.ClientTimeout(total=10)) as client:
        return await _execute(client, command, arg, group, token)
