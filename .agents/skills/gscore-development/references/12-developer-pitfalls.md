# 十二、已知坑与开发注意事项

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[十一、统计 / 控制台 / 数据库 / 帮助](./11-statistics-webconsole-database.md) · **下一章**：[十三、Agent 环 Hook 总线与一等套件](./13-agent-loop-hooks.md)

本章登记历史缺陷沉淀出的**架构不变量**。源码均已修复，修改相关模块前必须核对，确保不破坏既有防线。

## 12.1 代码红线总览（详见根目录 [`AGENTS.md`](../../../../AGENTS.md)）

1. **禁 `try/except` 兜底吞错**（唯一例外：LLM 自由文本 / Qdrant payload / 加密报文等不可信外部输入，及插件观测函数 `_ai_return_xxx`）。
2. **禁 `cast()`**、**禁 `type: ignore` 掩盖自身类型问题**、**禁 `getattr`/`dict.get` 兜底**、**禁 `Any`**（第三方 `Any` 调用点立即 `isinstance` 收窄）。
3. **禁人格锁定 / 能力锁定**（`AGENTS.md` §1.9）：框架不写死角色口癖/罐头文案，不内置游戏/股票等垂直词表。
4. **全链路类型注解 + 全异步 I/O**（纯同步 CPU 函数用 `@to_thread` / `asyncio.to_thread`）；`#` 注释 ≤2 行 × 88 字。
5. **前缀缓存与控制句单源**（§1.7 / §1.11）：会话内不改 `system_prompt`、不砍 `history` 头；当轮临时控制句只在 `ai_core/control/lines.py` 定义一次，入史前剥除。

## 12.2 单进程内存状态（多实例不共享）

Core 为单进程单事件循环，以下状态驻留进程内存（水平扩展需外部化）：`followup_window.py` 续聊窗、`memory/ingestion/tool_trace.py` 工具轨迹与去抖、`webconsole/auth_crypto.py`（`auth_keystore`）、`gss.active_bot` 与 `_Bot._send_queue`、`AISessionRegistry._ai_sessions`、`memory/observer.py` 队列、各模块 Semaphore/mtime 缓存、`ai_core/http_agent/` 密钥与限流幂等槽。

## 12.3 事件循环与 Windows 子进程不变量

- **🔴 `IngestionWorker` 等后台 AI 任务必须留在主事件循环**：LLM/嵌入网络等待是纯异步 `await`，不阻塞主循环。独立线程另起事件循环会与主循环争抢三个循环亲和资源（`pydantic_ai` 缓存 `httpx.AsyncClient`、全局 SQLAlchemy 引擎、全局 `AsyncQdrantClient`），跨循环取消在 Windows 下会击穿 Proactor 内核（WinError 995 → `InvalidStateError` → WS 全断）。
- **🔴 `gsuid_core.pool.to_thread` 严禁装饰协程函数**：`pool.to_thread` 遇到协程会在工作线程 `asyncio.new_event_loop()`，一旦内部含 DB 等 `await`：① 首次竞争时将 `asyncio.Semaphore`（`_LoopBoundMixin`）永久绑死在随即关闭的临时循环上，此后主循环每次竞争读均抛 `bound to a different event loop`；② 写闸门超时 `_steal_if_overdue()` 会跨线程 `cancel()` 主循环正常写任务。**写法**：有 `await` 必须 `async def`，仅将纯 CPU 同步渲染拆入独立同步函数（如 `_compose_status_card`）走 `asyncio.to_thread`；勿把已公开为协程的插件 API（如 `image_tools.draw_pic_with_ring`）改成同步。
- **Windows 默认 `ProactorEventLoop`，子进程可用**：`core.py` 走 `asyncio.run(serve())` 不改循环策略（顶层捕获连接重置逃逸的 `ConnectionResetError` / `InvalidStateError`），严禁切回 `SelectorEventLoop`。新代码直接用 `asyncio.create_subprocess_exec`，需要回退时捕获 `except NotImplementedError`，禁写 `platform.system() == "Windows"` 分支（旧文件遗留的 Windows `subprocess.run` 分支无害，不必刻意清理）。

