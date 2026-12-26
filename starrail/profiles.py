"""为 SRA v2.28.1 提供任务、通用自动化和扩展配置。浏览器只接收允许编辑的字段。"""

import asyncio
import hashlib
import json
import math
import re
from pathlib import Path
from urllib.parse import quote

import aiohttp

from .sra_client import _CONFIG, BUSY, COSMIC_MODES, SRAError, _request, _token, enabled_tasks, task_label, task_status, task_summary
from .sra_client import TASKS as _TASKS

_DATA = json.loads(Path(__file__).with_name('catalog.json').read_text(encoding='utf-8'))
CATALOG = _DATA['catalog']
_STRATEGIES = list(_DATA['strategies'])
_EXTENSIONS = {'AccountSwitch', 'AutoPlayer', 'AutoPlot', 'CurrencyWarsPlus', 'WarpForecast'}


def field(key, label, kind='boolean', note='', *, choices=None, low=None, high=None):
    return dict(key=key, label=label, type=kind, note=note, choices=choices, min=low, max=high)


def select(key, label, items, note=''):
    return field(key, label, 'select', note, choices=list(enumerate(items)))


def level(key, label, kind):
    options = [[0, '跳过']] + [[v['id'], v['name'] + ' · ' + v['result']] for v in CATALOG[kind]['levels']]
    return field(key, label, 'select', choices=options)


def number(key, label, low, high, note=''):
    return field(key, label, 'integer', note, low=low, high=high)


def group(section, label, *fields, when=None):
    return dict(section=section, label=label, fields=list(fields), when=when)


