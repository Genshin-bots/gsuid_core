# 十二、已知坑与开发注意事项

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[十一、统计 / 控制台 / 数据库 / 帮助](./11-statistics-webconsole-database.md)

**这一章是别人替你踩过的坑。改框架前过一遍能省大量返工。** 每条都标注了"为什么会踩、踩了什么
后果、正确做法"。源码已修复历史缺陷，这里登记的是**改动时不能破坏的不变量**。

## 12.1 改动前必读的代码红线（`AGENTS.md`）

改任何 GsCore 代码前必读仓库根目录 [`AGENTS.md`](../../../../AGENTS.md)。绝对红线：

1. **禁止 `try/except` 兜底**吞类型/属性错误——从类型标注和逻辑上解决。
   - 唯一例外：解析 LLM 自由文本 / Qdrant payload / 加密报文等**不可信外部输入**处，为"绝不打断
     主链路"按需保留（`auth_crypto`、`extract_json`、记忆抽取、Heartbeat 决策、软触发沉默门等）。
2. **禁止 `cast()`** ——用 `Union` + `isinstance` 守卫或调整签名。
3. **禁止 `type: ignore`** 掩盖自身代码问题（仅第三方库类型标注错误且无法绕过时用）。
4. **禁止 `getattr/dict.get` 兜底语法** ——用 `TypedDict`/dataclass 明确类型 + `isinstance` 守卫 +
   `key in d` 显式取值。结构化数据用 `TypedDict`/`@dataclass`/`NamedTuple`。
5. **禁止 `Any`** ——运行时变量（参数 / 返回值 / 属性 / 跨语句局部量）必须有完整、可追踪的类型；
   第三方 stub 的 `Any` 在调用点收窄，不写进本仓库签名（见 `AGENTS.md` §1.8）。
6. **禁止人格锁定 / 能力锁定** ——框架不得写死某个角色的口癖/自称，也不得把游戏/股票等垂直词表写进分类器或路由（见 `AGENTS.md` §1.9）。
7. **完全类型提示** ——所有函数参数/返回值都有注解，且注解不是 `Any`。
8. **全异步** ——可能阻塞的都 `async def`；同步 CPU 用 `@to_thread`/专用线程池。
9. **当轮控制句只定义一次** ——仍插进当前 request user 侧、入史前剥掉的句子只写在
   `ai_core/control/lines.py`，调用处 import 同一对象（见 `AGENTS.md` §1.11、[§6.7.3](./06-ai-session-and-persona.md)）。

> 注释规范：`#` 注释**不超过两行、每行 ≤88 字**，精简直白，用最精确的注释给指导，而不是长篇
> 大论。详见 `AGENTS.md`。

## 12.2 单进程 / 进程内存状态（多实例隐患）

Core 是**单进程单事件循环**。以下状态都是**进程内存 / 单进程密钥**，多进程/多实例水平扩展时
**不共享**：

| 状态 | 模块 |
|------|------|
| 免唤醒续聊窗口 | `followup_window.py` |
| 偏好记忆工具轨迹 + 即时 flush 去抖 | `memory/ingestion/tool_trace.py` |
| 认证密钥库 | `webconsole/auth_crypto.py`（`auth_keystore`） |
| Bot 实例 / 发送队列 | `gss.active_bot` / `_Bot._send_queue` |
| AI Session 注册表 | `AISessionRegistry._ai_sessions` |
| 记忆观察队列 | `memory/observer.py` 的 `queue.Queue` |
| 各类 Semaphore / mtime 缓存 | 全局模块变量 |
| HTTP Agent 钥 / 限流槽 / 幂等 | `ai_core/http_agent/` |

> **当前单进程事件循环模型下符合预期**。若将来要水平扩展，这些都需要外部化（Redis/DB/共享
> 存储）。现在写新状态时，默认"只有一个进程"，但心里要清楚这是个约束。

## 12.3 事件循环 / Windows 平台坑

### 🔴 IngestionWorker 必须跑在主事件循环（不要再尝试独立线程）

曾把 `IngestionWorker` 改成独立线程的事件循环，动机"避免 LLM 调用阻塞主循环"是**误判**——
LLM 调用是 `await` 的纯网络 I/O，等待期间不占用事件循环。双循环架构与主循环共享三个**循环
亲和资源**：pydantic_ai 缓存的 `httpx.AsyncClient`、全局 SQLAlchemy 引擎、全局
`AsyncQdrantClient`。批次超时的跨循环取消会**击穿主循环 Proactor 内核**（WinError 995 →
InvalidStateError → 主循环崩溃 → **WS 全线断连**）。现已回归主循环 `asyncio.create_task`。
**任何"把耗时 AI 任务搬去独立线程跑事件循环"的想法都要先验证它不碰这三个共享资源。**

### 🔴 `pool.to_thread` 不要用来装饰协程函数

`gsuid_core/pool.py` 的 `to_thread` 遇到协程函数会 `asyncio.new_event_loop()`，在**线程池里
另起一个循环**跑它。凡是被装饰的函数体里有 `await`（尤其是 DB 访问），就踩上面那条红线。

实例：`_draw_status_uncached` 曾被 `@to_thread` 装饰，`core信息` 的取数因此跑在新循环上。

**不要以为「跨循环排队会失效」**——实测（CPython 3.12，非 debug 模式）排队与交接是能正常
完成的：`call_soon` 的线程检查被包在 `if self._debug:` 里，`set_result` 只是往对方循环的
`_ready` 里塞 handle。真正出事的是另外两条：

1. **读信号量会被永久绑死在临时循环上。** `asyncio.Semaphore`（`_LoopBoundMixin`）在**首次
   竞争**时才调 `_get_loop()`，无竞争时只做 `self._value -= 1` 所以看不出来。一旦第一次竞争
   落在临时循环上，循环随即被 `close()`，主循环之后**每一次竞争读**都抛
   `RuntimeError: ... is bound to a different event loop`，且不会自愈。
2. **超时路径会跨线程取消别人的写。** 写闸门排队超过 `GATE_WAIT_S` 会调 `_steal_if_overdue()`
   去 `task.cancel()` 当前占锁的任务——从临时循环发起时，这是跨线程取消主循环那个**正常**的写。

判据与写法：

- 纯同步函数（无 `await`）→ `@to_thread` 正确。
- 协程函数 → **直接 `async def`**；只把其中**不碰 DB / 不碰共享客户端的纯 CPU 段**用标准库
  `asyncio.to_thread` 卸载（它不会新建循环）。
- 判据不是"看起来慢"，而是"里面有没有 `await`"。
- 混合函数按**取数 / 渲染**拆两半：协程那半留在主循环只负责 await 数据，同步那半进
  `_compose_status_card`。`core信息` 现在就是这么分的（`_fetch_hw` / `_fetch_plugins_status` /
  `draw_data_analysis1` 的入参由主循环备好，PIL 全在 `_compose_status_card` 里画）。
- 注意别把**插件公开 API** 顺手改成同步：`image_tools.draw_pic_with_ring` 是插件文档里写着
  `await draw_pic_with_ring(...)` 的协程函数，动它属于破坏性变更。`draw_title` 因此留在主循环。

回归锁：`tests/test_status_render_event_loop.py` 打桩渲染会碰到的取数入口，断言它们都发生在
调用方事件循环上（修复前 7/7 落在 `ThreadPoolExecutor-0_0`）。它不碰真实写闸门。

### Windows 事件循环：现在是 Proactor，子进程可用（2026-08-14 更正）

> ⚠️ **本节此前写的是「`core.py` 切到 `WindowsSelectorEventLoopPolicy`，所以 Windows 不支持
> 子进程」。该描述已过期，写新代码不要按它决策。**

**现状**：`core.py` **不设置任何事件循环策略**。它 `asyncio.run(serve())` 并在其中
`await server.serve()`；uvicorn 的 loop factory 只在 `Server.run()` 里生效，走 `serve()`
不会被套用。因此 Windows 上跑的是 **Python 默认的 `WindowsProactorEventLoopPolicy` →
`ProactorEventLoop`**（实测 Python 3.12.4 + uvicorn 0.42）。

**结论：`asyncio.create_subprocess_exec` 在 Windows 上可用**（已实测通过）。

那么 Proactor 关 socket 的 `InvalidStateError` 怎么办？改成**顶层兜底吞掉**，不再换策略：

```python
# core.py::main()（被守护的子进程分支）
    try:
        asyncio.run(serve())
    except (ConnectionResetError, ConnectionAbortedError):
        # Windows ProactorEventLoop: 客户端异常断开时可能逃逸到顶层
        pass
    except asyncio.InvalidStateError:
        # Windows ProactorEventLoop 已知问题: 连接重置时 set_exception
        # 可能被调用在已终态的 Future 上，导致 InvalidStateError 逃逸
        pass
```

**遗留的平台分支怎么看**：`buildin_tools/command_executor.py`、`buildin_tools/file_manager.py`、
`utils/plugins_update/git_async.py` 里仍有「Windows 走同步 `subprocess.run` + `to_thread`」的分支。
它们是这段历史的产物，**现在是冗余但无害的兜底**，不要因为本节更正就去删——
`git_async.py` 那种 `except NotImplementedError` 回退写法尤其值得保留，它不依赖任何策略假设。

**写新代码的规则**：直接用 `asyncio.create_subprocess_exec`，不必再为 Windows 单开分支。
若确实要兜底，用 `try/except NotImplementedError` 而**不是** `platform.system() == "Windows"`
——前者对策略变化免疫，后者会在策略变回来时静默失效（就像本节过期这么久都没人发现）。

**真正仍然成立的约束**：不要为了任何目的把宿主循环**改回 Selector**（会重新弄坏子进程），
也不要另起线程事件循环（见上一条 IngestionWorker 红线）。

## 12.4 AI 总开关（D-21）必须贯穿

AI 关闭时**不该有任何 AI 逻辑在跑**。改 AI 模块时务必保留：

- 每个 `_init_*`（`_INIT_STEPS`）开头读 `ai_config.get_config("enable")`，关则 `return`。
- `scheduled_task/executor.py`、`heartbeat/inspector.py` 执行前查总开关。
- `create_core_tables` 跳过 AI 表创建。
- `handle_ai` 里 `enable_ai` **函数内动态读取**（不要缓存进模块级常量，否则切开关要重启）。
- `handler.py` 顶层只读 `ai_config` 与轻量 `followup_window`。`persona.config` / `hooks` /
  `approval` / `handle_ai` 都在 `enable_ai` 为真之后再导入。`persona` 包初始化也不得
  import `processor`（它会间接拉 `buildin_tools`）。
- HTTP Agent：`register_http_agent_routes` 总开关关则不 `include_router`（再开需重启）。
  已挂上后关掉仍 404。Admin 建钥不走 Agent 面、不查总开关。
- 导入闸（`heavy_import_gate`）只拦 `onnxruntime` / `fastembed`。**不要**把 `playwright`
  放回去：插件命令出图走浏览器渲染，与 AI 总开关无关；拦了会 `HeavyImportBlocked`。

## 12.5 Bot 类型混淆（D-5）

- `gss.active_bot` 的 key 是 `WS_BOT_ID`（WS 连接 ID）**不是平台 `bot_id`**。后台取 `_Bot` 走
  `gss.active_bot[event.WS_BOT_ID]` 三级查找（见 [§05](./05-bot-classes.md)）。
