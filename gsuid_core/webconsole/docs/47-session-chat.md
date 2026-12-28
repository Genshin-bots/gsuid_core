# 47. 会话管理（消息记录）API - /api/history/chat

> 控制台「会话管理」页的数据来源。与 [18. History Manager](./18-history.md) 共用同一份内存历史，
> 区别是这里返回**按段还原的消息**（文本 / @ / 引用 / 图片 / 语音 / 视频 / 文件 / 表情 /
> 合并转发 / Markdown / 按钮 / 卡片），并附带置顶、备注、拉黑等面板状态。
>
> 消息段由 `gsuid_core/message_history/segments.py` 生成，前端类型定义在
> `gsuid_hub/src/lib/sessionChat/index.ts`，两边结构必须同步修改。

## 47.1 数据从哪来

| 数据 | 来源 |
|------|------|
| 会话与消息 | `HistoryManager`（滚动保留 12 小时，进程内） |
| 置顶 / 拉黑 / 备注 | `data/webconsole_chat_prefs.json`（面板状态，与适配器无关） |
| 群名 / 群头像 | `CoreGroup` 表 |
| 用户 openid / unionid / 群身份 | 入站消息的 `sender` 快照 |

**机器人发出的消息按「最终发出去的那条」入库**：`Bot.send` 里 `convert_message` 与
`to_markdown` 都跑完之后才写历史，所以控制台看到的段数组就是适配器实际下发的内容。

## 47.2 段结构

```json
{"type": "text",     "text": "你好"}
{"type": "at",       "qq": "10000", "name": ""}
{"type": "reply",    "id": "123456"}
{"type": "image",    "url": "https://…", "name": "本地路径", "error": "图片已过期"}
{"type": "record",   "url": "…", "error": "语音已过期"}
{"type": "video",    "url": "…", "error": "视频已过期"}
{"type": "file",     "url": "…", "name": "报告.pdf"}
{"type": "face",     "id": "1"}
{"type": "forward",  "count": 2, "items": [[seg, …], …]}
{"type": "markdown", "content": "## 标题", "template": {}, "raw": "…"}
{"type": "button",   "rows": [[{"text": "点我", "callback": "hi"}]]}
{"type": "ark",      "templateId": 23, "kv": [{"key": "", "value": ""}], "raw": "…"}
{"type": "meta",     "event": "user_join_group", "data": {"user_id": "10000"}, "text": "小明 加入了群聊"}
{"type": "unknown",  "kind": "some_type", "text": "[some_type]"}
```

Meta 事件（`user_join_group` / `user_exit_group` / `group_ban` / `group_recall` / `poke`）在 `handle_meta_event` 里以 `role="system"` 记一条展示记录：
不占 A 轨 `seq`、`link` 为 `null`，且 `HistoryManager.get_history()` 默认排除 `role="system"`（仅控制台分页与 `include_system=True` 可见），不会进入 AI、巡检或记忆隐私管道；接口返回额外带 `is_system: true` 与
`meta_event: {event, data, user_name, bot_self_id}`，前端按居中系统提示渲染。返回前会用 `coreuser`
的 `user_name` 补齐事件发起者（`meta_event.user_name`）、戳一戳目标（`data.target_name`）与操作者（`data.operator_name`）昵称，
库里查不到则保留原始 id；前端点击居中提示即可复制原始 id。

媒体一律不留大体积数据进内存：
- 直链（`http://` / `https://`）直接保留 URL 供前端加载；
- 本地文件路径原样保留路径文本（`name`），前端直接显示路径，不读盘、不转存；
- `base64` 内容一律不落内存，仅保留类型占位符（若无直链则标记 `{"type": "image", "url": "", "error": "图片已过期"}`），避免大图常驻内存撑爆进程。

普通文本消息一律保持为 `text` 段，不当 Markdown 解析（防止类似 `![x](D:/...)` 构造任意文件读取）；只有平台/适配器自身产生的 `markdown` 或 `template_markdown` 段才按 Markdown 处理。合并转发（`forward`）递归展开深度上限为 3 层、单层展开上限 100 条子项，超限后仅保留计数（`count`）。

## 47.3 会话列表

