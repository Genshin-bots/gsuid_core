---
name: gscore-development
description: >-
  早柚核心框架内部开发维护指南。修改 gsuid_core/ 框架核心（非业务插件）或排查启动、触发分流、AI 会话/工具装配/记忆/RAG/输出闸门时优先读取。
  覆盖：架构全景、core.py 启动时序与两阶段钩子（on_core_start_before/init_ai_core）、meta plugin 加载与配置热重载、
  handle_event 触发匹配与收件箱 handle_inbox_turn、_Bot/Bot/MockBot 区分、AI Session 路由与前缀缓存红线（保头裁中段/control/lines.py）、
  工具注册表与永冻核（MAIN_AGENT_CORE_TOOLS/L0 实体路由/find_tools+call_tool/visible_when/AgentNode/pre_send_gate 输出闸）、
  Heartbeat 巡检/免唤醒续聊/定时任务/Kanban、记忆系统（双路检索/Scope 隔离/idle_flush/偏好/认知枢纽）、RAG SQL 真值源与嵌入、
  统计/WebConsole 加密/SQLModel 写闸门/帮助系统、Agent 环 Hook 总线与套件（H00–H29）、D-1~D-22 历史缺陷与防回归不变量。
---

# GsCore 框架开发与维护指南

> **职责边界**：本指南面向 `gsuid_core/` 框架核心维护者；写业务插件读 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md)，查插件侧 AI API 读 [`gscore-ai-core-api`](../gscore-ai-core-api/SKILL.md)，写平台适配器读 [`gscore-adapter-development`](../gscore-adapter-development/SKILL.md)，部署运维读 [`gscore-deploy`](../gscore-deploy/SKILL.md)。按需读取下方 `references/` 子文档，源码为唯一事实源，改动核心机制后请同步更新对应章节。

## 章节导航与阅读路径

| 章节 | 核心模块与机制 | 参考文档 |
|------|----------------|----------|
| 一 | 架构全景：`gsuid_core/` 与 `ai_core/` 模块划分、组件依赖、消息→AI 总链路 | [01-architecture-and-modules.md](./references/01-architecture-and-modules.md) |
| 二 | 启动与生命周期：`core.py::main`、两阶段启动钩子、`init_ai_core` 顺序、关闭钩子、AI 总开关 | [02-startup-lifecycle.md](./references/02-startup-lifecycle.md) |
| 三 | 插件加载与配置：发现/分类、meta plugin 两阶段导入、依赖合并安装、`CoreConfig`/`PluginConfigStore`/`SV` 热重载 | [03-plugin-loading-and-config.md](./references/03-plugin-loading-and-config.md) |
| 四 | 事件与触发流转：`handle_event` 全流程、触发器匹配、命令 vs AI 分流、收件箱与长度/并发防护 | [04-event-trigger-flow.md](./references/04-event-trigger-flow.md) |
| 五 | Bot 三类体系：`_Bot` 底层连接与重连复用、`Bot` 业务包装、`MockBot` AI 拦截、发送队列串行化 | [05-bot-classes.md](./references/05-bot-classes.md) |
| 六 | AI Session 与 Persona：`ai_router`、群共享 Session、前缀缓存红线与保头裁中段、单源装配、Persona 热重载 | [06-ai-session-and-persona.md](./references/06-ai-session-and-persona.md) |
| 七 | 工具注册与 Agent 装配：`MAIN_AGENT_CORE_TOOLS` 永冻核、L0 实体路由、`find_tools`+`call_tool`、`visible_when`、`AgentNode`、`pre_send_gate` 与 `send_chat_result` | [07-tool-registry-and-agent.md](./references/07-tool-registry-and-agent.md) |
| 八 | 主动发言与任务编排：Heartbeat 巡检、免唤醒续聊与软唤醒路由、Scheduled Task、Kanban + 能力代理 + HITL 审批 | [08-heartbeat-scheduled-planning.md](./references/08-heartbeat-scheduled-planning.md) |
| 九 | 记忆系统：双路检索、Scope 隔离、Observer/Ingestion、分层语义图、偏好记忆、认知枢纽与公共域挂文 | [09-memory-system.md](./references/09-memory-system.md) |
| 十 | RAG 与嵌入：SQL 真值源与两级对账、启动挂载公共枢纽、Dense+BM25 混合检索、嵌入 Provider | [10-rag-knowledge-embedding.md](./references/10-rag-knowledge-embedding.md) |
| 十一 | 统计、控制台、数据库与帮助：AI Statistics、WebConsole 加密鉴权、SQLModel 基类与单写闸门、`register_help` | [11-statistics-webconsole-database.md](./references/11-statistics-webconsole-database.md) |
| 十二 | 已知坑与防回归不变量：D-1~D-22、事件循环、输出闸与拆气泡、交互脚手架、召回/记忆/套件化/ContextVar 隔离 | [12-developer-pitfalls.md](./references/12-developer-pitfalls.md) |
| 十三 | Agent 环 Hook 总线与套件：`H00`–`H29` 11 个接线点位、能力票 `AgentHookContext`、一等套件槽位替换 | [13-agent-loop-hooks.md](./references/13-agent-loop-hooks.md) |