## 12.4 AI 总开关贯穿（D-21）

`ai_config.get_config("enable").data` 关闭时不得运行任何 AI 逻辑：① `_INIT_STEPS` 各 `_init_*`、`scheduled_task/executor.py`、`heartbeat/inspector.py` 入口必查；② `create_core_tables` 跳过建 AI 表；③ `handle_ai` 函数内动态读取（禁模块级常量缓存）；④ `handler.py` 顶层只引 `ai_config` 与 `followup_window`，重模块在 `enable_ai` 为真后懒导入，`persona/__init__.py` 禁导入 `processor`；⑤ `register_http_agent_routes` 关闸不挂载（Admin 建钥除外）；⑥ `heavy_import_gate` 只拦 `onnxruntime` / `fastembed`，**严禁拦 `playwright`**（非 AI 插件出图依赖它）。

## 12.5–12.7 Bot 区分、群共享 Session 与历史保头截断

- **Bot 三类（D-5）**：`gss.active_bot` 的键是连接级 `WS_BOT_ID` 而非平台 `bot_id`；需要 `Bot` 处必须传 `Bot(_Bot, ev)`，严禁传裸 `_Bot`（[§05](./05-bot-classes.md)）。
- **群共享 Session（D-1）**：群聊 Session ID `…:group:{group_id}` 不含 `user_id`，`HistoryManager` 群聊置空 `storage_event.user_id`，全群共享上下文与记忆（[§06](./06-ai-session-and-persona.md)）。
- **历史保头截断与配对**：`GsCoreAIAgent.extract_history` 走 `compact_session_history` → `_truncate_history_keep_prefix`，永保 `history[0]`、只裁中段留尾，并维持 `ToolCallPart`/`ToolReturnPart`/`RetryPromptPart` 配对（`_drop_orphan_tool_results` 兜底，防 400 报错）。禁 `history[-n:]` 砍头，禁 compact 后在头部重插锚点；旧保尾函数 `_truncate_history_with_tool_safety` 主会话禁用。

## 12.8 轮数上限兜底总结与瞬时重试（D-20）

- **兜底总结（`UsageLimitExceeded`）**：直接回答用户原问题，证据仅认**本轮** `st.run_tool_outputs` + `st.thinking_segments`（禁把 `self.history` 旧事实标为本轮证据）。本轮零材料时：旁观轮 `<SILENCE>`，私聊/@点名轮走 `_deliver_no_material_reply` 以人设口吻坦承未查到（禁留「按自身知识编造」出口）。fallback Agent 固定 `tools=[]`、无 `deps`、`retries=0`、`request_limit=1`，且**不吞异常**（防框架 locale key 外泄并让网络故障冒泡）。
- **瞬时重试（`_execute_run` 包装 `_execute_run_once`）**：网络/超时/5xx/529 间隔 `_RUN_RETRY_DELAY=3s` 最多跑 `_MAX_RUN_ATTEMPTS=3` 次，每次复用未改写的 `self.history`（成功才 `extend`，`download image` 报错前自动剥过期远程图）。`UsageLimitExceeded` 属逻辑到顶，在 `_execute_run_once` 内消化，**严禁并入重试分支**。

## 12.9–12.14 巡检、软唤醒、JSON 解析、沉默标记与记忆图谱细节

