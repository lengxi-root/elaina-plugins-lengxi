# 货币战争角色详情遮挡恢复

适配 [StarRailAssistant v2.28.1](https://github.com/Shasnow/StarRailAssistant/tree/v2.28.1) 的 `tasks/currency_wars/CurrencyWars.py`。上游及本补丁采用 [AGPL-3.0-or-later](../../../starrail/LICENSE)。这些文件供助手容器使用，部署 QQ 插件时无需复制。

## 行为

识别不到出战、跳过、幕后茶歇或选择主角时，核对左上角「角色详情」和左侧菜单，匹配后按 Esc 返回。备战阶段如右侧同时出现「详情」和「出售」或「推荐」，点击场地空白处关闭角色卡。每次等待按钮最多处理三次遮挡。确认备战与出战按钮后，最多重新读取一次前后台和备战席，重新定位按钮再交给原流程。识别不出的页面保留原有失败处理。读到陌生角色名时也会关闭信息框。

恢复只针对当前对局内的遮挡。连接中断或任务已停止时，如需接续当前局，先在游戏中确认已有进度，选择「继续进度」进入备战阶段，再单独运行货币战争。不得将启动成功作为结算依据。

## 校验与部署

1. 从匹配的原始镜像取出脚本，并记录原始文件的 SHA-256。此版本原文件为 CRLF，校验值为 `9d4fbb63c906d41c17471e36239be0c4533c47143a588e23e1404480cff0c5a3`。升级前核对源码，避免把旧文件覆盖到新版镜像。
2. 在隔离目录按原路径放置 LF 副本。在目录根执行 `git apply --no-index --check /path/to/currency-wars-detail.patch`，再去掉 `--check` 应用补丁。用 Python 3.12 执行 `python /path/to/verify_guard.py tasks/currency_wars/CurrencyWars.py`，测试只模拟界面响应，无需连接游戏。
3. 恢复 CRLF 后的 SHA-256 应为 `abc32922d2b4e3481b9415fc72acaca256e5cba66f56d74ceb684ef31ffe228e`。经授权后备份原 Compose 文件，在助手服务上只读挂载修复后的脚本至 `/app/tasks/currency_wars/CurrencyWars.py`。保留原登录状态与日志卷。使用固定镜像重建该服务，检查实际导入路径、脚本校验值和任务状态。
4. 回滚时移除这一条挂载并用原始镜像重建助手服务。重建会中断当前进程，应先核对运行状态。