- **阅读直达**：初识与启动 `01 → 02 → 03`；触发分流与收发 `04 → 05`；AI 主环、工具装配与 Hook 总线 `06 → 07 → 13`；巡检编排/记忆/知识 `08 / 09 / 10`；控制台与库表 `11`；**动代码前必查** `12` 与根目录 [`AGENTS.md`](../../../AGENTS.md)。

## 核心架构不变量

- **单进程与事件循环红线**：Core 为单进程单循环服务（续聊窗口、工具轨迹、认证密钥、`_Bot` 队列、Session 表与记忆缓冲均驻进程内存）。Windows 运行默认 `ProactorEventLoop`，`asyncio.create_subprocess_exec` 直接可用（新代码勿写平台判断，兜底用 `except NotImplementedError`）。`IngestionWorker` 等共享 DB/Qdrant/httpx 客户端的任务必须跑在主事件循环，严禁另起线程事件循环，严禁对含 `await` 的协程套 `pool.to_thread`（[§12 §12.2–12.3](./references/12-developer-pitfalls.md)）。
- **两阶段启动与 AI 总开关**：`on_core_start_before` 在 WS 开放前阻塞执行建表与迁移；`on_core_start` 在 WS 就绪后后台运行（AI 子系统统一收敛于 `ai_core/startup.py::init_ai_core` 按 `_INIT_STEPS` 串行）。`ai_config.get_config("enable").data` 必须在 `handle_ai`、各 `_init_*`、定时任务及 `create_core_tables` 动态检查，关闸时零 AI 逻辑运行（[§02](./references/02-startup-lifecycle.md)、[§12 §12.4](./references/12-developer-pitfalls.md)）。
- **命令优先与 Bot 三类严格区分**：`handle_event` 先匹配 `SL.lst` 触发器，无匹配或 `user_pm > sv.pm` 才落入 AI（AI 调 `to_ai` 工具时在召回与执行双层复核权限）。`gss.active_bot` 以连接级 `WS_BOT_ID`（非平台 `bot_id`）索引 `_Bot`；业务与 AI 入口必须传 `Bot(_Bot, ev)`，严禁裸传 `_Bot`；AI 调触发器由 `MockBot` 拦截（[§04](./references/04-event-trigger-flow.md)、[§05](./references/05-bot-classes.md)）。
- **群共享 Session、前缀缓存与单源装配**：群聊 Session ID 为 `…:group:{group_id}`（不含 `user_id`，`HistoryManager` 群聊置空 `user_id` 共享上下文）。`system_prompt` 会话内严禁改串；`history` 必须走 `compact_session_history` 保头裁中段并保持 ToolCall/ToolReturn 配对；上下文唯一装配点为 `context_assembly.py` + `H05–H07`/`H29` Hook 套件（[§13](./references/13-agent-loop-hooks.md)）；当轮临时控制句与 `AT_OTHER_MARKER` 只在 `ai_core/control/lines.py` 定义并在入史前剥离；`interaction_scaffold.py` 判据仅限结构/语言学范畴，长度/内容门必须过 `extract_message_body`（[§06](./references/06-ai-session-and-persona.md)、[§12 §12.7/12.22d](./references/12-developer-pitfalls.md)）。
- **永冻通道核、L0 实体路由与能力隔离**：主会话 `tools[]` 线缆级永冻 `MAIN_AGENT_CORE_TOOLS`（12 项，名单见 [§07](./references/07-tool-registry-and-agent.md)），长尾与插件工具经当轮种子提示 + `find_tools` 返回紧凑契约、由 `call_tool` 统一鉴权执行。跨插件归属由 `entity_index.py` 确定性查表（L0 实体路由），嵌入仅做插件内细选；召回文本 `retrieval_text = name + docstring + covers + aliases`。多数据出图委派 `create_subagent(agent_profile="render_agent")`，`render_*` 属 `media` 对主人格独占剥离；框架严禁写死角色口癖或业务垂直词表（[§07](./references/07-tool-registry-and-agent.md)、[§12 §12.22e](./references/12-developer-pitfalls.md)）。
- **统一输出闸与呈现层边界**：出站合规唯一入口为 `output_gate.pre_send_gate`（按 `angle_bracket → ooc` 短路，主路径与 `send_message_by_ai` 共用 `GateBag`，仅 `<SILENCE>` / `<meme:…>` 合法，`<br>` / `<report>` 打回）；命中闸门一律让当前人格重说，零预设罐头。呈现层 `send_chat_result` 只做漏网 sanitize、保留 `\n\n` 空行拆气泡与超硬上限本地转图兜底，严禁压扁空行或暗拉子代理。APScheduler 与后台主动出站必须经 `detached_turn_scope()` 隔离前台 `ContextVar`（[§07 §7.12–7.13](./references/07-tool-registry-and-agent.md)、[§12 §12.22/12.26](./references/12-developer-pitfalls.md)）。
- **记忆 Scope、静默落库与配置/DB 约定**：记忆观察与是否发言正交（纯规则门控零 LLM）；私聊调用 `observe` / `dual_route_retrieve` 必须传 `group_id=None` 落 `user_global:`（严禁 `event.group_id or event.user_id`）；内存缓冲靠 `idle_flush_seconds` 对话静默即落库（[§09](./references/09-memory-system.md)、[§12 §12.22f](./references/12-developer-pitfalls.md)）。`StringConfig.set_config` 即时落盘热生效；SQLModel 严禁定义 `__tablename__`，查询挂 `@with_read_session`、写入挂 `@with_session`（受 SQLite 单写闸门 10s 预算约束），列比较一律 `col()` 包裹（[§03](./references/03-plugin-loading-and-config.md)、[§11](./references/11-statistics-webconsole-database.md)）。
- **独立插件子进程隔离（`runtime_bridge` + `packages/gscore-sdk`）**：默认所有插件走 `in_process`（零额外开销，未启用隔离插件时不拉起 `PluginSupervisor`）；切 `isolated` 前由 `isolation_check.py`（符号真值表拆至 `isolation_symbols.py`、AST 静态探测拆至 `isolation_probes.py`）做静态 AST + 跨插件反向引用预检（与 `worker_shim.py` / `worker_ai_shim.py` 共享 `HOST_INTERNAL_MODULES` 与符号级 `WORKER_AI_SYMBOLS` 单源真值；自定义 `visible_when` 经 `EvalToolVisibleReq` 回调 Worker 求值（只读 `ctx.deps`，报错/超时按可见），AI 开关、就绪状态与代理经 `AiHostStateDTO` 只读下发，当前模型识图能力经公开门面 `image_understand.get_current_model_capabilities()` 随 `InvokeToolReq` 透传，任务产物统一经公开门面 `planning.workspace.read_artifact()`（宿主按活跃 `@ai_tools` `invoke_id` 验签，越权抛 `PermissionError` 且不泄元数据）与 `put_artifact(..., set_as_output=True)` 读写，不暴露 `planning.models` 底层 ORM；主进程同样必然失败的可选 import 不拦，`import_api` 与米哈游兼容层计入元插件依赖；拦截 `kind=meta` 元插件（其消费方仍可独立隔离），且当前仅 SQLite 主库支持主库 DB RPC）。宿主侧 SQLite DB RPC 以 C 层 `set_authorizer` 同时校验 `arg1`/`arg2`、放行普通表 `CREATE INDEX` 同时阻断独立 `REINDEX`/`ANALYZE`/`CREATE VIEW`/`ATTACH`/触发器/裸事务/`PRAGMA` 写操作/危险函数（`zeroblob`/`randomblob`/`load_extension`）与敏感表（鉴权/审批/预算/AI 调度、记忆、统计、聊天与表情包表），并以 `set_progress_handler` 限时；Web 反代强制 `/api/<plugin_slug>/` 命名空间、动态保留宿主路由段、每 Worker HTTP/SSE 并发上限、剥离 `?token=`/`referer`/`refresh` 与 ASCII-safe HMAC 信封（绑定 method+path+query+nonce）；RM RPC 拆至零 AI 依赖的 `rm_rpc_host.py`，校验 `file` 管道后载荷、`ip.is_global` 与重定向每跳公网地址及跨插件读隔离；`ai_bridge` + `supervisor` 在服务端强制校验 `allow_user_outbound` 与 `@on_ai_register` 同步增量刷新；启动加 `--force-in-process` 强制全主进程回退并禁止在线切隔离；关机顺序须先 `PluginSupervisor.shutdown_all()` 再 `core_shutdown_execute()`。

## 关联资源

- **代码红线与核心文档**：[`AGENTS.md`](../../../AGENTS.md) · Agent 生命周期时序 [`docs/AI_AGENT_LIFECYCLE_SEQUENCE.md`](../../../docs/AI_AGENT_LIFECYCLE_SEQUENCE.md) · 记忆系统 [`docs/MEMORY_SYSTEM.md`](../../../docs/MEMORY_SYSTEM.md) · Takumi 出图 [`docs/TAKUMI_HTML_GUIDE.md`](../../../docs/TAKUMI_HTML_GUIDE.md) · HTTP Agent [`docs/HTTP_AGENT_API.md`](../../../docs/HTTP_AGENT_API.md) · WebConsole 后端文档 [`gsuid_core/webconsole/docs/README.md`](../../../gsuid_core/webconsole/docs/README.md)。
