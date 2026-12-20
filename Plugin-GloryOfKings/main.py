"""王者荣耀战绩插件 — 营地ID绑定 / 主页 / 战绩 / 战力 / 皮肤 / 群战绩订阅推送

运行环境: 最低 Python 3.11。别用 3.12+ 才合法的写法 —— f-string 内同引号嵌套、
表达式内反斜杠、替换字段内换行/注释, 以及 itertools.batched、Path.walk、
PEP 695 (type 语句 / def f[T]) 之类; 本机是新版解释器编译通过不代表线上 3.11 能跑。
"""

from core.plugin.context import ctx
from core.plugin.decorators import on_load, on_unload

__plugin_meta__ = {
    "name": "Plugin-GloryOfKings",
    "author": "冷曦",
    "description": (
        "王者荣耀: 营地ID绑定(多账号) + 主页/战绩/单局详情/英雄战力/皮肤查询 "
        "+ 群战绩订阅推送"
    ),
    "version": "1.1.6",
    "github": "https://github.com/lengxi-root/elaina-plugins-lengxi",
}

# 导入 app/ 子模块, 触发 @handler 注册
from .app import (
    advanced,  # noqa: F401
    auth,  # noqa: F401
    binding,  # noqa: F401
    help,  # noqa: F401
    hero,  # noqa: F401
    push,  # noqa: F401
    query,  # noqa: F401
)

_runtime = None


class PluginRuntime:
    """插件运行时 — 持有共享资源, 供 app/ 子模块调用"""

    __slots__ = ("api", "archive", "auth", "ctx", "db", "push", "rank_snapshot")

    def __init__(self, plugin_ctx):
        from .lib.api import WzryAPI
        from .lib.auth import AuthStore
        from .lib.battle_archive import BattleArchive
        from .lib.rank import RankSnapshot
        from .lib.store import PluginDB

        self.ctx = plugin_ctx
        db_path = plugin_ctx.get_data_path("wzry.db")
        self.db = PluginDB(db_path)
        self.auth = AuthStore(plugin_ctx.get_data_path("AuthPool.json"))
        self.api = WzryAPI(auth_store=self.auth)
        # 战绩归档 + 排名快照: 日报/周报/群报/排行榜的数据层
        self.archive = BattleArchive(plugin_ctx.get_data_path("BattleArchive.json"))
        self.rank_snapshot = RankSnapshot(plugin_ctx.get_data_path("RankSnapshot.json"))
        self.push = None

    async def start_push(self):
        from .app.push import PushScheduler

        self.push = PushScheduler(self)
        await self.push.start()

    async def stop_push(self):
        if self.push:
            await self.push.stop()
            self.push = None

    async def close(self):
        await self.stop_push()
        self.db.close()
        await self.api.close()

    @staticmethod
    def _bots() -> dict:
        try:
            from core.bot.manager import _bot_manager_ref

            if not _bot_manager_ref:
                return {}
            return _bot_manager_ref._bots or {}
        except Exception:
            return {}

    def get_sender(self):
        bots = self._bots()
        if not bots:
            return None
        appid = self.db.get_setting("push_appid", "")
        if appid:
            bot = bots.get(appid)
            return bot.sender if bot is not None else None
        return next(iter(bots.values())).sender

    def get_sender_for(self, appid: str, group_id: str = ""):
        appid = str(appid or "").strip()
        bots = self._bots()
        if group_id:
            appid = self.appid_for_group(group_id, appid)
            if not appid:
                return None
        if appid:
            bot = bots.get(appid)
            return bot.sender if bot is not None else None
        return self.get_sender()

    def appid_for_group(self, group_id, appid: str = "") -> str:
        gid = str(group_id)
        bots = self._bots()
        candidates = [(appid, bots.get(appid))] if appid else list(bots.items())
        for appid, bot in candidates:
            if bot is None:
                continue
            try:
                rows = bot.log_service.query_data(
                    "SELECT 1 FROM groups_users WHERE group_id=? "
                    "AND allow_proactive_msg=1 AND in_group=1 LIMIT 1",
                    (gid,),
                )
            except Exception:
                continue
            if rows:
                return str(appid)
        return ""

    def is_full_access(self, group_id, appid: str = "") -> bool:
        """检查群是否允许主动消息。"""
        return bool(self.appid_for_group(group_id, appid))


def get_runtime() -> "PluginRuntime | None":
    return _runtime


@on_load
async def _on_load():
    global _runtime
    auth.start_logins()
    _runtime = PluginRuntime(ctx)
    await _runtime.start_push()


@on_unload
async def _on_unload():
    global _runtime
    from .lib import render

    try:
        await auth.stop_logins()
    finally:
        render.clear_image_cache()
        runtime, _runtime = _runtime, None
        if runtime:
            await runtime.close()