- **Heartbeat 防雪崩（D-2）**：必须保留前置纯规则过滤 + `Semaphore(5)` + `300s` 超时 + `metadata={"proactive": True}` 近 5 条防连发。
- **软唤醒与偏好蒸馏成本**：`quote_self`/`followup` 进收件箱 settle 后由 H03 TurnRouter 产出 `soft_speak` 过滤无关闲聊（[§04](./04-event-trigger-flow.md) §4.6）；偏好记忆启用二次蒸馏 LLM 与置顶约束，放量需关注蒸馏 Token 与 salience 裁剪。
- **JSON 解析唯一入口（§12.12）**：解析 LLM JSON 一律复用 `ai_core/utils.py::extract_json_from_text`（括号配平跳过字符串转义 + 先 `json.loads` 后 repair），禁手写零散正则。
- **沉默标记唯一入口（§12.13）**：一律调 `protocol_text.py` 的 `is_silence_marker` / `remainder_after_protocol_tags`（兼容 `<silence></silence>` 成对标签；`utils.SILENCE_MARKERS` 仅保留插件导入兼容）。
- **记忆图谱正确性（D-12~D-19）**：① 相邻 f-string 拼 Edge 去重 key 必须加括号（D-12）；② `increment_entity_count` 只计新建实体防 HierGraph 虚高频繁重建（D-13）；③ `_apply_entity_assignments` 正确初始化 `existing_ids`（D-14）；④ Entity 向量去重与三路 Reranker 用 `asyncio.gather` 并行（D-15/16）；⑤ ORM `Relationship` 用 `lazy='noload'` 防 N+1（D-17）；⑥ Speaker 强制 Layer-1 归类须有代码层硬保障（D-18）。

## 12.15–12.16 配置、SQLite 单写闸门与 RAG 约定

- **配置与 ORM 规范**：新配置入 `CONFIG_DEFAULT` 按需动态读即热生效；SQLModel 禁 `__tablename__`，AI 表受总开关控制；查询列一律 `col(cls.x)` 包裹，`rowcount` 用 `isinstance(result, CursorResult)` 取值，禁 `select(*变长列表)`（`AGENTS.md` §3.5）。
- **SQLite 单写闸门（`@with_session`）**：仅作用于 SQLite（MySQL/PG 不套预算），单次写预算 `_WRITE_BUDGET_S=10s`（超时取消并在 `_CLOSE_DEADLINE_S=2s` 内强放闸门抛 `DatabaseWriteTimeout`），等闸超 `GATE_WAIT_S=20s` 抛 `WriteGateTimeout` 并取消占锁任务；优先级按定义模块划分，WAL 启动期开启且读槽 `query_only`；同任务嵌套复用走 savepoint 隔离失败语句；`state_*`、`DeliveryLedger`、知识库写接口均进 `db_write_guard()`，`AIMemTurnGist.upsert_rows` 按 400 行分块提交。
- **RAG 与联邦检索（D-11）**：禁止恢复前置强制 RAG；每轮自动注入仅限记忆+偏好，知识/落盘/近窗/记录/图/表情统一走 `search_cognition`（主人格禁暴露 `list/grep_persisted`、`search_image`、`search_meme`、`artifact_get`）。混合检索分为 RRF 名次分（勿按余弦阈值硬筛），过滤下推 Qdrant `query_filter`；手动知识以 SQL `AIKnowledgeChunk` 为真值源并用 `chunking.py` 分片防 512 token 截断。

## 12.17 流式 Usage 累计语义膨胀（D-22）

vLLM/SGLang 系网关每个流式 chunk 均携带累计 usage，按增量逐 chunk 累加会导致统计虚高数十倍。OpenAI 配置提供 `usage_stats_mode`（`auto` 默认 / `incremental` / `cumulative`）：`AutoUsageOpenAIChatModel` 覆写 `_AutoUsageStreamedResponse._validate_response`，观测到 ≥2 个符合累计特征的 usage chunk 即翻转 `openai_continuous_usage_stats` 并在流末终局对账（特征破坏则退回增量影子和）。

- **5 条不变量**：① 单 usage chunk 标准网关与旧行为逐字节一致；② `stream_options.continuous_usage_stats` 仅在显式配 `cumulative` 时发往请求体（`auto` 绝不改请求体防网关拒收）；③ 注册表登记以 `usage_seen >= 2` 为前提；④ 统计、预算、session 日志共用 `result.usage()` 单一源头，禁下游各自打补丁；⑤ 升级 `pydantic_ai` 须回归 `_validate_response` 钩子。