_DIFFICULTY = ['最低难度', '最高难度', '当前难度']
_PROFILE = [
    group(
        'startGame',
        '启动与登录',
        field('enabled', '启用启动游戏'),
        select('game.channel', '游戏渠道', ['国服', 'B 服', '国际服']),
        select('game.server', '国际服分区', ['亚洲', '欧洲', '美洲', '台港澳']),
        number('game.launchDelay', '启动等待（秒）', 0, 600),
        field('autologin', '自动登录'),
        field('relogin', '登录失败后重登'),
        select('loginMethod', '登录方式', ['助手已保存的账号', '云游戏扫码'], '账号和密码只保留在 SRA，网页不会读取或覆盖。'),
        field('game.useGlobalPath', '使用全局路径', note='仅影响本地客户端，云游戏无需设置程序路径。'),
    ),
    group(
        'trailblazePower',
        '开拓力与培养',
        field('enabled', '启用开拓力任务'),
        field('useAssistant', '使用支援角色'),
        field('useBuildTarget', '优先完成培养目标'),
        field('materialPriority', '培养材料优先', note='有材料副本时优先刷材料，跳过饰品和侵蚀隧洞。'),
    ),
    group(
        'trailblazePower',
        '副本队列',
        field('tasklist', '任务列表', 'tasks', '手动任务在前，自动分配在后。历战余响自动模式固定挑战 3 次。饰品提取可能使用沉浸器。'),
    ),
    group(
        'trailblazePower',
        '多倍活动',
        field('activity.enabled', '优先识别多倍活动', note='有额外奖励时加入自动分配队列。'),
        level('activity.gardenOfPlenty.level1', '花藏繁生 · 金', 'calyx_golden'),
        level('activity.gardenOfPlenty.level2', '花藏繁生 · 赤', 'calyx_crimson'),
        level('activity.realmOfTheStrange.level', '异器盈界', 'caver_of_corrosion'),
        level('activity.planarFissure.level', '位面分裂', 'ornament_extraction'),
    ),
    group(
        'trailblazePower',
        '补充开拓力',
        field('replenish.enabled', '允许补充体力', note='开启后可能消耗后备开拓力、燃料或星琼。'),
        select('replenish.way', '补充方式', ['后备开拓力', '燃料', '星琼']),
        number('replenish.times', '最多补充次数', 0, 99, '0 表示不补充。'),
    ),
    group(
        'receiveRewards',
        '奖励与兑换',
        field('enabled', '启用领取奖励'),
        field('rewards.trailblazeProfile', '漫游签证'),
        field('rewards.assignments', '派遣'),
        field('rewards.mail', '邮件'),
        field('rewards.namelessHonor', '无名勋礼'),
        field('rewards.giftOfOdyssey', '巡星之礼'),
        field('rewards.dailyTraining', '每日实训', note='未达标时可能自动合成材料或强化遗器。'),
        field('rewards.redeemCode', '兑换礼包码', note='SRA 会尝试同时获取官方兑换码。'),
        field('redeemCodes', '兑换码', 'textarea', '多个兑换码用空格隔开。'),
    ),
    group(
        'cosmicStrife',
        '选择玩法',
        field('enabled', '旷宇纷争', 'derived'),
        field('divergentUniverse.enabled', '启用差分宇宙'),
        field('currencyWars.enabled', '启用货币战争'),
    ),
    group(
        'cosmicStrife',
        '差分宇宙',
        select('divergentUniverse.mode', '运行方式', ['单层退出', '完整对局']),
        number('divergentUniverse.runtimes', '差分宇宙次数', 0, 99999),
        field('divergentUniverse.useTechnique', '使用秘技'),
        field('pointRewards.enabled', '积分满后停止并领奖'),
        when='divergentUniverse.enabled',
    ),
    group(
        'cosmicStrife',
        '货币战争',
        field('currencyWars.username', '开拓者名称', 'string', '必填，请填写游戏内的准确名称。'),
        select('currencyWars.mode', '博弈类型', ['标准博弈', '超频博弈']),
        select('currencyWars.difficulty', '难度', _DIFFICULTY),
        number('currencyWars.runtimes', '货币战争次数', 0, 99999),
        field('currencyWars.pointRewards', '积分奖励已满时跳过'),
        field('currencyWars.strategy', '攻略', 'select', choices=list(_DATA['strategies'].items())),
        when='currencyWars.enabled',
    ),
    group(
        'cosmicStrife',
        '刷开局条件',
        field('currencyWars.reroll.enabled', '启用刷开局', note='启用后替代常规货币战争。'),
        field('currencyWars.reroll.bossNames', '首领名称', 'string', '不同阶段用分号分隔。'),
        field('currencyWars.reroll.bossAffixes', '首领词缀', 'string', '多项用空格分隔。'),
        field('currencyWars.reroll.partners', '奇遇伙伴', 'string', '多项用空格分隔。'),
        field('currencyWars.reroll.investEnvironments', '投资环境', 'string', '多项用空格分隔。'),
        field('currencyWars.reroll.investStrategies', '投资策略', 'string', '不同阶段用分号分隔。'),
        when='currencyWars.enabled',
    ),
    group(
        'cosmicStrife',
        '货币战争高级选项',
        field('currencyWars.advanced.skipShopRefresh', '跳过商店刷新'),
        field('currencyWars.advanced.skipApplyStrategy', '跳过应用攻略'),
        field('currencyWars.advanced.skipHarvestCrystals', '跳过收取水晶'),
        field('currencyWars.advanced.skipEquip', '跳过装备分配'),
        when='currencyWars.enabled',
    ),
    group(
        'missionAccomplished',
        '完成后操作',
        field('enabled', '启用完成后操作'),
        field('logout', '登出游戏账号'),
        field('exitGame', '退出游戏'),
        field('exitApp', '退出助手'),
        field('logoff', '注销系统用户'),
        field('sleep', '系统睡眠'),
        field('shutdown', '系统关机', note='与注销、睡眠、退出助手互斥。系统操作依赖运行环境，可能中断远程服务。'),
    ),
]
_GENERAL = [
    group(
        'general',
        '识别与重试',
        field('ocrMatchConfidence', '文字识别置信度', 'number', '0 到 1，越高越严格。', low=0, high=1),
        field('templateMatchConfidence', '模板匹配置信度', 'number', low=0, high=1),
        field('isRetryOnTaskFailure', '失败后重启并重试', note='打开后，QQ 和面板的快捷刷取与领奖将暂停使用，保存的配置仍可执行。'),
        number('maxRetryCount', '最多重试次数', 0, 99),
        field('gameArgs.autoButtle', '自动战斗', note='实际取决于游戏内设置。'),
        field('cloudGame.browser.headless', '浏览器无头模式', note='下次启动浏览器时生效。'),
        field('cloudGame.browser.muteAudio', '浏览器静音'),
    ),
    group(
        'general',
        '助手快捷键',
        *[
            field('keybindings.' + key, title, 'hotkey')
            for key, title in [('e', '施放秘技'), ('f1', '活动界面'), ('f2', '纪行界面'), ('f3', '卡池界面'), ('f4', '指南界面'), ('stop', '停止任务')]
        ],
    ),
]

