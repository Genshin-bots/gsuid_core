# 四、事件处理与触发器流转

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[三、插件加载与配置系统](./03-plugin-loading-and-config.md) · **下一章**：[五、Bot 三类](./05-bot-classes.md)

本章讲一条消息进 `handle_event` 后到底经过哪些判断、命令与 AI 怎么分流、AI 在什么条件下
被触发。改消息处理顺序、加全局拦截、调触发条件前必读。

## 4.1 `handler.py::handle_event` 13 步

入口：`async def handle_event(ws: _Bot, msg: MessageReceive, is_http=False)`

```
1.  IS_HANDDLE 全局开关：not IS_HANDDLE → return
2.  黑名单 / 屏蔽列表 / 相同用户事件冷却（black_list / shield_list / same_user_cd）
3.  msg_process() 解析消息 → Event 对象
4.  用户消息记录到历史（history_manager.add_message）
5.  主人识别：user_pm == 0 → 后台确保订阅"主人用户"（不挡命令）
6.  用户/群组记账（后台 insert_user / insert_group，不挡命令）
7.  生成 session_id（Event.session_id 属性，见 §06）
8.  重复消息检查（instances 单实例 / mutiply_instances 多实例）
9.  相同消息冷却（cooldown_tracker.is_on_cooldown）
10. 命令前缀处理（移除 command_start 前缀）
11. 触发器匹配 _check_command()（遍历 SL.lst 所有触发器）
12. 命令执行：有匹配则执行 trigger.func()
13. AI 处理：无命令匹配则进 AI 流程
```

> **顺序即语义**：黑名单/冷却在最前（省成本）；历史记录在触发判断**之前**（AI 关了也照样
> 记历史、攒记忆）；触发器匹配在 AI 之前（**命令优先于 AI**）。加全局拦截要想清楚插在哪一步。
> 第 5、6 步只把写库放进后台：命令入队时，主人订阅和 `CoreUser` 可能还没提交。

> **入历史门控（2026-07-12）**：第 4 步的条件是 `_has_text or event.at_list`——**纯 @ 消息
> （at 段无文字）也必须入历史**，否则 @ 目标从历史里凭空消失，AI/Heartbeat 会把紧随其后的
> "醒了吗"误认为在叫自己（生产实测误判）。已知缺口：纯图片消息（无文字无 @）仍不入历史；
> 该门控与记忆 observe 门控（`_has_text or _img_urls`）是两套谓词，改任一侧前先看
> `docs/AI_CORE_CHANGE_REVIEW_20260712.md` §5.4 的统一方案。
> 另：`msg_process` 里 @Bot 判定已做 str 归一化（`str(_msg.data) == str(event.bot_self_id)`）——
> 适配器可能给 int 型 at 目标，不归一会让 @Bot 落进 at_list，下游「@的不是你」标注
> （history_format / utils）会**反向压制**真正的 @Bot 消息。
>
> **合并转发媒体隔离（`ev.node_media_ids`）**：`msg_process` 将 `node` 展平后，通过 `register_node_media()`
> 把内层 `image`/`video`/`record` 登记到 `RM`（单条上限 `NODE_MAX_MEDIA = 32`），结果写入
> `ev.node_media_ids`（`{子项索引: resource_id}`）与历史 `metadata["node"][i]["resource_id"]`，
> **禁止**混入顶层 `ev.image_id_list` / `ev.image_list`（避免干扰引用图切分、非惰性全量物化、
> 图片记忆/表情收集及单图插件）。引用同群历史合并转发时，`_reuse_quoted_node_media_ids()` 按同源内容
> （直链、`base64://`、`data:` 与 `bytes`）复用已有句柄并释放临时条目，并显式落库 `metadata["node_from_quote"]` 供线程视图区分归属（含仅 `@Bot` 无正文场景）。

## 4.2 触发器匹配（命令路径）

```
for sv in SL.lst:
    for _type in SL.lst[sv].TL:                 # 触发器类型（command/prefix/fullmatch/keyword/regex/...）
        for tr in SL.lst[sv].TL[_type]:
            if _check_command(trigger, priority, event):
                valid_event[trigger] = priority
```

`_check_command` 内部统一委托 `sv.is_sv_authorized` 校验：插件与 SV 的 `enabled`、`pm`、黑白名单、`area`、Bot 账号名单，再做触发器文本匹配；Core 帮助、AI 工具（含隔离进程 `to_ai`）、能力代理、技能与回执源码访问共用 `sv.is_plugin_authorized` / `sv.is_sv_authorized` / `sv.is_plugin_name_authorized` 单源真值。AI 路径传 `service_exempt=True`：MCP / HTTP Agent（常量在 `service_channels.py`）免白名单、`area` 与 Bot 名单；命令路径不传，禁止放开。
有匹配则按 `dispatch_sort_key` 排序后执行 `trigger.func(bot, event)`：先比「是否带插件前缀」、再比 SV `priority`，然后按类型
`fullmatch` > `command` > `prefix` / `suffix` > `regex` > `keyword`，同一类型再按命令字从长到短。
`regex` / `keyword` 的 `keyword` 是 pattern 或子串，不参与长度比较，避免正则源码长度压过精确命令。