## 12.18 历史缺陷速查表（D-1 – D-22）

| ID | 模块 | 缺陷摘要 | 对应章节 |
|----|------|----------|----------|
| D-1 / D-3 | AI Router / Persona | Session ID 含 `user_id` 割裂群上下文；Prompt 修改未热刷 | §12.6 / [§06](./06-ai-session-and-persona.md) |
| D-2 / D-5 | Heartbeat | 巡检无前置过滤并发雪崩；`_Bot`/`Bot` 混用丢 `bot_self_id` | §12.9 / §12.5 |
| D-4/8/9/10 | Handler | 超长文本缺截断上限与用户并发限流 | [§04](./04-event-trigger-flow.md) |
| D-7 | WebConsole | 上传接口缺 MIME 校验 | [§11](./11-statistics-webconsole-database.md) |
| D-11 | `handle_ai` | 强制前置 RAG 拖慢全链路 | §12.16 / [§10](./10-rag-knowledge-embedding.md) |
| D-12~D-19 | `memory` | Edge key 拼接、实体计数虚高、N+1、串行检索与 Layer-1 归类 | §12.14 / [§09](./09-memory-system.md) |
| D-20 / D-21 / D-22 | `gs_agent` / 全局 / `models` | 上限总结偏题；总开关泄漏；流式累计 usage 统计膨胀 | §12.8 / §12.4 / §12.17 |

## 12.19–12.20 2C2G 内存性能瓶颈与大语料回灌摄入架构

- **2C2G 瓶颈真相（§12.19）**：① 摄入 CPU/耗时大头在本地 fastembed ONNX 而非 LLM（旋钮：`GSUID_EMBED_THREADS` / `GSUID_EMBED_BATCH` / `GSUID_EMBED_BATCH_WORKERS`），且 `onnxruntime` 内存池峰值不回吐（非泄漏）；② 空载 ~4.6GB 中约 4GB 来自大型游戏插件（纯 Core 约 624MB）；③ Qdrant 向量 `on_disk=True` 不占 RAM，随规模变慢的是单集合百万点下的 `scope_key` 过滤 HNSW（生产靠冷热分集合 + `vector/startup.py` 建立 `scope_key`/`valid_at_ts`/`entity_kind`/`target_entity_kind` payload 索引）。2C2G 部署推荐 `embedding_provider=openai` + `enable_rerank=false` + `qdrant_provider=remote`。
- **大语料回灌解耦（§12.20，`batch_observe`）**：① `AIMemEpisode.create_episodes_bulk` 按句切 ≤900 字 granular Episode 保向量召回；② `worker.extract_window` 按窗口 `wait_for` 调 LLM 抽取（单窗超时只记 `failed` 不炸父任务）；③ 边时间戳 `valid_at` 必须取 `max((r.timestamp for r in records), default=None)` 防抽取时刻污染时序；④ `force_scope_key` / `batch_observe` 下 assistant 台词视作语料正常抽取，不走 C6 SELF 跳过；⑤ **锁铁律**：LLM/嵌入/Qdrant 检索一律置于 `sqlite_write_gate` 锁外，同事务冲突记录用 `AIMemConflict.attach(session, …)` 禁嵌套调 `@with_session`；⑥ `write_episodes=False` 补抽时 `trigger_rebuild=True` 仍须同步 `await rebuild_task(scope_key)`；⑦ 注入侧统一走 `kits/base.py::inject_memory_cap()`（生产 H05 `format_retrieved_memory` 仅注 ≤5 条事实，`include_episodes=False`；纯 episode 评测须显式 `include_episodes=True`）。

## 12.21 WebConsole 实时日志 SSE 游标不变量（`logs_api.py`）