```
GET /api/history/chat/sessions?limit=30&cursor=<上一页的 next_cursor>&bot=<bot_self_id>&type=group|private
```

返回 `{sessions: [...], count, total, has_more, next_cursor, bots}`，每项含 `session_id`、`type`、`title`（群名 / 昵称，取不到退回 id）、
`avatar`、`message_count`、`last_preview`、`last_time`，以及 `pinned` / `note` / `blacklisted`。

`bot` 支持传 `{WS_BOT_ID}:{bot_self_id}`（精确区分 WS 连接）或仅传 `bot_self_id`（兼容不区分连接），
`type` 传 `group` / `private`（其他非空值返回错误）。
过滤在排序与分页之前生效，`total`、`has_more` 与 `next_cursor` 都只针对当前范围，
所以某个 Bot 或私聊会话不会被其他 Bot 的大量活跃会话挤出第一页。
`bots` 是过滤前从全部会话聚合出的 Bot 下拉选项（`{value, label}`，同号跨 WS 连接时 `label` 附连接名消歧），
仅在首页（`cursor` 与 `ids` 均为空）返回；翻页或传 `ids=` 时返回空数组。
排序规则：置顶优先，其次按最后一条消息时间倒序。开启消息缓存时，仅在数据库中存在的历史会话也会被还原到列表中。

首屏只回一页（`limit` 默认 30，上限 200）：排序与分页先只用会话元数据，
切出这一页之后才给这些会话补标题、头像与最后一条，所以不会再为每个会话整份读一遍历史。

分页用**游标**而不是 `offset`：`cursor` 是上一页返回的 `next_cursor`（内部是「置顶 + 最后时间 + 会话号」），
下一页只取严格排在它之后的项。这样翻页途中某个会话来了新消息跳到最前，也不会让后面的页错位漏项。
`next_cursor` 为空串表示到底了。

要单独取某几个会话（例如新群第一次说话，前端只需往列表里插一项）时传 `ids=a,b,c`：
只回这几个会话、不分页，`has_more` 恒为 false。

## 47.4 会话消息

```
GET /api/history/chat/{session_id}/messages?limit=20&before=1760000000.0
```

时间正序返回，每条形如：

```json
{
  "role": "user",
  "self": false,
  "user_id": "777",
  "user_name": "小明",
  "timestamp": 1760000000.0,
  "content": "纯文本，给 AI 用",
  "segments": [{"type": "text", "text": "你好"}],
  "sender": {"user_id": "777", "nickname": "小明", "role": "admin"},
  "msg_id": "123456",
  "link": null
}
```

`link` 是 A 轨会话内链接（`EventLinkDict`，未分配 seq 的记录为 `null`）：

```json
{
  "seq": 5,
  "msg_id": "b5",
  "reply_to_seq": null,
  "reply_to_author": null,
  "at_targets": [],
  "at_self": false,
  "in_reply_to_seqs": [3],
  "seen_seq": 4,
  "evidence": ["ob_1a2b"]
}
```

- `seq`：会话内单调序号；`reply_to_seq`/`reply_to_author`：入站引用边（`self` 表示引用的是 Bot）；
- `at_self`：@ 的是 Bot 本人；`in_reply_to_seqs`：出站行的回复目标 seq；`seen_seq`：构造时已读水位；
- `evidence`：出站行关联的工具证据观测 ID（`ob_…`），明细走 47.10 接口。

## 47.10 线程视图与证据

```
GET /api/history/chat/{session_id}/thread_view?limit=40
GET /api/history/chat/{session_id}/evidence?obs_ids=ob_1a2b,ob_3c4d
```

`/thread_view` 返回 `thread_view.render_window` 渲染出的整窗文本（`{thread_view: "…"}`），
即模型 B 轨所见的时间线（`#seq`、`↩#n`、〔已发〕等标记都在文本里）。

`/evidence` 按出站消息 `link.evidence` 的 obs_id 返回观测明细数组 `observations`；
进程内证据库已逐出的 obs_id 会被跳过（返回空数组属正常）。每条形如：

