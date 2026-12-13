# 七、工具注册表与 Agent 装配

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[六、AI Session 路由与 Persona](./06-ai-session-and-persona.md) · **下一章**：[八、主动发言与任务编排](./08-heartbeat-scheduled-planning.md)

本章讲 AI 工具是怎么注册的、主 Agent 每轮怎么决定带哪些工具、子 Agent 和主 Agent 工具集的
差异，以及工具检索升级（Reranker + `find_tools` + `visible_when` + **covers/aliases 检索面** +
**节点语义路由**）。这是 AI 链路里最容易"越改越乱"的地方，改前务必读完。

## 7.1 工具注册表结构（`register.py`）

```python
# Dict[分类名, Dict[工具名, ToolBase]]
_TOOL_REGISTRY: Dict[str, Dict[str, ToolBase]] = {}
```

`@ai_tools` 装饰器把 async 函数包成 pydantic-ai `Tool` 存进对应 category。

```python
@ai_tools(
    category="default",
    check_func=None,
    covers=None,          # 数据覆盖面 → 检索文本
    aliases=None,         # 领域同义问法（须带领域前缀）
    visible_when=None,
    timeout=60.0,
    background=False,     # 超宽限转后台执行并回灌主会话（自动 code_callable=False）
    background_grace=5.0,
    approval=None,
    **check_kwargs,
)
async def my_tool(ctx: RunContext[ToolContext], ...) -> str: ...
```

| 参数 | 说明 |
|------|------|
| `category` | 工具分类，决定加载方式（见 §7.2） |
| `check_func` | 可选权限校验（同步/异步）。**已调用后**拦截执行并回错误文案 |
| `covers` | 数据/能力覆盖面列表；进 `ToolBase.retrieval_text` 与节点 roster「数据覆盖」 |
| `aliases` | 同义问法列表，**须带领域前缀**（如 `原神·深渊阵容`） |
| `visible_when` | 可选谓词 `(ctx)->bool`。**是否展示**阶段决定模型能否看到该工具（见 §7.6） |
| `timeout` | 单次执行超时秒数（默认 `60.0`，`None` 不限时） |
| `background` / `background_grace` | 长耗时工具后台宽限执行（见 §7.1c），开启后自动 `code_callable=False` |
| `approval` | 强制审批级别（`"user"` / `"master"`），批准后经 `_execute_post_approval` 复用完整超时与后台链路 |
| `**check_kwargs` | 传给 check_func 的额外参数 |

> **智能参数注入**：`@ai_tools` 自动分析函数签名，把 `RunContext[ToolContext]` / `Event` /
> `Bot` 类型参数**自动注入、不暴露给 LLM**，并重写 `__signature__` 保证 PydanticAI schema 兼容。
> 注解在**原函数模块**命名空间用 `get_type_hints` 解析后再交给 pydantic-ai。

> **工具健康度（2026-08）**：包装层对连续 `❌` 开头返回 / 超时记账；达阈值临时冻结执行
> （schema 仍可见，避免装配抖动）。`⚠️` 软失败**不**记入连败（防业务校验冻死工具）。

## 7.1b `run_code`（Monty）

`buildin_tools/run_code.py` 让模型写一段 Python。Core 进程拥有 1～2 个 Monty
worker 子进程，脚本在那些 worker 里跑，不在 Core 的 Python 解释器里 `exec`。
没人调用过就不启动；关机钩子关掉 worker。通道核和 `task_basics` 都挂这个名字，
所以主人格和能力代理每一轮都看得到。

沙箱里能 `await` 的名字必须同时满足：本轮已暴露、`ToolBase.code_callable is True`、
没被 `blocked_tool_names` 或人格工具范围拿掉。`code_callable` 默认 True，插件只读
工具不用声明。结构化记录与产物登记（`record_put`/`record_append`/`record_update`/`artifact_put`）
允许在代码内按循环顺序 `await` 批量写入；发消息、渲染出图、子代理委派、找工具、装技能、跑宿主机命令标成 `False`，
插件带外部副作用或直发消息的工具同样要显式 `code_callable=False`。`run_code` 自己不能被嵌套 await。

宿主调用仍进原工具包装，并记进 session log（`tool_call_id` 前缀 `mc_`）。
脚本的中间值不进模型上下文；交回的是最后一行表达式，`print` 不交回。
单次上限约 128 次宿主调用、16MB 堆、沙箱自己的执行时间 3 秒（等待宿主时不计）。
整段脚本墙钟 230 秒；到点会取消还在跑的宿主回调（搜索 / 抓页的包装函数体一并停）。
不挂文件系统，不开网络。一个 worker 崩溃只丢掉这一次脚本，池子自己换掉它。

## 7.1c 长耗时工具后台执行与共享回灌（`background_tools.py` + `async_delivery.py`）

`@ai_tools` 与 `SV.on_*(..., to_ai=...)` 共用 `register.execute_guarded_tool` 执行脊柱：
`check_func → tool_health 熔断门 → approval 审批闸 → _execute_post_approval（后台宽限 / 同步超时 → 健康度 → 归一化）`。

- **准入闸（`should_detach_background`）**：仅当 `allow_user_outbound=True`、非 `TEST`/`mcp_server`、`return_mode != "return"`、`ev.task_event is None` 且具备存活 WS 推送通道（`WS_BOT_ID in gss.active_bot` 或 `bot.bot.bot is not None`）时允许转后台；HTTP 接口、评测端点与子代理一律同步等待至 `timeout`。
- **短宽限同步 → 超限转后台**：先等 `background_grace` 秒（默认 `5.0`），宽限内完成直返（内部 `asyncio.TimeoutError` 与同步路径一致记失败不炸环）；超限后保留任务在后台继续跑、释放主会话锁，返回以 `BACKGROUND_TOOL_PENDING_PREFIX` 开头的静态事实回执，并登记 `note_async_dispatch_user`。
- **去重与生命周期**：按 `(tool_name, session/scope, user_id, sha256(args_key)[:12])` 去重防连点（异参/跨群不误吞）；`unregister_tools_of_plugin` 热重载卸载插件时取消在途任务，`cancel_background_tools_on_shutdown`（`priority=-10`）早于会话落盘取消在途任务。
- **共享回灌内核（`async_delivery.py`）**：与 `kanban_executor` 共用 `build_delivery_event`（清空旧 `msg_id`/附件/`raw_text`/`task_event`）、`resolve_live_bot/session`、`build_delivery_hints`、`sanitize_fallback_spoken`（无 session 降级剥离资源 ID 与内部提示词）与 `note_delivery_followup_if_sent`。后台纯归一化只登记 RM 资源 ID、绝不提前 `bot.send()` 防重复发图。
- **DeliveryGuard 与后置临时提示**：后台剥离置位 `_BACKGROUND_INFLIGHT_KEY` 与 `pending_async_delivery`（不写 `_DELEGATION_INFLIGHT_KEY`，不阻塞同轮委派；`send_message_by_ai` 发图不清后台在途态）。整批工具结束后由 `ToolCircuitBreaker.inject_post_return_nudges` 按用户维度出站账注入入史前自动剥除的 `ASYNC_DISPATCH_ACK_NUDGE` / `ASYNC_DISPATCH_SILENCE_NUDGE`。`lean_delivery_frame` 保留 `res_`/`img_` 句柄，`prepare.py` 同步置位 `delivery_has_image`。