_EXT_TITLES = {
    'enabled': '启用自动切号',
    'account_hint': '账号提示',
    'skip_plot': '自动跳过剧情',
    'score': '已有乐谱名称',
    'speed': '速度倍率',
    'loop': '循环次数',
    'start_delay': '启动延迟',
    'dry_run': '仅预演',
    'enable_hotkeys': '启用快捷键',
    'hotkey_pause': '暂停键',
    'hotkey_reset': '重置键',
    'version_start_date': '版本起始日',
    'version_days': '版本天数',
    'preview_before_end_days': '前瞻提前天数',
    'preview_status': '前瞻状态',
    'endgame_refresh_interval_days': '末日玩法刷新间隔',
    'endgame_first_refresh_offset_days': '首次刷新偏移',
    'endgame_refresh_count_override': '手动指定刷新次数',
    'include_today_endgame': '包含今日高难奖励',
    'weekly_reset_weekday': '周刷新日',
    'weekly_count_override': '手动指定周数',
    'include_today_weekly': '计入本周奖励',
    'version_compensation_jade': '更新补偿星琼',
    'has_monthly_card': '持有月卡',
    'daily_jade_without_card': '每日星琼（无月卡）',
    'daily_jade_with_card': '每日星琼（有月卡）',
    'endgame_jade_per_refresh': '高难每期星琼',
    'weekly_universe_jade': '每周宇宙星琼',
    'preview_jade': '前瞻星琼',
    'scan_bag': '扫描背包',
    'manual_current_jade': '现有星琼',
    'manual_special_pass': '专票',
    'manual_normal_pass': '通票',
    'scan_event_guide': '扫描活动指南',
    'event_reward_type': '活动奖励类型',
    'manual_event_jade': '活动星琼',
    'manual_event_special_pass': '活动专票',
    'manual_event_normal_pass': '活动通票',
}


async def _extensions(client):
    data = await _request(client, '/extensions')
    return {e['id']: dict(label=e['name'], executable=e.get('executable') is True) for e in data if e.get('id') in _EXTENSIONS}


async def _extension_groups(client, name):
    schema = await _request(client, f'/extensions/{name}/schema')
    fields = []
    for key, info in schema['properties'].items():
        if key not in _EXT_TITLES and key not in ('开拓者名称', '攻略', '运行次数', '难度', '超频博弈'):
            continue
        title = _EXT_TITLES.get(key, key)
        note = info.get('description', '')
        if key == '难度':
            fields.append(select(key, title, _DIFFICULTY))
        elif 'enum' in info:
            fields.append(field(key, title, 'select', choices=[[v, v] for v in info['enum']]))
        elif key == 'account_hint':
            fields.append(field(key, title, 'private', '留空保留原提示，填写将替换。不会回显账号信息。'))
        elif key == 'score':
            fields.append(field(key, title, 'string', '仅限助手已有的名称，不接受文件路径。'))
        elif info['type'] in ('string', 'boolean', 'integer', 'number'):
            fields.append(field(key, title, info['type'], note, low=info.get('minimum', 0), high=info.get('maximum', 10000000)))
    return [group('extension', '扩展选项', *fields)]


def _require(ok, message='配置或参数不正确。'):
    if not ok:
        raise SRAError(message)


