"""离线模拟 SRA 货币战争的按钮识别与遮罩恢复，仅取补丁文件中的待测方法。"""

import ast
import sys
from collections import deque
from pathlib import Path
from unittest.mock import Mock, sentinel

if len(sys.argv) != 2 or not __debug__:
    raise SystemExit('请使用 python verify_guard.py 已应用补丁的CurrencyWars.py')
SOURCE = Path(sys.argv[1])
LABELS = ['出战', '跳过', '幕后茶歇', '选择主角']
REGION = dict(from_x=0.9, from_y=0.65, to_x=0.98, to_y=0.75)
MISS = (-1, None)


def extract():
    tree = ast.parse(SOURCE.read_text(encoding='utf-8-sig'), filename=str(SOURCE))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'CurrencyWars')
    wanted = {'_cw_obstruction', '_wait_battle_button', 'battle'}
    methods = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name in wanted]
    assert {fn.name for fn in methods} == wanted
    plain = ast.parse('from __future__ import annotations\nclass Guard:\n    pass')
    plain.body[-1].body = methods
    namespace = {'logger': Mock(), 'CWIMG': sentinel}
    exec(compile(plain, str(SOURCE), 'exec'), namespace)
    return namespace['Guard']


Guard = extract()


class Operator:
    def __init__(self, buttons):
        self.buttons = deque(buttons)
        self.events = []
        self.actions = []
        self.fragments = {}
        self.preparation = True
        self.regions = []

    def wait_ocr_any(self, labels, **kwargs):
        assert labels == LABELS and all(kwargs.get(k) == v for k, v in REGION.items()), (labels, kwargs)
        self.events.append('wait')
        assert self.buttons, self.events
        return self.buttons.popleft()

    def ocr(self, **region):
        self.regions.append(region)
        x, y = region['from_x'], region['from_y']
        assert x < region['to_x'] and y < region['to_y'] and region['trace'] is False
        area = 'panel' if x > 0.6 else ('title' if y < 0.08 else 'menu')
        return [(None, text, 0.94) for text in self.fragments.get(area, [])]

    def locate(self, template):
        assert template is sentinel.PREPARATION_STAGE
        return sentinel.prep if self.preparation else None

    def press_key(self, key, **kwargs):
        assert key == 'esc', key
        self.events.append('esc')
        self.actions.append(('esc',))

    def click_point(self, x, y, **kwargs):
        self.actions.append(('point', x, y))
        self.events.append('point')

    def sleep(self, delay):
        assert 0 <= delay <= 5

    def click_box(self, box, **kwargs):
        self.events.append('click_box')
        self.actions.append(('box', box))

    def ocr_match(self, label, **kwargs):
        assert label in LABELS
        return None


def fake(buttons, obstructions=None):
    guard = Guard()
    op = guard.operator = Operator(buttons)
    states = deque(obstructions or [])

    def detect():
        op.events.append('detect')
        assert states, op.events
        return states.popleft()

    if obstructions is not None:
        guard._cw_obstruction = detect
    guard.refresh_character = lambda: op.events.append('field')

    def hand(force=False):
        assert force is True
        op.events.append('hand')

    guard.get_in_hand_area = hand
    guard.handle_special_event = lambda: op.events.append('special')
    guard.handle_tea_break = lambda: op.events.append('tea')
    return guard, op


def wait(guard):
    return guard._wait_battle_button(list(LABELS), dict(REGION))


def tests():
    for prep, title, menu, panel, expected in [
        (False, ['角 色', '详情'], ['光 锥', '遗器'], [], 'detail'),
        (False, ['角色详情'], ['行迹', '星魂'], [], 'detail'),
        (True, ['角色详情'], ['光锥'], [], ''),
        (True, ['角色信息'], ['行迹', '星魂'], [], ''),
        (False, [], [], ['详情', '出售'], ''),
        (True, [], [], ['详情'], ''),
        (True, [], [], ['出售', '推荐'], ''),
        (True, [], [], ['详 情', '出售'], 'card'),
        (True, [], [], ['详情', '推荐'], 'card'),
        (True, [], [], [], ''),
    ]:
        guard, op = fake([])
        op.preparation = prep
        op.fragments = dict(title=title, menu=menu, panel=panel)
        assert guard._cw_obstruction() == expected and not op.actions, op.fragments
    print('PASS 真实检测方法的 10 组 OCR/备战模板正反例，单一关键词不触发返回')
    for i in range(len(LABELS)):
        hit = (i, object())
        guard, op = fake([hit], [])
        assert wait(guard) == hit and op.events == ['wait'] and not op.actions
    print('PASS 四种正常按钮首次命中，原样返回且不做恢复操作')
    guard, op = fake([MISS], [''])
    assert wait(guard) == MISS and not op.actions and op.events == ['wait', 'detect'], op.events
    print('PASS 未识别遮罩不按键、不点击、不扫描阵容')
    for mask in ['detail', 'card']:
        old = (0, object())
        new = (0, object())
        guard, op = fake([MISS, old, new], [mask])
        assert wait(guard) == new, op.events
        assert op.events[-4:] == ['wait', 'field', 'hand', 'wait'], op.events
        assert op.actions == ([('esc',)] if mask == 'detail' else [('point', 0.30, 0.50)]), op.actions
        print('PASS', mask, '确认恢复后重读场上及备战席，返回新按钮坐标')
    guard, op = fake([MISS] * 4, ['detail'] * 3)
    assert wait(guard) == MISS
    assert len(op.actions) == 3 and op.events.count('detect') == 3 and not {'hand', 'field'}.intersection(op.events), op.events
    print('PASS 连续识别失败最多恢复三次')
    guard, op = fake([MISS, (0, object()), MISS], ['detail', ''])
    assert wait(guard) == MISS and len(op.actions) == 1, op.events
    print('PASS 复核时按钮消失，不复用旧坐标')
    final = (0, object())
    guard, op = fake([MISS, (0, object()), MISS, final], ['detail', 'card'])
    assert wait(guard) == final
    assert op.actions == [('esc',), ('point', 0.30, 0.50)] and op.events.count('field') == op.events.count('hand') == 1
    print('PASS 详情返回后再次遇到卡片，整次恢复最多刷新阵容一次')
    for idx in range(4):
        found = (idx, object())
        guard, op = fake([MISS, found], ['detail'])
        op.preparation = idx != 0
        assert wait(guard) == found and op.events == ['wait', 'detect', 'esc', 'wait'], op.events
    print('PASS 未匹配备战模板或其他按钮时不重读阵容')
    tea = object()
    guard, op = fake([MISS, (2, tea)])
    op.fragments = {'panel': ['详情', '出售']}
    assert guard.battle() is True and op.actions == [('point', 0.3, 0.5), ('box', tea)] and op.events[-1] == 'tea'
    print('PASS battle() 用真实识别方法收起备战卡片后由原流程处理茶歇')
    guard, op = fake([MISS], [''])
    try:
        guard.battle()
    except RuntimeError as exc:
        assert '未识别到战斗按钮' in str(exc)
    else:
        raise AssertionError('未知遮罩未停止')
    assert not op.actions and 'detect' in op.events
    print('PASS battle() 已接入保护，无法恢复时明确停止')


if __name__ == '__main__':
    tests()
