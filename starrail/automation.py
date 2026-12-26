"""为已进入游戏的 SRA v2.28.1 会话构造临时任务。"""

# 对应 SRA 的 tasks/config/trailblaze_power.toml 中雅利洛 VI 的金色花萼。
_TARGETS = {
    '信用点': (15, '珍藏之蕾（雅利洛VI）'),
    '经验书': (13, '回忆之蕾（雅利洛VI）'),
    '光锥经验': (14, '以太之蕾（雅利洛VI）'),
}
_ACTIONS = ('自动清体力', '刷一次', '领取奖励', '清日常')

TARGETS_TEXT = (
    '星铁副本 · 雅利洛 VI 拟造花萼（金）\n'
    '信用点、经验书、光锥经验，默认{target}。请先进入游戏主界面并解锁目标副本。\n'
    '自动清体力按当前开拓力分配挑战次数，每次 10 点。刷一次只挑战 1 次。\n'
    '领取奖励包括漫游签证、派遣、邮件、无名勋礼和巡星之礼。\n'
    '清日常先清体力再领奖。跳过每日实训和兑换码，不合成、不强化、不补充体力。'
)


def build_task(action: str, target: str = '信用点') -> dict:
    """返回 POST /api/task/run 的请求体，不改写已保存的账号配置。"""
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValueError('不支持的星铁任务')
    if not isinstance(target, str) or target not in _TARGETS:
        raise ValueError('副本仅支持信用点、经验书、光锥经验')

    level, level_name = _TARGETS[target]
    use_power = action != '领取奖励'
    reward = action in ('领取奖励', '清日常')
    tasks = []
    if use_power:
        tasks.append(
            {
                'name': '拟造花萼（金）',
                'id': 'calyx_golden',
                'level': level,
                'levelName': level_name,
                'count': 1,
                'runtimes': 1,
                'autoDetect': action != '刷一次',
            }
        )

    return {
        'persist': False,
        'config': {
            'name': 'Default',
            'version': 4,
            'startGame': {
                'enabled': False,
                'autologin': False,
                'relogin': False,
                'loginMethod': 1,
            },
            'trailblazePower': {
                'enabled': use_power,
                'useAssistant': False,
                'useBuildTarget': False,
                'materialPriority': False,
                'activity.enabled': False,
                'replenish.enabled': False,
                'replenish.times': 0,
                'replenish.way': 0,
                'tasklist': tasks,
            },
            'receiveRewards': {
                'enabled': reward,
                'rewards.trailblazeProfile': reward,
                'rewards.assignments': reward,
                'rewards.mail': reward,
                'rewards.namelessHonor': reward,
                'rewards.giftOfOdyssey': reward,
                # 实训未达标时，SRA 会尝试合成物品或强化遗器。
                'rewards.dailyTraining': False,
                'rewards.redeemCode': False,
                'redeemCodes': '',
            },
            'cosmicStrife': {'enabled': False},
            'missionAccomplished': {'enabled': False},
        },
    }