def _tasklist(rows):
    _require(isinstance(rows, list) and len(rows) <= 100, '每个配置最多 100 项副本任务。')
    jobs = []
    for row in rows:
        _require(isinstance(row, dict) and isinstance(row.get('id'), str))
        kind = CATALOG.get(row['id'])
        _require(kind and type(row.get('level')) is int, '未知副本类型或关卡。')
        level = next((item for item in kind['levels'] if item['id'] == row['level']), None)
        _require(level is not None, '该副本没有所选关卡。')
        auto = row.get('autoDetect')
        count = row.get('count')
        rounds = row.get('runtimes')
        _require(type(auto) is bool and type(count) is int and 1 <= count <= kind['max_count'], '每轮次数超出所选副本上限。')
        _require(type(rounds) is int and (0 if auto else 1) <= rounds <= 99, '手动轮数需在 1 到 99 之间。')
        jobs.append(dict(id=row['id'], name=kind['name'], level=level['id'], levelName=level['name'], count=count, runtimes=rounds, autoDetect=auto))
    return jobs


def _validate(f, value):
    kind = f['type']
    if kind == 'tasks':
        return _tasklist(value)
    if kind == 'boolean':
        valid = type(value) is bool
    elif kind == 'select':
        valid = any(type(value) is type(k) and value == k for k, _ in f['choices'])
    elif kind in ('integer', 'number'):
        valid = (type(value) is int or (kind == 'number' and type(value) is float)) and f['min'] <= value <= f['max'] and math.isfinite(value)
    else:
        valid = isinstance(value, str) and len(value) <= (4096 if kind == 'textarea' else 320) and '\x00' not in value
        if valid and (kind == 'hotkey' or f['key'].startswith('hotkey_')):
            valid = bool(re.fullmatch(r'([a-z0-9]|f(?:[1-9]|1[0-2])|esc|space|enter|tab)', value, re.I))
        if valid and f['key'] == 'score':
            valid = bool(re.fullmatch(r'[\w \-()（）·]{1,100}', value))
    _require(valid, '请检查「' + f['label'] + '」的类型或取值。')
    return value


def _clean(groups, data):
    visible = {}
    for g in groups:
        sec = g['section']
        target = visible.setdefault(sec, {})
        for f in g['fields']:
            key = f['key']
            if key not in data[sec]:
                continue
            val = data[sec][key]
            if key == 'tasklist':
                val = [{k: job[k] for k in ('id', 'name', 'level', 'levelName', 'count', 'runtimes', 'autoDetect') if k in job} for job in val]
            if f['type'] == 'private' or (key in ('score', 'currencyWars.strategy') and re.search(r'[/\\]|\.json', str(val), re.I)):
                val = ''
            target[key] = val
    return visible


def _revision(visible):
    return hashlib.sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest()


def _check_cosmic(cw):
    if not cw['enabled']:
        return
    _require(any(cw[flag] for flag in COSMIC_MODES), '请至少选择一个旷宇纷争玩法。')
    if cw['currencyWars.enabled']:
        _require(cw['currencyWars.username'].strip(), '请填写货币战争的开拓者名称。')
        _require(cw['currencyWars.runtimes'] > 0, '货币战争次数至少为 1。')
    if cw['divergentUniverse.enabled']:
        _require(cw['divergentUniverse.runtimes'] > 0, '差分宇宙次数至少为 1。')


def _patch(groups, data, changes):
    allowed = {(g['section'], f['key']): f for g in groups for f in g['fields']}
    _require(isinstance(changes, dict) and changes, '请先修改配置。')
    for sec, fields in changes.items():
        _require(isinstance(fields, dict) and fields)
        if sec == 'cosmicStrife':
            _require('enabled' not in fields, '玩法开关已更新，请刷新面板后重新选择。')
            if COSMIC_MODES.keys() & fields.keys() and not data[sec]['enabled']:
                # 旧配置及从任务列表移除的配置可能保留子开关，不能顺带恢复未选的玩法。
                for flag in COSMIC_MODES:
                    data[sec][flag] = False
        for key, val in fields.items():
            f = allowed.get((sec, key))
            _require(f and key in data[sec], '包含不支持的字段。')
            if f['type'] == 'private' and not val:
                continue
            data[sec][key] = _validate(f, val)
            if key == 'currencyWars.strategy':
                data[sec]['currencyWars.strategyIndex'] = _STRATEGIES.index(val)
    if 'missionAccomplished' in data:
        end = data['missionAccomplished']
        _require(sum(bool(end[k]) for k in ('exitApp', 'logoff', 'sleep', 'shutdown')) <= 1, '退出助手、注销、睡眠、关机只能选择一项。')
        cw = data['cosmicStrife']
        if COSMIC_MODES.keys() & changes.get('cosmicStrife', {}).keys():
            cw['enabled'] = any(cw[flag] for flag in COSMIC_MODES)
        _check_cosmic(cw)
        power = data['trailblazePower']
        if power['replenish.enabled']:
            _require(power['replenish.times'] > 0, '允许补充体力时请指定最多补充次数。')