命中后按类型分轨：`type == "message"`（`on_message`）另轨入队——**不挡 AI、不进 Trace、
不调用 `count_data`**（keyword 常为 uuid4，计入命令会污染看板 / `core信息`）。其余触发器才记
命令统计，并在存在 `command_triggers` 时跳过 AI。启动时 `purge_uuid4_command_stats` 会清掉
历史 uuid4 伪命令行并回写 `CoreDataSummary.command`。

> **权限不足 = 不匹配 → 落 AI**：若某 SV `pm=2`，而用户 `user_pm=3`（权限更低），该命令
> "不匹配"，消息落入 AI 流程。如果该触发器声明了 `to_ai`，AI 可能尝试调它对应的工具——
> 此时**桥接层会再做一次同样的权限检查**并把"权限不足"文本返回给 AI（见 [§07](./07-tool-registry-and-agent.md)）。

> **输入法空格**：`Trigger` 匹配时去掉整句首尾空格（含全角空格、NBSP），并允许插件前缀和命令之间有空格。
> 命令词内部只在「中文 ↔ 英文/数字」交界允许多余空格（`绑定uid` 对得上 `绑定 uid`）；中文内部、英文内部的空格是参数分隔，保留。
> 命中后 `ev.text` 去掉命令词紧外侧的那层空格，参数内部空格不动。`raw_text` 不改写。
> `on_regex` 只去掉前缀后面的那层空格再套正则，正则里的 `\s` 仍由插件自己写。`on_keyword` 仍是字面包含，不跨交界拼词。
> 群聊热路径仍是注册时拼好的 `prefix+keyword` 做一次 `startswith`：首字对不上前缀就返回。只有首字是空格或前缀首字时才走慢匹配。
> `on_prefix` 的命令词后可以跟空格（`市盈率对比 光大银行` 与 `市盈率对比光大银行` 等价），但后面必须还有内容，裸命令不命中。
> 这条判定统一由 `Trigger._check_prefix` 承担：`check_command` 里 `prefix` 分支不落到首字探针，否则空前缀触发器（`_probe` 为空）会被误杀。

## 4.3 AI 触发条件（`handler.py`）

无命令匹配后，按以下顺序决定是否进 AI：

```
1. enable_ai 全局开关（运行时动态读取 ai_config.get_config("enable").data）
2. 黑白名单检查（user/group 在 ai_black_list / ai_white_list）
3. Persona 配置检查：persona_config_manager.get_persona_for_session(session_id)
   └── 返回 None（没有 persona 命中该 session）→ 不触发 AI
4. AI Mode 检查：
   ├── "提及应答" in ai_mode → 检查 @机器人(is_tome) 或 命中 keywords
   └── 免唤醒续聊窗口内的普通群发言 → 软触发（trigger_type="followup"，见 §4.6）
5. 唤醒判定：classify_wake(event, …) → InboxScheduler.submit(PendingEntry)；落定合并后入队 TaskContext(coro=run_turn(turn))
```

> `enable_ai` 在 `handle_ai.py` 是**函数内动态读取**而非模块级常量——WebConsole 切总开关后
> 无需重启即生效（历史缺陷 D-21 的修复，见 [§12](./12-developer-pitfalls.md)）。

### 提及应答模式判断

```python
if "提及应答" in ai_mode:
    should_respond = event.is_tome          # @机器人
    if not should_respond and keywords:
        msg_text = getattr(event, "raw_text", "") or ""
        should_respond = any(kw in msg_text for kw in keywords)
    if not should_respond:
        return
```

其他模式：`定时巡检`（见 [§08](./08-heartbeat-scheduled-planning.md)）；`命令补充`
（命令已经把回复发出去之后，按概率再补一句，见下）；`自主行动`
（作息内自己看一眼，见 [§8.4](./08-heartbeat-scheduled-planning.md)）。

### 命令补充