## 7.2 工具分类（category）与加载方式

| 分类 | 加载方式 | 典型工具 |
|------|----------|----------|
| `self` | 仅主 Agent 可执行；**不一定进通道核** | `send_message_by_ai`、`schedule_task`（一次性/周期创建统一入口）钉核，列出/改/删等经 `find_tools` + `call_tool` 按需调用（白名单拦插件滥用 `self`） |
| `buildin` | 可检索；核内只留通道能力 | 核：`search_cognition`、`read_handle`、`read_life_journal`、`web_search_tool`、`read_image`、`run_code`、`record_meme`、`dispute_directive`。`web_fetch_tool` / `read_video` / `get_self_info` / `get_self_persona_info` / `state_*` 经 `find_tools` + `call_tool` 按需调用 |
| `common` | 向量检索按需 | `create_subagent`、`get_period_overview`、`lookup_person_memory`、`collect_meme`、Kanban 管理类、`state_list`/`state_delete`/`state_append`。未锁业务插件时，`find_tools` 保底核心状态域与记忆域（`记忆概览`/`记忆时间线`/`用户档案`）工具不被弱相关插件专用项误吞，并自动解锁 `search_turns`/`read_session` 的 `visible_when`。上述只读周期与档案工具同步纳入 `INTERNAL_DATA_PACK` 供插件节点按需复用。`search_image`/`search_meme`/`list_persisted_outputs`/`grep_persisted_outputs`/`artifact_get` 对主人格 `visible_to_capability_only`（回想走 `search_cognition`，深读走 `read_handle`） |
| `media` | 向量检索按需；**主人格 exclusive 剥离** | `render_html_to_image`、`render_card`、`render_markdown_to_image`、**`render_chart_spec`**（声明式 SVG 图表；由 **`render_agent`** 白名单持有） |
| `by_trigger` | 向量检索按需 | 插件 `to_ai` 自动注册的触发器工具 |
| `mcp` | 启动按已保存清单注册，不连接；注册、注销、重载后用完整注册表同步向量。`find_tools` 的 `need` 等于工具名或插件名时直接挂上 | `mcp_{server}_{tool}`，插件名 `mcp_{server}` |
| `default` | 框架内置 `default` 工具为**子 Agent 专属**；第三方插件默认注册的 `default` 工具可由主人格经 `call_tool` 按需调用 | 框架内置：`_get_current_date` |
| `meta` | **不被向量检索**，由 gs_agent 按门控显式注入 | `find_tools`、`call_tool`（见 §7.5） |

> **通道核是固定名单**（`MAIN_AGENT_CORE_TOOLS`，群/私同一份，含 `find_tools` / `call_tool` 共 13 项）：发现（`find_tools`）、按需执行（`call_tool`）、沙箱代码（`run_code`）、委派（`create_subagent`）、回想（`search_cognition`）、深读（`read_handle`）、手账（`read_life_journal`）、发送（`send_message_by_ai`）、联网搜索（`web_search_tool`）、识图（`read_image`）、定时创建（`schedule_task`）、表情收藏（`record_meme`）、指令申诉（`dispute_directive`）。主会话对这 13 项做**线缆级永冻**（无图轮也保持 schema 稳定，避免抖动打穿前缀缓存；`read_video`、`capability_map` 均不占冻结核席位；定时任务统一入口为 `schedule_task`）。
> `get_main_agent_tools()` 按该名单装配，不再把整个 `self`+`buildin` 分类铺进 schema。
> 定时任务仍注册为 `self`（仅主人格可执行）；创建入口钉核，列出/改/删经状态信号 / `find_tools` / 本句检索进入附加池。
>
> **安全隔离**：`self` 工具仅主 Agent（防子 Agent 直接操作用户数据）；`default` 工具（文件/
> 系统命令）仅子 Agent。改 category 等于改安全边界，谨慎。
>
> 主人格 system **不**贴工具族速览（避免把插件名写进每个会话的稳定前缀）。
> `format_capability_family_overview` 只出现在 `find_tools` / `get_self_persona_info` 回执。
> `capability_map` 与速览都不列 exclusive / `visible_to_capability_only` / media·default·meta。

## 7.3 主 Agent 三层工具池（`gs_agent.py::_execute_run`）

主 Agent 每轮工具列表 = **保底池 + 状态驱动 + 查询池快照**，再在快照之后追加**本轮种子**：

| 层 | 机制 | 作用 |
|---|---|---|
| L1 通道核 | `get_main_agent_tools()`：`MAIN_AGENT_CORE_TOOLS`（群/私同一份） | 发现/回想/委派/发送 + 一次性/周期提醒入口 |
| L2 状态提示种子 | 在途任务/未完定时任务向 `turn_seeds` 注入查询/变更种子（渐进模式下仅当轮 user 侧提示 `find_tools`，不破冻结 schema） | 跨轮追问定时任务/Kanban 进度 |
| L3 会话快照 | `_recent_tool_families`（sticky 3 轮）+ `_session_toolset_frozen` 首轮拍定后原样复用 | tools[] 跨轮不变 |
| L4 族展开 | `expand_tools_to_families()` | 召回任一工具即带出整族（"能建就能改/删"） |
| L5 本句检索 | 当前句向量召回未暴露工具（含 self/buildin）；省略跟进才拼上文 | 闲聊跳过；工具/问答必搜 |
| 本轮种子 | 检索命中 + 触发词钉扎 + 在途状态种子，渐进模式下转 `turn_seed_hint_line` | 保住工具段前缀缓存；未点名/旁白轮复原冻结池并由执行门拦截 |

保底池全保留；查询池族展开后受 `tool_extra_pool_max` 限制。本轮种子另计，最多 4 个。群画像标签不再把工具冻进快照，只在省略跟进时拼进检索 query。`send_*` 仍不进静态附加池，但本轮种子豁免这层剥离。

> **在途短轮瘦池（2026-08-16）**：`has_active_task` 且剥壳后真人句 ≤48 字时置
> `RunOnceState.in_flight_short`。装配层跳过语境标签池与向量检索，`max_extra_tools≤2`，
> 在途看板/产物查询工具经 `turn_seeds` 提示 `find_tools` 按需挂载。这是通道形态（句长 + 活跃任务），
> 不是话题词特判。唤醒词只剥装配壳内「ASCII 直接贴非 ASCII」。

