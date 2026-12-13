"""模块位置与旧版 AI 开发的机器人绑定兼容。"""

from functools import wraps
from pathlib import Path

from core.plugin.bot_scope import plugin_bot_scope

MODULE_DIR = Path(__file__).resolve().parent
MODULE_NAME = MODULE_DIR.name
FRAMEWORK_ROOT = MODULE_DIR.parents[1]
LEGACY_PLUGIN_NAME = "ai_dev"


def use_previous_bot_binding(handler):
    """按既有绑定执行请求，无需把路由或模块注册为插件。"""

    @wraps(handler)
    async def wrapped(request):
        from core.application import get_app

        app = get_app()
        manager = app.plugin_manager if app is not None else None
        if manager is None:
            return await handler(request)
        with plugin_bot_scope(manager, LEGACY_PLUGIN_NAME):
            return await handler(request)

    return wrapped
