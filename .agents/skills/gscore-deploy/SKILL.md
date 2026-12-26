---
name: gscore-deploy
description: >-
  早柚核心部署配置与排障指南。部署运维 GsCore、配置控制台/安全/数据库/AI 服务、连接上游 Bot 或排查启动与运行故障时优先读取。
  覆盖：Python 3.11+ 环境与 uv/poetry/pdm/pip 启动、Docker mount/bundle 模式与代理、四层配置（config.json/core_config.json/插件配置/ai_core/*.json）、
  WS_TOKEN/TRUSTED_IPS 公网安全与失败封禁、WebConsole（REGISTER_CODE 单管理员/ECDH+AES-GCM 握手/限流）、
  插件命令或手动安装与 Git 镜像源切换、NoneBot2/AstrBot/Koishi/NapCat 等适配器对接、SQLite/MySQL/PostgreSQL 切换、
  AI 核心开关与模型/嵌入/Rerank/Qdrant/AnySearch/Tavily/Jina/Exa/MCP 配置、v3→v4 迁移、data/ 目录结构与内置 core 命令。
---

# GsCore 部署、配置与排障指南

> 按需读取下方 `references/` 子文档（编码环境读文件，运行时调 `read_skill_resource`），勿一次性全量载入；运行时查询当前实例版本、已装插件或功能开关状态请调用 `get_core_runtime_info`。

## 章节导航与部署路径

| 章节 | 核心内容 | 参考文档 |
|------|----------|----------|
| 一 | 环境与依赖：Python `>=3.11,<4.0`、git、包管理器与平台特性 | [01-environment.md](./references/01-environment.md) |
| 二 | 源码安装：克隆仓库与 `uv` / `poetry` / `pdm` / `pip` 四种安装方式 | [02-install.md](./references/02-install.md) |
| 三 | 启动服务：启动命令、`--host`/`--port`/`--dev`、本地评测变量、systemd / supervisor / 容器启动 | [03-startup.md](./references/03-startup.md) |
| 四 | 配置总览：`config.json`、`core_config.json`、插件独立配置与 AI 配置分层 | [04-config-overview.md](./references/04-config-overview.md) |
| 五 | `config.json` 详解：`HOST`、`PORT`、`WS_TOKEN`、`masters`、`sv`、`command_start`、`log` 等 | [05-config-json.md](./references/05-config-json.md) |
| 六 | `core_config.json` 详解：自动更新/重启、风控文案、转图阈值、Git 镜像源（`GitMirror` / `GitMirrorMode`） | [06-core-config-json.md](./references/06-core-config-json.md) |
| 七 | WebSocket 安全：`WS_TOKEN`、`TRUSTED_IPS`、失败封禁、鉴权流程与公网加固 | [07-security-ws.md](./references/07-security-ws.md) |
| 八 | WebConsole：访问地址、`REGISTER_CODE`、功能矩阵、ECDH+AES-GCM 握手与 IP 限流 | [08-webconsole.md](./references/08-webconsole.md) |
| 九 | 插件管理：命令安装/卸载/更新、手动克隆、Git 镜像源切换与自动更新策略 | [09-plugins.md](./references/09-plugins.md) |
| 十 | 连接上游 Bot：NoneBot2 / AstrBot / Koishi / Hoshino / ZeroBot / YunZai / XYBotV2 / NapCat 等适配器清单 | [10-bots.md](./references/10-bots.md) |
| 十一 | 数据库配置：默认 SQLite、切换 MySQL / PostgreSQL / 自定义 URL、备份与迁移 | [11-database.md](./references/11-database.md) |
| 十二 | Docker 部署：挂载模式 `mount` 与全量模式 `bundle`、`.env`、容器内代理与镜像源 | [12-docker.md](./references/12-docker.md) |
| 十三 | AI 核心部署：`ai_config` 总开关、OpenAI 兼容模型、嵌入/Rerank/Qdrant、AnySearch/Tavily/Jina/Exa/MCP 多源策略 | [13-ai.md](./references/13-ai.md) |
| 十四 | 升级与迁移：Core 与插件热更、GenshinUID v3→v4 数据导入、配置 Schema 迁移 | [14-upgrade.md](./references/14-upgrade.md) |
| 十五 | 目录与路径速查：`data/` 布局、数据库、日志、主题、备份与 WebConsole 静态目录 | [15-data-layout.md](./references/15-data-layout.md) |
| 十六 | 故障排查：启动报错、WS 拒连、控制台拒登、Docker 代理、依赖冲突、资源拉取慢、风控 | [16-troubleshooting.md](./references/16-troubleshooting.md) |
| 十七 | 内置命令速查：`core` 管理命令、权限等级 `pm`、命令前缀与黑白名单 | [17-commands.md](./references/17-commands.md) |

- **部署直达**：首次搭建 `01 → (源码 02+03 | Docker 12) → 04+05 → 07+08 → 10 接 Bot → 09 装插件`；生产进阶 `11 数据库 / 13 AI 核心 / 14 升级迁移`；日常运维与排障 `15 / 16 / 17`。

## 核心运维要点速查

- **服务形态与监听**：Core 是 FastAPI + WebSocket + APScheduler 后端服务，不直连聊天平台，由上游 Bot 作为 WS 客户端连接 `/ws/{bot_id}`。`HOST` 默认 `localhost`（支持 `0.0.0.0` / `dual` / `all` / `none`），`PORT` 默认 `8765`；CLI `--host` / `--port` / `--force-in-process`（紧急全主进程回退，禁止在线切隔离）仅当次生效不写回文件（[§03](./references/03-startup.md)、[§05](./references/05-config-json.md)、[§10](./references/10-bots.md)）。源码安装优先 `uv sync`（自动解析同仓 `packages/gscore-sdk` workspace）。
- **四层配置文件**：① `data/config.json`（网络监听、鉴权、Master 与 `sv` 权限矩阵）；② `data/core_config.json`（自动更新/重启、代理、镜像与全局行为，建议在 WebConsole 修改）；③ `data/plugins_configs/<plugin>.json`（各插件配置）；④ `data/ai_core/*.json`（AI 子系统配置，见 [§04](./references/04-config-overview.md)）。
- **公网与控制台安全红线**：公网监听 `0.0.0.0` 必须配置 `WS_TOKEN`（Core 与 Bot 保持一致）或 `TRUSTED_IPS`，否则外网 WS 连接将被全部拒绝（[§07](./references/07-security-ws.md)）。WebConsole 位于 `http://<HOST>:<PORT>/app`，采用 ECDH + AES-256-GCM 应用层加密与 IP 滑动窗口限流；使用 `config.json` 的 `REGISTER_CODE` 注册**唯一**管理员账号（[§08](./references/08-webconsole.md)）。
- **插件安装、资源与自动更新**：Master 发送 `core 安装插件 <名称>`（默认走 `cnb.cool` 镜像，失败回退 GitHub），或手动 `git clone` 到 `gsuid_core/plugins/` 后执行 `core 重启`。访问海外受限时在 `core_config.json` 切换 `GitMirror` / `GitMirrorMode`（或配置环境变量代理），或手动解压资源包至 `data/<plugin>/resource/`。`AutoUpdateCore` / `AutoUpdatePlugins` 默认开，`AutoRestartCore` 默认关（生产建议配合 systemd 或 Docker `--restart always` 开启，见 [§06](./references/06-core-config-json.md)、[§09](./references/09-plugins.md)、[§16](./references/16-troubleshooting.md)）。
- **数据库、容器持久化与 v3 迁移**：默认 SQLite（`data/GsData.db`），高并发切 MySQL / PostgreSQL 需安装对应异步驱动并在控制台改连接后重启（[§11](./references/11-database.md)）。Docker 必挂持久化目录为 `/gsuid_core/data`、`/gsuid_core/gsuid_core/plugins`、`/venv`（[§12](./references/12-docker.md)）。v3 迁移需将导出目录拷入 `data/<plugin>/`、删掉其内旧 `config.json`，启动后由 Master 发 `导入v3数据`（[§14](./references/14-upgrade.md)）。
- **权限层级与命令头**：`masters`（`pm=0`）、`superusers`（`pm=1`），`sv` 控制各服务的 `pm` / 黑白名单 / 作用域；`command_start` 默认为空，一旦填入前缀则所有命令必须带该前缀触发（[§05](./references/05-config-json.md)、[§17](./references/17-commands.md)）。
- **AI 核心部署**：`ai_config.json` 默认 `enable=false`；开启后在 WebConsole 配置 OpenAI 兼容模型 Provider。网络搜索默认 `AnySearch`（免 Key 可用，支持切换 Firecrawl / Tavily / Jina / Exa / MCP，`error_switch` 故障转移），网页抓取默认 `Jina Reader` + 本地回退（[§13](./references/13-ai.md)）。

## 关联资源

- **在线文档与同仓专题**：官方文档站 https://docs.sayu-bot.com · 代码与安全规范 [`AGENTS.md`](../../../AGENTS.md) · 记忆系统 [`docs/MEMORY_SYSTEM.md`](../../../docs/MEMORY_SYSTEM.md) · HTTP Agent 接口 [`docs/HTTP_AGENT_API.md`](../../../docs/HTTP_AGENT_API.md)。
- **关联技能**：框架内部与启动时序 [`gscore-development`](../gscore-development/SKILL.md) · 插件开发 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md) · 适配器协议 [`gscore-adapter-development`](../gscore-adapter-development/SKILL.md)。