> **L4 族展开的公平性（2026-07-15 修）**：`expand_tools_to_families` 曾是**赢家通吃**——
> 排名第一的族整族展开占满预算后直接 `break`。`异环面板` 族 9 个成员 > 上限 8，于是它独占
> 整个附加池，鸣潮的同类面板工具永远进不了列表，AI 只能拿异环工具硬答"玄翎秧秧面板"。
> 现在的规则：① 排名第一的族仍整族纳入（最匹配的能力必须完整可用）；② 后续族放不下整族
> 时**跳过而非中断**，让更小的族补齐剩余预算；③ 展开后仍未进池的**种子**逐个补进来
> （**种子兜底席位**，至多 `_SEED_SEATS=4` 个）——宁可小幅超预算。
>
> **席位发给"种子"而不是"族"**：种子是本轮的语义命中，一个都不该被大族挤掉。若只按族发
> 席位，**跨能力族的提问会缺工具**——"看看我练度 + 这角色怎么提升"同时命中「鸣潮面板」与
> 「鸣潮资料库」两族，资料库族整族放不下时只补 1 个席位，它命中的第 2、3 个种子
> （如 `get_char_signature_weapon_wuwa` 专武推荐）就被丢了。
>
> **注册新能力族时注意族大小**：族成员数超过附加池上限（`tool_extra_pool_max`）会挤压其他族。
> 不变量与回归用例见 `tests/test_tool_family_expansion.py`（含"新实现 ⊇ 旧实现"超集断言、
> 跨族提问用例）。
>
> **单领域部署**：人格侧能力族固定 `dynamic`，`config.json` **没有** `tool_packs`。
> 要某插件工具每轮都在，写进 `tool_names`；只要缩小检索池，用 `enabled_tools`
> （如 `["*", "!别的插件"]` 或只列该插件名）。能力代理节点仍可用 `tool_packs`
> 挂 `capability_domain` 整族。群画像标签不预装工具。本轮对口工具走种子名单，不进快照。

> ⚠️ **工具能被召回的前提是完整检索面**。入库 / 精排文本 = **`ToolBase.retrieval_text`**
> = `name` + docstring（`description`）+ 可选 `covers` + 可选 `aliases`。
> docstring 若被写在函数体首条语句之后（如 `logger.info(...)` 之后）就只是普通字符串，
> `__doc__` 为 `None` → **注册成功但永远召不回**且零运行时症状。`@ai_tools` 对空 docstring
> **warning**、插件缺 `covers` 时 **debug** 审计。详见 [§12.22e](./12-developer-pitfalls.md)
> 与 [gscore-ai-core-api §2.2.1](../../gscore-ai-core-api/references/02-ai-tools-decorator.md)。

```python
def get_main_agent_tools() -> ToolList:
    """通道核 MAIN_AGENT_CORE_TOOLS（群/私同一份）。"""
async def search_tools(query, limit=4, category="all", non_category="", rerank=True, exclude_names=None) -> ToolList: ...
def get_all_tools() -> Dict[str, ToolBase]: ...          # 平铺所有工具
def get_registered_tools() -> Dict[str, Dict[str, ToolBase]]: ...  # 按分类
```

## 7.3b L0 实体路由：确定性定插件，嵌入只做插件内细选（2026-07-15）

**嵌入做「实体 → 插件」的路由是方向性错误**：「玄翎秧秧属于鸣潮」是**世界知识，不是文本
相似度**，嵌入学不会——除非把 60 个角色名全写进 docstring（不可扩展）。实测（`eval/tool_selection`
基线，350 例）跨插件路由准确率只有 **49.7%**，跟掷硬币差不多："tartaglia面板"（原神达达利亚）
能召回一池子异环工具。每多一个游戏插件，「面板/角色/练度」的近义工具簇就多一层碰撞。

`search_tools_with_entity_routing`（`rag/tools.py`）把这一步变成**确定性查表**：
先查 `ai_core/entity_index.py` 的实体身份索引拿到插件归属，再把该插件的工具提到种子队列
前面，让嵌入只负责"插件内选哪个工具"（scope 从 1000+ 缩到几十，这是它擅长的）。

**效果**：Pool Recall 74.9% → **99.7%**，Top-Seed 49.7% → **99.7%**。

**保守不变量**（路由是加分项，不接管召回）：

- **无实体命中 / 命中归属歧义 → 行为与普通 `search_tools` 完全一致**（有测试逐字节锁死，
  这是它敢上生产的前提）；
- 只按**当前消息**做工具路由，不把历史原话拼进检索 query——否则"上轮问长离、这轮设提醒"会被
  上轮实体劫持（跨轮延续由 L3 会话驻留负责）；
- 最近对白里的别名仍要写成 user 侧硬事实（`format_alias_bindings`）。当前句没有实体、
  最近对白只有一个插件时，丢掉碰撞进来的其它插件工具，并用该插件深召回补位；
- 至少留 1 个种子名额给通用最佳匹配；
- 命中插件的工具被语义阈值砍光时才撤阈值重捞（插件归属已确定性确认，不必再让一个
  按模型标定的阈值否决它）。

> ⚠️ **实体索引的护栏不是防御性编程，是必需品**：真实注册表里有 `日` `月` `春` `夏` 这类
> **单字别名**和 `xx` `dj` `ly` 这类 ASCII 缩写，不设防会让几乎每条中文消息都误路由。
> 详见 `entity_index.py` 模块 docstring 与 `tests/test_entity_index.py`。
>
> 另一个坑：ASCII 词边界**不能用 `\b`**——Python 正则的 `\w` 把 CJK 也算单词字符，于是
> `\btartaglia\b` 在 `"tartaglia面板"` 里**匹配不上**，所有"英文别名+中文"的提问会静默漏掉
> 路由。必须用显式 ASCII 字符类断言。这个 bug 单测差点放过去，是评测抓到的。

## 7.4 主 / 子 Agent 工具集差异

- **主 Agent**：通道核 + 语境 + 查询池（`search_tools(exclude_names=核内名)` 检索未暴露工具，含未进核的 self/buildin）。**不调 `default` 专属文件工具作为核**。
- **子 Agent**（`create_subagent`）：`search_tools(non_category="self")`，加载 `buildin`/`common`/
  `default`。**不调 `self`**。有 `max_iterations=3` 硬限制（防"思考→执行→报错→思考"死循环）。

> **2026-11 永冻核心 + `call_tool` 更新**：主会话（`Chat` / `Agent`，`_frozen_core_eligible()` 唯一判定）固定挂载 13 个核心工具（含 `find_tools`、`call_tool`、`run_code`、`read_life_journal`、`schedule_task`、`dispute_directive` 等），并在首轮拍快照后全程线缆级冻结 `tools[]`（不跨轮追加工具、不发虚假 `tools_change`），彻底消除 `tools[]` 变动造成的 KV 前缀缓存击穿。长尾工具由 `find_tools` 在回执里返回紧凑 JSON 参数契约，再经 `call_tool(tool_name, arguments_json)` 统一校验权限/主人格边界/自主行动白名单/参数并透传多模态 `ToolReturn` 执行；控制台日志 API 展示层自动标注为 `call_tool(原函数)`。`Autonomy` 同样挂载 `call_tool`（受 `AUTONOMY_TOOL_ALLOWLIST` 严格约束），旧 `RetrievableToolset` 与 `add_once_task` / `add_interval_task` 已彻底移除。

## 7.5 渐进式工具暴露：`find_tools` + `call_tool`

**要解决的问题**：每轮按本轮用户消息静态检索装配工具，**跨轮澄清会漏召回**——
"帮我查天气"→AI 反问"哪个城市"→用户"广州"，这轮只拿"广州"去检索，召不回天气工具。

