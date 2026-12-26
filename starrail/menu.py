"""云星铁单图菜单与纯文本回退，共用指令、参数和使用说明。"""

from __future__ import annotations

import os
from functools import lru_cache
from io import BytesIO
from pathlib import Path

_TITLE = '星铁自动化菜单'
_GUIDE = ('仅限主人', '群聊 @机器人，私聊直接发送。整套执行请发「星铁运行 Default」。')
_HELP = '星铁自动化菜单    ·    星铁帮助    ·    /sra help'

# 每行依次为命令、参数、说明、别名、私聊限制。别名与中文命令使用相同参数。
_SECTIONS = (
    (
        '游戏操作',
        '点击坐标以 1280 × 720 截图左上角为原点',
        (
            ('星铁状态', '', '查看助手任务状态', '/sra status', False),
            ('星铁启动', '', '仅启动游戏，不会继续清体力或领奖', '', False),
            ('星铁登录码', '', '获取扫码登录二维码', '', True),
            ('星铁截图', '', '查看当前游戏画面', '', False),
            ('星铁点击', 'x y', '例如「星铁点击 640 360」点击画面中心', '', False),
            ('星铁按键', 'F', '支持 W A S D F M V ESC ENTER SPACE 1–4', '', False),
            ('星铁停止', '', '停止当前助手任务', '/sra stop', False),
        ),
    ),
    (
        '体力与奖励',
        '仅使用现有体力，体力不足时停止',
        (
            ('星铁自动清体力', '[材料]', '可选信用点、经验书、光锥经验', '', False),
            ('星铁刷一次', '[材料]', '挑战一次材料副本', '', False),
            ('星铁领取奖励', '', '领取可用奖励', '', False),
            ('星铁清日常', '[材料]', '先清体力，再领取奖励', '', False),
            ('星铁副本列表', '', '查看支持的副本和材料', '', False),
        ),
    ),
    (
        '配置与日志',
        '方括号中的参数可省略',
        (
            ('星铁配置列表', '', '查看配置名和序号', '/sra configs', False),
            ('星铁任务列表', '[配置名]', '查看启用顺序和详情，默认 Default', '', False),
            ('星铁删除任务', '序号 [配置名]', '移出单项任务，保留详细设置', '', False),
            ('星铁确认删除', '验证码', '在原会话中确认，60 秒内有效', '', False),
            ('星铁运行', '[配置名|序号|all]', '按原设置运行，all 运行全部', '/sra run', False),
            ('星铁任务日志', '[条数]', '查看助手日志', '/sra logs', True),
            ('星铁活动记录', '[条数]', '查看插件操作记录', '/sra activity', False),
        ),
    ),
)


def _default(target: str) -> str:
    return target if target in ('信用点', '经验书', '光锥经验') else '信用点'


def menu_text(target: str = '信用点') -> str:
    lines = [_TITLE, *_GUIDE]
    for index, (title, hint, rows) in enumerate(_SECTIONS):
        lines.extend(('', f'【{title}】{hint}'))
        if index == 1:
            lines.append(f'默认材料为{_default(target)}。')
        for name, args, description, alias, private in rows:
            command = f'{name} {args}'.rstrip()
            if alias:
                command += ' 或 ' + alias
            lines.append(command + '  ' + description + ('（仅私聊）' if private else ''))
    return '\n'.join([*lines, '', '查看菜单    ' + _HELP])


def _fonts():
    win = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    candidates = (
        os.environ.get('SRA_FONT_FILE'),
        win / 'msyh.ttc',
        win / 'Deng.ttf',
        win / 'simhei.ttf',
        win / 'NotoSansSC-VF.ttf',
        '/usr/share/fonts/msyh/msyh.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf',
        '/usr/share/fonts/truetype/noto/NotoSansSC-Regular.ttf',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
        '/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf',
    )
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_file():
            name = path.name.replace('Regular', 'Bold')
            bold = path.with_name({'msyh.ttc': 'msyhbd.ttc', 'Deng.ttf': 'Dengb.ttf'}.get(name, name))
            yield str(path), str(bold if bold.is_file() else path)


def _icon(canvas, name, x, y, side, ink, tint):
    """以 32 × 32 的坐标绘制线性图标，缩小后保留平滑边缘。"""
    from PIL import Image, ImageDraw

    unit = 8
    tile = Image.new('RGBA', (32 * unit, 32 * unit))
    pen = ImageDraw.Draw(tile)
    pen.rounded_rectangle((0, 0, 32 * unit - 1, 32 * unit - 1), radius=9 * unit, fill=tint)

    def line(*points):
        path = [(int(px * unit), int(py * unit)) for px, py in points]
        pen.line(path, ink, width=14, joint='curve')
        for px, py in path:
            pen.ellipse((px - 6, py - 6, px + 6, py + 6), ink)

    def circle(cx, cy, r, fill):
        pen.ellipse(((cx - r) * unit, (cy - r) * unit, (cx + r) * unit, (cy + r) * unit), fill, outline=ink, width=13)

    if name == 'dashboard':
        for left, top, bottom in ((7, 7, 17), (7, 21, 25), (18, 7, 11), (18, 15, 25)):
            pen.rounded_rectangle((left * unit, top * unit, (left + 7) * unit, bottom * unit), radius=14, outline=ink, width=14)
    elif name == 'game':
        line(
            (11, 9),
            (21, 9),
            (23, 9.5),
            (24.5, 11),
            (25.5, 14),
            (27, 20.5),
            (26.5, 22),
            (25, 23.5),
            (23.5, 23.5),
            (22, 23),
            (19, 20),
            (13, 20),
            (10, 23),
            (8.5, 23.5),
            (7, 23.5),
            (5.5, 22),
            (5, 20.5),
            (6.5, 14),
            (7.5, 11),
            (9, 9.5),
            (11, 9),
        )
        line((10, 14.5), (14, 14.5))
        line((12, 12.5), (12, 16.5))
        circle(19, 15.5, 1, ink)
        circle(22, 13, 1, ink)
    elif name == 'energy':
        line((17.5, 5.5), (7, 17.5), (15, 17.5), (13.5, 26.5), (25, 13.5), (16, 13.5), (17.5, 5.5))
    elif name == 'settings':
        for cx, cy in ((13, 10), (20, 16), (12, 22)):
            line((7, cy), (25, cy))
            circle(cx, cy, 2.4, tint)
    tile = tile.resize((side, side), Image.Resampling.LANCZOS)
    canvas.paste(tile, (x, y), tile)