def _warnings(data):
    warnings = []
    if 'startGame' not in data:
        return warnings
    p = data['trailblazePower']
    r = data['receiveRewards']
    end = data['missionAccomplished']
    if p['enabled']:
        warnings.append('执行开拓力任务')
        if p['replenish.enabled']:
            way = ['后备开拓力', '燃料', '星琼'][p['replenish.way']]
            warnings.append(f'使用{way}补充体力，最多 {p["replenish.times"]} 次')
        if any(v.get('id') == 'ornament_extraction' for v in p['tasklist']):
            warnings.append('饰品提取可能消耗沉浸器')
    if r['enabled'] and r['rewards.dailyTraining']:
        warnings.append('每日实训可能合成材料或强化遗器')
    if end['enabled']:
        warnings.extend(f['label'] for f in _PROFILE[-1]['fields'][1:] if end.get(f['key']))
    return warnings


async def _names(client):
    names = await _request(client, '/configs')
    return [n for n in names if isinstance(n, str) and _CONFIG.fullmatch(n) and n == n.strip(' .') and not n.startswith('_api_')]


def _valid_name(name):
    return isinstance(name, str) and bool(_CONFIG.fullmatch(name)) and name == name.strip(' .') and not name.startswith('_api_')


async def _load(client, kind, name):
    if kind == 'profile':
        _require(_valid_name(name) and name in await _names(client), '配置不存在，请刷新列表。')
        path = '/configs/' + quote(name, safe='')
        data = await _request(client, path)
        _require(data.get('version') == 4, '助手任务配置版本已变化，请先更新插件适配。')
        # SRA PUT 会保留未提交的账号、密码，不向网页提供密文。
        data['startGame'].pop('username', None)
        data['startGame'].pop('password', None)
        return path, _PROFILE, data
    if kind == 'general':
        return '/settings', _GENERAL, await _request(client, '/settings')
    _require(kind == 'extension' and name in _EXTENSIONS, '没有此扩展。')
    path = f'/extensions/{name}/config'
    data = await _request(client, path)
    groups = await _extension_groups(client, name)
    return path, groups, {'extension': json.loads(data) if isinstance(data, str) else data}


def _response(groups, data):
    visible = _clean(groups, data)
    revision = _revision(visible)
    cw = visible.get('cosmicStrife')
    if cw and not cw['enabled']:
        # 版本校验使用原始值，页面开关只反映实际会执行的玩法。
        for flag in COSMIC_MODES:
            cw[flag] = False
    return dict(groups=groups, values=visible, revision=revision, warnings=_warnings(data))