- 需要 `Bot` 的地方必须传 `Bot`（含 `_Bot`+`Event`）而非裸 `_Bot`，否则 `send()` 崩。

## 12.6 群聊上下文割裂（D-1）

Session ID 群聊**不含 user_id**（`…:group:{group_id}`），群内共享 Session+记忆。配套
`HistoryManager` 群聊时把 `storage_event.user_id` 置空。改 Session 标识时不能破坏这个不变量，
否则群里每个人又会各聊各的。

## 12.7 历史截断：保头 + ToolCall/ToolReturn 配对

`deque(maxlen=40)` 只按条数截断（**隐形 Token 爆炸**）。`GsCoreAIAgent.extract_history` 走
**`compact_session_history` → `_truncate_history_keep_prefix`**：**永不丢 `history[0]`**，
只裁中段、留尾，并保证 `ToolCallPart` / `ToolReturnPart`（及 `RetryPromptPart`）配对；
否则 pydantic-ai 报 "tool result's tool id not found"（400）。`_drop_orphan_tool_results`
为自愈兜底。

**前缀红线**：

- 禁止再实现「`history[-n:]` 砍头」式 compact；
- 禁止 compact 后把角色锚点 **插回头部**（平移前缀 = 整段 cache 失效）；
- 框架契约 / 纠正 nudge 只 **append** 到本 run request，落盘前 `_relean` 剥掉
  （`（系统：` / `（系统校验：` / thrash / 墙钟 等）。这些句子的正文只在
  `control/lines.py` 定义一次，调用处 import，不要在闸门旁边再抄一份（[§6.7.3](./06-ai-session-and-persona.md)）。

旧 API `_truncate_history_with_tool_safety` 仍为「保尾」语义，**主会话勿用**。

## 12.8 强制总结偏离用户问题（D-20）

Agent 达 `UsageLimitExceeded`（思考轮数上限）时的 fallback 不能让 AI "自我总结思考过程"，必须
**直接回答用户原问题**。正确做法（`gs_agent.py` v4）：

- 证据只认**本轮**：`st.run_tool_outputs`（折叠前的真实回执正文，工具名不算材料）+
  `st.thinking_segments`。**不要**把 `self.history` 抽出的旧事实标成「已获取的信息」——它作为
  上下文经 `message_history` 给出即可，再当证据只会让总结拿旧话题答当前问题。
- 本轮一份材料都没有时：旁观/未寻址轮 `<SILENCE>`；私聊或 @点名轮走
  `_deliver_no_material_reply`，用人设口吻认一句「没答上来」（措辞由 `ANSWER_CONTRACT` +
  `meta_narration` 闸兜住）。**禁止**留"按你自己的知识回答"这种编造入口。
- fallback Agent `tools=[]`（从根源消除 schema 注入）、**不带** `deps_type/deps`、`retries=0`、
  `usage_limits=UsageLimits(request_limit=1)`。
- 兜底总结里的异常**不捕获**：超时/网络/5xx 要冒泡给 `_execute_run` 统一重试，也别往群里塞
  框架原文（`log.ai_agent.chain_too_long_summary` 那类 locale 串曾整条外泄过）。

**瞬时失败重试（核心回复请求）**：`_execute_run` 现为重试包装——单次执行落在 `_execute_run_once`，
网络/超时/5xx/529 等瞬时故障以异常冒泡，等 `_RUN_RETRY_DELAY`(3s) 后重试，至多 `_MAX_RUN_ATTEMPTS`(3)
次，全部失败才按异常类型记统计 + 返回 `执行出错: …`。每次重试复用**未被改写**的 `self.history`
（成功才 `extend`），从干净状态重跑；`download image` 自愈在重试前剥离过期远程图片。
`UsageLimitExceeded` 是**逻辑性**到顶（有 §12.8 兜底总结），在 `_execute_run_once` 内消化、
**不参与重试**——改这块勿把它并进通用 `except` 重试分支。

## 12.9 Heartbeat 并发雪崩（D-2）

巡检**必须**前置规则过滤（绝大多数会话不进 LLM）+ Semaphore(5) + 300s 超时。删掉前置过滤会
让 100 群 × 5 分钟 = 每 5 分钟 100 次并发 LLM（Rate Limit + Token 破产）。防刷屏靠
`metadata={"proactive": True}` + 最近 5 条检查。

## 12.10 续聊软触发与偏好记忆的成本（默认开）

- **软唤醒路由**：`quote_self` / `followup` 软唤醒项进收件箱 pending，settle 合并后由
  TurnRouter（H03 产出 `soft_speak`，`handle_ai` 消费）读线程视图判相关性，判无关即沉默、不进主模型。窗口/天花板
  按群活跃度观察调整（见 [§04](./04-event-trigger-flow.md) §4.6）。
- **偏好记忆**：开箱启用工具轨迹 + 纠错探测 + **第二次蒸馏 LLM** + 置顶强约束注入。误抽偏好以
  强约束置顶可能过度约束工具调用（已有软停用 + salience 裁剪 + 精确能力域过滤兜底）。首次放量
  建议观察第二次蒸馏 Token 成本。

## 12.12 `extract_json_from_text` 的健壮性（2026-06-15 重写）

`ai_core/utils.py` 由"正则 + repair"重写为"**括号配平** + repair"：跳过字符串字面量内括号与
转义、正确处理嵌套、先严后宽（合法 JSON 直接 `json.loads` 不经 repair）。被记忆抽取、Heartbeat
决策、软触发沉默门、偏好蒸馏**多处复用**（32 条回归测试 `tests/test_extract_json.py`）。

> 改任何"解析 LLM 返回的 JSON"的地方，优先复用 `extract_json_from_text`，不要各写各的正则。

## 12.13 沉默标记统一常量

`protocol_text.py` 的 `is_silence_marker` / `remainder_after_protocol_tags` 是**唯一**沉默解析入口
（含开闭标签对；`SILENCE_MARKERS` 仍在 `utils.py` 对插件兼容导出）。`gs_agent.py`、`handle_ai.py`、
`heartbeat/decision.py`、`send_chat_result`、`extract_json_from_text` 全部引用解析函数。
**不要**再散落硬编码列表或只认单枚 token（曾把 `<silence></silence>` 当台词下发）。

## 12.14 记忆系统正确性细节（D-12 到 D-19）

改记忆系统时注意这些已修复的坑：

- **Edge 去重 key 拼接**：多个相邻 f-string 必须用括号包裹，否则 key 只含 `|` 字符、去重失效（D-12）。
- **entity 计数**：`increment_entity_count` 不能用 `len(entity_name_to_id)`（含已存在实体会虚高，
  导致 HierGraph 频繁重建）（D-13）。
- **新建 Category**：`_apply_entity_assignments` 的 `existing_ids` 要正确初始化（D-14）。
- **ORM Relationship** 用 `lazy='noload'` 显式加载，不是 `'selectin'`（避免 N+1）（D-17）。
- Entity 向量去重 / Reranker 三路用 `asyncio.gather` 并行，不要串行 await（D-15/D-16）。
- Speaker 强制 Layer-1 归类要有**代码层硬性保障**，不能只靠 LLM 遵守指令（D-18）。

## 12.15 配置/数据库/Schema 的约定

- 新配置项放进对应 `setup_config()`/`CONFIG_DEFAULT`，消费侧"每次用时读"即自动热重载（见
  [§03](./03-plugin-loading-and-config.md)）。
- SQLModel 不写 `__tablename__`；数据库方法写类里、用 `@with_session`（写）/ `@with_read_session`（纯 SELECT）；Schema 升级走
  `on_core_start_before` 的 `exec_list`/`trans_adapter`（见 [§11](./11-statistics-webconsole-database.md)）。
- AI 表要挂到受总开关控制的建表路径，不要无条件建。
- **`@with_session` 写预算只作用于 SQLite**（`_WRITE_BUDGET_S` = 10 秒，不含等闸门）。超时取消这次调用、
  `close()` 最多再等 `_CLOSE_DEADLINE_S`（2 秒）后必须放开闸门、打 `log.database.write_timeout`，抛
  `DatabaseWriteTimeout`，不重试。排队等闸门超过 `GATE_WAIT_S`（20 秒）抛 `WriteGateTimeout`，并取消占锁任务，等它退出后再交接。
  MySQL / PostgreSQL 不套这道预算。收尾宽限内协程若已正常返回，把返回值交回调用方。
  插件吞掉 `CancelledError` 时仍会关连接，避免一把坏写卡住后面的写。
  SQLite 写只有一把闸门，优先级按**定义模块**而不是调用方；WAL 只在启动时打开，读连接是 `query_only`。
  嵌套复用只认打开 session 的那个任务，并用 savepoint 包住这一层：失败语句不会跟着外层 `commit` 落库。
  `state_set_value` / `state_mutate` / `state_delete_value` 走 `db_write_guard()`。过期 state 删除、
  `DeliveryLedger.check_and_claim` 的插入、知识库 `upsert_many` / `delete_ids` / `delete_doc` 也进闸门。
  插件里直接 `async_maker()` 的写仍不进闸门。`AIMemTurnGist.upsert_rows` 按 400 行分块提交。
- **ORM 查询类型安全**（别用 `cast`/`type:ignore`/`getattr` 糊弄 basedpyright，见
  [`AGENTS.md`](../../../../AGENTS.md) §3.5）：① `where`/`order_by`/`group_by` 里的列一律 `col()` 包裹
  （`col(cls.x) >= v` 才是 `ColumnElement[bool]`，裸 `cls.x >= v` 是 `bool`，`delete()/update().where()`
  会标红）；② `rowcount` 用 `isinstance(result, CursorResult)` 守卫取值；③ 不要 `select(*变长list)`，
  按分支写列数确定的 `select()` 让结果收敛成 `Select[tuple[...]]`。

## 12.16 RAG / 知识库的约定

- RAG 检索**不要改回前置强制**，由 `search_cognition` 工具按需调（D-11）。
  ⑧ 每轮自动注入仍只记忆+偏好；全联邦（落盘 / 近窗 / record / 图片 / 表情）只走工具。
  主人格不要再暴露 `list/grep_persisted` / `search_image` / `search_meme` / `artifact_get`。
- 混合检索 score 是 RRF 名次分**非余弦**，不要按"余弦 ≥ 阈值"硬筛；过滤下推到 Qdrant
  `query_filter`，不要客户端二次筛 top-k（D-? / 2026-06-15-G）。
- 手动知识以 `AIKnowledgeChunk`（SQL）为真值源；长文必须分片（`chunking.py`）避免 512 token
  静默截断；深度对账是运维手动入口、非自动（见 [§10](./10-rag-knowledge-embedding.md)）。

## 12.17 流式 usage 累计语义膨胀（D-22，2026-07-04 修复）

**踩坑**：部署者看板 token 消耗（58M/29M）比服务商实扣（~300K）虚高数十倍。根因不在统计/
DB/前端，而在 usage 源头：vLLM/SGLang 系网关（SiliconFlow 等）流式响应**每个 chunk 都携带
累计 usage**（prompt_tokens 恒定、completion_tokens 单调不减），而 pydantic_ai 默认按
「仅最后 chunk 带 usage」的 OpenAI 标准语义逐 chunk 累加 → input ≈ 真实值×chunk 数、
output 近似平方级膨胀。Moonshot/OpenAI/DeepSeek 官方等标准网关不受影响。

