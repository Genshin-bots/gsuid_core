---
name: gscore-plugin-review
description: >-
  早柚核心插件审核与商店准入指南。对第三方或自研 GsCore 插件做代码审查、合规体检或评估能否上架插件商店时优先读取（输出 P0/P1/P2 分级报告；从零写插件见 gscore-plugin-development）。
  覆盖：隔离浅克隆与 AST/导入/ruff/basedpyright 静态扫描、入口结构与 Python 3.11 兼容性、触发器前缀隔离与渲染/帮助/状态核对、
  get_res_path 存储红线与备份容灾、SQLModel 读写分离与 gs_subscribe 规范、Web 路由/前端页鉴权与防公网 IP 泄露/防群聊登录劫持/SSRF/XSS、
  AI 工具召回面/background/scope 隔离与 AgentNode 防泛词抢占、代码红线与异步 I/O 审计及 CalabiyauUID 实战复盘。
---

# GsCore 插件审核与商店准入指南

> **职责边界**：本指南用于系统审查已有插件并输出 P0/P1/P2 分级准入结论；从零开发插件读 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md)，核对 AI API 签名读 [`gscore-ai-core-api`](../gscore-ai-core-api/SKILL.md)，核对宿主内部行为读 [`gscore-development`](../gscore-development/SKILL.md)，润色审查文案读 [`human-talk`](../human-talk/SKILL.md)。先跑标准静态体检，再按插件涉及的子系统按需读取下方 `references/` 章节。

## 章节导航

| 章节 | 审核维度 | 参考文档 |
|------|----------|----------|
| 一 | 审核流程、隔离浅克隆、自动化 AST/导入/ruff/basedpyright 扫描脚本与报告模板 | [01-workflow-and-static-checks.md](./references/01-workflow-and-static-checks.md) |
| 二 | 目录结构、嵌套/meta 入口、`pyproject.toml`、Python 3.11 兼容陷阱、体积与 License | [02-structure-packaging-and-compat.md](./references/02-structure-packaging-and-compat.md) |
| 三 | 触发器前缀隔离、权限、`on_meta`、PIL/pytakumi/playwright 渲染、帮助/状态与文档核对 | [03-triggers-messaging-and-help.md](./references/03-triggers-messaging-and-help.md) |
| 四 | 运行时存储：`get_res_path` 红线、禁写源码目录、缓存/磁盘上限、`register_backup_path`、镜像容灾 | [04-data-storage-and-resources.md](./references/04-data-storage-and-resources.md) |
| 五 | 数据库、配置与调度：SQLModel 基类、读写分离、10s 写闸门、`exec_list`、`StringConfig` 脱敏、`gs_subscribe` | [05-database-config-and-scheduler.md](./references/05-database-config-and-scheduler.md) |
| 六 | Web 路由、前端页与安全隐私：共享 `app`/`PluginAPI`、鉴权、防公网 IP 泄露、防群聊劫持、频控、SSRF/路径穿越/XSS | [06-web-security-and-privacy.md](./references/06-web-security-and-privacy.md) |
| 七 | AI 集成：`to_ai` vs `@ai_tools`、召回面、`ai_return`、`background=True`、`scope` 隔离、`AgentNode` 防抢词与 `shared_tool_names` | [07-ai-integration-review.md](./references/07-ai-integration-review.md) |
| 八 | 代码红线、类型安全与全异步审计：禁 `Any`/`cast`/`type:ignore`/`getattr`/兜底异常、真 bug 甄别、禁假异步与 `Bot`/`_Bot` 混用 | [08-code-redlines-and-async.md](./references/08-code-redlines-and-async.md) |
| 九 | 完整实战复盘：`CalabiyauUID` 从静态扫描到 P0/P1/P2 拆解与准入定级 | [09-case-study-calabiyau.md](./references/09-case-study-calabiyau.md) |

## 标准审核流程（6 步）

