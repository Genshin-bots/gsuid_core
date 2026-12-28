---
name: gscore-adapter-development
description: >-
  早柚核心平台适配器开发指南。接入聊天平台至 GsCore 或调试适配器与 Core 通信时优先读取（运行在平台侧经 WebSocket 转发消息，区别于 Core 内业务插件）。
  覆盖：/ws/{bot_id} 路由与二进制帧（msgspec）、Message/MessageReceive/MessageSend/Button 结构、bot_id 三层语义与冒号拆分、
  Token 鉴权/心跳/重连与收发双协程、上报构造（user_pm/is_tome/命令前缀/reply 正文与 reply_id 拆分/node 合并转发）、
  下发路由与 log_ 日志包、base64:///link:///file:// 三态图片、按钮与 Markdown 映射、双 ID 平台（villa/heybox）与 QQ 官方 msg_seq 时序、
  meta 五类标准元事件（进退群/禁言/撤回/戳一戳）、echo 撤回回执及 unsend/ban/kick 控制包。
---

# GsCore 平台适配器开发指南

> **职责边界**：适配器运行在聊天平台侧（NoneBot2 / Koishi / AstrBot / 原生 SDK），经 WebSocket 做协议转换与消息收发，不承载业务逻辑；Core 内业务插件开发见 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md)。按需读取下方 `references/` 子文档（运行时调 `read_skill_resource`），勿一次性全量载入。

## 章节导航与任务路径

| 章节 | 核心内容 | 参考文档 |
|------|----------|----------|
| 一 | 早柚协议总览：`/ws/{bot_id}` 路由、二进制帧、收发全景、与插件分工 | [01-protocol-overview.md](./references/01-protocol-overview.md) |
| 二 | 数据结构：`Message` / `MessageReceive` / `MessageSend` / `Button` 字段与 `bot_id` 三层语义 | [02-data-structures.md](./references/02-data-structures.md) |
| 三 | 连接生命周期：Token 鉴权、心跳、断线重连、收发双协程骨架与最小客户端 | [03-connection-lifecycle.md](./references/03-connection-lifecycle.md) |
| 四 | 上报消息（平台→Core）：各 `content` 类型构造、`user_pm` 映射、`is_tome`、命令前缀 | [04-report-message.md](./references/04-report-message.md) |
| 五 | 发送消息（Core→平台）：`recv` 按 `bot_id` 路由、各 `type` 落地与 `log_` 包 | [05-send-message.md](./references/05-send-message.md) |
| 六 | 按钮与 Markdown：`Button` 布局、跨平台映射与 `template_*` 模板 | [06-buttons-and-markdown.md](./references/06-buttons-and-markdown.md) |
| 七 | 图片与多媒体：`base64://` / `link://` / `file://`、`image_size`、音视频/文件、图床 | [07-image-and-media.md](./references/07-image-and-media.md) |
| 八 | 特殊平台：双 ID 拼接、`group` 段、QQ 官方 `msg_id`/`msg_seq` 时序、回调按钮、文件上报 | [08-special-platforms.md](./references/08-special-platforms.md) |
| 九 | 端到端完整示例：最小适配器 → OneBot v11 全功能适配器 | [09-full-adapter-example.md](./references/09-full-adapter-example.md) |
| 十 | 易错点与红线清单：二进制帧、路由、图片形态、`node`、日志包、时序 | [10-pitfalls.md](./references/10-pitfalls.md) |
| 十一 | 元事件与控制通道：进退群/禁言/撤回/戳一戳上报、`echo` 回执、撤回/禁言/踢人控制包 | [11-meta-and-control.md](./references/11-meta-and-control.md) |
| 十二 | 引用拆分与合并转发迁移：`reply`=正文 / `reply_id`=ID、上报与查看 `node` | [12-reply-and-node.md](./references/12-reply-and-node.md) |

- **任务直达**：从零接入 `01 → 02 → 03 → 04 → 05 → 09`；富媒体与特殊平台 `06 / 07 / 08`；元事件与撤回禁言 `11`；旧适配器升级引用/转发 `12`；交付前逐项核对 `10`、`11 §11.7`、`12 §12.9`。