**统一执行后端（`call_tool`）**：

`find_tools` 在回执里附带每个命中工具的紧凑参数契约（`format_compact_tool_schema`），不修改 `tools[]` schema；模型下一步通过 `call_tool(tool_name, arguments_json)`（支持对象或 JSON 字符串）直接分派执行。`call_tool` 统一校验工具边界（`is_call_tool_allowed`，与 `run_code` 共用；自主行动会话同时受 `AUTONOMY_TOOL_ALLOWLIST` 守卫）、权限 `check_func`、熔断状态与 Pydantic 参数校验，并透传多模态 `ToolReturn`。

一次永冻主会话 run 的时间线：

```
step1  tools[] = 13 项永冻核心（含 find_tools / call_tool）
       ToolCall: find_tools(need="查询某城市实时天气")
       回执: 列出 get_weather 及紧凑参数契约 (city: str)
step2  tools[] 完全不变（KV 前缀缓存零击穿）
       ToolCall: call_tool(tool_name="get_weather", arguments_json={"city": "广州"})
```

两个核心组成部分：

1. **`ToolContext.dynamic_tool_names: Set[str]`**（`models.py`）——单轮共享集合（`ToolContext`
   每轮新建，作用域天然是"单次 run"，轮末自然丢弃）。
2. **`find_tools` + `call_tool` meta-tools**（`buildin_tools/dynamic_tool_discovery.py`、`buildin_tools/call_tool.py`，`category="meta"`）——
   模型发现缺工具时先调 `find_tools`，再由 `call_tool` 校验并执行。**不声明 `capability_domain`**。
   **分档一次返回（专用能力 > 专用工具 > 通用能力 > 通用工具）**：
   0. **始终检索**，禁止因「列表已有专用工具」提前 return。已暴露且 covers/retrieval
      真正命中的专用工具并入分档回执（提醒直调），短 cover（不足 3 字）不算命中。
      **禁止**同域立刻 return（`n in hay or hay in n` 已删）；中文另用 ≥4 字窗口。
      `need` 等于已注册工具名或插件名时，从注册表直接挂上，并跳过词面过滤。
      工具名前缀只在全部命中属于同一插件、且 `need` 以该插件名开头时挂上。
      含空白的句子不按标识符挂。短前缀打到多个插件时不挂。
      向量检索报未启用时，已经按名字挂上的工具仍进入分档。
   1. 向量召族 + 节点匹配，代码分层后一组回执。exclusive 工具折叠成所属专用能力，不回灌主人格。
      折叠所属节点同样过对口检查。
   2. 通用节点（research / memory_curator / scheduler）不得压过插件专用工具。
   3. **专用节点入档前必须对口**（`need_matches_node_text`：when_to_use / covers / ≥4 字窗口）。
      短关键词或语义邻居不算命中。对口专用才丢掉通用档；不对口保留通用调研/网页搜索。
      缺口文案禁止教模型「做不到」。系统提示只陈述分档，不写「优先 subagent」。

**装配门控**（`gs_agent.py`）：

```python
# 主会话：`_frozen_core_eligible()` 判定后始终冻结 13 项核心工具（含 find_tools + call_tool）；
# Autonomy：通过 AUTONOMY_TOOL_ALLOWLIST 同样挂载 find_tools + call_tool。
# 冻结与否由 `_frozen_core_active()` 统一判定，无独立开关。
```

`meta` 已加入 `NON_SEARCHABLE_TOOL_CATEGORIES`，`find_tools` 与 `call_tool` **永不被向量检索召回**，只由 gs_agent 显式装配。

> `find_tools` + `call_tool` 既解决跨轮澄清漏召回，又把 `tools[]` 线缆协议完全冻结。冻结是主会话唯一装配形态，无回退开关。

## 7.6 条件隐藏：`visible_when`（2026-06-19）

`@ai_tools` 的 `visible_when` 谓词被包成 pydantic-ai 的 `prepare` 函数挂到 `Tool(prepare=...)`。
`prepare` 每个 step 对每个工具求值，返回 `None` 即本步对模型隐藏（schema 都不下发）。判定
抛异常时**默认可见**。

通用谓词集中在 `buildin_tools/visibility.py`，管理员专属工具共用 `visible_to_admin`（例如 `install_skill`）：
- **后台与能力代理（无 ev）**：返回 `True` 不隐藏，由 `check_func` 执行期兜底。
- **交互式用户**：仅管理员（`ev.user_pm == 0`）可见。


| 机制 | 阶段 | 作用 |
|------|------|------|
| `check_func` | "已调用"后 | 拦截执行并回错误文案 |
| `visible_when` | "是否展示" | 决定模型能否看到该工具 |

二者纵深互补。

> `visible_to_admin` 只判 `user_pm == 0`。`command_exec/tools.py` 的
> `_cmd_visible_to_master` / `_has_pending_for_master` **刻意不共用**：它们还叠加了命令执行器
> `enable` 开关与 `operator_user_ids` 操作员白名单（后者无 ev 时偏隐藏），语义不同不要合并。
>
> **高危执行工具**（如 `run_command`、`run_skill_script` 及插件注册的高危工具）不走 `visible_to_admin`。
> 它们用 `tool_risk.visible_to_master_operator` + `check_high_risk_operator`：只认
> `core_config["masters"]`，**无 Event 也拒绝**（不认任务行上的 `user_pm`）。
> 主人格和子代理同一道门。详见 [§8.3](./08-heartbeat-scheduled-planning.md)。

**保底池条件隐藏（2026-06-20）**：`visible_when` 已从附加池下沉到**保底池**里的窄场景常驻
`@ai_tools` 默认 `timeout=60`；`web_search_tool` / `web_fetch_tool` 显式 `100` 以覆盖多源 failover；
长等待工具用更大值或 `None`（见 `.agents/skills/gscore-ai-core-api` §2）。

工具——`buildin_tools/visibility.py` 给 `read_image`（`context_has_image`）与 `web_fetch_tool`
（`context_has_url`）各挂一个谓词：工具仍属 `buildin` 保底、需要时立即出现，但图片/URL 无关
轮不下发其 schema，把保底实下发从 14 压到 ~12。两谓词都**连 `ctx.messages` 一起扫**（不只看
`ev` 文本）——`web_fetch` 的 URL 常来自 `web_search_tool` 的**工具结果**，只看 `ev` 会在
"search→fetch"时误隐藏（且 `visible_when` 同样作用于 `find_tools` 动态暴露，隐藏后现拉也救不回）。
谓词一律**偏可见**。`read_image`（`context_has_image`）与 `read_video`（`context_has_video`）同时扫描顶层字段、上下文文本及合并转发 `ev.node_media_ids`；`read_video` 还要求模型声明 video，且 `find_tools` 召回后同一轮不再藏。`message_has_media_handles` 同样纳入 `ev.node_media_ids` 与 `ev.video_id_list`，防止群聊软唤醒转发媒体时误跳过工具检索。详见 [`docs/AI_CORE_TOOL_RETRIEVAL_UPGRADE_20260619.md`](../../../AI_CORE_TOOL_RETRIEVAL_UPGRADE_20260619.md) §11。