1. **隔离取码**：将目标仓浅克隆至临时 `scratch/`（严禁克隆进生产 `plugins/`），记录 commit 短号、文件数与体积（[§01 §1.1](./references/01-workflow-and-static-checks.md#11-准备与隔离获取)）。
2. **执行静态体检**：一次性运行 AST 红线扫描、`gsuid_core.*` 导入实测、依赖与外链核对、`ruff check` 及 `basedpyright`（[§01 §1.2](./references/01-workflow-and-static-checks.md#12-自动化静态扫描脚本)）。
3. **核查基础兼容**：核对 `pyproject.toml`（Python 3.11 兼容）、入口三件套、`force_prefix`、资源路径及 `README`/`help.json` 一致性（[§02](./references/02-structure-packaging-and-compat.md)–[§04](./references/04-data-storage-and-resources.md)）。
4. **深审高危模块**：凡含数据库/配置/调度必审 [§05](./references/05-database-config-and-scheduler.md)，含 Web 路由/登录页/前端页必审 [§06](./references/06-web-security-and-privacy.md)，含 AI 工具/知识/代理必审 [§07](./references/07-ai-integration-review.md)，逐行读源码不靠汇总臆测。
5. **回查宿主事实源**：对疑似框架违例（如 `bot.send(bytes)`、热重载清理、工具独占剥离）先查 `gsuid_core/` 源码确认真实行为，严禁凭记忆误报。
6. **出具分级报告**：按 P0/P1/P2 给出精确文件行号、触发路径、影响与改法，明确准入结论（[§01 §1.4](./references/01-workflow-and-static-checks.md#14-审核报告输出模板)）。

## 分级准入标准与高频红线

| 级别 | 准入决定 | 判定边界与典型项 |
|------|----------|------------------|
| **🔴 P0 阻断** | **禁止上架**（修复后复审） | 安全/隐私漏洞、恶意代码、直接崩溃或破坏宿主与其他插件：泄露宿主机公网 IP、群聊发可劫持登录链接、无鉴权写接口、Python 3.11 语法/API 崩溃、写插件源码目录、无前缀 `on_keyword`/`on_message` 污染全局流、`AgentNode` 无域泛词抢占他域工具 |
| **🟡 P1 建议修** | **建议修后上架**（可附条件） | 潜在运行异常、性能隐患或规范偏离：`basedpyright` 检出的 `NotRequired` `KeyError`、同步 HTTP 假异步、长耗时 `to_ai` 缺 `background=True`、无界缓存无淘汰、README 命令与触发器不符、缺 `register_status` |
| **🟠 P2 提示** | **允许上架**（README/`installMsg` 注明） | 外部接口稳定性、运维告知与可维护性：依赖个人/逆向接口、本地凭据存储免责声明、最低 Core 版本说明、缺离线单测 |

- **高频红线**：① 运行时文件必走 `get_res_path("<PluginName>")`，禁写 `plugins/` 或 `Path.cwd()`；② 依赖安装器不拦 `requires-python`，必查 `type X =`、`rmtree(..., onexc=)` 等 3.12+ 专属特性；③ Web 登录禁自动探测广播 `http://<公网IP>:端口`，账号登录限私聊并配服务端频控；④ `AgentNode.match_keywords` 禁写 `"复盘"`/`"查询"` 等泛词，主人格与代理共用的只读工具须列入 `shared_tool_names`；⑤ 主动推送走 `gs_subscribe`，Web 路由复用共享 `app`/`PluginAPI`，SQLModel 禁 `__tablename__` 且纯查询挂 `@with_read_session`。

## 关联资源

- **同仓规范**：代码红线总则 [`AGENTS.md`](../../../AGENTS.md) · 插件开发规范 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md) · AI Core API [`gscore-ai-core-api`](../gscore-ai-core-api/SKILL.md) · 框架内部与已知坑 [`gscore-development`](../gscore-development/SKILL.md)。