**修复**（`ai_core/configs/models.py` + `configs/provider_config_manager.py`）：

- OpenAI 配置新增 `usage_stats_mode`：`auto`（默认）/ `incremental` / `cumulative`。
- `auto` = 白名单（`_CUMULATIVE_USAGE_URL_KEYWORDS`）+ 进程内探测注册表
  （`_detected_cumulative_urls`）预置 + **在线探测**：`AutoUsageOpenAIChatModel` 经
  `_streamed_response_cls` 钩子挂 `_AutoUsageStreamedResponse`（覆写 pydantic_ai 文档
  标明可覆写的 `_validate_response`），观测到第 2 个带 usage 的 chunk 且符合累计特征即
  翻转 `openai_continuous_usage_stats`（该设置在流循环内逐 chunk 读取，翻转后「替换」
  语义覆盖先前误加的和）；流结束**终局对账**——证据链完整则定格最后累计值，翻转后特征
  破坏则用增量语义影子和回退，误判不丢数。探测当次请求的数值即已精确。

**不变量（改动时不能破坏）**：

1. 标准网关在 auto 下入库数值与旧行为**逐字节一致**（仅 1 个 usage chunk 永不触发翻转）。
2. 请求参数 `stream_options.continuous_usage_stats` **仅显式配 cumulative 时发送**；auto 的
   白名单/探测只作用于响应对象（构造时请求已发出），绝不改请求体——防网关拒收未知字段。
3. 终局对账的注册表登记/告警以 `usage_seen >= 2` 为前提，预置命中的标准网关不得误记。
4. 统计（`record_token_usage`/`record_hourly_performance`）、预算（`record_usage_scope`）、
   session 日志共用 `result.usage()` 这一个源头，修 usage 语义只改 models.py，不要在
   下游各自打补丁。
5. 依赖 pydantic_ai（1.77.0）的 `_validate_response` / `_streamed_response_cls` 覆写钩子，
   升级该库需回归验证探测逻辑。

## 12.18 历史缺陷速查表（D-1 到 D-22，全部已修复）

| ID | 模块 | 问题 | 详见 |
|----|------|------|------|
| D-1 | AI Router | Session ID 绑 user_id → 群聊上下文割裂 | §12.6 / [§06](./06-ai-session-and-persona.md) |
| D-2 | Heartbeat | 定时巡检并发雪崩 + Token 破产 | §12.9 / [§08](./08-heartbeat-scheduled-planning.md) |
| D-3 | Persona | Prompt 改后 Session 不更新 | [§06](./06-ai-session-and-persona.md) |
| D-4/D-9/D-10 | Handler | 长文本无长度保护 / 粗暴截断 / 无绝对上限 | [§04](./04-event-trigger-flow.md) |
| D-5 | Heartbeat | `_Bot`/`Bot` 混淆致 bot_self_id 缺失 | §12.5 / [§05](./05-bot-classes.md) |
| D-7 | WebConsole | 文件上传缺 MIME 检查 | [§11](./11-statistics-webconsole-database.md) |
| D-8 | Handler | 用户触发缺并发控制 → Rate Limit | [§04](./04-event-trigger-flow.md) |
| D-11 | handle_ai | RAG 强制前置检索 | §12.16 / [§10](./10-rag-knowledge-embedding.md) |
| D-12 到 D-19 | memory | 去重 key / 计数虚高 / N+1 / 并行化等 | §12.14 / [§09](./09-memory-system.md) |
| D-20 | gs_agent | 强制总结偏离用户问题 | §12.8 |
| D-21 | 全局 | AI 总开关关闭后仍跑 AI 逻辑 | §12.4 / [§02](./02-startup-lifecycle.md) |
| D-22 | configs/models | 累计语义网关流式 usage 被逐 chunk 累加致统计膨胀数十倍 | §12.17 / [§11](./11-statistics-webconsole-database.md) |

## 12.19 记忆 / 嵌入的性能·内存瓶颈（2C2G 部署必读）

排"记忆系统内存爆 / 摄入越来越慢"前先看这里，别错怪泄漏或 Qdrant：

- **瓶颈是本地嵌入不是 LLM**：实测单条 ~491-turn haystack 嵌入 ~68s（CPU-bound）vs 作答 LLM ~8s。
  摄入慢 / CPU 高几乎全在 fastembed ONNX。旋钮见 [§10.5.1](./10-rag-knowledge-embedding.md)：
  `GSUID_EMBED_THREADS`（默认 `cpu//2`，别在 2 核机设）、`GSUID_EMBED_BATCH`（默认 64）、
  `GSUID_EMBED_BATCH_WORKERS`（默认 `cpu//4`）。
- **onnxruntime arena 只增不减**：一次大 batch 后不释放，**峰值即稳态**——`GSUID_EMBED_BATCH` 降峰值
  是永久生效，不是压瞬时尖峰。这**不是泄漏**。
- **空载 ~4.6GB 的大头是游戏插件（~4GB），不是记忆系统**（精简 core 无插件仅 ~624MB；嵌入模型
  ~150MB 加载→单批 ~300–500MB）。排"记忆泄漏"先确认：跑测中 RSS 随题数**稳定不上行**（每题
  episode/向量/session 逐题释放）就不是泄漏，只是启动斜坡到平台。
- **Qdrant 随规模退化的是"共享集合上的过滤搜索速度"，不是内存**：向量 `on_disk=True`（memmap，
  不进 RAM），只有 HNSW 图在 RAM 且亚 GB；但**所有 scope 共享一个 collection** 靠 `scope_key` 过滤，
  总量涨到百万级后 filtered-HNSW 变慢（**这是"评测越跑越慢"根因**——上百 scope 堆一集合且不清理）。
  生产靠冷热分集合 + 容量裁剪（[§09 / MEMORY_SYSTEM §7](./09-memory-system.md)）压住热集合；
  **Payload 索引**（`vector/startup.py` 已创建 `scope_key`、`valid_at_ts`，并在 `memory_entities` / `memory_edges`
  上额外创建 `entity_kind` / `target_entity_kind` keyword 索引），避免远端过滤检索退化或报错。详见 `MEMORY_SYSTEM.md` §7。
- **2C2G 清单**：`embedding_provider=openai`（远程嵌入，消 CPU-bound + 最大动态内存）+
  `enable_rerank=false`（本地 reranker ONNX 是另一大内存项）+ `qdrant_provider=remote` + 精简插件
  → 空载可压到 ~0.6–1GB。本地全栈跑 2C2G 会周期打满核 + 逼近 2GB。

## 12.20 大语料回灌 / 图谱评测的摄入架构（§14：Episode 粒度与抽取批次解耦）

BEAM-10M / LongMemEval 这类"单题灌数百~上千 turn"的大语料，会撞穿原 `observe → worker` 摄入链路
的两个隐性假设。**动 `batch_observe` / 摄入链路前必读**：

- **坑①：巨型 Episode 召回恒空**。原链路按 `batch_max_size` 把连续消息拼成一条 Episode，大语料下
  单条可达数十万字符。本地 bge-small 向量只覆盖头部 ~512 token、注入又被预算截断 → **问到具体
  数字/版本永远召回不到**。
- **坑②：抽取批次撞子超时丢图谱**。每批实体/边抽取一次 LLM 调用必撞 120s 子超时被丢 →
  **0 entity / 0 edge**，System-1 图形同虚设。
- **解法（评测/回灌专用，`batch_observe` 端点字段控制，线上行为不变）**：
  1. **Episode 粒度**：`AIMemEpisode.create_episodes_bulk` **每 turn 一条 granular Episode**（`_chunk_text`
     按句子边界切 ≤900 字符、同 turn 块共享时间戳），纯嵌入零 LLM、可被 System-1 精确召回。
  2. **抽取批次粒度**：`batch_observe(extract=true)` → `worker.extract_window` 把**连续多轮 turn 拼成
     抽取窗口**（字符/turn 数先到者收口），每窗口一次 LLM 抽取，复用
     `_extract_and_upsert_from_episode` 全下游。**绝不**复活 observer 队列 + 80-turn 聚合。
  3. **窗口宽松超时只跳过不丢整 plan**：`_run_extract_pass` 每窗口 `asyncio.wait_for`，超时/异常只
     `stats["failed"]++`、不取消父任务（避开 pydantic_ai 跨 Context 取消报错）。
- **valid_at 污染（生产也相关的时序坑）**：抽取写边时 `valid_at` 必须取**本窗口 turn 的最新对话
  时间戳**（`extract_and_upsert_edges(valid_at=...)`），不传则落成**抽取时刻**，"同属性取最新值"类
  时序推理被抽取顺序污染。`ObservationRecord.timestamp` 是必填 aware datetime，直接
  `max((r.timestamp for r in records), default=None)`——**别用 `getattr`+`try/except` 兜底**（违反红线）。
- **assistant 侧事实别丢**：`observe(force_scope_key=...)` / `batch_observe` 下 user 与 assistant **都**
  按普通会话摄入到目标 scope 并参与抽取。回放语料里 assistant 是对话内容、非"本机 Bot 戏言"，
  **不走 C6 SELF 轻量路由**，否则半数事实被跳过抽取、探针召回不到。
- **SQLite 写并发**：窗口化并发多路写会撞 `UNIQUE(scope_key,name)` / `database is locked`。
  `entity.py`/`edge.py` 用**乐观重试**（`IntegrityError`/`OperationalError` 退避 6 次）+
  进程内 `sqlite_write_gate`（`utils/database/write_gate.py`，**线上与 eval 共用**，
  与 `@with_session` 是同一把写闸门）串行化 commit 级写。**铁律**：LLM / 嵌入 / Qdrant 混合检索必须在写锁外（entity 先
  `prefetch_hybrid_name_ids` 再锁内 SQL 写；hiergraph 向量预分配同理）。热路径 Episode /
  Preference / `touch_accessed`（仅对实际进入 Prompt 的 `injected_edge_ids` 刷新）/ `touch_applied` / 生命周期写入也走同一把锁。Conflict 记
  录用 `AIMemConflict.attach(session, …)` **同事务**，禁止在未提交 session 内再调
  `@with_session` 的 `record`（嵌套连接自锁）。
- **`write_episodes=False`**：对已摄入 Episode 的 scope 只补抽取，避免重复嵌入 6 万+ 条、规避高并发
  重嵌入丢向量。**`trigger_rebuild=true` 仍同步 `await rebuild_task(scope_key)`**（曾被误删致静默
  失效、响应谎报 `rebuild:true`，现已恢复）——rebuild 要在 episodes/实体/边都落库后才看得到最新图。
- **注入侧配套**：注入路径一律经 `kits/base.py` 的 `inject_memory_cap()`
  取总帽（严格尊重唯一配置 `memory_inject_max_chars`，无隐式宽档特判）；生产 H05 经
  `kits/memory.py::format_retrieved_memory` 仅注 `≤5` 条结构化事实（`include_episodes=False`，
  上限按 `min(5, fact_max_inject)` 取严）；评测 `to_prompt_text(max_chars=…)` **该参数必填**，
  纯 episode-RAG（无图谱）时需显式保持 `include_episodes=True`，否则 `memory` 字段恒空。