人格 `ai_mode` 含 `命令补充` 时启用（默认不含）；命令回复发出后以 `receipt` 唤醒项提交收件箱，详见 [§4.7](#47-命令补充aside--回执唤醒)。

## 4.3b HTTP Agent 面（不是 `handle_event`）

`POST /api/v1/agent/chat/stream` **禁止**注入 `handle_event`。开流后只补 H00/A 轨，然后调用
与适配器同源的 `run_passive_interactive_chat`（H01/长度/预算/session/turn）。`is_http` 的
`wait_task` 只绑命令路径，不是禁 `handle_event` 的理由。AI 总开关关闭时
`register_http_agent_routes` 不挂该面。

## 4.4 `handle_inbox_turn` 收件箱轮（`handle_ai.py`）

群聊按「多方事件流」建模，不再是一对一问答：

```
1. handler 写 A 轨：_record_inbound_history 给每条消息分配会话内单调 seq（EventLink）
2. classify_wake 判定唤醒类型：private/mention/name/quote_self/followup/receipt（hard/soft）
3. InboxScheduler.submit(PendingEntry)：同会话单飞，pending 进 settle 合并窗口
   （私聊/群聊 hard 4.0s / 群聊未说完起手式与 soft 8.0s / 上限 12.0s；同一发言人等待期内续发
   无 @ 消息亦自动顺延并并入 turn.entries）；_build_turn 按 hard 优先 + seq 升序合并窗口内
   **全部说话人**（上限 8 条，溢出留待下一轮），仅同批同说话人的全等重复句幂等折叠，
   一次落定后入队 TaskContext(run_turn)；复读避让改由时间线 + 提示词协议模型侧判行
4. handle_inbox_turn(turn)：并发信号量 + 长度防护 → get_ai_session → 一段开口门
   → TurnRouter（群聊收件箱轮在 source=="llm" 时统一消费 soft_speak: bool 拦截复读/三方提及/软触发无关；
     离线退化 structural_fallback 保底放行 hard 项）
   → run_interactive_turn：render_delta 线程视图（待回应行首 ★#seq、行内 [图片 img_…] 句柄、
   出站〔依据〕与 [群播报·来源] 标签）作 B 轨输入
   → InboxKit 注入（待你回应）补充块（仅回执/滞后送达/出窗引用事实）
   → turn.reached_model=True 紧邻 session.run
5. 出站：send_chat_result 先 parse_reply_plan 解析 <reply #seq>，分组发送（多说话人批内显式
   reply 一律挂引用消歧；target/bubble 帽随批内说话人数放宽）；
   OutboundBinding 写入 EventLink（in_reply_to_seqs/evidence），回执通道不拦截；
   工具调用经 events_by_seq 按 source_seq 切换真实发言人身份与权限
6. 结算：按说话人独立 settle_turn（防多人合批张冠李戴）；answered 集合只含 pending 项；
   未达模型不推进 read_seq，模型前错误重试 1 次后过期，已达模型故障直接过期
```

> `enable_ai` 在 `handle_ai.py` 仍是函数内动态读取——WebConsole 切总开关后无需重启（D-21）。

## 4.5 双层长度防护

恶意/超长输入会击穿 Token 预算，两层硬保护（沿用原 `handle_ai_chat` 口径）：

```python
ABSOLUTE_MAX_LENGTH = 60000   # 硬截断
MAX_SUMMARY_LENGTH = 15000    # 超过则子 Agent 摘要
```

| 层级 | 触发 | 处理 | 目的 |
|------|------|------|------|
| 一 | `> 60000` 字符 | 硬截断 + 提示 | 防子 Agent Token 爆炸 / API 超限 |
| 二 | `> 15000` 字符 | 子 Agent 智能摘要 | 压缩长文保留关键信息 |
| 无 | `≤ 15000` 字符 | 直接传主 Agent | 正常处理 |

## 4.6 免唤醒续聊与软唤醒（收件箱 settle）

旧「软防抖 + reactive_gate 沉默门」已由收件箱落定合并 + TurnRouter 取代：

- **续聊窗口**：`followup_window.py` 不变——硬触发登记窗口、不续费、有硬天花板与
  `follow_up_max_replies` 上限；窗口内普通发言按 `followup` soft 唤醒提交。
- **soft 唤醒与统一路由门**：`quote_self`（引用 Bot 的消息）与 `followup` 先入 pending，
  settle 合并多条为一轮；TurnRouter 读 `render_router_view`（含 `[你的称呼]` 与 `〔依据〕`）判开口，
  群聊收件箱轮在 `source=="llm"` 时统一以 `route_decision.soft_speak=False` 沉默早退（不进主模型），
  超时/退化 `structural_fallback` 时保底放行 hard 项。正文点名人格升 hard。
- **引用≠找你**：TurnRouter 与主模型读同一份事实（被引用对象的完整出处：
  `↩#n(你→名 · 时间 · 闲聊回复)`），router prompt 写明原则，不再替模型下结论。
- **回执唤醒**：`command_aside` 命令回执以 `receipt` 类型进收件箱（A 轨 `你[回执]` 行），
  批次含 hard 项时不受回执工具策略限制。

| 配置 | 默认 | 说明 |
|------|------|------|
| `follow_up_window` | 45s | 续聊窗口长度 |
| `follow_up_max_total` | 300s | 硬天花板 |
| `follow_up_max_replies` | 2 | 单窗口内续聊成功回复上限 |

（收件箱落定上限 `_INBOX_SETTLE_MAX_S=12.0s` 与高活跃群静默阈值 `12 条/分` 已内置为固定常量。）

`statistics` 触发分布按 wake kind 记录。

## 4.7 命令补充（`aside` → 回执唤醒）

`ai_core/command_aside/` 不再做独立点评 run，改为在命令执行后向收件箱提交 `receipt` 唤醒项：

- **回执与原命令可见**：命令回执以 `你[回执]` 行入 A 轨，不再向 B 轨合成假对话，也不在 `capture.py` 解码/压缩图片字节；回执轮切片按 `reply_to_user_id` 保留同用户上下文，并**仅**透出已过 `aside` 过滤的触发原命令（后续其他命令保持 `[用户调用了 bot 功能]` 遮蔽，防凭据泄露）。
- **失败/用法错误优先唤醒与自主决策**：无新增人格配置键。相应形态概率 `> 0` 且未在冷却期时，失败或用法类回执（含否定成功词、排除“0个错误/无异常+成功”）直接提交收件箱（概率为 `0` 仍完全关闭），使用 `2.0s` 落定窗；`inbox_pending` 块预算为 `2400`，`（回执上下文）` 将 `RECEIPT_FAILURE_HINT` 置顶并补充原命令（保留前置 `command_start` 前缀）、经 `is_sv_authorized` 过滤的同插件可用命令列表及异步源码摘录（复用 `plugin_read` 目录排除）。同时解锁完整上下文（H05 记忆预取）、本轮工具种子检索、冻结核工具及插件只读源码工具 `read_command_plugin_file`（仅限 `.py`/`.md` 且排除隐藏/`data` 目录，多插件批按 `<插件名>/<路径>` 访问；经 `EPHEMERAL_TOOLS_EXTRA_KEY` 挂入并并入 `EXPOSED_TOOLS_EXTRA_KEY`，不改冻结 12 工具 schema 且已豁免 `evidence` 捕获）。触发 `admit_pre_router` 复读判定时同步排除 `command_seq` 防重跑一次被误静音；未捕获异常仅记异常类名不泄露细节。
- **过时自动取消**：纯失败回执批采用稳定 `command_key`（基于 `trigger.func` 解包标识，兼容多别名/正则/关键字，缺失时回落 `command_hit` + 命令头）在入模型前、主通道/流式/兜底出站（含 `guards`/`settle`/`gs_agent`）与工具出站前（`send_message_by_ai`）统一检查并单调锁存 `InboxTurn.superseded`；仅当触发用户在原命令后重跑同命令并收到 `command` 通道非失败回执时静默取消，被取消发送不写入 `_run_sent_texts`、`host.history`、冷却与 `note_self_reply`。
- **建议记忆与冷却落定**：`handle_inbox_turn` 消费 `InteractiveTurnResult.delivered_text`（兼容 `by_bot`）与 `turn.tool_delivered` / `sent_media` 落定 `settle_receipt_entries`；仅单条且无工具查询/代查的失败回执按 `persona_name + session_id`（对象未找到类再加规范化参数）写入 `aside_recall.json`（7 天 TTL、200 条上限），彻底防止跨群/跨私聊隐私与跨参串味。成功回执含「✅/成功」且无硬错误/否定成功词时不误判为失败。
- **结构排除**：`pm <= 2` 的服务、`SV(aside=...)`、触发器 `aside`、元事件 `on_meta(aside=...)`、人格 `aside_skip_plugins`、`aside_cooldown_seconds` 及群潜水/冷淡静默门全部沿用；非失败纯图且 `aside_allow_tools=False` 仍防空图刷屏。

## 4.8 触发方式统计维度

| 唤醒类型 | 说明 | 记录位置 |
|---------|------|----------|
| `private` | 私聊消息 | `inbox/state.py::classify_wake` |
| `mention` | @机器人 | `inbox/state.py::classify_wake` |
| `name` | 正文呼名（人格名/关键词/别名） | `inbox/state.py::classify_wake` |
| `quote_self` | 引用 Bot 已发消息 | `inbox/state.py::classify_wake` |
| `followup` | 免唤醒续聊窗口内发言 | `followup_window` + `classify_wake` |
| `receipt` | 命令回执（原 aside） | `command_aside/runner.py` |
| `heartbeat` | 定时巡检主动发言 | `heartbeat/inspector.py` |
| `scheduled` | 定时/循环任务 | `scheduled_task/executor.py` |