```json
{
  "obs_id": "ob_1a2b",
  "tool_name": "mcp_xxx_query",
  "service": "服务ID或插件名",
  "requested_by": "100000001",
  "requested_by_seq": 3,
  "credential_owner": "100000001",
  "outcome": "auth_required",
  "outcome_label": "缺凭据",
  "stale": false,
  "observed_at": 1760000000.0,
  "summary": "需要绑定凭据",
  "handle": ""
}
```

`credential_owner`：`null`=非 MCP 工具、`"shared"`=共享凭据、其他=个人凭据 uid；
`stale=true` / `outcome_label=已失效（凭据已变更）` 表示该观测早于最近一次凭据变更。

`self=true` 表示机器人自己发的。`msg_id` 是平台消息 ID，引用回复要用它。

默认只回最新一页（`limit` 默认 20，上限 500）。往上翻时把当前最早一条的 `timestamp` 传进 `before`，
拿到的就是它之前的一页；`has_more` 为 false 表示没有更早的消息了。游标按时间走，
新消息插进来也不会让翻页错位。

## 47.5 发送消息

```
POST /api/history/chat/{session_id}/send    (multipart/form-data)
```

| 字段 | 说明 |
|------|------|
| `mode` | `plain` / `markdown` / `card` / `rich` |
| `text` | 普通文本（`plain` 模式下生效） |
| `markdown` | markdown 正文（`markdown` 模式下生效，平台不支持时适配器自动降级） |
| `card` | `{type, content}` 的 JSON，出 `card` 段。面板只开放图文卡片 `tuwen`，字段用 QQ 官方叫法 `title` / `description` / `pic_url` / `url`，空字段不发；`desc` / `picUrl` / `jumpUrl` 也会被归一成官方字段名，认不出的字段直接丢弃（官方接口对多余字段是报错不是忽略）。协议端发不出 card 时适配器会跳过该段 |
| `at` | 逗号分隔的用户 id 列表，@ 段排在正文之后 |
| `reply` | 被引用消息的 `msg_id`，reply 段排在最前 |
| `images` / `records` / `videos` / `files` | 上传文件。`rich` 模式下四个都会带上（前端按 MIME 自动分段）；普通文本模式下也可附带上传图片 |

发出去的消息会经 `Bot.send` 自动进历史，随后由 WebSocket 推回前端，不需要本地插入。

### 47.5.1 复读原消息

```
POST /api/history/chat/{session_id}/repeat    (application/json)
{"key": "c123", "msg_id": "", "timestamp": 0, "role": "user", "content": ""}
```

由服务端按 `key`（`CoreMessageCache` 主键，校验 `session_id` 归属）或 `msg_id` / `(role, timestamp, content)`（`HistoryManager` 内存记录）定位原消息，重发其中的文字、Markdown 与图片：
- 站内资源 `/api/history/resource/{rid}` 直接从 `RM` 读取字节重发；
- `http(s)` 图片在 `base64` 发送模式下逐跳校验公网 DNS 与重定向后拉取字节（上限 20 MB），阻断内网/回环 SSRF，不经过 `sget` 全局缓存；
- 跳过 `@`、引用、本地路径与过期占位图；无可复读内容时返回 `status: 1`。

### 47.5.2 群成员管理（禁言 / 踢人 / 撤回）

```
POST /api/history/chat/{session_id}/ban     {"user_id": "10000", "duration": 600}   // duration 秒，0 = 解除禁言
POST /api/history/chat/{session_id}/kick    {"user_id": "10000"}
POST /api/history/chat/{session_id}/recall  {"msg_id": "<平台消息 ID>"}
```

- 分别对应 `Bot.ban` / `Bot.kick` / `Bot.unsend`，要求对应 Bot WS 处于**已连接态**（断连留存期直接返回失败，避免重连后延迟补发），经活跃 WS 下发控制包
  （`excute_ban_user` / `excute_kick_user` / `excute_delete_message`），并传 `wait_result=True` 等待平台回执。
- 返回 `data.confirmed`：`true` 平台执行成功；`false` 表示请求已发出但未收到回执（结果未知，最长等 6 秒，超时后不会在重连时补发）；
  平台明确失败或 WS 断连时返回 `status: 1` 与失败原因。