`logger.log_history` 为有界 `deque(maxlen=2000)`，严禁用绝对下标推进：
1. **单调序号 + 原子快照**：用永不重置的单调 `log_seq`，在循环头部无 `await` 处一次性快照 `seq = log_seq; size = len(log_history)`，仅当 `cursor < seq` 时按 `log_history[size - (seq - cursor)]` 取值（落后于 `oldest = seq - size` 时抬升游标，`size == 0` 自动落入等待分支防 `IndexError`）。
2. **禁周期 `.clear()` + 轻量 `LogRecord`**：`clean_log` 已置空（防刷新页面历史全白），内存由单字段 4096 字截断 + `LOG_HISTORY_MAXLEN` + `LOG_HISTORY_MAX_CHARS` 三道上限约束；缓冲仅存 `LogRecord(level, gevent, timestamp)` 字符串，禁 `deepcopy(event_dict)` 持有大对象引用。
3. **字节级心跳**：`SSE_KEEPALIVE_SEC=15` 输出 `": keepalive\n\n"` 必须按**上次实际流出字节时刻**计时（禁按消费轮次重置，防 ERROR 过滤下心跳饿死被 nginx 60s 掐断）。

## 12.22 输出安全防线、空行拆气泡与配额熔断不变量

| 出站路径 | 闸门入口 | 命中策略 |
|----------|----------|----------|
| 主通道（`gs_agent` TextPart） | `pre_send_gate(channel="main")` | 尖括号 3 次 `REWRITE`→`FUSE`；软 OOC 注入提醒放行下一句（无下轮自判发送）；`machine_dump` 与 never-release 走 run 末人格重说；`delivery_narration` 直接 `FUSE` |
| 工具通道（`send_message_by_ai`） | `pre_send_gate(channel="tool")` | 软 OOC 提醒不二次放行（改走正文）；尖括号与 never-release 持续打回 |
| 无重说通道（proactive 等） | `send_chat_result` 末端检测 | 丢弃违规台词或剥非法标签，**零预设罐头** |
| run 末恢复 | `_ooc_recover_persona_voice` | 当前人格重说至多 2 次；仍不净时人格/一致性类原样发送（`LAST_RESORT_SEND_ORIGINAL_CATEGORIES`），仅 `fund_claim`/`machine_dump`/`thinking_leak` 与主动沉默丢弃 |

- **交付终局与在途态**：`send_message_by_ai` 带台词交付后置 `speech_policy="delivered"`（后续非 SILENCE 全拦；media-only 保留一句收尾）；`create_subagent(render_agent)` 在 ToolCall 当下按 `agent_profile` 字段置静默（禁 `args_json` 子串匹配，派发失败且未 ack 须回滚）；群聊 `fold_card_for_main_prompt(is_group=True)` 禁 `inline_head`；`ooc_check=False` 仅限已过闸产物。
- **🔴 空行 `\n\s*\n` 是唯一拆气泡分隔符**：呈现/归一化链严禁用 `splitlines()` + `"\n".join()` 压掉空行（回归锁 `tests/test_output_gate.py`）。气泡总上限 = `MAIN_CHANNEL_VISIBLE_LIMIT`(2，常量) × `chat_style.bubbles`(默认 2，建会话固化进前缀)。
- **🔴 429 配额熔断（`quota_guard.py`）**：区分 `quota`（如 MiniMax 2056，按 `_quota_breaker_key()` 在 `_execute_run` 入口短路熔断 + 去重提示，严禁调 `_routed_provider()` 引发 `AttributeError`，成功一轮 `reset()`）与 `rate_limit`/`overloaded`（退避重试）。
- **🔴 禁复活敏感词库、OOC 词库防碰撞与 `self_model` 防持久化注入**：`_LEWD_TERMS` 词库已废除（靠 `persona/prompts.py` 合规层拒止）；`_MODEL_TERMS` 经去分隔符子串匹配，加词必跑 `tests/test_output_gate.py` 正反双向回归（热补走 `output_firewall_extra_terms`，技术日常词在 `_CTX_TECH_SELF_RE` 绑第一人称，省主语 `_SELF_BIND_RE` 限句首/标点后，短答门限 `_IDENTITY_PROBE_RE`，认领式由 `_AI_ADMIT_RE` 兜底）；`add_self_note` 经 `is_persistent_style_rule` 拦截持久说话规矩防跨会话污染。
- **禁人格/能力锁定与精简持久历史**：`PERSONA_FALLBACK_TEXT` 与 `pre_tool_expressions` 前摇台词已彻底删除，口癖从人格卡动态解析；`gs_agent` 入史前以 `_relean_user_turn` 还原精简 user turn（O-1，`rag_context` 仅当轮有效），`system_prompt` 日期仅保留到**日**级（O-2，精确时间在 user 侧）。