## 核心协议不变量

- **双协程独立链路**：一协程监听平台事件编码 `MessageReceive` 上报 Core，另一协程监听 Core 下发 `MessageSend` 调平台 API 发出（[§01](./references/01-protocol-overview.md)、[§03](./references/03-connection-lifecycle.md)）。
- **强制二进制帧**：Core 使用 `receive_bytes()` / `send_bytes()`；适配器必须用 `msgspec.json.encode(...)` 产出 `bytes` 发送二进制帧，发送文本帧直接解析失败（[§01](./references/01-protocol-overview.md)、[§10](./references/10-pitfalls.md)）。
- **`bot_id` 三层语义与冒号拆分**：① 连接路径 `/ws/{bot_id}` 为连接级 ID（对应 `Event.WS_BOT_ID`，如 `NoneBot2`）；② 消息体 `bot_id` 为平台标识（下发路由依据，如 `onebot`、`qqgroup`）；③ `bot_self_id` 为机器人账号 ID。消息 `bot_id` 含冒号时（如 `onebot:red`），Core 取前缀作 `event.bot_id` 共享触发器，完整值留存 `real_bot_id`（[§02](./references/02-data-structures.md)）。
- **命令前缀与 `is_tome`**：除平台原生斜杠指令外，上报前严禁剥离命令前缀（由 Core 按 `command_start` 统一剥离）；上报 `at` 段 `data == bot_self_id` 时 Core 置 `is_tome=True`，`direct` 私聊自动 `is_tome=True`（[§04](./references/04-report-message.md)）。
- **图片三态全兼容**：下行 `image` 可能为 `base64://`、`link://`（自动转链）或 `file://`（本机/协议端路径透传），适配器三者均须支持（[§07](./references/07-image-and-media.md)）。
- **引用拆分与 `node` 合并转发**：上报时 `reply` 填被引用正文、`reply_id` 填被引用消息 ID，被引用图片作 `image` 段同报；下发时 `reply` 与 `reply_id` 均作消息 ID 转平台引用段。合并转发 `node` 的 `data` 为扁平 `List[Message]`（禁嵌套、禁拼入 `text`）；引用转发时 `reply` 以 `[合并转发]` 开头并附 `node`；不支持原生转发的平台遍历逐条发送（[§04](./references/04-report-message.md)、[§05](./references/05-send-message.md)、[§12](./references/12-reply-and-node.md)）。
- **双 ID 会话拼接**：需双 ID 定位的平台（如米游社大别野、小黑盒）上报构造 `group_id = f"{id1}-{id2}"`，下发按 `split("-")` 还原（[§08](./references/08-special-platforms.md)）。
- **日志包与控制包禁当聊天发送**：`bot_id == 路由 bot_id` 且首段 `type` 为 `log_INFO/WARNING/ERROR/SUCCESS` 时仅按级别打印日志（[§05](./references/05-send-message.md)）；`excute_delete_message`、`excute_ban_user` 与 `excute_kick_user` 须调用平台撤回/禁言/踢人 API；`MessageSend.echo` 非空时发完必须回传 `recall_message_id` 回执（[§11](./references/11-meta-and-control.md)）。
- **标准元事件仅五类**：`user_join_group`、`user_exit_group`、`group_ban`、`group_recall`、`poke`，统一以单段 `Message("meta-<事件名>", data)` 上报（[§11](./references/11-meta-and-control.md)）。

## Core 源码与关联指引

- **Core 协议源码**：WS 入口与鉴权 `gsuid_core/core.py`；模型 `gsuid_core/models.py`、`gsuid_core/message_models.py`；上报解析 `gsuid_core/handler.py`（`msg_process` / `get_user_pml`）；下行编码 `gsuid_core/segment.py`、`gsuid_core/bot.py`（`target_send`）；日志回显 `gsuid_core/gs_logger.py`；最小测试客户端 `gsuid_core/client.py`。
- **关联技能**：插件开发 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md) · 部署与 `WS_TOKEN` 配置 [`gscore-deploy`](../gscore-deploy/SKILL.md) · 框架内部机制 [`gscore-development`](../gscore-development/SKILL.md)。