def _plan(name, data):
    """列出 SRA 将按顺序执行的已启用模块，不推断当前正在运行的任务。"""
    keys = enabled_tasks(data)
    power = data['trailblazePower']
    jobs = power['tasklist']
    rows = []
    notes = []
    for key in keys:
        values = data[key]
        if key == 'startGame':
            detail = '扫码登录' if values.get('loginMethod') == 1 else '使用助手保存的账号'
        elif key == 'trailblazePower':
            parts = []
            if power['activity.enabled']:
                parts.append('多倍活动')
            if power['useBuildTarget']:
                parts.append('培养目标')
            for job in jobs[:3]:
                kind = CATALOG.get(job.get('id'), {})
                level = next((v['name'] for v in kind.get('levels', []) if v['id'] == job.get('level')), '')
                parts.append((kind.get('name', '未知副本') + ' ' + level).strip())
            if len(jobs) > 3:
                parts.append(f'共 {len(jobs)} 个副本')
            detail = '、'.join(parts) or '未设副本、培养目标或多倍活动'
        elif key == 'cosmicStrife':
            parts = []
            if values.get('divergentUniverse.enabled'):
                parts.append(f'差分宇宙 {values["divergentUniverse.runtimes"]} 次')
            if values.get('currencyWars.enabled'):
                title = '刷开局' if values.get('currencyWars.reroll.enabled') else '货币战争'
                parts.append(f'{title} {values["currencyWars.runtimes"]} 次')
            detail = ' → '.join(parts) or '未选玩法'
        else:
            detail = (
                '、'.join(f['label'] for g in _PROFILE if g['section'] == key for f in g['fields'] if f['key'] != 'enabled' and values.get(f['key']) is True)
                or '未选子项'
            )
        rows.append(dict(key=key, label=task_label(key, data), detail=detail))
    if not rows:
        notes.append('暂未启用任务，请在自动化配置中打开所需开关。')
    elif keys == ['startGame']:
        notes.append('当前配置只启动游戏，不会自动清体力或领奖。')
    if jobs and 'trailblazePower' not in keys:
        notes.append(f'保留了 {len(jobs)} 项副本，但开拓力总开关已关闭。')
    return dict(name=name, tasks=rows, notes=notes, revision=_revision(_clean(_PROFILE, data)), warnings=_warnings(data))


async def _remove(client, path, name, key, data):
    _require(isinstance(key, str) and key in enabled_tasks(data), '该任务不存在或已经移除。请刷新任务列表。')
    # SRA 的五项任务由 enabled 控制，关闭目标项可保留其参数和整个副本队列。
    label = task_label(key, data)
    data[key]['enabled'] = False
    await _request(client, path, data, method='PUT')
    _, _, saved = await _load(client, 'profile', name)
    _require(_clean(_PROFILE, saved) == _clean(_PROFILE, data), '保存结果与预期不符，请刷新配置核对。')
    return dict(_plan(name, saved), message=f'已从「{name}」移除「{label}」，详细设置已保留。')


