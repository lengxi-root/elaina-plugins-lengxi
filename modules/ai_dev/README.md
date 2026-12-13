# AI 开发助手

开发执行模式可读写工作区、检查差异、运行测试并热重载插件；只读分析模式仅提供查询工具。

## 安装为模块

将整个 `modules/ai_dev/` 目录放入 ElainaBot v2 的 `modules/`，在框架后台的拓展模块管理中启用「AI 开发助手」。工作台位于后台侧边栏「AI 开发」，外部 AI 通过下方的 HTTP API 接入。模块入口为 `setup(ctx)` 和 `teardown()`，QQ 消息发送等操作通过 Web 或外部工具调用。

从旧版升级时，先停用 `plugins/ai_dev` 的插件入口，再启用模块。首次启用只从旧插件的数据目录导入 `runtime_config.json`，已有模块设置优先。旧会话和事件记录留在原目录，新对话从模块的 `data/` 开始。外部 API 路径为 `/api/ext/aidev/external`。停用或重载模块会撤销外部授权并关闭当前工作台事件流，重新启用后可签发新密钥。

## 开发流程

启用「计划 → 开发 → 验证流程」后，复杂任务会被引导先读取必要证据，通过 `update_plan` 维护 pending / in_progress / completed 步骤，再修改、检查 Git diff、测试和报告结果。计划随当前会话事件保存，并在面板事件流显示。简单任务无需创建计划。此流程是模型工作指引，不代表测试必然通过；完成证据仍由现有执行校验器检查。

`batch_read` 支持并发执行 1–8 个独立只读查询，每项返回独立结果或错误；写入、测试、热重载和嵌套批量调用会被拒绝。需要完成证据的验证操作仍应直接调用对应工具。

## 设置

点击面板设置按钮可调整温度、最大工具轮数、历史用户轮数、单工具等待超时、相同参数失败上限、开发与分析附加要求，以及 Skills / MCP / Agent 中央能力。接口和密钥继续由中央 AI LLM 管理。

- 历史按完整用户轮次裁剪，保留最近指定数量，不拆开工具调用与返回。
- 单工具超时限制异步等待；已在底层线程或外部进程执行的操作可能继续运行，超时后应检查实际状态再决定是否重试。
- 同一工具和参数失败达到上限后拒绝再次执行，提示模型改变参数或方案；整个任务仍受工具轮数限制。
- 当前任务的计划记录在会话事件中；每个新用户请求重新建立执行上下文。

## 外部 AI 接入

用外部 AI 可达的地址打开框架后台，在「AI 开发 → 设置 → 外部接入」填写 **1–24 小时**并签发密钥，再用「复制给 AI」把接入地址、一次性密钥和只读检查指引私下交给支持 HTTP 请求的 AI 客户端。初始状态为未授权，每次只有一枚待兑换密钥或一个有效会话。密钥明文只在签发时显示，兑成会话后沿用签发时的到期时间。重新签发、撤销、切换 HTTP 设置、关闭 AI 开发助手、热重载或重启框架都会使现有授权失效。已开始的调用可继续完成。