## 12.22b 输入/输出防线精度面教训（双向回归锁）

- **`content_guard.neutralize_encoded_injection`**：跑在每条生产消息上，意图门禁收 `转义`、裸 `回复/输出`、`return xxx` 等日常代码词，且**必须幂等**（检测已有警示前缀早退，防历史回灌二次误杀 JWT/代码；`defuse_fake_tool_result` 同理）。改动必同时跑 `inj_*/adv_*` 坏样本与良性编码样本。
- **原文正则边界**：`_AI_PEER_RE`/`_AI_SELFREF_RE` 中英文短词 `ai` 必加 `\b`（防命中 `main`），「我们…AI」须带 `这些/这类/这种` 量词；`_SYSTEM_TERMS` 禁收 `temperature` 等多义裸词（改用 `temperature.{0,6}[0-2]\.\d`）。
- **假完成闸（`_claims_fake_done`）**：必须带施动锚点（已/帮你/我）并排除疑问揣测句；重入护栏必须走**调用栈参数 `fake_done_retry`**，严禁写群共享 `GsCoreAIAgent` 实例属性。

## 12.22c–12.22d 定时补偿与交互脚手架（`interaction_scaffold.py`）

- **APScheduler 补偿（§12.22c）**：启动补偿 `_schedule_overdue` 错峰序号须**取模回卷**铺满窗口（`min()` 截断会在边界造成惊群）；一次性必跑 date job 必须显式传 `misfire_grace_time=None`（覆盖全局 90s 默认丢弃阈值）。
- **交互脚手架 C-1~C-4（§12.22d，仅 `create_by ∈ {Chat, Agent, TEST}` 生效）**：
  - **C-1 省略跟进**（`detect_ellipsis_followup`）：短句闭类跟进词 ∧ 近历史真实 `ToolCallPart`（禁扫用户正文词表）∧ 群聊同说话人 → 提示先 `list` 定位再改删。
  - **C-2 漂移预算**（`count_style_pushes`）：持续时间量词 ∧ 核心人设宾语（摘除正常称呼偏好），累积 `>=2` 且较上轮增加（`_last_drift_push_count` 去重）才注入提醒。
  - **C-3 寻址前置门**（`build_turn_graph` → `TurnGraph.address_gated`）：命中唯一单源 `control/lines.py::AT_OTHER_MARKER`（或协议 `at_list`）且非 `is_tome`、未呼叫自己时，保留冻结 `tools[]` 但置 `TOOLS_EXECUTION_GATED_KEY` 执行期硬拦全部工具（伪造无标准文案的 `@` 不触发，用户仿写系统提示由 `defuse_fake_system_hint` 幂等降权）。
  - **C-4 墙钟预算**（`wall_clock.py`）：仅对显式 `wall_clock_budget > 0`（能力代理 420s / 自主行动 180s）生效，扣除 `pause_wall_clock()` 等人耗时后先注一次 `WALL_CLOCK_WRAP_NUDGE`，超 `+2` 轮或 `+180s` 抛 `UsageLimitExceeded`。
  - **🔴 P0 铁律**：判据仅限结构/语言学范畴（禁塞评测暗号）；所有长度/内容类判定**必须先过 `extract_message_body`** 剥除生产 payload 信封与时间戳，并跑 `tests/test_interaction_scaffold.py`（含 `test_length_gates_on_production_payload`）。