async def _editor(client, body):
    op = body.get('op')
    kind = body.get('kind')
    name = body.get('name', '')
    _require(isinstance(name, str) and isinstance(kind, str))
    if op == 'names':
        return dict(names=await _names(client))
    if op == 'status':
        return await task_status(client)
    if op == 'plan':
        _require(kind == 'profile')
        _, _, data = await _load(client, kind, name)
        return _plan(name, data)
    if op == 'index':
        return dict(names=await _names(client), catalog=CATALOG, tasks={key: v[0] for key, v in _TASKS.items()}, extensions=await _extensions(client))
    if op == 'load':
        _, groups, data = await _load(client, kind, name)
        return _response(groups, data)
    _require(body.get('confirm') is True, '请确认本次更改。')
    if op == 'stop' and kind == 'extension':
        _require(name in _EXTENSIONS)
        await _request(client, f'/extensions/{name}/stop', {})
        return dict(message='已请求停止扩展。')
    # 全局和扩展设置有独立的保存接口，不改本次执行的任务列表。
    if not (op == 'save' and kind in ('general', 'extension')):
        status = await _request(client, '/task/status')
        _require(status.get('status') in ('idle', 'completed', 'stopped', 'failed'), BUSY if op == 'run' else '正在执行任务，请在当前任务结束后再修改。')
    if op == 'create':
        _require(kind == 'profile' and _valid_name(name) and not name.isdecimal() and name.lower() != 'all', '请使用不含路径符号的非纯数字配置名。')
        _require(name not in await _names(client), '配置名已存在。')
        path = '/configs/' + quote(name, safe='')
        await _request(client, path, {})
        # 新建云游戏配置时默认用扫码登录，不复制其他账号的凭据。
        data = await _request(client, path)
        data['startGame'].pop('username', None)
        data['startGame'].pop('password', None)
        data['startGame'].update(loginMethod=1, relogin=False)
        data['receiveRewards']['rewards.dailyTraining'] = False
        await _request(client, path, data, method='PUT')
        return dict(message='已新建配置。')
    path, groups, data = await _load(client, kind, name)
    current = _response(groups, data)
    _require(body.get('revision') == current['revision'], '配置已被修改，请重新载入后再继续。')
    if op == 'remove':
        _require(kind == 'profile')
        return await _remove(client, path, name, body.get('key'), data)
    if op == 'delete':
        _require(kind == 'profile' and name.lower() != 'default' and body.get('typed') == name, '不能删除默认配置，请完整输入需删除的配置名。')
        await _request(client, path, method='DELETE')
        return dict(message='已从助手配置列表移除。')
    if op == 'save':
        changes = body.get('changes')
        _patch(groups, data, changes)
        payload = changes if kind == 'general' else (data['extension'] if kind == 'extension' else data)
        await _request(client, path, payload, method='PUT')
        _, new_groups, updated = await _load(client, kind, name)
        if 'cosmicStrife' in changes:
            for key in ('enabled', *COSMIC_MODES):
                _require(updated['cosmicStrife'][key] == data['cosmicStrife'][key], '助手未保存玩法开关，请重新载入核对。')
        for section, fields in changes.items():
            for key in fields:
                _require(updated[section].get(key) == data[section][key], '助手未保存全部更改，请重新载入核对。')
        return dict(_response(new_groups, updated), message='配置已保存。')
    _require(op == 'run' and kind in ('profile', 'extension'))
    _require(isinstance(body.get('single', ''), str), '请指定单项任务或运行整套配置。')
    settings = await _request(client, '/settings')
    _require(settings['general'].get('cloudGame.enabled') is True, '未开启云游戏模式。')
    if 'allProfiles' in body:
        batch = body['allProfiles']
        _require(kind == 'profile' and not body.get('single') and isinstance(batch, list) and len(batch) > 1)
        names = await _request(client, '/configs')
        _require(
            isinstance(names, list) and len(names) == len(batch) and names[0] == name and all(_valid_name(n) for n in names) and len(set(names)) == len(names),
            '配置列表已变化或存在临时配置，请刷新后重试。',
        )
        for n, item in zip(names, batch, strict=True):
            _require(isinstance(item, dict) and item.get('name') == n, '配置顺序已变化，请刷新后重试。')
            profile = data if n == name else (await _load(client, 'profile', n))[2]
            _require(_revision(_clean(_PROFILE, profile)) == item.get('revision'), '配置已被修改，请刷新后重试。')
            _require(enabled_tasks(profile), f'配置「{n}」没有启用任何任务，请单独运行其他配置。')
        _require(await _request(client, '/configs') == names, '配置列表已变化，请刷新后重试。')
        await _request(client, '/task/run', {})
        return dict(message=f'已提交全部 {len(batch)} 套配置。')
    if kind == 'extension':
        info = (await _extensions(client)).get(name)
        _require(info and info['executable'], '此扩展随游戏启动生效。')
        # SRA 2.28.1 的 config 参数会改变扩展保存路径，不能把游戏配置当作扩展配置。
        await _request(client, f'/extensions/{name}/run', {})
    elif section := body.get('single'):
        _require(isinstance(section, str) and section in _TASKS)
        if section == 'cosmicStrife':
            _require(data[section]['enabled'], '请先启用差分宇宙或货币战争并保存。')
            _check_cosmic(data[section])
        await _request(client, '/task/single', {'taskName': _TASKS[section][1], 'configName': name})
        return dict(message=f'已提交单项「{task_label(section, data)}」，不会继续执行其他任务。')
    else:
        summary = task_summary(data)
        await _request(client, '/task/run', {'configName': name})
        return dict(message='已提交整套配置。' + summary)
    return dict(message='已提交扩展，请查看运行状态。')


async def editor(body):
    token = await asyncio.to_thread(_token)
    async with aiohttp.ClientSession(headers={'X-Access-Token': token}, timeout=aiohttp.ClientTimeout(total=10)) as client:
        return await _editor(client, body)