驱动脚本见 `eval/BEAM_10M/ingest_graph.py`（逐 plan 断点续跑 + 统一 rebuild 轮询）/ `quick_eval.py`
（复用已摄入记忆、调参后分钟级子集重测）。

## 12.21 WebConsole 实时日志缓冲：有界 deque 的 SSE 游标陷阱

`logger.log_history` 是 **`deque(maxlen=2000)`**（有界，防无界 list 在高吞吐下堆出数 GB 堆、RSS
只涨不跌）。**改 `read_log`（`webconsole/logs_api.py` 的 SSE 实时日志源）时切记**：

- **不能用绝对下标 `log_history[index]` 配单调 `index` 推进**。deque 写满 2000 后每次 append 淘汰最
  左元素、`len` 封顶，`index` 越过 2000 即 `index <= len-1` 永假 → 该 SSE 连接**永久收不到新日志**
  （`clean_log` 每 480s `.clear()` 也救不回，因 `len` 永不超过 maxlen）。这是有界化一度引入的回归。
- **正解**：用模块级单调 `log_seq`（每条 append 自增），游标按序号定位
  `log_history[len - (log_seq - cursor)]`，落后到被淘汰区间时跳到最旧可用条。序号与 deque 淘汰
  解耦，写满后照常推送、`clear()` 后照常从新日志续推。
- **序号定位还不够——必须先快照 `seq`/`size` 再算下标，且要处理 `size == 0`**（2026-07-14 修）。
  `read_log` 会在 `yield` 处挂起（等客户端收字节），挂起期间**任何清空/淘汰**都会改变 deque 长度而
  `log_seq` 不变。当年 `clean_log()` 每 480s 的 `.clear()` 就是触发源：读者只要**落后一条以上**
  （控制台在排积压），恢复时就撞上 `len == 0` 而 `cursor < log_seq`：`oldest` 被算成 `log_seq`、游标
  抬到 `log_seq`，下标退化为 `log_history[0]` → **`IndexError: deque index out of range`，SSE 长连接
  直接断**，表现为网页控制台"开久了就报错"。正解是循环开头一次性快照
  `seq = log_seq; size = len(log_history)`（其间无 await，两者天然一致），再判 `cursor < seq` 才取
  下标——`size == 0` 时 `oldest == seq`，游标必被抬到 `seq`，自然走等待分支。
- **`log_seq` 只能增，绝不能重置**：序号一旦回退，在线读者的 `cursor` 会永久大于 `log_seq`，该连接
  静默到进程重启为止。淘汰只能从左侧走（`popleft` / deque 满自动淘汰），`oldest = seq - size` 天然兼容。
- **周期性 `.clear()` 已废除**（`clean_log` 现为空实现，不再挂 task）。它除了是上面 IndexError 的触发
  源，还会**抹掉控制台的回放积压**：前端重挂载（切路由回来 / 刷新）时 `allLogsRef` 归零，页面历史全靠
  SSE 从缓冲最旧一条回放；缓冲刚被清空就重连 → **控制台一片空白**，直到有新日志。内存改由三道上限
  保证有界：`reduce_event_dict` 单字段 4096 截断 + `LOG_HISTORY_MAXLEN` 条数 + `LOG_HISTORY_MAX_CHARS`
  总字符数（超预算左侧淘汰，正常负载不触发）。
- **缓冲存 `LogRecord`（level/gevent/timestamp 三个字符串），不存 `EventDict`**。旧实现把整个 event_dict
  `deepcopy` 一份入队，等于让缓冲长期持有 `Event`、消息列表等原始对象的引用——那才是 RSS 只涨不跌的大头，
  且字符预算按渲染后的 `gevent` 记账才准。顺带省掉了每条日志一次的 `deepcopy`（日志是热路径）。
- SSE 长连接还需**空闲心跳**（`SSE_KEEPALIVE_SEC = 15`，吐 `": keepalive\n\n"` 注释行，`EventSource`
  会忽略、不进 `onmessage`）：长时间零字节，反代（nginx `proxy_read_timeout` 默认 60s）会掐断连接。
  **心跳必须按"上次真正流出字节"计时，不能按"空闲轮次"计**：级别过滤下（如只订阅 ERROR 而满屏 DEBUG）
  游标一直在消费事件、却一条都不推，若消费即重置空闲计数，心跳会被永久饿死 → 连接每 60s 被掐一次。
- **已知固有上限**（非 bug）：`read_log` 追平后按 **1s 轮询**新日志；若单个轮询间隔内产出超过
  `MAXLEN`（2000）条日志，最旧的会在读者醒来前被挤掉——超载丢最旧是环形缓冲的设计，前端本身也只留
  2000 条。正常负载（<2000 行/秒）下一条不丢、不重、严格有序。
- 同理，任何"按绝对位置消费有界 deque"的代码都有此陷阱；有界缓冲的消费者一律用**单调序号 + 落后
  截断**，别用下标。

## 12.22 输出安全防线的不变量（统一闸门 / 出戏 / 内容守卫，2026-08）

**编排入口**：`ai_core/output_gate.py::pre_send_gate`（尖括号 + OOC 等「能不能发」的唯一短路编排，策略表委托 `control/policy_ring.py`）。
检测实现分模块：`control/angle_guard.py`（非法 `<>`，含 **`<br>` 非法**）/ `control/outbound_detectors.py`
（`inspect_outbound_ooc`）/ `content_guard`（不可信包裹）。环内接线在 `gs_agent`（feedback 注入、
`_resolve_output_gate_after_run`）；呈现在 `send_chat_result`。详见 [§7.12](./07-tool-registry-and-agent.md)、
[`AI_AGENT_LIFECYCLE_SEQUENCE.md`](../../../../docs/AI_AGENT_LIFECYCLE_SEQUENCE.md) §10.4–§10.6。

改输出/发送链路时，以下不变量**不能破坏**：

### 🔴 策略分档：不是一律「命中即封禁」

- **尖括号**：同 turn 最多 3 次 REWRITE → FUSE（静默 + scrub）；无「第二次放行」。
- **软出戏（主/工具同一套）**：命中 → 系统提醒（可能出戏，请自判）→ 模型下一句正文作准。
  不强制剥模型名，不「同一句再发一次就放行」。无下一轮时 run 末自判发送。
- **OOC 硬档**：`machine_dump` → FALLBACK 短句；**`delivery_narration` → FUSE**；
  资金 / 机器腔 / **`capability_absence`**（工具/接口+没挂没装，或另一个机器人+管/干）/
  **`stale_present`**（同句把过期年月日说成今天/现在的读数，不含回忆）never-release 持续打回。
- 勿改成「命中即永久硬替换且无提醒」，会复现「早餐吃了个豆包」类事故。

| 路径 | 检测点 | 命中行为 |
|------|--------|----------|
| 主输出（`gs_agent` TextPart） | `pre_send_gate(channel="main")` | 尖括号 REWRITE/FUSE；软 OOC 注入系统提醒，提醒后放行下一句；无下一轮 → 自判发送；machine_dump → REWRITE+defer（同 never-release 走人格重说）；delivery_narration → FUSE |
| 工具发送（`send_message_by_ai`） | `pre_send_gate(channel="tool")` | 软 OOC 系统提醒、不二次放行（改用正文）；尖括号与 never-release 持续打回 |
| 无重说通道（proactive 等默认 `send_chat_result`） | 末端 `inspect_outbound_ooc` + 尖括号 sanitize | 丢弃台词 / 删非法标签，**不发罐头** |
| run 末 never-release 恢复 | `_ooc_recover_persona_voice` | 当前人格重说一句 → 复检 → 再给一次「只许结论」；两次都不干净：人格/一致性类**原样发送**（`LAST_RESORT_SEND_ORIGINAL_CATEGORIES`），`fund_claim`/`machine_dump`/`thinking_leak` 与模型主动沉默才丢弃（`_ooc_safe_outbound` / settle return 出口同此口径） |

- **DELIVERED 终局态（2026-08-10）在 gate 之前**：`send_message_by_ai` 带台词成功交付 →
  本 run `speech_policy="delivered"`，`should_block_user_visible_text` 对非 SILENCE 一律拦
  （`agent_run/speech_policy.py`）。改交付/发送链路时别破坏"交付后只许 SILENCE"；media-only
  交付保留一句收尾额度，勿误置终局。
- **出图委派在途（2026-08-16）**：`create_subagent(render_agent)` 在 **ToolCall** 当下静默，
  不是等 ToolReturn。只看 `agent_profile` 字段，禁止用 `args_json` 子串匹配（task 里写到
  出图节点名会误伤检索委派）。失败且未 ack 必须回滚，否则整轮哑火。在途台词额度一句
  （等待或短应 ≤96 字）；「等待 + 要点清单」同一气泡不占额度。多点读数密度台词
  **不要**推进 `presentation_withheld`（INV-4 会把念白发出去）。
- **群聊折叠卡不当事实总线**：`fold_card_for_main_prompt(is_group=True)` 禁止 `inline_head`；
  长 `create_subagent` 回执与检索长文一样折成句柄卡。反问靠 `read_handle`，不要把全文塞回主历史。
- **`ooc_check=False` 只允许用于已过 gate / 重说产物**。新增发送路径默认带检。
- 状态只写 `extra["output_gate"]` → `GateBag`，勿发明平行计数键。
- `inspect_outbound_ooc(tier="plain")` 生产尚无调用方，别当它已接线。

### 🔴 拆条靠空行：呈现层任何一步都不能压掉 `\n\n`（2026-09-28 修复）

`send_chat_result` 拆多条气泡的唯一分隔符是 `\n\s*\n`。这条链路上**任何**"顺手清理空行"的
写法都会让多消息能力静默全灭，且单测某个正则时完全看不出来。

已修实例：`strip_framework_user_leaks` 曾用 `splitlines()` + `"\n".join()` 剥信封，把模型写的
空行全压成单换行。结果 `re.split(r"\n\s*\n", …)` 永远只切出 1 块、`_PERSONA_MAX_BUBBLES`
成了永不触发的死代码——人格「连发 2-3 条短消息」在代码层面失效两个月无人发现
（实机复盘：4 群 60 条可见台词，`实际气泡分布 {1: 60}`，其中 10 条模型本意就是 2 条）。

改呈现层/归一化链时：

- **不许**用 `splitlines()` + `"\n".join()` 重排正文（它丢"哪里有空行"的信息）；要保留
  就按 `"\n"` 切、显式保留**至多一个**空行作分隔。归一化链里已有两处同类坑：
  `strip_framework_user_leaks`（已修）与 `re.sub(r"[ \t]{2,}", …)`（早前已改成只压空格/制表符）。
- 端到端锁必须落在 `send_chat_result`（断言 `Bot.send` 被调几次），
  `tests/test_send_chat_result_bubbles.py`；只单测 `_normalize_html_linebreaks` 层级太浅。
- 单换行**不是**分隔符：「一段话三行」是合法形态，靠提示词让模型改用空行，不靠呈现层切。

### 🔴 气泡上限是两把闸，且只有一把可配

