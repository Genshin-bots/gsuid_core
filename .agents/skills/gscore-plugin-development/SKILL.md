---
name: gscore-plugin-development
description: >-
  早柚核心业务插件开发指南。新建或改造 GsCore 业务插件、编写触发器/数据库/渲染/Web 页或接入 AI 工具与能力代理时优先读取。
  覆盖：嵌套入口三件套、Plugins/SV 层级与 meta plugin、8 类触发器与 on_meta 五类标准元事件（进退群/禁言/撤回/戳一戳）、消息收发与 wait_recall/unsend/ban/kick、
  StringConfig 配置、SQLModel 基类（@with_session/@with_read_session/exec_list/后台注册）、gs_subscribe 订阅与定时任务、生命周期钩子、
  register_help/register_status、PIL→pytakumi→playwright 渲染与自定义字体、to_ai+ai_return 批量改造（优先）与 @ai_tools（covers/aliases）、
  ai_entity/ai_alias/create_agent/AgentNode 能力代理/ai_skill 运行时技能、共享 FastAPI 路由与 register_plugin_page 前端页、register_embedding_provider 与代码红线。
---

# GsCore 业务插件开发指南

> 按需读取下方 `references/` 子文档（编码环境读文件，运行时调 `read_skill_resource`），勿一次性全量载入。查 AI Core 接口精确签名读 [`gscore-ai-core-api`](../gscore-ai-core-api/SKILL.md)，上架前合规体检读 [`gscore-plugin-review`](../gscore-plugin-review/SKILL.md)。

## 章节导航与开发路径

| 章节 | 核心主题 | 参考文档 |
|------|----------|----------|
| 一 | 插件基础结构：目录命名、嵌套入口三件套、`Plugins` vs `SV`、`pyproject.toml`、资源路径、`meta` 插件、独立 Ruff / `.vscode` | [01-plugin-basics.md](./references/01-plugin-basics.md) |
| 二 | `SV` 与触发器：8 类消息触发器语义对比、通用参数、签名规范、`on_meta` 五类标准元事件 | [02-sv-and-triggers.md](./references/02-sv-and-triggers.md) |
| 三 | 消息收发：`Event` 字段、`bot.send` 多形态、`send_option`、`receive_resp` 多步会话、`wait_recall`/`unsend`/`ban`/`kick` | [03-messaging.md](./references/03-messaging.md) |
| 四 | 配置管理：`CONFIG_DEFAULT`、`StringConfig` 与全量 `Gs*Config` 类型 | [04-config-management.md](./references/04-config-management.md) |
| 五 | 数据库操作：SQLModel 基类、`@with_session` / `@with_read_session`、`async_maker`、后台管理注册、`exec_list` 迁移 | [05-database.md](./references/05-database.md) |
| 六 | 定时任务与订阅：APScheduler 装饰器、`gs_subscribe` 主动推送强制规范 | [06-scheduler-and-subscribe.md](./references/06-scheduler-and-subscribe.md) |
| 七 | 生命周期钩子：启动前/启动后/关闭/Bot 上线 4 类钩子分工 | [07-lifecycle-hooks.md](./references/07-lifecycle-hooks.md) |
| 八 | 帮助与状态：`register_help`、`get_new_help`、`register_status` | [08-help-system.md](./references/08-help-system.md) |
| 九 | 图片渲染范式：PIL → pytakumi → playwright 选型、`register_html_font` 自定义字体、AI 图表 `render_chart_spec` | [09-image-rendering.md](./references/09-image-rendering.md) |
| 十 | AI 集成（优先）：`to_ai` 与 `ai_return` 单函数双用桥接 | [10-ai-to-ai-and-ai-return.md](./references/10-ai-to-ai-and-ai-return.md) |
| 十一 | AI 集成：`@ai_tools` 纯 AI 内部工具与 `covers` / `aliases` 召回面 | [11-ai-tools-decorator.md](./references/11-ai-tools-decorator.md) |
| 十二 | AI 集成：知识库 `ai_entity` 与别名 `ai_alias` 注册 | [12-ai-knowledge-and-alias.md](./references/12-ai-knowledge-and-alias.md) |
| 十三 | AI 集成：`create_agent` 专用轻量 Agent | [13-ai-create-agent.md](./references/13-ai-create-agent.md) |
| 十四 | AI 集成：能力代理 `AgentNode` 注册与 `render_agent` / 业务专域编排 | [14-ai-capability-profile.md](./references/14-ai-capability-profile.md) |
| 十五 | 完整插件示例：`MyGameUID` 端到端样板 | [15-full-plugin-example.md](./references/15-full-plugin-example.md) |
| 十六 | 常用工具速查：`get_res_path`、`send_msg_to_master`、`error_reply`、限流/缓存/字体/`to_thread`/批量播报 | [16-common-utilities.md](./references/16-common-utilities.md) |
| 十七 | 代码规范红线：禁兜底 `try/except`、`cast`、`type:ignore`、`getattr`/`dict.get`、`Any` 与同步阻塞调用 | [17-code-redlines.md](./references/17-code-redlines.md) |
| 十八 | `to_ai` 批量改造工作流：调用链下钻定位、数据层 `ai_return` 注入、能力代理配套与验收清单 | [18-ai-trigger-migration.md](./references/18-ai-trigger-migration.md) |
| 十九 | 插件挂载 FastAPI 接口：复用共享 `app`、`Depends(require_auth)` 鉴权、路由命名与反模式 | [19-fastapi-plugin-api.md](./references/19-fastapi-plugin-api.md) |
| 二十 | 嵌入 Provider 扩展：`register_embedding_provider` 懒加载工厂与故障降级 | [20-embedding-provider-registry.md](./references/20-embedding-provider-registry.md) |
| 二十一 | 随插件分发运行时 AI Skill：`ai_skill(目录)` 注册 `skills/<name>/SKILL.md` 与脚本/资源 | [21-ai-skill-registration.md](./references/21-ai-skill-registration.md) |
| 二十二 | 插件挂载 WebConsole 前端页：`register_plugin_page`、`PluginAPI`、页面 i18n 与 Hub iframe | [22-plugin-pages.md](./references/22-plugin-pages.md) |
| 二十三 | 标准图床、媒体托管与 Bot 平台扩展：`register_image_host` / `register_bot_platform`（多账户、视频/文件、发图与 MD/按钮矩阵联动） | [23-media-host-registry.md](./references/23-media-host-registry.md) |

