"""QQ 任务清单与一次性移除确认。由主入口在助手操作锁内调用。"""

import re
import secrets
import time
from dataclasses import dataclass

from .profiles import _valid_name, editor
from .sra_client import SRAError

TASK_COMMANDS = ('任务列表', '删除任务', '确认删除')
_SENSITIVE = re.compile(r'密码|密钥|令牌|验证码|手机号|cookie|authorization|bearer|password|token|secret|api.?key|://|@|\d{6,}|[A-Za-z0-9_=-]{32,}', re.I)


@dataclass(frozen=True)
class _Request:
    code: str
    expires: float
    name: str
    key: str
    label: str
    revision: str


_pending: dict[tuple[str, str, str], _Request] = {}
_issued: dict[str, float] = {}


def qq_scope(event):
    app = getattr(event, 'appid', None)
    user = getattr(event, 'user_id', None)
    group = getattr(event, 'group_id', None)
    if not app or not user or (event.is_group and not group):
        return None
    return str(app), str(user), f'group:{group}' if event.is_group else 'private'


def _display(text):
    if not isinstance(text, str) or _SENSITIVE.search(text):
        return '［已隐藏］'
    return ' '.join(text.split())


def _summary(plan):
    tasks = plan['tasks']
    lines = [f'「{_display(plan["name"])}」任务列表（按执行顺序）']
    if not tasks:
        lines.append('该配置尚未启用任务。')
    for index, item in enumerate(tasks, 1):
        detail = _display(item.get('detail', ''))
        lines.append(f'{index}. {_display(item["label"])}' + (f'  ·  {detail}' if detail else ''))
    lines.extend(_display(note) for note in plan.get('notes', []))
    if tasks:
        lines.append('发送「星铁删除任务 序号 [配置名]」移出单项，不填配置名时使用 Default。')
    return '\n'.join(lines)


def _new_code(now):
    # 被取代、已用过的验证码在原有效期内也不能再次分配。
    for _ in range(10):
        code = str(100000 + secrets.randbelow(900000))
        if code not in _issued:
            _issued[code] = now + 60
            return code
    raise SRAError('暂时无法生成验证码，请稍后重试。')


async def _confirm(scope, arg):
    pending = _pending.get(scope)
    if not pending or not re.fullmatch('[0-9]{6}', arg) or not secrets.compare_digest(pending.code, arg):
        raise SRAError('验证码无效或已过期，请在原会话确认最新请求，或重新发送「星铁删除任务」。')
    # 提交前消费验证码。即使超时或版本冲突，也必须重新核对任务。
    del _pending[scope]
    await editor(
        {
            'op': 'remove',
            'kind': 'profile',
            'name': pending.name,
            'key': pending.key,
            'revision': pending.revision,
            'confirm': True,
        }
    )
    return f'已从「{_display(pending.name)}」移出「{pending.label}」，详细设置已保留。'


async def task_command(command, arg, scope=None):
    now = time.monotonic()
    for ident, pending in list(_pending.items()):
        if pending.expires <= now:
            del _pending[ident]
    for code, expires in list(_issued.items()):
        if expires <= now:
            del _issued[code]

    if command != '任务列表' and not scope:
        raise SRAError('请在 QQ 的主人会话中发起并确认删除。')
    if command == '确认删除':
        return await _confirm(scope, arg)
    if command == '删除任务':
        _pending.pop(scope, None)
        match = re.fullmatch(r'([1-9][0-9]{0,2})(?:[ \t]+(.+))?', arg)
        if not match:
            raise SRAError('请发送「星铁删除任务 序号 [配置名]」，例如「星铁删除任务 2」。')
        number = int(match[1])
        name = match[2] or 'Default'
    elif command == '任务列表':
        name = arg or 'Default'
    else:
        raise SRAError('不支持该任务操作。')
    if not _valid_name(name):
        raise SRAError('配置名无效，请查看「星铁配置列表」。')
    plan = await editor({'op': 'plan', 'kind': 'profile', 'name': name})
    if command == '任务列表':
        return _summary(plan)
    if number > len(plan['tasks']):
        raise SRAError('序号超出范围，请先查看该配置的「星铁任务列表」。')
    item = plan['tasks'][number - 1]
    if plan.get('name') != name or not plan.get('revision') or not item.get('key'):
        raise SRAError('任务信息不完整，请重新查看任务列表。')
    now = time.monotonic()
    code = _new_code(now)
    label = _display(item['label'])
    _pending[scope] = _Request(code, now + 60, name, item['key'], label, plan['revision'])
    return f'将从配置「{_display(name)}」移出第 {number} 项「{label}」，保留详细设置。\n请在 60 秒内于本会话发送「星铁确认删除 {code}」。不确认则不修改。'