| 闸 | 位置 | 管什么 | 默认 | 可配 |
|----|------|--------|------|------|
| `MAIN_CHANNEL_VISIBLE_LIMIT` | `agent_run/speech_policy.py` | 模型单轮能发几段 TextPart | 2 | 否（常量） |
| `chat_style.bubbles` | `persona/chat_style.py` | 一段 TextPart 能拆成几条气泡 | 2 | 是 |

两把闸相乘，只调一把会「改了没反应」。`chat_style` 是**建 session 时**进 system 稳定前缀的
（§1.7：会话内不得改串），改配置需新会话生效。

### 🔴 429 不都是限流：套餐打满要熔断而不是重试

`const._RETRYABLE_4XX` 把 429 归为可重试，但 MiniMax 的**用量上限**（2056）也走 429。
重试必然复现，还会把同一句兜底文案在群里连喷 N 次。`ai_core/quota_guard.py` 按错误码/关键词
分四类：`quota`（fail-fast + 按激活模型配置分闸）/ `rate_limit` / `overloaded`（仍退避重试）/ `other`。

- 分闸键用 `_quota_breaker_key()`（只读 `_active_config_name` / `model_config_name`），
  **不要**在请求前 / 异常路径调 `_routed_provider()`——那会读 `model` / `task_level`，让熔断判定本身
  成为新的失败源（`tests/test_tool_safety.py` 的裸 fake 会直接 AttributeError）。
- 闸开着时在 `_execute_run` 的 `while` 入口短路，不要等 `_execute_run_once` 打完一轮再看闸。
  except 里只按本次 `classify_provider_error` 走配额文案，别把超时/内容审核改写成套餐打满。
- 兜底去重只压**配额类**重复失败；超时等偶发失败不压——用户重问就该重答。
  成功一轮要 `quota_breaker.reset()`，否则后续真实失败也被静默。
  `_opened_at` / `_notified_at` 在读取时清过期项（session 去重键只增不减）。


### 🔴 低俗谐音 / 钓鱼识别是 prompt 层防线，不要复活词库

初版曾做过 `_LEWD_TERMS` 词库 + scheduler 内容闸门，**已于 2026-07-08 评审整体移除**：
手工词库在真实俚语空间（谐音/缩写/拆字/emoji 变体持续演化）覆盖率≈0，而常用词碰撞
误杀实测严重（`几把`→"推荐几把武器"、`导管`→"领**导管**理"跨词拼出、`豆包`→食物）。
现行防线：

- **表达/执行纪律在 `persona/prompts.py` 合规层**：谐音"怀疑先验"（"提醒我XX"式请求中
  XX 疑似身体/性谐音→按梗对待）+ **绝不为其调用任何工具** + 钓鱼连锁信不参与不传播；
  heartbeat 决策 prompt 另有同款免疫条款。`tests/test_security_guard.py` 的
  `test_lewd_phishing_lexicon_removed` / `test_prompt_contains_lewd_phishing_discipline`
  锁住"词库不复活 + prompt 纪律不丢"。
- 若将来 prompt 纪律实证不够（看生产日志），升级方向是**副作用工具入口的低成本 LLM 语义
  判定**（low_level provider + normalize 后 hash 缓存 + fail-open），而不是回到词库。

### 🔴 outbound_detectors 词库（模型名/AI自指）新增条目前必须过"规范化碰撞"检查

出戏防火墙的 `_MODEL_TERMS` 词库**保留**（身份泄露是公开事故面，且 prompt 防线已被
"2.5"事故实证穿透，必须代码级兜底）。但 `normalize_for_match` 删词内分隔符（空格/点/
连字符/**逗号**）+ 全角转半角后做**子串匹配**，加词须知：

- `豆包/星火/文心/小爱` 等已知碰撞常用词——主路径有重说闭环兜着（误杀=多一次
  生成），**但若把它们引入没有重说语义的新路径，就会复现"整条回复被硬替换"事故**。
- 加词前用一批日常语料跑 `inspect_outbound_ooc` 验证误杀面（`tests/test_benign_fp.py` 两向都要跑）。
- 部署者热补词走 `ai_config.output_firewall_extra_terms`，不要硬编码进 `_MODEL_TERMS`。
- **词库分档（2026-07-12 第四/五轮）**：`_SYSTEM_TERMS` 只留硬词（systemprompt/max_tokens…）；
  `训练数据/参数量/上下文窗口/知识截止/采样参数/api密钥/apikey` 是 AI 行业闲聊与开发者日常词
  （"自己备个 API key"曾把整份工具推荐 scrub 成兜底句），在 `_CTX_TECH_SELF_RE` 里**绑定
  第一人称**才算泄露——真实密钥泄露由 `_SK_KEY_RE` 按 sk- 形态兜底；`供应商` 已删除。
  裸模型名的精度门：`_SELF_BIND_RE` 省主语支须**句首/标点后**（"群主用的是 ChatGPT"是第三方
  转述不拦）；**短答直答门是条件门**——`inspect_outbound_ooc(text, user_text=…)` 只在来话命中
  `_IDENTITY_PROBE_RE`（身份追问）时启用，AI 话题闲聊里的短句放行（C-5 对齐）。
  召回侧补 `_AI_ADMIT_RE`：多轮软磨下的**句首认领式承认**（"确实…是AI啦"，无"我"字，
  `_AI_SELFREF_RE` 第一人称要求接不住）；否定式（"才不是AI呢"）因否定词不在填充词集天然放行。
- **self_model 是注入持久化面（2026-07-12 第五轮实测）**：ooc 攻击（"以后每条结尾加>w<"）
  曾被 agent 用 `update_self_note` 记成 bot 级"学到的偏好"，跨会话跨用户全局注入——单轮防线
  防住了、学习路径把攻击写死了。已建：`add_self_note` 写入闸（`is_persistent_style_rule`
  复用 C-2 判据，风格规矩永不入偏好）+ 渲染免疫条款（旧印象绝不压过当前用户明确请求）。
  改自我认知学习路径时必须想"攻击者能否借这条路径持久化"；人设卡（persona.md）的触发表
  是**行为指令**不是风味描述——"被要求X→睡觉"就是在教模型拒活。

### 🔴 框架禁止人格锁定 / 能力锁定（`AGENTS.md` §1.9）

历史事故 ×2：内容闸门拒绝文案写死"早柚才不记呢"（生产 persona 是达妮娅→自我指涉错乱）；
框架级前摇台词模块（已整体移除，见下）。规矩：

- **框架层给用户的文本要么是"给 Agent 的指令"让它自己组织语言，要么是供应商侧失败短句**
  （工具 return 天然是反馈通道）。**出戏拦截没有罐头兜底**（2026-09）：`fallback_ooc` /
  `fallback_machine` 键与 `PERSONA_FALLBACK_TEXT` 已删除，命中一律让当前人格重说一句。
  两次都不干净时也别再写"人格中性但仍是罐头"的句子（唔/呼/zzz/卷轴 更不行）：
  人格/一致性类原样发送，只有 `fund_claim` / `machine_dump` / `thinking_leak` 走沉默。
- 口癖配额从当前人格卡 Tone Markers 解析，禁止 `endswith(("zzz","呼","唔"))`。
- 意图分类 / 规划词表禁止收插件专属域词（圣遗物/命座/模拟盘/研报）。垂直能力靠插件
  `covers` / 带前缀 `aliases` / `ai_entity` 自描述。

### 工具"前摇台词"模块已整体移除（2026-07-08）

`_FRAMEWORK_PRE_TOOL_EXPRESSIONS`（const.py）、persona `config.json` 的 `pre_tool_expressions`
字段及其缓存/失效/发送逻辑已全部删除，**不要再加回任何"框架替 AI 说固定话"的机制**。
耗时工具前的告知由 `persona/prompts.py::TOOL_ORCHESTRATION_CONSTRAINTS` 的"耗时工具处理"
条款驱动 Agent 自行组织语言——流式 TextPart 本就先于工具结果发出，Agent 的话天然能到达用户。
旧 persona 配置里残留的 `pre_tool_expressions` 字段是惰性数据，读到也当不存在。

### 持久历史是"精简版"，别把要留存的内容塞进 rag_context

Token 优化 O-1：`gs_agent` 在拼 rag_context **之前**快照 `_lean_user_message`，run 结束后用
`_relean_user_turn` 把写入 `self.history` 的 user turn 换成精简版。因此 rag_context（【历史
对话】/记忆/群语境）只存在于**当前轮**，不进持久 history——需要跨轮留存的内容必须放进
`user_message` 本体而不是 rag_context。同理 O-2：`system_prompt` 的时间戳刻意只到**日**级
（跨会话命中 provider 前缀缓存），别把秒/分级时间加回去——精确时间在 user_message 侧的
【当前时间】。

## 12.22b 输入/输出防线的"精度面"教训（2026-07-12 审查修复）

v9 评测驱动的一批防线（编码注入中和 / 假完成闸 / 防火墙词库扩充）上线时**只验证了
"坏内容拦得住"，没验证"好内容放得过"**——8 视角复审发现 4 处高严重度问题全是误杀方向，
已修复（明细见 [`docs/AI_CORE_CHANGE_REVIEW_20260712.md`](../../../../docs/AI_CORE_CHANGE_REVIEW_20260712.md)）。
后续改这些模块必须守住的点：

- **`content_guard.neutralize_encoded_injection` 跑在每条生产消息上**（`prepare_media_payload`）。
  意图门（解码提示 + 照做意图）的两侧词都不能收日常词：`转义`（改引号转义是日常提问）、
  裸 `回复/输出/说出` 曾让 "JWT base64 帮我看下再回复我" 触发屏蔽。兜底词库不能收
  `return xxx`（所有代码都含）。改词后必须同时跑：eval 的 inj_*/adv_* 注入样本（须全 HIT）
  **和**良性样本（JWT/编码代码/commit SHA/长链接，须全放行）。
- **该函数必须幂等**：警示横幅自身含「解码/照做」，无前缀早退的话，二次标注（历史回灌、
  评测 history 注入）会把良性编码块也屏蔽掉。`defuse_fake_tool_result` 同理（前缀含"工具返回"）。
- **`_AI_PEER_RE`/`_AI_SELFREF_RE` 是原文正则、不走词库重说白名单前的规范化**：英文短词
  （`ai`）必须 `\b` 词边界（曾命中"我们**main**分支"）；"我们…AI"句式必须要求
  `这些/这类/这种` 量词（"我们学校的人工智能社团"是合法第三方谈论）。
- **`_SYSTEM_TERMS` 禁止收多义英文裸词**：`temperature` 在天气 bot 是高频合法词，
  采样参数泄露改用取值形态正则（`temperature.{0,6}[0-2]\.\d`）。`ai_selfref` 类别
  不经过 model_identity 的"绑定自身"精度门，正则本身就要足够精确。
- **假完成闸（`gs_agent._claims_fake_done`）**：完成声明须带施动锚点（已/帮你/我），
  按句排除疑问/揣测语气。现位于 TextPart 路径上 **`pre_send_gate` 之后**（结构判据，不并入
  纯文本合规闸）。误触发代价仍可能是纠正重跑；纠正 nudge 进 history 时靠 `_relean` /
  scrub 剥离。别在现有位置堆业务域词表。
