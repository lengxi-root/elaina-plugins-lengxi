"""ElainaBot AI 开发模块的 Web 工作台与外部接入生命周期。"""

import asyncio
import os
import shutil
import tempfile
from pathlib import Path

from core.base.logger import EXTENSION, get_logger
from core.plugin.bot_scope import use_plugin_scope
from core.plugin.web_pages import get_routes, register_page, unregister_page

from .runtime import FRAMEWORK_ROOT, LEGACY_PLUGIN_NAME, MODULE_DIR, MODULE_NAME
from .services import central
from .services import config as aiconfig
from .storage.repository import AIStore
from .web import external
from .web import routes as webpanel

__module_meta__ = {
    "name": "AI 开发助手",
    "author": "冷曦",
    "description": "通过中央 AI LLM 模块调用模型并自主编写/修改框架插件",
    "version": "2.1.0",
    "github": "https://github.com/lengxi-root/elaina-plugins-lengxi",
}

log = get_logger(EXTENSION, "ai_dev")

_PANEL_HTML = str(MODULE_DIR / "assets" / "panel.html")
_PAGE_KEY = "ai-dev"
_capability_task: asyncio.Task | None = None

_ICON = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M12 2a3 3 0 0 0-3 3v1a3 3 0 0 0-3 3 3 3 0 0 0-3 3 3 3 0 0 0 3 3v1a3 3 0 0 0 3 3 '
    '3 3 0 0 0 3 3 3 3 0 0 0 3-3 3 3 0 0 0 3-3v-1a3 3 0 0 0 3-3 3 3 0 0 0-3-3 3 3 0 0 0-3-3V5a3 3 0 0 0-3-3z"/>'
    '<path d="M12 8v8M8 12h8"/></svg>'
)


def _migrate_legacy_settings(data_dir: Path, legacy_dir: Path):
    marker = data_dir / ".legacy-plugin-imported"
    if marker.exists() or not legacy_dir.is_dir() or legacy_dir.resolve() != legacy_dir:
        return
    source = legacy_dir / "runtime_config.json"
    target = data_dir / source.name
    if (
        source.is_file()
        and not source.is_symlink()
        and not target.exists()
        and not target.is_symlink()
    ):
        temporary = None
        try:
            with (
                source.open("rb") as old,
                tempfile.NamedTemporaryFile(dir=data_dir, delete=False) as output,
            ):
                temporary = Path(output.name)
                shutil.copyfileobj(old, output)
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    marker.touch()


def _legacy_plugin_dir(app):
    from core.plugin.manager import PluginManager

    if any(route["path"].startswith("/api/ext/aidev/") for route in get_routes()):
        raise RuntimeError("AI 开发接口已被占用，请在后台停用旧版 AI 开发插件")
    plugins_dir = FRAMEWORK_ROOT / "plugins"
    legacy = plugins_dir / LEGACY_PLUGIN_NAME
    if (legacy / "main.py").is_file():
        # 冷启动时模块先于插件加载，因此也检查旧插件的持久化开关。
        manager = app.plugin_manager or PluginManager(plugins_dir)
        if not manager.is_load_disabled(LEGACY_PLUGIN_NAME):
            raise RuntimeError("请先停用旧版 AI 开发插件，再启用模块")
    return legacy


async def setup(ctx):
    """初始化存储、注册 Web 路由并联接中央 AI 服务。"""
    from core.application import get_app

    global _capability_task
    app = get_app()
    if app is None:
        raise RuntimeError("框架未初始化")
    legacy_dir = _legacy_plugin_dir(app)
    data_dir = Path(ctx.data_dir).resolve()
    await asyncio.to_thread(_migrate_legacy_settings, data_dir, legacy_dir / "data")
    store = getattr(app, "_ai_dev_store", None)
    if store is None or Path(store._data_dir).resolve() != data_dir:
        app._ai_dev_store = await asyncio.to_thread(AIStore, str(data_dir))

    # 模块可能由有机器人绑定的插件启用，路由与中央能力任务应由模块持有。
    with use_plugin_scope(None):
        try:
            register_page(
                key=_PAGE_KEY,
                label="AI 开发",
                source="module",
                source_name=MODULE_NAME,
                icon=_ICON,
                html_file=_PANEL_HTML,
            )
            webpanel.register_routes()
            external.start()
            injected = central.register_capabilities() if aiconfig.enabled() else []
            if injected:
                log.info("已向中央 AI LLM 注入 %s 个 AI 开发能力", len(injected))
            _capability_task = asyncio.create_task(
                _watch_ai_service(), name="ai-dev-capabilities"
            )
        except BaseException:
            await teardown()
            raise
    log.info("AI 开发助手模块已启用")


async def teardown():
    global _capability_task
    external.stop()
    webpanel.unregister_routes()
    unregister_page(_PAGE_KEY)
    try:
        if _capability_task is not None:
            task, _capability_task = _capability_task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await webpanel.stop_jobs()
    finally:
        central.unregister_capabilities()


async def _watch_ai_service() -> None:
    while True:
        central.get_service()
        await asyncio.sleep(5)