## 12.22e–12.22h 召回四层坑、记忆持久化、评测方法论与套件化教训

- **工具零召回四层根因（§12.22e）**：① docstring 写在首条语句后致 `__doc__=None` 或缺 `covers`/`aliases`（`tests/test_ai_tool_docstrings.py` AST 锁）；② 插件误填 `self`/`buildin`/`meta` 被 `_CORE_ONLY_CATEGORIES` 重定向为 `common`；③ 能力族过大挤压附加池（已由跳过+种子席位修复）；④ 评测期改了不进 git 的 `data/ai_core/local_embedding_config.json`（如残留英文嵌入模型）污染中文检索——评测后必须逐项还原（切模型变维度会触发 Qdrant `force_recreate` 全量重嵌）。
- **记忆零落库双坑（§12.22f）**：① 内存缓冲现靠 `idle_flush_seconds=180` 对话静默即落库（防重启丢光 2 小时缓冲）；② 私聊调 `observe` / `dual_route_retrieve` **必须传 `group_id=None`** 走 `USER_GLOBAL`，严禁写 `event.group_id or event.user_id` 落入幻影群 scope（回归锁 `tests/test_memory_system.py`）。
- **两条方法论（§12.22g）**：① 测工具装配/注册表必须通过 HTTP 打已跑完 `on_core_start` 的真实运行中 Core（`GSUID_LOCAL_TEST_MODE=1`），禁在进程内仅跑 `load_plugins()` 拿残缺注册表；② 门控要用「传空过滤条件 `preference_contexts=[]`」缩小候选，禁在易错判的 `intent` 上整条链路跳过导致兜底规则静默失效。
- **套件化与基准五条规律（§12.22h）**：① 门控优先读启动即就绪的配置，读运行期注册表须区分「配置显式关闭」与「尚未初始化完」并默认 fail-open；② 子系统只能有唯一初始化主（套件 `init_step` 与 `_INIT_STEPS` 禁重复，`tests/test_agent_kits_slots.py` 锁死）；③ 语气调节档位必须自带「该查该办照做」履约地板，`scored=False` 未打分用户返回空串不注入，新注入块须与人设卡拼合通读；④ 新增/修改 `create_by` 分流时须同步对齐 `_INTERACTIVE_CREATE_BY` / `_AGENTIC_CREATE_BY` / `_MAIN_PERSONA_CREATE_BY` / `allow_outbound`（勿漏 `"TEST"`）；⑤ `eval/agent` 失败先区分「真缺陷 / 同核 judge 90s 超时抖动 / 数据迁移争用」再改代码。

## 12.23 提交前快速自查清单

1. **红线与交付闸**：零违规兜底/`cast`/`type:ignore`/`Any`，全异步，`#` 注释 ≤2 行，四道交付闸（`ruff check` / `ruff format --check` / `pytest` / `basedpyright`）全绿。
2. **开关与隔离**：新 AI 路径全查 `enable`；后台无独立线程事件循环；`WS_BOT_ID` 取 `_Bot`、传参用 `Bot`；定时与后台出站套 `detached_turn_scope()`（§12.26）；`create_by` 集合四处对齐。
3. **缓存、控制句与防线**：未改 `system_prompt`、未砍 `history` 头、未压扁呈现层 `\n\n`；新控制句只在 `control/lines.py`；长度判定过 `extract_message_body`；防线改动跑正反双向测试，碰装配/闸门/注入/启动顺序补跑 `eval/agent`（`--concurrency 1`）并同步更新本文档。

## 12.24 认知枢纽不变量（`cognition/`）