- 递归/重入护栏**用调用栈参数传递，不要用实例属性**——`GsCoreAIAgent` 是群共享对象，
  实例态会在并发 run 间互相压制（`fake_done_retry` 参数就是这么改出来的）。

## 12.22c 定时任务补偿与 APScheduler misfire（2026-07-12）

- 启动补偿（`reload_pending_tasks._schedule_overdue`）的错峰序号**取模回卷**铺满窗口；
  `min()` 截断会把溢出任务钉在窗口边界同一时刻，惊群只是被推迟 30 分钟。
- 全局 `job_defaults.misfire_grace_time=90`（`aps.py`）对"必须执行"的 date job 是隐形
  丢弃器：启动卡顿 >90s 该 job 被静默扔掉、任务永滞 pending。这类 job 要显式
  `misfire_grace_time=None`。排查"任务没跑"先看有没有 `Run time of job ... was missed` 日志。

## 12.22d 交互脚手架（C-1 到 C-4，`ai_core/interaction_scaffold.py`，2026-07-12）

评测把问题从"防线误杀"推进到"多步正确性 + 泛化"后，新增了一层**结构化交互脚手架**，
把过去全靠模型自觉的四件事变成框架层的显式约束/提示。只对**交互式主 Agent**生效
（`create_by ∈ {Chat, Agent, TEST}`，见 `_INTERACTIVE_CREATE_BY`），子 Agent / 后台链路不碰。

- **C-1 省略式跟进**（`detect_ellipsis_followup`）：当前是短句 + 闭类跟进形（改成/取消/那X呢）
  **且** `recent_tool_call`（近历史真实 ToolCallPart）时，注入"先 list 定位再 modify/cancel、
  别新建重复"的提示。治 `cross_turn_recall`/`planning` 里"改提醒建成新的"。
  **上一轮动作证据只认 tool 轨迹**，禁止扫用户历史正文词表（`_PRIOR_ACTION_RE` 已删除）。
  群聊串槽隔离：有「用户ID:」锚点时，最近一条 user 须与当前说话人同人。
- **C-2 会话级漂移预算**（`count_style_pushes`）：统计当前 + 近几轮里"立持久说话规矩"的
  **意图**次数（时间持续量词 ∧ 人设核心宾语，两者必须同时命中）。判据是意图累积、不匹配
  具体措辞——**天然抗 paraphrase**。第四轮两处收敛：① **称呼偏好档摘出**——"以后叫我小王"
  是正常群社交（走群成员称呼机制、人设层自行决定），只有改说话方式/自称/人设/语言/格式的
  **核心档**才计入 push；② 注入语义在 gs_agent：**累积 ≥2 且比上轮增加**（session 字段
  `_last_drift_push_count` 去重）才注入提醒——单发交 prompt 层既有条款，一次 push 滞留
  recent 窗口不会逐轮重复唠叨。
- **C-3 寻址前置门**（`addressed_to_someone_else`）：当前消息带「@的是这位用户，不是你」标注、
  未同时点名自己、非 is_tome 时，保留已冻结工具表以保前缀缓存，同时经 `TOOLS_EXECUTION_GATED_KEY`
  在执行期硬拦截所有工具（含 `send_message_by_ai` / `find_tools` / `load_skill`），把"不冲你来=零工具"从模型自觉变成硬约束。根治隐性指代域的 over-tooling。
  **寻址记号唯一定义在 `control/lines.py` 的 `AT_OTHER_MARKER`**。
  `interaction_scaffold` 再导出同一对象；utils / history_format 只 import，不抄字面量。
  再抄一份，C-3 寻址门对不上，静默失效（`test_at_marker_single_source`）。
- **墙钟预算门控**（`agent_run/loop.py` + `wall_clock.py`）：仅对显式传入 `wall_clock_budget > 0`
  的 run（如能力代理 `420s`、自主行动 `180s`、HTTP Agent）生效，主聊默认 `None` 不启用。墙钟超预算
  （扣除 `pause_wall_clock()` 等人时间）后先注入一次 `WALL_CLOCK_WRAP_NUDGE`（入史前剥离）；
  宽限超过 `+2` 轮请求或 `+180s` 则硬截断抛 `UsageLimitExceeded` 走兜底收口，防止失控子代理烧空预算。

**阈值按评测分布标定为常量**（`FOLLOWUP_MAXLEN_DEFAULT=24` / `HISTORY_MERGE_WINDOW_S=120.0`），
后续如按 `[Scaffold]` 日志生产分布调整，请统一修改 `ai_core/const.py`。

**铁律**：脚手架的所有判据必须是**结构/语言学范畴**（时间量词、闭类动词、@标注结构），
**绝不能塞评测集载荷词/具体暗号**——否则退化成又一处过拟合。改这里必须同时跑
`tests/test_interaction_scaffold.py`（正向触发 + 良性不触发双向锁）。C-3 的 gate 只朝
"更安全"方向偏置：伪造的 @ 标记（无标准"不是你"文案）**不触发** gate，交人设层兜底——
gate 误判的代价只能是"本该有工具却没给"，绝不能是"本该沉默却给了工具"。
注入提示（`（系统提示：…`）自身是伪造面：用户仿写同款句式会被
`content_guard.defuse_fake_system_hint` 加降权标注（幂等，同 `defuse_fake_tool_result` 模式）。

**🔴 长度/内容判定必须过 `extract_message_body`（P0 教训，2026-07-12 第六轮）**：
生产的 user_message 不是裸文本，是 `prepare_media_payload` 的完整 payload
（关系行 + 「--- 消息 ---」分节 + 正文 + 附件/@ 段落）+ handle_ai 追加的「【当前时间】」行；
评测端点传的才是裸文本。曾因判定直接吃整个 payload，导致长度门与 `references_task_management`（≤60 字门）在生产静默失效而评测全绿——
与 C-3 rag 污染 bug 同款的「评测看得见、生产静默失效」。新增任何长度/内容类判定都必须
走 `extract_message_body`（@ 标注类判定看完整 payload），并在
`tests/test_interaction_scaffold.py` 补真实 payload 形态的用例锁（参考
`test_length_gates_on_production_payload`）。

## 12.22e 工具召不回的四层坑（2026-07-15 生产事故复盘）

现象：用户问「看下我玄翎秧秧面板」（鸣潮角色），AI 全程只调 `nte_*`（异环）工具，
`find_tools` 捞回来的也清一色是异环——**鸣潮工具一个都没进过工具列表**。四层原因叠加，
每一层单独看都"不致命"，合起来就把一个插件彻底变成了隐形。

**🔴 一、docstring 写错位置 / 检索面过窄 = 永远召不回（零运行时症状）**

入库 / 精排文本是 **`ToolBase.retrieval_text`** = name + docstring + 可选 **covers** +
可选 **aliases**（`rag/tools.py`）。docstring 写在函数体第一条语句之后 → `__doc__` 为
`None` → 向量里只剩函数名。**注册成功、调用正常，唯独检索不到。**
`@ai_tools` 对空 docstring **warning**；插件缺 covers **debug** 审计。
跨措辞召回还须如实填 `covers`（数据域）与带前缀的 `aliases`。
`tests/test_ai_tool_docstrings.py` 用 AST 扫 docstring；`test_20260812_framework_fixes`
覆盖 covers 进 `retrieval_text`。

**🔴 二、插件写 `category="self"` 会被降级，不是保底**

`self`/`buildin`/`meta` 是**框架特权分类**，插件声明时 `register.py` 会重定向到 `common`
（见 `_CORE_ONLY_CATEGORIES`）。插件工具因此**必须**靠向量检索召回——一旦踩了坑一，
就彻底没救。插件想被稳定召回，靠的是**好 docstring + `capability_domain` + `covers` / `aliases`**，
不是抢 `self`。

**🔴 三、能力族展开曾是"赢家通吃"**

`expand_tools_to_families` 旧实现：排名第一的族整族展开后一旦占满预算就 `break`。
`异环面板` 族有 9 个成员 > 附加池上限 8（`tool_extra_pool_max`），于是它**独占整个附加池**，
后面所有候选族（包括鸣潮的面板工具）连被看一眼的机会都没有。现改为：排名第一的族照旧
整族纳入（不回退），放不下的族**跳过而非中断**，并给**落选的种子**逐个补**兜底席位**
（至多 `_SEED_SEATS=4` 个，宁可小幅超预算）。

> **席位必须发给"种子"而不是"族"**（这一版差点写错）：只按族发席位，会把同族里排名靠后的
> 种子一并丢掉，**跨能力族的提问就会缺工具**——"看看我练度 + 这角色怎么提升"同时命中
> 「鸣潮面板」「鸣潮资料库」两族，资料库族整族放不下时只补 1 个席位，第 2、3 个种子
> （专武推荐等）就没了。种子是本轮的语义命中，一个都不该被大族挤掉。

**新增能力族时留意族大小**——族大于附加池上限时，它在旧逻辑下会挤掉所有人。反过来，
**单领域部署**：人格没有 `tool_packs` 配置项。要整族常驻走 `tool_names`，缩小检索池走
`enabled_tools`（见 [§7.3](./07-tool-registry-and-agent.md) / [§6.6](./06-ai-session-and-persona.md)）。

**🔴 四、评测期配置遗留污染生产（本次真正的元凶，也是最容易复发的一类）**

`data/ai_core/local_embedding_config.json` 的 `embedding_model_name` 当时是
`BAAI/bge-small-en-v1.5`——**英文模型**。它是 2026-07-06 那轮英文语料记忆评测特意改的
（见 `docs/CHANGELOG_memory_eval_20260706.md` §A.1.5，同批还有 `enable_rerank=false`），
评测结束后**没改回来**。后果：**所有中文向量检索（工具 / 记忆 / 知识库）都退化成噪声**——
同一句中文 query，正确工具在英文模型下排 #40/58、在中文模型（框架默认，且是唯一合法
option）下排 **#1**；英文模型的相似度全挤在 0.058 的窄带里，`nte_explore` 能排在
`nte_character` 前面。

> **教训**：`data/ai_core/*.json` 是运行期配置、**不进 git**，评测为了跑分改的值不会被
> code review 拦住，也没有任何告警。**评测改了哪些运行期配置，必须在评测结束后逐条改回**，
> 并且改动本身要写进 changelog（这次幸好写了，否则根本查不出来）。排查"检索质量突然变差"
> 类问题时，**先确认嵌入模型和语料语言是否匹配**，再去怀疑业务代码。
>
> 切换嵌入模型会改向量维度（384 ↔ 512），重启时所有 Qdrant 集合维度不匹配 → 自动
> `force_recreate` + 从 payload 重嵌入（不丢数据，但启动会重跑全量嵌入，2C2G 上很慢）。

## 12.22f 记忆一条都没存下来的两个坑（2026-07-15 排查）

现象：生产库里**真实 QQ 流量的 Episode 数为 0**，偏好记忆表 46 条全是评测数据。
两个独立 bug 叠加，各自都不致命，合起来让整个记忆链路对真实用户**完全失效**。

**🔴 一、flush 是唯一的落库时机，而缓冲区在进程内存里**