- **开发直达**：从零建插件 `01 → 02 → 03 → 15`；配置/库表/推送/钩子/帮助/渲染 `04 / 05 / 06 / 07 / 08 / 09`；接入 AI `10+18（已有命令批量改造，优先） | 11（纯工具） | 12（知识别名） | 13（临时 Agent） | 14（能力代理） | 21（运行时 Skill）`；挂 HTTP 接口与前端页 `19 + 22`；扩展嵌入后端 `20`；工具复用与交付前红线自查 `16 → 17`。

## 核心开发规范速查

- **目录入口、meta 插件与独立工程配置**：标准嵌套结构为外层 `__init__.py` + 空 `__nest__.py`、内层 `__init__.py`（声明 `Plugins(...)`）+ 空 `__full__.py`。基础设施插件声明 `[tool.gsuid] kind = "meta"` 并暴露内层 `api/`（硬依赖直接 `import`，软依赖先 `import_api("pkg")` 再 `import`，禁 `try/except` 或改 Core）。插件仓根自带 `ruff.toml` 与 `.vscode/settings.json`（`extraPaths` 指向 Core 根，见 [§01](./references/01-plugin-basics.md)）。
- **`Plugins` / `SV`、触发器与元事件**：`Plugins` 为插件级配置，`SV` 按调用栈自动归属插件。优先用 `on_command` / `on_prefix` / `on_fullmatch` / `on_regex`，慎用无前缀 `on_keyword` / `on_message` 防污染全局消息流。`on_meta` 仅监听五类跨平台归一事件（`user_join_group` / `user_exit_group` / `group_ban` / `group_recall` / `poke`），用 `ev.get_meta(key)` 取值，与命令流及默认对话历史双向隔离（[§02](./references/02-sv-and-triggers.md)）。
- **撤回、禁言、踢人与主动推送**：`await bot.send(..., wait_recall=True)` 返回消息 ID 列表供 `await bot.unsend(...)` 撤回；`await bot.ban(user_id, group_id, duration)` 禁言（`0` 解禁）、`await bot.kick(user_id, group_id)` 踢人，三者均支持 `wait_result=True` 等待平台回执（HTTP 模式与 AI `MockBot` 下均忽略，独立子进程经 `WorkerBotProxy` 与 `gscore-sdk >= 0.1.3` `Context` 同步支持，见 [§03](./references/03-messaging.md)）。定时/主动推送**强制走 `gs_subscribe`**，严禁遍历 `gss.active_bot` 硬编码发群（[§06](./references/06-scheduler-and-subscribe.md)）。
- **数据库与运行时存储**：运行时文件一律存 `get_res_path("<PluginName>")`（`data/` 下），禁写插件源码目录（[§16](./references/16-common-utilities.md)）。SQLModel 类禁写 `__tablename__`；纯查询挂 `@with_read_session`，写操作挂 `@with_session`；已上线表加列放 `on_core_start_before` 跑 `exec_list`（[§05](./references/05-database.md)）。图片渲染优先级为 **PIL → pytakumi → playwright**（[§09](./references/09-image-rendering.md)）。
- **AI 工具、召回面、能力代理与运行时 Skill**：同一函数 `to_ai` 与 `@ai_tools` 二选一（用户也可触发的命令一律用 `to_ai`，并下钻到「数据已获取、图片未生成」的数据层注入 `_ai_return_xxx()`，该辅助函数是插件内**唯一**允许 `try/except` 兜底之处，见 [§10](./references/10-ai-to-ai-and-ai-return.md)、[§17](./references/17-code-redlines.md)、[§18](./references/18-ai-trigger-migration.md)）。工具必须补齐 `covers`（数据域）与带领域前缀的 `aliases` 保跨措辞召回（[§11](./references/11-ai-tools-decorator.md)）。多步专业域注册 `AgentNode` 能力代理（交付边界由框架自动叠加，出图派 `render_agent`，见 [§14](./references/14-ai-capability-profile.md)）。随仓分发运行时技能在顶层调 `ai_skill(Path(__file__).parent / "skills")`（区别于 `.agents/skills` 开发文档，见 [§21](./references/21-ai-skill-registration.md)）。
- **Web 接口、前端页、MCP 钩子与嵌入扩展**：后端接口直接从 `gsuid_core.webconsole.app_app import app` 挂 `/api/<plugin>/...` 并配 `Depends(require_auth)`（禁另起 FastAPI 实例，独立进程模式下宿主强制校验路由位于 `/api/<plugin_slug>/` 命名空间，见 [§19](./references/19-fastapi-plugin-api.md)）；控制台前端页用 `register_plugin_page` + `PluginAPI()` + `web/locales/*.json`（[§22](./references/22-plugin-pages.md)）。MCP Server 鉴权/补字段/导出过滤钩子与 `register_embedding_provider` 懒 import 工厂均在插件 `__init__.py` 顶层注册（[§20](./references/20-embedding-provider-registry.md)、[`gscore-ai-core-api §11`](./../gscore-ai-core-api/references/11-mcp-image-search-and-meme.md)）。
- **独立进程兼容与 `gscore-sdk`（0.13.0+）**：现有插件默认主进程运行零改动；切入独立子进程须遵守隔离规范——仅可导入经 Worker shim 适配的 `ai_core` 公开子模块（禁直连 `ai_core.hooks`/`kits`/`session_registry`/`rag`/`web_search`/`planning.models`/`buildin_tools.image_reader` 等内部模块）、禁在跨插件间互相直接 `import` 内存状态（公共库应声明为 `kind=meta` 元插件，元插件留在主进程而消费方可独立隔离）、禁原地 monkey-patch 宿主 `segment`/`handler`/`gss`/`data_store`、`@ai_tools` 的自定义 `visible_when` 须定义在同一文件且只读 `ctx.deps`（宿主每步回调 Worker 求值，报错按可见）、只读 AI 配置仅限 `ai_config.get_config("enable")` 与 `web_fetch_config.get_config("proxy")`、读写任务产物请使用公开门面 `planning.workspace.read_artifact(res_id, ctx=ctx)`（独立进程仅活跃 `@ai_tools` 调用内可用，越权抛 `PermissionError`）与 `put_artifact(..., set_as_output=True)`、查询当前模型多模态能力请用 `image_understand.get_current_model_capabilities()`、读 `RM` 须用异步 `await RM.ahas/apeek/aregister*`（禁止同步 `RM.peek`/`RM.has`）、自定义持久化表推荐绑定插件私有独立 SQLite（`DatabaseBind`）。新插件可选用 `gscore_sdk.Plugin` + `Context` + `MockContext` 编写与宿主解耦的双模插件并离线单测。

## 关联资源

- **同仓规范与文档**：代码红线总则 [`AGENTS.md`](../../../AGENTS.md) · WebConsole 后端文档 [`gsuid_core/webconsole/docs/README.md`](../../../gsuid_core/webconsole/docs/README.md) · HTML 渲染规范 [`docs/TAKUMI_HTML_GUIDE.md`](../../../docs/TAKUMI_HTML_GUIDE.md)。
- **关联技能**：AI Core API 速查 [`gscore-ai-core-api`](../gscore-ai-core-api/SKILL.md) · 插件审核与商店准入 [`gscore-plugin-review`](../gscore-plugin-review/SKILL.md) · 框架内部机制 [`gscore-development`](../gscore-development/SKILL.md)。