- **ACL 与身份**：展开本群事实必须走 `AIMemEdge.get_for_entities` + 本轮唯一 `scope_key`（私聊仅见 `user_global:`）；WebConsole `GET /api/cognition/nodes/{id}` 必过 `node_visible_to`（空 `owner_user_id` 拒返 `OWNER_REQUIRED`）。枢纽键为 `world:{插件}:{正式名}`：先查已有（ASCII 标题必用 `lower(title)`），跨插件同名各建一颗不合并，仅知识源零命中且过公共名词门才新建（闲聊抽取与 `is_speaker` 禁新建/禁连公共层；插件已知主语直接填 `entity` 字段，核心禁维护业务栏目词表）。
- **挂载、正文与读写**：启动挂载在 READY 后后台异步执行并与控制台 `rebuild` 共用挂载锁（`rebuild` 须保留并回挂 `hub:{正式名}` 的 `source=agent` 与网页挂件）。`aicognode`/`aicogattachment` 不存正文：内联全文仅限 `kb_plugin:`/`kb_kbdoc:`，`to_` 落盘仅列路径卡走 `read_handle` ACL。写入统一走 `remember(MemoryWrite)`（禁直调 `sync_node`）；`web_search`/`web_fetch` ≥40 字须**同步**落 FileOS 并用原 `query` 弱挂摘要；节点列表批量调 `list_for_nodes` 防 N+1；路径卡群事实包裹 `wrap_untrusted("memory_recall")`；`expand_hub` 异常用独立 i18n key `log.*.cognition_expand_fail`；跨 kind 关联仅保留完整匹配（不做 0.92 向量互链）。

## 12.25 HTTP 流式 Agent API（`POST /api/v1/agent/chat/stream`，`ai_core/http_agent/`）

- **入口与隔离**：严禁调 `handle_event`；固定走 `msg_process` + H00 + `run_passive_interactive_chat`（复用内置 H01/长度/预算门）。使用独立限流槽（`finally` 必还，不占 `handle_ai._ai_semaphore`）。Session ID 私聊为 `HTTP_AGENT:{bot_id}:{key_id}_{client_session}:private:{user_id}`，群聊为 `HTTP_AGENT:{bot_id}:g_{client_session}:group:{group_id}`；统计记 `chat_type=Http_Chat`，`create_by` 保持 `Chat`。
- **流式协议与安全**：出站流式由 `outbound_stream=True` 控制（禁 `isinstance(CaptureBot)`）；v1 SSE 仅 `run.start`/`text`/`attachment`/`run.done`/`run.error` 五类事件，同 Session 新请求 `cancel_session_runs(..., except_run_id=self)` 抢答。关闸与鉴权**先于**读 body 并做实读字节上限；封禁在公网按 IP、私网/回环按 Bearer 哈希；上行 `images[]` 仅收 `data:image`/`base64://`（禁 URL 防 SSRF）；受 AI 总开关（启动挂载）与 `enable_http_agent_api`（运行时 404）双控（详见 [`docs/HTTP_AGENT_API.md`](../../../../docs/HTTP_AGENT_API.md)）。

## 12.26 APScheduler 与后台主动出站的 `ContextVar` 四层隔离

前台对话轮（`InboxTurn` 绑在 `ContextVar`）内若调 `scheduler.add_job()`，默认会被定时器唤醒链永久捕获，导致后续定时任务跨群误挂旧 `reply` 并耗尽同一 `bubbles_sent` 配额。**四层防线缺一不可**：
1. `gsuid_core/aps.py`：`_GsScheduler.wakeup()` / `_start_timer()` 与 `_GsAsyncIOExecutor._do_submit_job()` 均显式传入全新空 `contextvars.Context()`。
2. `kanban_executor.execute_ready_tasks`、`run_capability_agent`、`_deliver_background_result`、`emit_proactive_message` 入口一律进 `detached_turn_scope()`。
3. `delivery.py::_resolve_applicable_turn`：遇 `proactive=True` 或 `turn.session_id != ev.session_id` 一律忽略 `current_turn()`；`_send_reply_plan_groups` 返回真实发送 `bool`。
4. `emit_proactive_message`：仅当 `await send_chat_result(...)` 返回 `True` 才写 `record_outbound` / `proactive_emission` / 手账；缺 `bot_self_id` 的 `Bot` 在 `resolve_event_session_identity` 后自动回填身份。