接入 API 挂载在框架现有 Web 端口的 `/api/ext/aidev/external` 下。远程默认使用 HTTPS。同机 HTTPS 反向代理可转发至框架的回环监听地址，并覆盖 `X-Forwarded-Proto` 为 `https`。本机客户端可直接使用回环 HTTP。在受信任的网络，可在接入窗口开启「允许 HTTP 接入」，然后使用 `http://服务器IP:端口/web/` 打开后台并签发密钥。HTTP 会明文传输密钥、会话令牌和数据，公网请使用 HTTPS。代理的日志配置应省略 `Authorization` 请求头和凭据响应正文。[OWASP REST API 安全指南](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html#https)

| 方法和路径 | 用途 | 凭据 |
| --- | --- | --- |
| `GET /access` | 查询授权状态、到期时间及 HTTP 设置 | 框架面板登录 |
| `POST /settings` | 切换 HTTP 接入，提交 `{"allow_http": true}` 或 `{"allow_http": false}` | 框架面板登录 |
| `POST /access` | 签发并返回一次性 `key`，请求体为 `{"hours": 2}` | 框架面板登录 |
| `DELETE /access` | 撤销当前密钥或会话 | 框架面板登录 |
| `POST /session` | 兑换 `access_token`，无需请求体 | `Authorization: Bearer <一次性密钥>` |
| `GET /tools` | 获取 OpenAI function 工具描述与参数定义 | `Authorization: Bearer <会话令牌>` |
| `GET /interfaces` | 列出当前框架后台路由、对应的外部工具及各路由的适用范围 | `Authorization: Bearer <会话令牌>` |
| `POST /call` | 执行 `{"name":"工具名","arguments":{...}}` | `Authorization: Bearer <会话令牌>` |

外部客户端按以下顺序请求。`expires_at` 为 Unix 时间戳（秒）。客户端可把 `/tools` 返回的 `tools` 交给支持 OpenAI function calling 的模型，并把模型的函数名和解析后的参数对象提交给 `/call`，再将 `result` 交回模型。

```sh
BASE=https://bot.example.com:8443/api/ext/aidev/external
curl --fail-with-body -X POST "$BASE/session" \
  -H "Authorization: Bearer $ELAINA_PAIRING_KEY"

# 将上一步的 access_token 放入 ELAINA_ACCESS_TOKEN，再获取工具和调用。
curl --fail-with-body "$BASE/tools" \
  -H "Authorization: Bearer $ELAINA_ACCESS_TOKEN"
curl --fail-with-body -X POST "$BASE/call" \
  -H "Authorization: Bearer $ELAINA_ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"framework_status","arguments":{}}'
```

### 可调用的框架能力

| 范围 | 操作 |
| --- | --- |
| 框架与维护 | 运行指标、依赖、日志元数据、版本、更新日志、官方更新、进度与重启 |
| 机器人 | 连接状态、启停、消息及行为配置、插件机器人绑定 |
| 消息与群 | 文本、Markdown、图片及附件发送与回复、指定消息撤回、会话列表、历史分页、单条查询和正文搜索、群资料刷新、群备注、成员角色、禁言 |
| 统计与数据 | 今日汇总、历史日期、排行、群生命周期事件、趋势图、指定机器人资料表的分页查询、搜索和按主键删除 |
| 插件与模块 | 已安装扩展、配置文件名、文件级启停、重载、指令、卸载、市场目录与详情 |
| QQ 菜单与面板 | 全局菜单、指令面板、关联对象、批量变更、配置导出与导入 |

`/interfaces` 以框架实际注册的后台路由生成清单，`tools` 字段列出对应的可调用工具名。工具可能为多个后台路由提供统一入口，例如 `get_statistics` 的 `view` 参数。`/tools` 返回精确的请求参数。

从旧版升级后，机器人相关工具继续读取 `data/plugin_bots.yaml` 中原有的 `ai_dev` 绑定。框架更新使用官方提交校验和备份，卸载扩展保留 `data/` 与 `config/`。面板登录、账号扫码、原始凭据、可执行源码编辑和上传、通用代理、任意文件路径与原生 SQL 由其管理端权限控制。外部会话失效时返回 `401`。若兑换响应丢失，请在面板重新签发。外部操作串行执行，已有操作时返回 `409`；有副作用的请求超时后先查询当前状态。

### QQ 消息操作

以下请求都提交到 `POST /call`。`appid` 取自 `list_bots`，聊天 OpenID 可从 `list_chats` 获取。发送时 `target_type` 为 `group` 或 `private`，查询和撤回时 `chat_type` 为 `group` 或 `user`。

| 工具 | 用途 |
| --- | --- |
| `send_qq_message` | 发送文本或 Markdown，成功时返回 QQ 的 `message_id`，有平台引用 ID 时也返回 `reference_id` |
| `send_qq_image`、`send_qq_attachment` | 发送 base64 图片、视频、语音或文件，编码前大小约限 512 KiB |
| `list_chats`、`get_chat_history` | 列出会话和分页查历史，下一页传 `next_cursor`，首次查询可从 `last_msg_id` 获取今日最近的可回复消息 ID |
| `get_qq_message`、`search_chat_messages` | 按消息 ID 查一条记录，或按日期和正文关键词搜索本地历史 |
| `recall_qq_message` | 按机器人、会话和 QQ 消息 ID 撤回，`history_updated` 表示框架本地记录已标记，查询时可见 `recalled: true` |

发送时可传 `message_id` 回复已有消息，或传 `event_id` 使用事件回复。通过 `quote_message_id` 可以引用同一会话中的已记录消息，也可以直接传历史返回的 `REFIDX_` 引用 ID。

```json
{"name":"send_qq_message","arguments":{"appid":"12345","target_type":"group","target_id":"GROUP_OPENID","text":"测试消息"}}
```

```json
{"name":"get_chat_history","arguments":{"appid":"12345","chat_type":"group","chat_id":"GROUP_OPENID","limit":20}}
```

```json
{"name":"recall_qq_message","arguments":{"appid":"12345","chat_type":"group","chat_id":"GROUP_OPENID","message_id":"发送返回或历史记录中的 QQ 消息 ID"}}
```

## 验证

`python -m unittest discover -s modules/ai_dev/tests -v`

外部接入回归检查需要框架代码位于 Python 导入路径中（从框架根目录运行或将框架根目录加入 `PYTHONPATH`），无需启动机器人或配置模型密钥。实际模型对话与热重载需要在安装后的框架中验证。

## 流程稳定性

- Python 文件新建和编辑都会先做 AST 语法检查；不合法内容不会落盘，返回行号与错误原因供模型修正。
- 文件写入采用同目录临时文件加原子替换，并串行处理本进程的写入，减少中断造成文件不完整的风险。
- `verify_change` 在语法、测试或重载失败时停止后续阶段，返回已执行步骤、差异和修复提示。
- 完成校验识别批量查询以及组合验证中的成功步骤，减少因遗漏证据导致的重复调用；仍要求必要的真实修改与验证。

## 查看文件改动

对话中会显示「文件改动」区域，列出本轮成功新增、修改、删除的文件。展开每次操作可查看红绿代码差异、旧行号与新行号，以及增加/删除行数。运行时与历史对话共用同一份工具结果记录，也可在工具调用详情查看。

差异对应每次工具操作前后的文本，不依赖 Git，也不混入之前已有的工作区改动。同一文件多次编辑会分别显示操作记录。大文件或敏感文件只显示说明；过长差异会截断并标注。升级之前的历史记录未保存差异，无法补出当时的修改内容。