- `ban` / `kick` 仅群聊可用；`ban` 的 `duration` 上限 30 天（超出按 30 天处理），`0` 表示解除禁言。
- `recall` 用于撤回机器人自己的消息（管理员身份也可撤回群成员消息），`msg_id` 即消息列表返回的平台消息 ID。
  机器人自己发出的消息在发送完成后补写 `msg_id`，右键菜单同样显示「撤回」。
- 会话管理页消息右键菜单里的「撤回 / 禁言 / 踢出」即调用这三个接口，并按 `confirmed` 回显成功/警告。

## 47.6 会话偏好

```
POST /api/history/chat/{session_id}/prefs
{"pinned": true, "note": "自家小群", "blacklisted": false}
```

三个字段都可省略，只改传了的。`note` 传空串表示清除，最长 64 字。

> `blacklisted` 写的是**框架级全局黑名单**（`sp_config` 的 `BlackList`，与「拉黑」命令同源）：
> 群聊记群号、私聊记 QQ 号，命中后该会话不再触发任何命令 / AI / 插件。

## 47.7 群 / 用户信息卡

```
GET /api/history/chat/{session_id}/info?user_id=
```

群聊返回群名 / 群号 / 人数（优先从 `CoreGroup` 表查询）；私聊返回昵称 / 群名片 / 群身份 / openid / unionid（优先取最近消息的 `sender` 快照；若进程重启导致内存历史清空，会自动从消息缓存表恢复快照；无快照时退回早柚用户库 `CoreUser` 补齐昵称与头像）。

## 47.8 实时推送

```
WS /api/history/chat/ws?token=<控制台登录令牌>
```

帧格式：

```json
{"type": "message", "session_id": "…", "message": {…}}
{"type": "message_patch", "session_id": "…", "message": {"role": "assistant", "content": "…", "timestamp": 0, "msg_id": "…", "recalled": true}}
{"type": "cleared", "session_id": "…"}
{"type": "deleted", "session_id": "…"}
{"type": "ping"}
```

`HistoryManager.add_message` 写入后经 `message_history/hub.py` 广播；订阅者队列上限 128 条，满时丢新消息不阻塞发消息主链路；`ping` 每 25 秒一帧，用来保活并顺带发现断开的客户端。出站消息发出后才拿到平台 `msg_id`，`attach_msg_id` 会补发 `message_patch` 并回写缓存行；消息被撤回（经接口或 `meta-group_recall`）时 `mark_recalled` 同样推送带 `recalled: true` 的 `message_patch` 并回写缓存行。

## 47.9 消息缓存

内存里的历史只有 12 小时，重启就没了。开启缓存后会把**消息原始段**写进数据库
（表 `coremessagecache`），重启后控制台还能翻。

```
GET  /api/history/chat/cache          → {hours, enabled, count}
POST /api/history/chat/cache          {"hours": 24}   // 0 = 不缓存
POST /api/history/chat/cache/clear    → {removed}
```

- 配置项 `CacheHours` 在 `data/configs/message_cache_config.json`，**默认 0（不缓存）**，
  单位小时，上限 8760。改的是同一份数据的两个入口：
  **框架配置 → 消息缓存**，以及**会话管理页头部的数据库图标**；
- 写入走 `message_history/cache.py` 的后台协程：`add_message` 里只投递，不落库阻塞；
  批量 200 条 / 最多等 2 秒，队列满（2000）就丢，绝不反压消息链路；
- 清理每 10 分钟一次，删掉 `created_at` 超出保留窗口的行；改小保留时长会立刻清一次；
- 关掉缓存**不会**删存量数据，要清就调 `cache/clear` 或面板上的「清空缓存」；
- 读的时候内存优先：`/messages` 把库里内存没有的补上（按 `角色 + 时间 + 内容` 去重）；
  `/sessions` 也会把只在库里存在的会话列出来。
- `/sessions` 不碰消息表：每个会话的「条数 + 最后一条时间」物化在
  `coremessagecachesession`（写入时同事务累加，清理时按受影响会话重算），
  列表排序分页只读这张汇总表，翻多少页都是会话数级别的点查；
  切出当前页之后，才按会话号取这一页每条最新整行（`where session_id in (...)`），
  不会为整张表拉 `segments` / `sender`。