> ⚠️ **约束**：`prepare` 每 step 对每个工具求值，`visible_when` 谓词**必须廉价、内存判定**，
> 切忌每步查库/发网络。贵的前置条件走 L2 状态驱动（加载时判一次）。

**群聊发现/委派/回想（2026-08-28）**：点名无法用正则穷尽，`find_tools` /
`create_subagent` / `capability_map` / `search_cognition` **不再按点名硬拒**，是否调用交给
模型（prompt 仍写「别人互聊就别调」）。调度新建/变更仍用 `sched_create_ok` /
`sched_mutate_ok`（管理形藏新建，不要求 history 有 ToolCall）。装配层
C-3 `@别人` 仍零工具。
点名轮**不得**因误判闲聊跳过向量检索（瘦核已不含 `web_search_tool`）。

## 7.7 两段式 domain 检索（`search_tools_by_domain`）

```python
search_tools_by_domain(query, domain_limit=3, per_domain_limit=6, recall=12)
```

先语义召回（含 Reranker 精排）得到种子，再**聚合到 `capability_domain`**，取语义最靠前的至多
`domain_limit` 个能力族**整族**纳入（未声明 domain 的种子按"单工具族"各占一名额）。以**能力族**
为最小装配单位，保证"能建就能改/删"、避免半个族被截断；用 domain 数量（非工具总数）控规模。
`find_tools` 用它作检索后端。

> `search_tools(rerank=True)` 先粗召回 `_RERANK_RECALL_LIMIT=20` 个，过滤后用交叉编码 Reranker
> 按 **`retrieval_text`（name+doc+covers+aliases）** 精排再裁到 `limit`。Reranker 未启用/异常时
> 降级回"按向量分数取前 limit"。主装配路径已降 limit（8→4、`MAX_EXTRA_TOOLS` 16→8）。

## 7.7b 能力节点语义路由 + roster 覆盖面（2026-08）

关键词 `match_keywords` 是快路径，**必有洞**（XAU / 伦敦金 / 纳指…）。
`agent_node/semantic_routing.py` 在注册表上叠加内存向量：节点检索文本 =
`node_id + display_name + when_to_use + keywords + 所辖工具 covers`。
`planning` 启动末 `sync_agent_nodes()`；运行期懒加载补齐。嵌入不可用时回退关键词。

`format_capability_roster()` 每行追加「数据覆盖：…」（由 `aggregate_node_covers` 聚合），
与真实工具能力同源，避免人维护关键词导致的自述失真。

## 7.8 触发器桥接工具（`by_trigger`）

插件 `@sv.on_command(..., to_ai="...")` 声明非空 `to_ai`（作为 AI 工具 docstring）→ 插件加载时
`_register_trigger_as_ai_tool()` 把触发器包成 AI 工具，注册到 `_TOOL_REGISTRY["by_trigger"]`，
向量检索按需加载。装饰器同时支持透传 `covers`、`aliases`、`timeout`、`background`、`background_grace`（仅 `to_ai` 非空时生效；`background=True` 自动置 `code_callable=False`，未填 `to_ai` 却传入非默认 `timeout`/`background=True` 时打 warning 忽略）。

AI 调用时：

1. **权限检查（召回 + 执行双层，实时热更）**：召回（`search_tools` / `find_tools` / 首轮种子）按 `ToolBase.effective_pm()` 动态读取 `min(sv.pm, plugin.pm)` 前置过滤高权限命令；群聊合批经 `effective_caller_pm(ev, events_by_seq)` 取批内最小 `user_pm` 作召回上界，执行期仍由 `call_tool(..., source_seq=...)` 校验 `plugins.enabled` / `sv.enabled` / `user_pm <= sv.pm`。
2. **多前缀触发器（`command` / `prefix` / `fullmatch` 元组）**：自动在末尾暴露 `command: Literal[(*keywords, "")] = ""`（保留单关键词位置参数不变）。AI 可显式传 `command` 或留空按 `text` 前缀推断（ASCII 前缀带字母数字边界与大小写容错）；非法非空 `command` 直接拦截报错，不静默回退首项。
3. `MockBot` 代理 `bot.send`：图片→`RM.register()` 返回资源 ID；纯文本→收集为工具返回值；
   `receive_resp` 返回 `None`（AI 不支持交互式等待）。
4. 触发器内可 `ai_return()` 向 AI 返回纯文本中间结果。
5. AI 据工具返回（文本摘要 + 资源 ID）决定是否 `send_message_by_ai(image_id=...)` 把图发给用户。

> **工具 BM25 分词与权限隔离**：`rag/tool_lexical.py` 的 `tokenize()` 由 7 个 Qdrant `sparse_bm25_cjk_v1` 稀疏集合共享，**不可静默修改**；工具内存 BM25 独立使用 `tokenize_tools()`（≥2 字中文词段仅用 bigram 降噪）。`ensure_index(get_all_tools())` 恒基于全集建索引，权限与作用域过滤走 `lexical_scores(query, allowed)` 白名单。
>
> **内置 `@ai_tools` 权限规范**：不新增装饰器参数；复用 `check_func=check_pm` / `check_high_risk_operator` 或 `visible_when=visible_to_admin` / `visible_to_master_operator` 即可自动归入 `pm=0` 并在召回阶段对普通用户隐藏。

> 详细 API（给插件作者）见 `gscore-ai-core-api` 的触发器桥接章。本章只描述框架侧机制。

## 7.9 MCP 工具集成（`ai_core/mcp/`）

RAG 的 `sync_tools` 在 MCP 注册之前跑完。启动时 `register_all_mcp_tools` 读
`enabled=true` 且已保存工具清单的配置，不调用 `list_tools`、不连接服务器，注册到
`_TOOL_REGISTRY["mcp"]` 之后，用 `get_all_tools()` 的完整结果再同步一次向量库。
控制台单独注册先摘掉该服务器的旧工具，再连接并 `list_tools`，最后在 `finally` 里同步一次。
禁用、删除、注销走 `unregister_mcp_server`，摘掉后再同步一次。重新加载先清空 `mcp` 分类，
再调用 `register_all_mcp_tools`；启用列表为空也同步，否则卸掉的 MCP 点会留到下次启动。
工具名是 `mcp_{server}_{tool}`，插件名是 `mcp_{server}`。`find_tools` 的 `need` 等于工具名
或该插件名时，向量库没有这个点也从注册表挂上。只把 MCP 工具传给 `sync_tools` 会删掉其它工具的向量。

- **MCP 工具权限热更**：`_register_mcp_tool` 的 `ToolBase.pm_resolver` 与 `_build_mcp_check_func` 共用同一实时解析器，运行时调整 `tool_permissions` 在召回与执行两端即时对称生效。
- **MCP 工具 ID 格式**：`{mcp_id} - {tool_name}`（如 `minimax - web_search`），用
  `parse_mcp_tool_id` / `format_mcp_tool_id` 解析组装。
- **通用调用**：`mcp_tool_caller.call_mcp_tool(mcp_tool_id, arguments)` 不需注册为 AI 工具即可
  调；Web Search / Image Understand 走它。