@lru_cache(maxsize=3)
def _render(regular: str, bold: str, target: str) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    width, header, row, section, padding, gap = 1200, 238, 78, 112, 16, 30
    heights = [section + len(rows) * row + padding for _, _, rows in _SECTIONS]
    height = header + sum(heights) + gap * (len(heights) - 1) + 130
    canvas = Image.new('RGB', (width, height), '#ffffff')
    draw = ImageDraw.Draw(canvas)
    text, secondary, accent = '#1a1a2e', '#4a4a6a', '#5865f2'
    groups = (('game', accent, '#e9ebfb'), ('energy', '#29a28d', '#e2f3f0'), ('settings', '#9273d9', '#efebfa'))
    left, right = 82, 1118

    @lru_cache(maxsize=24)
    def font(path, size):
        return ImageFont.truetype(path, size=size)

    def label(x, y, value, size, color, *, strong=False, align='l', limit=1200):
        face = bold if strong else regular
        while size > 22 and draw.textlength(value, font=font(face, size)) > limit:
            size -= 1
        style = font(face, size)
        # 中文和拉丁字形按真实墨迹高度居中。
        top, bottom = draw.textbbox((0, 0), value, font=style)[1::2]
        draw.text((x, y - (top + bottom) // 2), value, font=style, fill=color, anchor=align + 'a', stroke_width=int(strong and regular == bold))
        return x + round(draw.textlength(value, font=style))

    def badge(x, y, value, color, fill, *, size=26, align_right=False):
        w = round(draw.textlength(value, font=font(regular, size))) + 32
        if align_right:
            x -= w
        draw.rounded_rectangle((x, y - 23, x + w, y + 23), radius=12, fill=fill)
        label(x + w // 2, y, value, size, color, align='m')

    # 非中文字体对不同汉字可能只绘制相同缺字方框。
    for path in {regular, bold}:
        face = font(path, 32)
        if bytes(face.getmask('星')) == bytes(face.getmask('铁')):
            raise ValueError('缺少中文字符')

    _icon(canvas, 'dashboard', 48, 46, 98, '#ffffff', accent)
    label(174, 95, _TITLE, 65, text, strong=True)
    badge(1152, 95, _GUIDE[0], '#4752c4', '#eff0fe', size=29, align_right=True)
    label(49, 185, _GUIDE[1], 31, secondary, limit=1100)

    y = header
    for index, (title, hint, rows) in enumerate(_SECTIONS):
        kind, ink, tint = groups[index]
        bottom = y + heights[index]
        draw.rounded_rectangle((43, y + 4, 1157, bottom + 4), radius=30, fill='#f4f5f7')
        draw.rounded_rectangle((42, y, 1158, bottom), radius=30, fill='#f8f9fa', outline='#e5e7eb', width=2)
        _icon(canvas, kind, left, y + 25, 62, ink, tint)
        label(164, y + 56, title, 40, text, strong=True)
        if index == 1:
            badge(390, y + 56, '默认材料  ' + target, '#167c69', tint)
        label(right, y + 56, hint, 28, secondary, align='r')
        y += section
        for name, args, description, alias, private in rows:
            draw.line((left, y, right, y), '#e6e8ed', 2)
            mid = y + row // 2
            end = label(left, mid, name, 33, text, strong=True)
            if args:
                label(end + 13, mid, args, 28, '#4752c4', limit=450 - end)
            end = label(492, mid, description, 30, secondary, limit=413 if alias else 626)
            if private:
                badge(end + 20, mid, '仅私聊', '#4752c4', '#e9ebfb', size=25)
            if alias:
                label(right, mid, alias, 29, accent, align='r', limit=192)
            y += row
        y = bottom + gap
    label(54, height - 66, '查看菜单', 31, secondary, strong=True)
    label(1146, height - 66, _HELP, 31, accent, align='r')
    out = BytesIO()
    canvas.save(out, format='PNG')
    return out.getvalue()


def menu_image(target: str = '信用点') -> bytes | None:
    """返回 PNG。渲染不可用时由调用方使用 menu_text()。"""
    try:
        for regular, bold in _fonts():
            try:
                return _render(regular, bold, _default(target))
            except (OSError, ValueError, RuntimeError):
                continue
    except (ImportError, OSError):
        pass
    return None
