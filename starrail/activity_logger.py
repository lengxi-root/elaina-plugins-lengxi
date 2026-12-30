"""移植自 MiaoR1Zibing 的 astrbot_plugin_sra_rms/activity_logger.py。

2026-12-26 适配 ElainaBot_v2，限制记录字段和归档总量。来源和修改说明见 NOTICE.md。
SPDX-License-Identifier: AGPL-3.0-only
"""

import json
import math
import re
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

_COMMANDS = {
    '自动化菜单',
    '启动',
    '登录码',
    '截图',
    '点击',
    '按键',
    '停止',
    '状态',
    '运行',
    '单项运行',
    '刷一次',
    '自动清体力',
    '领取奖励',
    '清日常',
    '副本列表',
    '配置列表',
    '任务列表',
    '删除任务',
    '确认删除',
    '活动记录',
    '任务日志',
}
_RESULTS = {'ok': '成功', 'fail': '失败', 'warn': '提醒'}


class ActivityLogger:
    """只记录固定命令及结果，保留当前文件和上一份归档。"""

    _max_bytes = 128 * 1024

    def __init__(self, data_dir: Path, plugin_name: str):
        name = plugin_name if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', plugin_name) else 'starrail'
        self._file = data_dir / f'{name}_activity.log'
        self._archive = self._file.with_suffix('.log.1')
        self._lock = Lock()

    def log(self, category: str, desc: str, result: str = 'ok', elapsed: float = 0.0) -> None:
        """耗时以秒计。拒绝含参数的命令和原始错误信息。"""
        if desc not in _COMMANDS or result not in _RESULTS:
            return
        if not math.isfinite(elapsed) or not 0 <= elapsed <= 86400:
            return
        entry = {
            'time': datetime.now(UTC).isoformat(timespec='seconds'),
            'category': category if category in ('command', 'sra_api') else 'command',
            'description': desc,
            'result': result,
            'elapsed': round(elapsed, 3),
        }
        line = (json.dumps(entry, ensure_ascii=False) + '\n').encode('utf-8')
        try:
            with self._lock:
                self._file.parent.mkdir(parents=True, exist_ok=True)
                if self._file.exists() and self._file.stat().st_size + len(line) > self._max_bytes:
                    self._file.replace(self._archive)
                with self._file.open('ab') as stream:
                    stream.write(line)
        except OSError:
            # 日志不可用不应使已经发送的游戏操作被判为失败。
            return

    def get_summary(self, count: int = 20) -> str:
        """按时间顺序展示最近的操作，跳过损坏记录和旧版含自定义描述的行。"""
        recent: deque[str] = deque(maxlen=max(1, min(count, 20)))
        with self._lock:
            for path in (self._archive, self._file):
                try:
                    with path.open('rb') as stream:
                        stream.seek(max(0, path.stat().st_size - self._max_bytes))
                        for line in stream:
                            try:
                                entry = json.loads(line)
                                desc = entry['description']
                                if desc not in _COMMANDS:
                                    continue
                                status = _RESULTS[entry['result']]
                                elapsed = entry['elapsed']
                                if not 0 <= elapsed <= 86400:
                                    continue
                                when = datetime.fromisoformat(entry['time']).astimezone()
                                source = '面板' if entry.get('category') == 'sra_api' else 'QQ'
                                recent.append(f'{when:%m-%d %H:%M:%S} {source} {desc} {status} {elapsed:.2f} 秒')
                            except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
                                continue
                except OSError:
                    continue
        if not recent:
            return '暂无活动记录。'
        return f'最近 {len(recent)} 条操作（服务器本地时间）\n' + '\n'.join(recent)