- **热重载**：`POST /api/ai/mcp/reload` 清掉已注册 MCP 工具、重读配置、按已保存清单重注册并同步向量库。不连接服务器。
- **MCP Server**（`mcp/server.py`）：反向把 **`_TOOL_REGISTRY` 启动快照**对外暴露；默认挂载
  主服务 **`/api/mcp`**（Streamable HTTP，与 8765 同端口），或 stdio。鉴权：
  静态 key 与/或插件钩子（**框架不 import 任何插件**；二者均空时为开发用开放模式）。
  插件在 import 时注册：`register_mcp_token_verifier` / `register_mcp_event_enricher` /
  `register_mcp_export_filter`。签名与示例见
  [gscore-ai-core-api §11.1.7](../../gscore-ai-core-api/references/11-mcp-image-search-and-meme.md#117-mcp-server-插件扩展点)。

## 7.10 运行时 Skill 系统与统一安装链路（`ai_core/skills/`，2026-07）

Markdown Skill（`SKILL.md`，agentskills.io 约定）与 `@ai_tools` 工具是两套体系（见
`skills/__init__.py` 模块 docstring）。`loader.py` 负责解析 `SKILL.md` 与生成紧凑中文索引
`format_skills_index`，`resource.py` 持全局 `skills` 字典，`buildin_tools/skill_tools.py` 提供
全中文工具（`load_skill` 常驻核，`list_skills` / `read_skill_resource` / `run_skill_script` 按需调用）；
`operations.py` 是全部管理操作（增删改 + `_rebuild_skills` 热重载）的唯一入口。

**统一安装函数 `operations.install_skill(source_url, skill_name, update)`**——git 克隆 / 下载
压缩包 / 写单文件的三条旧路径已收敛于此，返回 `SkillInstallResult`（TypedDict）：

1. **来源自适应**：`.git`/`git@` 走浅克隆；其余 URL 先 HTTP 下载按**内容魔数**识别
   zip / tar.gz / 单个 SKILL.md（frontmatter 文本）；拿到 HTML 网页再回退试 git clone
   （覆盖 `github.com/x/y` 主页型地址），并识破 dumb-http「克隆出空仓库却 exit 0」的假成功。
2. **先落临时目录再进 data**：找出全部含 `SKILL.md` 的技能根（支持嵌套、一包多技能），
   找不到 `SKILL.md` 直接拒装——这是防「Agent 照第三方 setup 文档把技能装到
   `~/.workbuddy` 等错误路径」的关键闸门。
3. **目录名 = frontmatter `name`**：自研 `loader.py` 以 frontmatter `name` 为 skills 字典键，
   安装目录名必须跟随它，否则 `delete_skill` 的 `SKILLS_PATH/<name>` 定位会失效。
   无 name 时依次退到入参 / 目录名 / URL 推导（含 `?slug=`），技能名一律过路径穿越校验。
4. **安装/更新一体**：同名已存在默认报错，`update=True` 先整体解析命名与冲突再整批拷贝
   （不留半成品），拷贝剔除 `.git`，结束调 `_rebuild_skills()` 即时生效并校验确实被加载。

**两个消费方**：webconsole `POST /api/ai/skills/clone`（`asyncio.to_thread` 包装，见
`webconsole/docs/15-ai-skills.md` §15.4）；AI 工具 `buildin_tools/skill_installer.py::install_skill`
（`category="common"` 向量检索按需召回，`check_pm` + `visible_to_admin` 双层限主人）。

> ⚠️ `_rebuild_skills` 必须**就地** `skills.clear()+update()` ——`skills` dict 被 webconsole 与
> `skill_tools` 按引用共享，重新绑定新 dict 会让旧引用者读到过期数据。


## 7.11 AgentNode 统一与工具能力族（2026-07-07）

Persona 与能力代理画像统一为 **AgentNode**（`ai_core/agent_node/`）：统一注册表
（`register_agent_node` / `get_node` / `resolve_node`）+ persona 目录只读投影
（mtime 自动刷新）。工具装配抹平为**能力族（tool packs）**（`agent_node/tool_packs.py`）：

- `dynamic`：五层自动装配（本章 7.x 描述的整套）。人格投影恒挂此族（不进 `config.json`）；
  能力节点声明后 `runner` 传 `create_agent(dynamic_tools=True)`，gs_agent 装配并与显式工具合并；
- `task_basics`：原 `runner._ALWAYS_TOOLS`（artifact/state/record/search/web 族）；
- 任意 `capability_domain` 名可整族挂载；插件可 `register_tool_pack` 注册静态族。

`gs_agent.dynamic_tools`（None=旧门 / True=装配并合并 / False=永不）；persona 节点
`tool_names`（config.json 新键）在装配分支被并入保底池。预算不在节点上——统一读
`ai_config` 的 `task_max_iterations` / `task_max_tokens`。task-mode 系统提示词 =
节点身份核 + 交付边界叠加（`compose_task_prompt`，节点可 `boundary_override`），
再附上委派人的人格 ID。需要替这个人做选择或答题时，用
`get_self_persona_info(info_type="card")` 读 persona.md。不抄主会话的框架约束。

另：`@ai_tools(approval="user"|"master")` 是统一审批中心的**工具策略门**——声明后
每次调用强制过 `approval.tool_call_gate`（完全访问豁免仅 user 级 / 一次性放行
grant / 自动提交审批），不依赖 LLM 自觉。详见
[`docs/AGENT_NODE_UNIFICATION_20260707.md`](../../../../docs/AGENT_NODE_UNIFICATION_20260707.md)。

**MCP 能力节点（2026-11）**：启用且 `register_as_ai_tools` 的 MCP 服务在启动时自动
注册 `source="mcp"` 的 AgentNode（`node_id = mcp_{config_id}`，仅内置核心节点常驻主人格花名册，MCP/插件/用户节点均不直接逐行进 `system_prompt`）。`mcp/node_profile.py` 生成基线节点；用户在控制台改的名字/描述/关键词
以**覆盖层**（`MCPNodeOverlay`，`capability_agents/persistence.py`）落盘并与基线合并；
generated_profile 由 `mcp/profile_generator.py` 用 `task_level="high"` 异步补全并直接生效。
`find_tools` 对同一 MCP server 直调工具最多暴露 2 个，命中时对应节点必入专用档
（`_apply_mcp_tool_quota`），引导走 `create_subagent` 委派。市场安装与 logo 代理见
`webconsole/mcp_market_api.py` 与 `webconsole/docs/26-mcp-config.md`。

## 7.12 主 Agent 输出链路：统一输出闸门 `pre_send_gate`（2026-08）

> 端到端时序与决策表见 [`docs/AI_AGENT_LIFECYCLE_SEQUENCE.md`](../../../../docs/AI_AGENT_LIFECYCLE_SEQUENCE.md) §10.4–§10.6。
> 不变量与词库纪律见 [§12.22](./12-developer-pitfalls.md)。

**分层（合规 vs 呈现）**：

| 层 | 模块 | 职责 |
|----|------|------|
| **策略检测** | `angle_bracket_guard` / `control/outbound_detectors` | 独立可测；不直接发消息 |
| **编排** | `output_gate.pre_send_gate` | **唯一**「能不能发 / 打回 / 熔断」入口 |
| **环内接线** | `gs_agent` | TextPart 调 gate；`ModelRequest` 注入 feedback；run 末 `_resolve_output_gate_after_run` |
| **呈现** | `send_chat_result` | report / meme / 长文出图 / 拆条 / 漏网 sanitize；**不做**策略打回 |

**策略顺序（短路）**：

1. **`angle_bracket`**（`angle_bracket_guard`）：非法尖括号标签（如 `<bubble/>`、**`<br>`**）→
   `REWRITE`；同 turn 累计 3 次 → `FUSE`（本轮静默 + scrub 脏 history / nudge）。
   - 协议标签（检测前剥掉，不触发闸）：`<SILENCE>` / `<meme:…>`。
   - **`<br>` / `<report>` 不是协议**——打回重写；多项数据出图用
     `create_subagent(render_agent)`（呈现层仍兼容剥离遗留 report body 并出图）。
   - 同一次 `ModelResponse` 内多 `TextPart`：`begin_response_batch` + `count_attempt=False` →
     **只计 1 次 attempt**；多段 feedback 用 `merge_rewrite_feedbacks` 合并后注入下一轮请求。
   - 检测启发式：形如 `</?Name…>`；`List<str>` 等 PascalCase 泛型 / 含 `@` 邮箱跳过，降假阳性。
2. **`ooc`**（`outbound_detectors.inspect_outbound_ooc` + `policy_ring.evaluate_ooc_gate`）：
   - 主路径：`machine_dump` → `REWRITE`+`defer_ooc`（与 never-release 同路：run 末让当前
     人格自己重说一句，**无罐头兜底**）；**`delivery_narration`
     → `FUSE`**（交付已完成，重说无意义，直接静默）；资金红线持续 `REWRITE`。
   - **软出戏**（`model_identity` / `ai_selfref` 等）：主/工具同一套——命中不强制剥模型名、
     不二次发送放行。注入 `（系统校验：…可能出戏）` 让模型自判；提醒送达后只放行**主路径
     下一句正文**。无下一轮请求时 run 末 `_ooc_rewrite_and_send` 按自判结果发送（可保持原文）。
   - 工具路径（`pre_send_gate(channel="tool")`）：软出戏持续打回，要求改用正文；资金 / 机器腔
     **never-release** 持续打回。
   - OOC 类目：`model_identity` / `ai_selfref` / `system_term` / `fund_claim` /
     `machine_dump` / **`delivery_narration`** / **`capability_absence`**（工具/接口+没挂没装，
     或另一个机器人+管/干，never-release）/ **`stale_present`**（同句把过期年月日说成今天/现在的读数）。

**发送之后可以继续说**：`send_message_by_ai` 带台词交付、以及发图之后，模型可以自己接着说，
包括追问和较长收尾。话术闸不再因交付终局、引导追问或发图过长把台词改成沉默。
编排词、交付状态汇报、长结构报告体、完成态和在途多说仍然拦截。拦住后先让模型重说一次，重说仍不合格才沉默。已经说过一句等待的在途句，以及纠正轮里再次被拦的话，不再重说。`text=` 与 TextPart 共用 `should_block`。
配图发送不再把多段说明判成 `report_speech`。`send_message_by_ai` 话术不合格时整次不发，把原因退回给模型改写。不是第二条说话人。

**一轮只说一句与后台派发后置接话（2026-11-30）**：带**函数** ToolCall 的回复里，文字一律不由主循环发送，
记 unsent，从 `new_messages` 尾部剥掉；工具结果回来后，无 ToolCall 的回复才开口（hosted 搜索不当函数工具）。
- **三层解耦**：`create_subagent`、`@ai_tools(background=True)` 与即时 `register_kanban_task` 的 `ToolReturnPart` 只写永久为真的静态事实（避免污染持久 `history` 或被 FileOS 长卡折叠吞掉规则），并调用 `note_async_dispatch_user` 记录触发用户 ID；
- **并发屏障与多人合批隔离**：`send_message_by_ai` 与主通道发送按用户维度登记 `sent_user_ids`。等整批并发工具全部执行完、FileOS 折叠完成后，由 `ToolCircuitBreaker.inject_post_return_nudges` 比较 `async_dispatch_uids - sent_user_ids`：若发起人尚未收到本轮回复且非框架回灌轮，向当轮 `UserPromptPart` 注入 `ASYNC_DISPATCH_ACK_NUDGE`（提示角色简短应一声），否则注入 `ASYNC_DISPATCH_SILENCE_NUDGE`（提示 `<SILENCE>`），落盘前由 `_relean_user_turn` 自动剥除；
- **出图在途标记**：`create_subagent` 目标为 `render_agent` 时置位 `delegated_render + pending_async_delivery`（派发前拒派且无在途时回滚）；内部轻量节点（`memory_curator` / `scheduler_assistant`）同步直跑，其余节点走看板后台。
**委派并列（2026-09-25）**：同一次模型回复里的多个 `create_subagent` 由运行时一起开工。
框架不会把一条任务自动拆成多次调用；模型没在这一次里并列发出的，deferred 回执之后
同 run 再补会被挡住，等回灌再决定自己答还是 `render_agent`。
HTTP SSE 的 `: ping` 不是可见台词。只有图、模型没写字时直接出 attachment，不补固定台词。

**状态**：仅 `ToolContext.extra["output_gate"]` → 类型化 `GateBag`（会话重启即丢，无旧键）。

**run 收尾**（`gs_agent._resolve_output_gate_after_run`）：`plan_angle_after_run` 规划熔断 scrub /
`replace_map` 安全替换 history（禁止多脏→同一条干净）/ 补轻量重写；补写失败亦 `set_fused`。
**尖括号熔断不阻断**本轮已 defer 的 OOC 自判发送（二者正交）。OOC / 尖括号共用
`_lightweight_text_rewrite`（无工具单轮 Agent）。

**假完成闸**仍在 TextPart 路径、gate **之后**（结构判据：零工具却声称办完），不并入 `pre_send_gate`。

后续新增「打回/熔断」类策略：只在 `output_gate` 挂 `_eval_*`，**不要**在 `gs_agent` 再平行写第二套顺序。

> 原"工具前摇台词"机制（`_FRAMEWORK_PRE_TOOL_EXPRESSIONS` + persona `pre_tool_expressions`）
> 已整体移除：耗时工具前的告知由 prompt 条款驱动 Agent 自行组织语言，框架不再替 AI 说
> 固定话（历史上两次硬编码人格台词事故的根治，见 §12.22）。

## 7.13 `send_chat_result` 的文本归一化链（`ai_core/delivery.py`，`utils.py` 保留契约重导出）

**呈现层**：在主路径 / `send_message_by_ai` 已过 `pre_send_gate`（或 proactive 无反馈通道）之后调用。
**所有**下发给用户的 AI 文本都经此函数。按序大致为：

`_strip_tool_call_artifacts` → `_strip_special_control_tokens` →
**`_resolve_and_deliver_leaked_handles`** → **制品两通道兜底**（结构化块 /
遗留 report body 出图；主路径应已工具出图）→
**`angle_bracket_guard` 漏网 sanitize**（非法 `<>` 删除；`<br>`→换行）→
`_normalize_html_linebreaks` → meme 解析 → `_strip_persona_markdown` →
（`ooc_check=True` 时）OOC 末端替换 → **长 markdown 整篇出图** → 空行拆条下发。

> 📨 **`send_message_by_ai` 的文本也必须走这条链 + 单轮硬限流**（2026-07-15，对应 session
> ...914411529 早柚"狂飙 + 刷 markdown"）。此工具原来是**裸 `bot.send(MessageSegment.text)`**，
> 绕过整条归一化——弱模型把它当**回复通道**一轮连发 3-4 条，`**加粗**` / 研报排版 / emoji 原样
> 刷进群，且刚加的"长 markdown 出图"对它一次不生效。双修：① 文本改走 `send_chat_result(...,
> ooc_check=False)`（入口已 `pre_send_gate(channel="tool")`，此处只做呈现），媒体
> 仍 `bot.send`；② 加 `PER_TURN_SEND_MESSAGE_LIMIT`（=2）单轮节流（与 `scheduler.py`
> `schedule_task` 同构，key=`(session_id, turn_id)`，`gs_agent` finally `clear_turn_send_throttle`），
> 超限直接拒发并提示"改用正文输出"。回归锁 `tests/test_send_message_by_ai_guard.py`。

> 🧹 **内部资源句柄不许泄漏给用户——且要"补发"而非"留断链"**（`_resolve_and_deliver_leaked_handles`，
> 2026-07-15）。`create_subagent` / kanban 回执带 `res_deb5b2e0d2a4` 这类句柄，供主人格
> `send_message_by_ai(image_ids=res_xxx)` 发图 / `file_ids=res_xxx` 发文件（≤10MB）。弱模型有时**不发内容、反而把句柄本身写进
> 正文**（"详细的放那里面了 res_xxx 自己看吧"）。**光删 ID 反而更怪**——剩下"放那里面了…自己看"
> 指向空气；图片句柄更糟：模型压根没发图，删了 ID 用户啥也没有。故：**当正文除句柄外只剩一句短
> 指路（<120 字，说明模型没真正交付内容）时，把句柄所指资源补发出去**——图片 artifact（`res_` 落盘
> image/* 或 `img_` RM）直接发图、短句成图注；纯文本 artifact（`res_` inline）把内容并进正文走后续
> 管线（够长自动出图）。正文本身已够长（模型已讲清楚）或资源拿不到 → 退回纯抹除（`_strip_resource_handles`）。
> **铁律**：无论能否补发，返回文本**绝不残留句柄**；补发全程 try/except，绝不因失败阻断发送。
> ⚠️ 这是**兜底网**；根因（`create_subagent` 双份播报 + 回执诱导偷懒）已在 §8 从源头修（回执改成
> "请你转述给用户"、executor 对交互式派发静默），修好后本网极少触发。

> 🖼️ **长 markdown 整篇出图**（2026-07-15 新增，配置 `render_long_markdown_as_image`，默认关）。
> 空行拆条本是人格"连发 2-3 条短消息"的能力，但 agent 的长研报 / 报告（多标题 + 表格 +
> 分隔线）会被拆成**几十条刷屏**，且 IM 不渲染 markdown、满屏字面 `**` / `|` 极难看。
> `send_chat_result` 在拆条前先判定：命中"结构化长 markdown"且当前人格启用了 `render_agent`
> 时，把未剥 markdown 的 `md_source` 交给 `render_agent` 出一张信息卡；没启用、或没交出图片，
> 才用 `render_md_to_bytes`。兜底图样式在 `markdown_dark.css`：近黑底、奶油色标题、金色小节，
> 列表用横线分隔，不画左侧色条。两路都失败则**优雅降级**回拆条。判定**刻意保守**（`_should_render_markdown_image`）：
> 须够长（`_MARKDOWN_IMAGE_MIN_CHARS=400`）+ 拆分后 ≥3 段 + 含明确结构信号——**表格 / ≥2 个
> ATX 标题 / ≥2 个整行粗体小标题（`**一、xxx**`）/ 编号列表 ≥2 项 / 无序列表 ≥3 项 / 水平线且 ≥1 标题**。
> （agent 研报常用 `**粗体小标题** + 编号建议` 而非 markdown 表格 / `#` 标题，故一并纳入——否则像
> session ...644256 药明康德那条会被拆成 ~8 段。）**纯口语连发短句、单段短文、代码块**都不命中
> （代码块要可复制，保留文本行为）。OOC 兜底命中时（`clean_text` 已被替换成短兜底文本）也不出图。
> 总开关见 `ai_config.render_long_markdown_as_image`（最小字数 400 与最大宽度 760 已内置为常量）。回归锁同下。

> 🔴 **尖括号协议（2026-08）**。仅 `<SILENCE>` / `<meme:…>` 合法。
> - **`<br>`**：非法 → gate 打回；sanitize 漏网时落成 `\n`。
> - **`<report>`**：协议已废止 → gate 打回；主契约是 `create_subagent(render_agent)` 出图；
>   `send_chat_result` 仅兼容剥离遗留 body 并渲染资料图。
> - 连发短消息用**空行**，不要自造尖括号标签。
>
> 代码块 / 行内代码在 linebreak 归一化路径中**原样保留**（用户可能在问 HTML 本身）。
> 回归：`tests/test_angle_bracket_guard.py`、`tests/test_output_linebreaks_and_preference_gate.py`。

> 🖼️ **出图委派 `render_agent`（2026-08）**：多数据点出图**主路径**是
> `create_subagent(agent_profile="render_agent", task=事实包)`，不是主人格保底
> `render_html_to_image`。渲染工具属 `media` + `capability_domain="资料出图"`，由
> `render_agent` 白名单持有；交互主人格经 exclusive 剥离后不应直调。
> 工具侧：默认**自由 HTML**；原生 `<table>` → flex 网格；自动嵌图。
> **真图表**：`render_chart_spec(type, data=[{label,value},…] | series=[{name,data}])`
> → 内联 SVG（line/bar/hbar/pie）。多实体对比必须 `series` + 图例；有正负含义才 `signed`
> （升/降色只表达符号）。缺测点断线、不补 0；类目标签保留约 18 字。
> 嵌进 HTML 再 `render_html_to_image`（渲染引擎无 JS，echarts/canvas 不可用）。
> 主人格在工具返回后只注入软提示 `POST_TOOL_OUTPUT_CONTRACT`（长对照可出图，短答/换路均可），
> 不再锁死「唯一合法下一步 = render_agent」。
> 详见 [`docs/TAKUMI_HTML_GUIDE.md`](../../../../docs/TAKUMI_HTML_GUIDE.md)、
> `capability_agents/profiles.py` 中 `render_agent`。

> 新增任何"模型输出后处理"：**打回/熔断**挂 `output_gate`；**通道变换/sanitize** 挂 `send_chat_result`——
> **不要**在各调用方各写一份。proactive / 兜底总结 / 子 Agent 转述等所有路径都经呈现链下发。