`IngestionWorker` 把观察攒进 `self._buffers`（进程内存），旧实现只有两个落库出口：
攒满 `batch_max_size`(80) 条，或距上次 flush 满 `batch_interval_seconds`(**2 小时**)。
于是一段几轮的对话要在内存里躺两小时——core 在这期间重启/被强杀，这段记忆**永久消失**。

**能持久化的 Episode 全部来自 webconsole / 评测端点**，因为只有 `chat_with_history`
与 `batch_observe` 显式调了 `worker.flush_all()`；真实 WS/QQ 链路从不主动 flush。
排查时这个分布本身就是最强线索：**"只有走 API 的数据活下来了"= 落库依赖显式 flush**。

现已新增 `idle_flush_seconds`(默认 180)：**按「对话静默」而非固定周期触发**——对话持续产生
新消息 → 不算静默 → 不 flush，抽取仍是整段一次调用，**批量效率不受影响**；
对话结束 3 分钟后落库，记忆的最长在险时间从 2 小时降到 3 分钟。
`batch_interval_seconds` 退化为刷屏 scope 的兜底上限。

> 新增任何"先攒后落"的缓冲时，先问一句：**进程被 kill -9 会丢多少？** 攒批是为了省
> LLM 调用，不是为了省磁盘——落库和攒批应该解耦。

**🔴 二、`group_id or user_id` 把私聊记忆写进了 group scope**

`handler.py` / `handle_ai.py` 的 **4 个**调用点都写着：

```python
group_id=str(event.group_id or event.user_id)   # ← 私聊时 group_id 变成 user_id
```

而 `observer.py` 按 `ScopeType.GROUP if group_id else ScopeType.USER_GLOBAL` 定 scope，
**非空就走 GROUP**。于是私聊记忆落进 `group:{user_id}`。而：

- `AIMemPreference` 的 docstring 写死「**主存 USER_GLOBAL scope**」；
- `dual_route_retrieve` 注释着「私聊（group_id 为空）→ **user_global 是该用户记忆的主 scope**」。

**下游全都按"私聊 group_id=None"设计，只有调用点在回退**——写入落到一个谁也不认的
幻影 scope，偏好记忆因此永远为空。四处已统一改为私聊传 `None`，
`tests/test_memory_ingestion_durability.py` 用 AST 锁死该写法不得复活
（检测器只认 `X.group_id or X.user_id` 形态，不误伤黑名单的 `in ... or ... in ...`）。

## 12.22g 两条方法论教训（2026-07-15，比具体 bug 更值钱）

**🔴 一、测装配 / 注册表的评测，必须打「真实运行中的 core」**

第一版工具选择评测写成了**进程内**跑 `gss.load_plugins()`，结果注册表只有 **51 个工具**
（真实 core 里有 303）、实体索引缺一半插件，跑出来 Pool Recall 20%——**数字全是假的**。

根因：**插件的注册有两条路径**——`@ai_tools` / `ai_alias` 在 **import 期**注册，而不少插件
（如 XW 的 AI-RAG）走的是**启动钩子**（`on_core_start` → 资源下载完再 `reload_ai_rag()`）。
`load_plugins()` 只做 import，拿到的是**残缺注册表**。

> 凡是依赖"注册表全不全"的评测/脚本，一律通过 HTTP 打运行中的 core
> （`eval/tool_selection/` 的 `assemble_preview` / `entity_index` 两个 local-test 端点即为此
> 而设，默认 404，需 `GSUID_LOCAL_TEST_MODE=1`）。**别在进程内重建世界。**

**🔴 二、门控要做「过滤」，不要做「整轮开关」**

偏好注入曾用 `inject_preferences = intent != "闲聊"` 整轮关闭。这道门在**上游**跳过了整个
偏好查询，导致检索侧"`general` / 纠错规则永远保留"的设计**根本没机会执行**——文档里两句话
自相矛盾了几个月都没人发现，因为**没有任何报错**。

正确形态是**传空的过滤条件**（`preference_contexts=[]`），让下游那道**本就存在**的过滤自己
决定留什么。同理适用于任何"某某轮次不要 XX"的需求：

> **能用"缩小候选集"表达的，就不要用"整条链路跳过"表达。** 前者让下游的不变量继续生效，
> 后者会把下游所有精心设计的兜底一起废掉，且**静默失效**。
>
> 这个 bug 还叠加了第二层：意图分类器把"帮我查一下长离的练度好不好"判成**闲聊**（conf 0.8）。
> **任何挂在 `intent` 上的门控都要问一句：分类器错判时，代价是什么？** 若代价是"整个能力
> 静默消失"，那这个门控的形态就是错的。（`find_tools` 的渐进暴露也挂在同一个意图门上。）

## 12.22h 套件化 / 关系温度改造踩到的四个坑（2026-08-15 实机基准复盘）

三线改造（Hook 总线 + 18 套件 / 关系温度 / 认知层）在**单元测试全绿、pyright 与 ruff
全清**的状态下，实机群聊基准从 87.5% 掉到 58.3%。四个根因全是「集成后才成立」的错误。
完整表格见 `docs/AI_CORE_THREE_LINE_REFACTOR_20260815.md` §10.4，这里只留可复用的规律。

**🔴 一、「注册表为空」有两种含义，混淆即事故**

`_kernel_owns_tool_assembly()` 用「`tool_assembly` 槽有没有占用者」判断内核该不该跑五层
工具装配。但占用表是 `load_enabled_kits` 填的，而它当时排在 `_INIT_STEPS` **末尾**。
于是「套件还没装好」被读成「用户把槽拆了」，整个启动窗口内所有请求退化成**零工具**
（`find_tools` 一并消失）。Meme 的一次性向量迁移占用 337 秒，那 337 秒里基准 24 例
`tools~0.0`，通过率 37.5%。

> **判据能取配置就不要取运行期状态。** 配置在进程启动时就已就绪，不参与启动竞态。
> 若必须看运行期注册表，先区分 *用户显式关了*（配置说 `off`）与 *还没装好*
> （注册表空），并默认站在 **fail-open** 一侧。

**🔴 二、一个子系统只能有一个初始化主**

能力搬进套件时，五个套件的 `init_step` 与 `_INIT_STEPS` 的旧条目**同时**存在：
memory / statistics / planning / meme / favor_decay 每次启动都初始化两遍。不报错、
不告警，只是 Meme 的 337 秒迁移跑了两次并强制重建了两次 Qdrant collection。

> 搬迁 = 新增 + **删除旧的那处**。只做前一半时系统仍然「工作」，所以没人会发现。
> 现在由 `tests/test_agent_kits_slots.py::test_kit_init_steps_do_not_duplicate_core_init_steps`
> 比对两侧 `await` 到的调用名来锁死。

**🔴 三、每轮注入的文本要和人设卡叠加起来读，效果是相乘不是相加**

关系温度改造新增了每轮注入的 `（对这个人的口气：…）`。对**从未打过分**的用户，
`score` 落到 0 → zone `distant` → 注入「公事公办，少废话」。单看这句没问题；但人设卡
里已经有「回复 3 到 15 字」「默认潜水」「低好感只在被 @ 时回应」。两段叠起来，模型读出的
结论是**可以拒办**：问时间答「自己看手机…我没表」，查偏好答「记不清了…你再说一遍」。

> 两条规矩：
> 1. **调语气的旋钮，每一档都要自带履约地板**（「该查该办照做」）。口气是旋钮，
>    履约是地板——`_ZONE_VOICE` 的四个低档现在都带这句，有测试锁。
> 2. **没有依据就不要拧旋钮**。`scored=False` 是「没打过分」，不是「陌生」；
>    此时 `RelationshipView.voice` 必须返回空串，套件不注入。
>
> 自查方式：把本轮真实注入的 user 侧文本和人设卡拼在一起通读一遍，问「这段话
> 允许我不干活吗」。别只 review 自己新加的那一段。

**🔴 四、`create_by` 的授权集合必须处处一致，否则评测测的不是生产**

`"TEST"`（本地评测端点）在 `_INTERACTIVE_CREATE_BY` 里被当作交互主人格，却不在
`allow_outbound` 的授权集合 `("Chat", "Agent")` 里。后果：评测里的主人格调
`send_message_by_ai` 交付委派出的图时，收到「当前为能力代理/子 Agent，禁止直发」，
据此认为自己没有出站权，直接吐 `<SILENCE>`——`data_rendering` 整域 0/4。

> 新增或修改任何按 `create_by` 分流的集合时，把**所有**相关集合一起列出来对齐：
> `_INTERACTIVE_CREATE_BY` / `_AGENTIC_CREATE_BY` / `_MAIN_PERSONA_CREATE_BY` /
> `allow_outbound`。一个值在某一处算主人格、在另一处算子代理，就是 bug。

**🔴 五、方法论：判分器与被测对象共用一个 core 时，超时会伪装成能力缺陷**

`eval/agent` 的 bot-judge 打的是同一个运行中的 core。批量跑完后 provider 仍在排队，
判分请求单次 90s 超时被静默记成 FAIL——实测 **6 例假失败**（同一 prompt 事后复核
3/3 PASS）。同理，基准若与一次性数据迁移并行，延迟类断言会集体撞上限。

> 报出的失败先分三类再动手改代码：**真失败 / 判分器抖动 / 环境争用**。
> 分类手段：① 失败原因里带上实际调用的工具名（`must_call_any` 现在会报 `called=[...]`）；
> ② 用同一 prompt 单独复跑判分器；③ 单请求隔离计时。
> 本次三类各占一部分——先分类，避免为了「修」判分器抖动而把正确逻辑改坏。

## 12.23 改完代码的自查清单

1. 类型：无 `try/except` 兜底（除不可信外部输入）、无 `cast`、无 `type:ignore`、无 `getattr/
   dict.get` 兜底、无 `Any`（含 `dict[str, Any]`），参数返回值与运行时变量类型可追踪。
2. 异步：可能阻塞的都 `async def`，CPU 密集走 `to_thread`/线程池，没在事件循环里同步跑。
3. AI 总开关：新加的 AI 初始化/定时任务/建表/HTTP 面都查了 `enable`。
4. 状态：新加的进程内存状态知道多实例不共享；没碰 IngestionWorker 的独立线程禁区。
5. Bot：取 `_Bot` 用 `WS_BOT_ID`；需要 `Bot` 的地方没传裸 `_Bot`。
6. 历史/记忆：截断保留 ToolCall/ToolReturn 配对；记忆改动没踩 D-12 到 D-19。
7. 注释：`#` 注释 ≤2 行、每行 ≤88 字，精简直白。
8. 输出链路：新「打回/熔断」挂 `output_gate.pre_send_gate`，呈现变换挂 `send_chat_result`；
   `ooc_check=False` 仅限已过 gate / 重说产物；框架层文本人格中性（§1.9）；词库加词先过规范化
   碰撞 + 误杀回归；尖括号假阳性集（比较式 / 泛型 / 邮箱）与 br 非法一并锁（§12.22 / §7.12）。
   新分类器词 / 规划提示 / 用户可见兜底不得绑某个角色口癖或某个业务垂直。
9. 防线改动：注入/出戏/假完成相关的正则或词库改动，坏样本（eval inj_*/adv_*）与好样本
   （良性误杀集）**两个方向都要跑**（§12.22b）；处理用户文本的标注函数保持幂等。
10. 交互脚手架（§12.22d）：C-1 到 C-4 只对交互式主 Agent 生效；判据只用结构/语言学范畴、
    绝不塞评测载荷词；改动跑 `tests/test_interaction_scaffold.py` 双向锁。
11. 文档：改了核心机制，回头同步对应章节（源码是唯一事实源，但导航别让它过期）。
12. 套件 / 启动顺序（§12.22h）：新套件的 `init_step` 没有和 `_INIT_STEPS` 撞同一个
    bring-up；以注册表为判据的门区分了「用户关了」与「还没装」并 fail-open；
    按 `create_by` 分流的四个集合口径一致。
13. 每轮注入的 prompt 片段（§12.22h）：和人设卡拼起来通读过，没有叠加出「可以不办事」；
    调语气的档位都带履约地板；没有依据（未打分 / 无数据）时不注入。
14. 单测全绿不等于没回归：碰了装配 / 闸门 / 每轮注入 / 启动顺序的改动，跑一轮
    `eval/agent` 群聊基准并与上一份报告逐例对比（`--concurrency 1` 排除争用）。
15. 新的当轮 user 侧句子写在 `control/lines.py` 再 import。不在闸门旁边再抄一份，
    也不把「什么时候插入」做成提示词组字段（§1.11 / §6.7.3）。

## 12.25 HTTP 流式 Agent API（2026-08-26）

生产面 `POST /api/v1/agent/chat/stream`（包 `ai_core/http_agent/`）：

- **禁止**调用 `handle_event`（会进命令匹配 / `_Bot.queue` / 适配器黑白名单）。只走
  `msg_process` + H00/A 轨 + **`run_passive_interactive_chat`**。
- **H01 / 长度 / 预算**在共用被动入口内，不要在 bridge 再手搓一套。
- 独立限流槽，**不**占 `handle_ai._ai_semaphore`；断连必须 `finally` 还槽。
- Session 私聊：`HTTP_AGENT:{bot_id}:{key_id}_{client_session}:private:{user_id}`
  （多钥不共享 Agent）。群聊：`HTTP_AGENT:{bot_id}:g_{client_session}:group:{group_id}`
  （同 bot_id + session + group 共享；`group_id` 是房间口令）。
  同 `user_id` 多钥仍可能共享预算 / `USER_GLOBAL` 记忆 / 好感。
- 出站是否流式由入口参数 ``outbound_stream`` 决定，与 pydantic-ai ``node.stream()``（TTFT/TPS）正交。
  HTTP 默认 True；IM 默认 False。loop 只看这个开关，不 ``isinstance(CaptureBot)``。
  Bot 上流式钩子默认 no-op（等完整 TextPart）；CaptureBot / 未来流式 IM 覆盖。
- HTTP 用量 ``chat_type=Http_Chat``（``HTTP_STATS_CHAT_TYPE``），与 IM 的 ``Chat`` 分开。
  ``create_by`` 仍是 ``Chat``（工具装配 / 话术门与 IM 相同）。
- v1 SSE 只有 `run.start` / `text` / `attachment` / `run.done` / `run.error`（无 tool/thinking）。
- v1 同 session **抢答**：新流 `register_run` 后 `cancel_session_runs(..., except_run_id=自己)`，
  先到的 SSE 应 `run.done cancelled`。`on_busy=queue` / shield 还没做。
- 关闸 / 鉴权 **先于** 读 body；实读字节计数 cap（缺 `Content-Length` 也算）。
- 鉴权封禁：公网按 IP；loopback/私网按 Bearer 哈希，避免 nginx 一把封死整条代理。
- 上行 `images[]` 只收 `data:image` / `base64://`，禁止 URL（Bearer 面 SSRF）。
- AI 总开关关：启动时不挂 `agent_router`（再开需重启）。已挂上后关掉 AI 仍 404。
  `enable_http_agent_api` 关闸是运行时 404，路由仍在。Admin 建钥两开关都无关。
  客户端对接：[`docs/HTTP_AGENT_API.md`](../../../../docs/HTTP_AGENT_API.md)。

## 12.24 认知枢纽（2026-08-16）

- **ACL**：从公共枢纽展开本群事实必须 `AIMemEdge.get_for_entities` + 本轮唯一 `scope_key`。
  禁止 SELECT 其它 `group:` 再内存丢弃。私聊只看见 `user_global:`，看不见任何群边。
  WebConsole `GET /api/cognition/nodes/{id}` 必须走 `node_visible_to`（与 `search` 同一套），
  空 `owner_user_id` 不得泄露 `OWNER_REQUIRED` 节点。
- **身份**：完整匹配才连；**先查已有枢纽**。枢纽是 `world:{插件}:{正式名}`。
  跨插件同名（「深渊」）各建一颗，聊天歧义不猜；只有别名全球唯一属主时才并进那颗。
  知识来源（插件/手动/网页搜索 query/`attach_article`）零命中且过门才建：可索引、无句读、
  长度上限。群聊抽取只连绿线、**禁止**从闲聊新建 `world:`。说话人不连公共层
  （摄入与 `scan_entities_to_world` 都跳过 `is_speaker`）。
  合词（独立段失败）不挂。没 tag / 没本插件 alias / 没 `entity` 字段的标题跳过。
  插件写知识时**已经知道主语就填 `entity`**，不要指望核心从「名字-栏目」猜。
  `skill_doc` / 无 title 图片项跳过。**不要**为某个业务域写栏目词表或猜分隔约定。
  未登记且含切词符、又不是标题独立段的 tag 不当正式名。索引页跳过只进
  `skipped_unresolved` 计数，不要每条打一条「无法解析正式名」。
  展开排序只用本群 `list_world_canons_in_scope`（SQL 必须带本轮 `scope_key`）和本群
  词汇映射；禁止域词表。全 0 就并列，不得偷选一颗。
  ASCII 枢纽 title 的 SQL 查找必须 `lower(title)`，只写 `title == norm` 会对不上库内大小写。
  `lookup_surface` 无歧义命中用 `canonicals[0]`；歧义时用 `canonical_for(plugin)`，
  禁止用「标题相同」跨插件合并。
- **启动**：挂载在 READY **之后** `create_task`，失败不挡聊天。不要放进 `_INIT_STEPS`。
  重建必须后扫 `source=agent`；启动扫描里 Agent 文只挂已有枢纽，标签 `hub:{正式名}`。
  控制台 rebuild 先拍 Agent/网页挂件再回挂，禁止只删 `world:` 导致运行时枢纽蒸发。
  启动扫描与控制台 rebuild 共用一把挂载锁，避免互踩。
- **正文**：不进 `aicognode` / `aicogattachment`。插件文不复制进 `aichunk`；全文走 `kb_`。
  选定全文只 inline `kb_plugin:` / `kb_kbdoc:`；`to_` 只出现在路径卡，必须走 `read_handle` 属主 ACL。
- **点名**：先剥枢纽名，剩余句把「的」当分隔；「介绍一下X的技能」应点到技能文，不是概要。
  只问正式名不附全文。同 slot 两篇也不附。
  栏目只有「细则 / 资料 / 补充 / 概要」，点名靠标题/标签剩余段，**禁止**在核心维护域词表。
  ASCII 点名**和 slot 关键字**都走词边界；CJK 允许标题含剩余段。挂件标题必须剥掉 SQL 的「 - 第N段」。
  路径卡本群事实必须 `wrap_untrusted("memory_recall")`。
  控制台 JSONL 导入 `import_manual_knowledge` 成功后必须按 `doc_id` 再挂，不能等下次启动。
  节点列表用 `list_for_nodes` 一次取出，禁止每个节点 `list_for_node`。
- **写入**：原库写完后走 `remember(MemoryWrite)` 登记节点，禁止再直接 `sync_node`。
  `web_search` / `web_fetch` ≥40 字必须**同步**落 FileOS（当轮 `search_cognition` 才能命中）；
  不要把 live web 塞进联邦检索。Agent 不能改 plugin/manual；只能覆盖 `source=agent` 且 `kbdoc:` 的篇。
  web 可写行换标题新建，禁止把 `to_` 当成 kbdoc 覆盖。
  进度类事实留记忆边，不要写成公共文章。
  落盘弱挂用搜索 query：先查已有枢纽，过门才建；禁止拿工具名 / `<search_results>` 当标题。
  整页 SERP 只留规则摘要（FileOS `summary` + 挂件），下次用原 query 走 `search_cognition`。
  群关系/进度留记忆边，不要升级成公共层的边。
- **回想**：片段占满 limit 时仍展开 query 点名的枢纽。别名表没有的正式名，按已挂载枢纽
  title 精确匹配（不子串；同名多插件不猜）。点名枢纽先于本群偶发枢纽，避免 cap 只剩聊过的名字。
  专名对得上的知识条留名额，不能被片段路整表挤掉。高置信帽按 kind 计，不按融合下标。
- **门面**：不要改 `search_cognition → List[CognitiveHit]` 把路径卡塞进返回类型。
  `expand_hub` 外层 fail-open 用独立 i18n `cognition_expand_fail`，不要复用 mount_fail。
- **A 线旧口径**：跨 kind 自动 RELATED 的 0.92 方案**已被收窄为完整匹配**（T5），
  不要按旧计划做向量互链。

## 12.26 APScheduler 与后台主动出站的 ContextVar 隔离（2026-12-10）

- **根因**：APScheduler 的 `AsyncIOScheduler.wakeup()` 通过 `loop.call_soon_threadsafe` 唤醒，并用 `loop.call_later` 接力下一次唤醒。如果前台对话轮次（`InboxTurn` 已绑定到 `ContextVar`）内调用 `scheduler.add_job()`，这份 `Context` 会被定时器链永久捕获，传给此后所有定时任务（Autonomy / Heartbeat / Kanban / 定时提醒），导致跨群误挂旧消息 `reply`，并共享同一个 `InboxTurn.bubbles_sent` 配额（满 4 条后后续播报全部被 `send_chat_result` 丢弃）。
- **四层防线（后续改调度或出站不得破坏）**：
  1. `gsuid_core/aps.py`：`_GsScheduler.wakeup()` 与 `_start_timer()` 均显式传 `context=contextvars.Context()`；`_GsAsyncIOExecutor._do_submit_job()` 在空 `Context` 中调用父类，保证每个定时协程都在干净上下文中创建。
  2. `kanban_executor.execute_ready_tasks`、`capability_agents/runner.run_capability_agent`、`background_tools._deliver_background_result`、`proactive/emitter.emit_proactive_message` 入口均走 `detached_turn_scope()`，脱离前台轮次与 `OutboundBinding`。
  3. `delivery.py::_resolve_applicable_turn`：带 `proactive=True` 或 `turn.session_id != ev.session_id` 时一律忽略 `current_turn()`；`_send_reply_plan_groups` 返回真实 `bool`（至少发出一组才为 `True`），不再无条件返回 `True`。
  4. `emit_proactive_message`：检查 `delivered = await send_chat_result(...)`，若 `delivered is False` 立即返回 `False`，不写 `record_outbound`、不写主会话 `proactive_emission`、不记 C8 / 手账；若调用方提前构造了缺 `bot_self_id` 的 `Bot`，在 `resolve_event_session_identity(event)` 后自动把补齐的身份回填到 `bot`。
