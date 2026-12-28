# 七、工具注册表与 Agent 装配

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[六、AI Session 路由与 Persona](./06-ai-session-and-persona.md) · **下一章**：[八、主动发言与任务编排](./08-heartbeat-scheduled-planning.md)

## 7.1 工具注册表结构（`register.py`）

`_TOOL_REGISTRY: Dict[str, Dict[str, ToolBase]]` 按分类存放工具，`@ai_tools` 将 `async def` 包装为 PydanticAI `Tool`：

```python
@ai_tools(
    category="default",
    check_func=None,          # 调用后权限校验（同步/异步），拦截返回错误文案
    covers=None,              # 数据/能力覆盖面 → 进 retrieval_text 与节点 roster
    aliases=None,             # 同义问法列表（须带领域前缀，如 "原神·深渊阵容"）
    visible_when=None,        # 每步可见性谓词 (ctx) -> bool，见 §7.6
    timeout=60.0,             # 单次超时秒数（None 不限时；web_search/fetch 为 100.0）
    background=False,         # 超宽限转后台执行并回灌主会话（自动置 code_callable=False）
    background_grace=5.0,
    approval=None,            # 强制审批门："user" | "master"
    **check_kwargs,
)
async def my_tool(ctx: RunContext[ToolContext], ...) -> str: ...
```

- **智能签名注入**：在原函数模块命名空间以 `get_type_hints` 解析注解，自动注入 `RunContext[ToolContext]` / `Event` / `Bot` 参数并重写 `__signature__`，不暴露给 LLM。
- **工具健康度熔断**：包装层统计连续 `❌` 返回与超时，达阈值临时冻结执行（保持 schema 可见防前缀抖动）；`⚠️` 软校验失败不计入连败。

## 7.1b `run_code`（Monty 沙箱子进程）

`buildin_tools/run_code.py` 按需懒启动 1–2 个 Monty worker 子进程执行模型 Python 脚本（关机钩子回收，崩溃自动替换，无文件系统与网络）。同时挂载于通道核与 `task_basics`。

- **可 `await` 条件**：本轮已暴露、`ToolBase.code_callable is True`、且未被 `blocked_tool_names` 或人格范围剔除。只读工具默认 `True`；`record_put`/`record_append`/`record_update`/`artifact_put` 允许循环批量写入；发消息、出图、委派、`find_tools`、装技能、宿主机命令及带外部副作用的插件工具必须显式 `code_callable=False`（`run_code` 不可自嵌套）。
- **执行边界**：宿主调用仍过原包装层并记入 session log（`tool_call_id` 前缀 `mc_`）；单次上限约 128 次宿主调用、16MB 堆、沙箱纯计算 3s、总墙钟 230s（超时一并取消在途宿主回调）；仅返回最后一行表达式值，`print` 不返回。

## 7.1c 长耗时工具后台执行与共享回灌（`background_tools.py` + `async_delivery.py`）

`@ai_tools` 与 `SV.on_*(..., to_ai=...)` 共用 `register.execute_guarded_tool` 执行链：`check_func → tool_health → approval → _execute_post_approval（后台宽限 / 同步超时 → 健康度 → 归一化）`。

- **剥离准入（`should_detach_background`）**：仅当 `allow_user_outbound=True`、非 `TEST`/`mcp_server`、`return_mode != "return"`、`ev.task_event is None` 且具备存活 WS 通道时允许剥离；HTTP 接口、评测端点与子代理一律同步等至 `timeout`。
- **宽限与去重**：先等 `background_grace`（默认 `5.0s`），超时后转后台释放主会话锁，返回 `BACKGROUND_TOOL_PENDING_PREFIX` 静态回执并记 `note_async_dispatch_user`。按 `(tool_name, session/scope, user_id, sha256(args_key)[:12])` 防连点去重；插件热重载 `unregister_tools_of_plugin` 与停机钩子 `cancel_background_tools_on_shutdown(priority=-10)` 自动取消在途任务。
- **共享回灌与后置提示**：与 `kanban_executor` 共用 `async_delivery.py`（`build_delivery_event` 清空旧 `msg_id`/附件/`task_event`、`resolve_live_bot/session`、`sanitize_fallback_spoken` 降级剥离句柄、纯归一化只登记 RM 不提前 `bot.send()`）。剥离时置 `_BACKGROUND_INFLIGHT_KEY` 与 `pending_async_delivery`（不写 `_DELEGATION_INFLIGHT_KEY`）；整批工具结束后由 `ToolCircuitBreaker.inject_post_return_nudges` 按用户出站账注入入史前剥离的 `ASYNC_DISPATCH_ACK_NUDGE` / `ASYNC_DISPATCH_SILENCE_NUDGE`。

## 7.2 工具分类与永冻通道核

| 分类 | 归属与装配规则 | 典型工具 |
|------|----------------|----------|
| `self` | 仅主 Agent 可调（白名单防插件滥用） | 钉核：`send_message_by_ai`、`schedule_task`；其余经 `find_tools`+`call_tool` |
| `buildin` | 框架基础工具；核外项按需检索调用 | 钉核：`search_cognition`、`read_handle`、`read_life_journal`、`web_search_tool`、`read_image`、`run_code`、`load_skill`；核外：`web_fetch_tool`、`read_video`、`record_meme`、`get_self_info`、`state_*` |
| `common` | 向量/BM25 检索按需 | `create_subagent`（钉核）、`get_period_overview`/`lookup_person_memory`/`list_group_members`（兼入 `INTERNAL_DATA_PACK`）、`remember_user_alias`/`forget_user_alias`、`collect_meme`、定时/Kanban 管理；`search_image`/`search_meme`/`list_persisted_outputs`/`grep_persisted_outputs`/`artifact_get` 为 `visible_to_capability_only` |
| `media` | `render_agent` 白名单持有，**主人格 exclusive 剥离** | `render_html_to_image`、`find_images`、`render_chart_spec`、`render_card`、`render_markdown_to_image` |
| `by_trigger` | 插件 `to_ai` 触发器桥接，按需检索 | 各插件命令工具 |
| `mcp` | 启动按已存清单注册不连远端，按需检索或按名直挂 | `mcp_{server}_{tool}`（插件名 `mcp_{server}`） |
| `default` | 框架内置仅子 Agent 挂载；插件默认注册项主人格可经 `call_tool` 调用 | 框架内置：`_get_current_date` |
| `meta` | 永不进向量检索，由 `gs_agent` 显式挂载 | `find_tools`、`call_tool` |

- **12 项线缆级永冻通道核（`MAIN_AGENT_CORE_TOOLS`，定义于 `interaction_scaffold.py`，群/私同源）**：`find_tools`、`call_tool`、`search_cognition`、`read_handle`、`web_search_tool`、`read_image`、`send_message_by_ai`、`schedule_task`、`create_subagent`、`run_code`、`read_life_journal`、`load_skill`（`record_meme` 已退至 `_FROZEN_CORE_RETIRED` 按需调用）。主会话首轮拍快照后全程冻结 `tools[]`，彻底避免工具集抖动击穿 KV 前缀缓存。主人格 `system_prompt` 不贴工具族速览（`format_capability_family_overview` 仅在 `find_tools` / `get_self_persona_info` 回执返回）。

## 7.3 主 Agent 工具装配层与能力族展开（`gs_agent.py`）

| 层级 | 机制 | 作用 |
|------|------|------|
| L1 通道核 | `get_main_agent_tools()` → `MAIN_AGENT_CORE_TOOLS` | 发现、执行、回想、深读、委派、出站与提醒创建 |
| L2 状态种子 | 在途 Kanban / 未完定时任务向 `turn_seeds` 注入管理种子 | 跨轮追问进度时在 user 侧提示 `find_tools` |
| L3 会话快照 | `_session_toolset_frozen` + `_recent_tool_families`（sticky 3 轮） | 保证线缆层 `tools[]` 跨轮恒定 |
| L4 能力族展开 | `expand_tools_to_families()`（受 `tool_extra_pool_max` 约束） | 命中任一工具带出同域能力族 |
| L5 本句检索 | 当前句向量+BM25 召回未暴露工具（省略跟进才拼上文，闲聊跳过） | 产出 `turn_seed_hint_line`（至多 4 枚种子） |

- **在途短轮瘦池（`in_flight_short`）**：`has_active_task` 且剥壳后真人句 ≤48 字时跳过向量检索，`max_extra_tools <= 2`，靠 `turn_seeds` 提示 `find_tools`。
- **L4 族展开公平性（防大族通吃）**：① 首名能力族整族纳入；② 后续族超预算时**跳过而非 `break`**，由更小族补齐；③ 仍未入池的本轮语义命中种子按**种子粒度**（非按族）补入兜底席位（`_SEED_SEATS=4`），防止跨能力族提问丢工具。
- **单领域部署与检索面**：人格无 `tool_packs` 配置（常驻写 `tool_names`，缩池写 `enabled_tools`）；能力节点可用 `tool_packs` 挂整族。检索文本 `ToolBase.retrieval_text = name + docstring + covers + aliases`；docstring 若写在函数体首句之后则 `__doc__` 为 `None` 导致永久零召回（`@ai_tools` 空 docstring 打 warning）。查询接口：`get_main_agent_tools()`、`search_tools(...)`、`get_all_tools()`、`get_registered_tools()`。

## 7.3b L0 实体路由（`entity_index.py` + `search_tools_with_entity_routing`）

跨插件归属（「某角色属于哪个游戏」）是世界知识而非文本相似度。`search_tools_with_entity_routing` 先查 `entity_index.py` 确定性定位插件并软提权，嵌入仅负责插件内选工具（Pool Recall / Top-Seed 达 99.7%）。

- **保守不变量**：① 无实体命中或归属歧义时行为与普通 `search_tools` 逐字节一致；② 仅按**当前消息**路由（禁拼历史防上轮实体劫持）；③ 别名绑定以中立参考 `format_alias_bindings` 注入 user 侧，多插件同名显式并列候选；④ `recall_turn_seeds` 与 `find_tools` 调 `align_seeds_to_context_plugin(..., hard=False)` 做软提权，不硬丢跨插件工具且至少保 1 个通用最佳席位；⑤ 确定性命中插件被语义阈值砍空时才撤阈值重捞。
- **索引边界护栏**：过滤单字别名与超短 ASCII 缩写防全局误触发；ASCII 词边界严禁用 Python `\b`（`\w` 含 CJK 会导致 `"tartaglia面板"` 匹配失败），必须用显式 ASCII 字符类断言（回归锁 `tests/test_tool_registry.py`）。

## 7.4 主 / 子 Agent 工具集边界

- **主会话**（`Chat` / `Agent`，由 `_frozen_core_eligible()` 唯一判定）：永冻 12 项核心工具，长尾工具经 `find_tools` 返回紧凑参数契约后由 `call_tool(tool_name, arguments_json)` 执行（控制台日志展示为 `call_tool(原函数)`）。`Autonomy` 同样挂 `find_tools` + `call_tool`，受 `AUTONOMY_TOOL_ALLOWLIST` 严格约束。
- **子 Agent**（`create_subagent`）：`search_tools(non_category="self")` 加载 `buildin`/`common`/`default`，禁用 `self`，默认 `max_iterations=3` 防死循环。

## 7.5 渐进式发现与执行：`find_tools` + `call_tool`

跨轮澄清（如反问城市后用户只答「广州」）导致静态单句检索漏召回。模型调 `find_tools(need=...)` 获取命中工具及紧凑 JSON 参数契约（`format_compact_tool_schema`），不改动 `tools[]`，下一步调 `call_tool(tool_name, arguments_json)` 统一校验边界（`is_call_tool_allowed`，与 `run_code` 共源）、`check_func`、熔断状态与 Pydantic 参数并透传多模态 `ToolReturn`。

- **`find_tools` 分档回执规则（`专用能力 > 专用工具 > 通用能力 > 通用工具`）**：
  1. 始终执行检索（禁因已暴露工具提前 `return`）；`need` 精确等于工具名/插件名（或无空白且唯一匹配某插件前缀）时直接从注册表挂入并跳过词面过滤。
  2. 向量召族 + 节点匹配合并分层；exclusive 工具折叠为所属专用能力代理（不回灌主人格）并做对口检查。
  3. 通用节点（`research` / `memory_curator` / `scheduler`）不得压过插件专用工具；专用节点入档必须满足 `need_matches_node_text`（`when_to_use` / `covers` / ≥4 字窗口），对口才剔除通用档，不对口保留通用调研/搜索。
- `meta` 分类列入 `NON_SEARCHABLE_TOOL_CATEGORIES`，永不被向量召回。

## 7.6 条件隐藏：`visible_when`（`buildin_tools/visibility.py`）

`visible_when` 包装为 PydanticAI `Tool(prepare=...)`，每 step 求值返回 `None` 即隐藏该工具（抛错默认可见）。**谓词必须纯内存零 I/O**，与执行后拦截的 `check_func` 纵深互补。

- **权限谓词区分**：① `visible_to_admin` 仅在有 `ev` 时判 `ev.user_pm == 0`（无 `ev` 后台放行交 `check_func`）；② `command_exec` 的 `_cmd_visible_to_master` 额外叠加开关与 `operator_user_ids`（无 `ev` 偏隐藏，勿合并）；③ 高危工具（`run_command` / `run_skill_script`）走 `tool_risk.visible_to_master_operator` + `check_high_risk_operator`，只认 `core_config["masters"]`，无 `Event` 亦硬拒。
- **通道核媒体/URL 谓词**：`read_image`（`context_has_image`）、`web_fetch_tool`（`context_has_url`）、`read_video`（`context_has_video`）同时扫描顶层字段、`ctx.messages` 工具回执（防 `search→fetch` 误藏）及合并转发 `ev.node_media_ids`（详见 [`docs/AI_CORE_TOOL_RETRIEVAL_UPGRADE_20260619.md`](../../../../docs/AI_CORE_TOOL_RETRIEVAL_UPGRADE_20260619.md)）。
- **群聊门控**：`find_tools` / `create_subagent` / `search_cognition` 不按正则点名硬拒；定时管理类工具归属 `category="self"`（仅主 Agent 可用）；C-3 `@别人` 轮通过执行门硬拦全部工具。

## 7.7 两段式能力族检索与节点语义路由

- **`search_tools_by_domain(query, domain_limit=3, per_domain_limit=6, recall=12)`**：`search_tools(rerank=True)` 先粗召回 `_RERANK_RECALL_LIMIT=20` 项经交叉编码 Reranker 按 `retrieval_text` 精排（未启用自动退回向量分），再聚合到至多 `domain_limit` 个 `capability_domain` 整族纳入（`find_tools` 检索后端）。
- **节点语义路由（`agent_node/semantic_routing.py`）**：对 `node_id + display_name + when_to_use + keywords + 所辖工具 covers` 建立内存向量（`planning` 启动末 `sync_agent_nodes()`，嵌入不可用回退关键词）；`format_capability_roster()` 由 `aggregate_node_covers` 动态拼接真实数据覆盖面。

## 7.8 触发器桥接工具（`by_trigger`）与 BM25 索引

`@sv.on_*(..., to_ai="...")` 在加载时经 `_register_trigger_as_ai_tool()` 注册入 `by_trigger`，支持透传 `covers`、`aliases`、`timeout`、`background`、`background_grace`。

1. **双层实时权限**：召回期按 `ToolBase.effective_pm()` 动态读 `min(sv.pm, plugin.pm)` 过滤；`CallerVisibility` 逐个真实发言人事件复核插件/SV 的 enabled、pm、黑白名单、area 与 Bot 名单，合批中任一发言人可用即可见。执行期 `call_tool(..., source_seq=...)` 复核开关与权限。内置 `@ai_tools` 复用 `check_pm` / `visible_to_admin` 自动对齐 `pm=0`。
2. **服务级访问解析器**：`ToolBase.access_resolver` 仅由 `to_ai` 触发器桥接设置，优先于插件名判定并精确到 SV；`ToolBase.allowed_for_event(ev, user_pm=None)` 是统一入口。触发器工具在 `call_tool` 模式跳过通用插件门，保留「该插件已禁用 / 权限不足 / 不在可用范围」等具体拒绝；`run_code` 模式仍先走通用门。
3. **多前缀触发器**：元组关键词自动追加 `command: Literal[(*keywords, "")] = ""`，留空按 `text` 前缀推断，非法非空值直接报错。
4. **`MockBot` + `ai_return`**：逐段拦截媒体登记 `RM` 资源 ID 并收集文本，`receive_resp` 恒返 `None`。
5. **分词隔离红线**：`rag/tool_lexical.py` 的 `tokenize()` 由 7 个 Qdrant `sparse_bm25_cjk_v1` 集合共享，**严禁静默修改**；工具内存 BM25 独立使用 `tokenize_tools()`（全集建索引，经 `lexical_scores(query, allowed)` 白名单过滤权限与作用域）。

## 7.9 MCP 工具集成（`ai_core/mcp/`）

- **生命周期与全量向量同步**：启动时 `register_all_mcp_tools` 在 RAG 初次 `sync_tools` 之后读取已存清单直接注册（不连远端），随后**必须传 `get_all_tools()` 全集**再同步一次向量库（只传 MCP 子集会误删其余工具向量；启用列表为空也须同步以清残留）。单服注册、`unregister_mcp_server` 及 `POST /api/ai/mcp/reload` 同理。
- **权限与调用**：`ToolBase.pm_resolver` 与 `_build_mcp_check_func` 共用实时解析器，改 `tool_permissions` 在召回与执行两端即时生效。ID 格式 `{mcp_id} - {tool_name}`；内部可直调 `call_mcp_tool(mcp_tool_id, arguments)`。
- **MCP Server（`mcp/server.py`）**：将 `_TOOL_REGISTRY` 启动快照暴露于 `/api/mcp`（Streamable HTTP）或 stdio；插件顶层可注册 `register_mcp_token_verifier` / `register_mcp_event_enricher` / `register_mcp_export_filter`（框架零插件硬导入）。

## 7.10 运行时 Skill 系统（`ai_core/skills/`）

运行时 Markdown 技能（`SKILL.md`）独立于 `@ai_tools`：`loader.py` 解析并生成 `format_skills_index`，`skill_tools.py` 暴露 `load_skill`（常驻核）及 `list_skills` / `read_skill_resource` / `run_skill_script`。

- **统一安装 `operations.install_skill(source_url, skill_name, update)`**：① 自适应 `.git` 浅克隆、魔数识别 zip/tar.gz/单 `SKILL.md`、HTML 主页回退 clone 并识破空仓假成功；② 先落临时目录定位含 `SKILL.md` 的根，无 `SKILL.md` 拒装；③ 安装目录名强制对齐 frontmatter `name` 并做路径穿越校验；④ `update=True` 原子替换剔除 `.git` 后调 `_rebuild_skills()`。
- **引用稳定红线**：`_rebuild_skills()` 必须**就地** `skills.clear() + skills.update()`，严禁重绑新 dict 破坏 `webconsole` 与 `skill_tools` 共享引用。

## 7.11 `AgentNode` 统一模型与 MCP 能力节点

- **统一节点与工具族（`ai_core/agent_node/`）**：Persona（只读投影，mtime 热刷，恒挂 `dynamic`）与能力代理统一为 `AgentNode`。`tool_packs` 支持 `dynamic`、`task_basics`、任意 `capability_domain` 或 `register_tool_pack` 静态族；预算统一读 `ai_config` 的 `task_max_iterations` / `task_max_tokens`；task-mode 提示词由 `compose_task_prompt` 自动叠加交付边界与委派人人格 ID（需读人设卡时调 `get_self_persona_info(info_type="card")`）。`@ai_tools(approval="user"|"master")` 强制走 `approval.tool_call_gate`。
- **MCP 能力节点**：启用 `register_as_ai_tools` 的 MCP 服务自动生成 `node_id = mcp_{config_id}` 节点（不逐行进 `system_prompt`），控制台编辑存 `MCPNodeOverlay` 覆盖层并由 `profile_generator.py` 异步补全；`find_tools` 对单 MCP server 直调工具限额 2 个（`_apply_mcp_tool_quota`），同时将对应节点推入专用档引导 `create_subagent` 委派。

## 7.12 统一输出闸门 `pre_send_gate`（`output_gate.py`）

> 完整时序见 [`docs/AI_AGENT_LIFECYCLE_SEQUENCE.md`](../../../../docs/AI_AGENT_LIFECYCLE_SEQUENCE.md) §10.4–§10.6，防回归不变量见 [§12.22](./12-developer-pitfalls.md)。

| 层级 | 模块 | 职责 |
|------|------|------|
| 策略检测 | `angle_bracket_guard` / `control/outbound_detectors` | 纯函数检测，不直接发消息 |
| 唯一闸门 | `output_gate.pre_send_gate` | 编排「放行 / 打回重写 / 熔断」（状态仅存 `ToolContext.extra["output_gate"]` → `GateBag`） |
| 环内收尾 | `gs_agent`（`_resolve_output_gate_after_run`） | TextPart 过闸、注入合并 feedback、run 末 scrub 脏历史与 `_lightweight_text_rewrite` |
| 呈现下发 | `delivery.send_chat_result` | 漏网 sanitize、表情解析、超硬上限转图、空行拆气泡（不做策略打回） |

- **短路顺序**：
  1. **`angle_bracket`**：剥除合法 `<SILENCE>` / `<meme:…>`（跳过 PascalCase 泛型与邮箱）后，命中 `<br>` / `<bubble/>` / `<report>` 等非法标签 → `REWRITE`，同轮满 3 次 → `FUSE`（静默 + scrub）；同次 `ModelResponse` 多 `TextPart` 经 `begin_response_batch` 仅计 1 次 attempt。
  2. **`ooc`**：软出戏（`model_identity` / `ai_selfref`）在主通道注入系统提醒让模型下一句自判（无下轮则 run 末自判发送），工具通道持续打回要求改走正文；`machine_dump` 与 never-release 类目（`fund_claim` / `capability_absence` / `stale_present`）持续打回并在 run 末让当前人格重说（零罐头）；`delivery_narration` 直接 `FUSE` 静默。
- **交付漏图防线（`kanban_executor.py` + `background_tools.py` + `planning/runtime.py` + `prepare.py` + `settle.py` + `control/policy_ring.py` + `message_sender.py` + `resource_manager.py`）**：`kanban_executor` 与 `background_tools`（仅采集显式返回图与 `format_rm_resource_hint("image", ...)` 提示行句柄，不再用 `RM` 全局副作用抓图或从自由文本正则扫句柄）均通过 `bind_delivery_wake_payload(DeliveryWakePayload)` 透传结构化失败态与待发图片句柄；`RM.peek` / `RM.get` 抛出继承自 `ValueError` 的 `ResourceNotFoundError`（摆脱中文报错子串匹配）。若回合结算时 `st.image_sent_this_run` 仍为 `False`（含仅调用 `send_message_by_ai(text=...)` 漏传图导致 `direct_user_sent=True` 的场景），`run_settle_policy_ring` 先发 `delivery_image_unsent` 纠正轮（经 `DeliveryGuardCarry` 继承 `outbound_topic` 并回传终态销账结果），兜底前重读剩余未销账 ID，仍未发出时经 `deliver_pending_delivery_images` 复用 `send_message_by_ai` 的归属、防重台账、安全过滤与 `_record_media_outbound_audit` 审计链路仅补发图片（零编造台词；发图成功后先清回滚占位并完成销账/`mark_root_delivered`，`policy_ring` 在 `finally` 同步 `st.image_sent_this_run`）；纠正与兜底均未发出时回退主结算环避免跳过假完成/主人称呼校验；`kanban_executor` 对含主图的完成态交付帧仅在确认发图后标记 `mark_root_delivered`。
- **单轮开口与后台派发接话**：含函数 ToolCall 的响应文字一律暂存剥除，待工具返回后无 ToolCall 的响应才开口；`send_message_by_ai` 交付后允许自然追问收尾（话术不合格整次退回改写）。`create_subagent`、`background=True` 工具与 `register_kanban_task` 回执只写静态事实并记 `note_async_dispatch_user`，整批工具结束后由 `inject_post_return_nudges` 对未获回复的发起人注入 `ASYNC_DISPATCH_ACK_NUDGE`（已回复则注入 `ASYNC_DISPATCH_SILENCE_NUDGE`）；同次回复中并列的多个 `create_subagent` 并发启动，deferred 回执后同 run 禁补派。`_claims_fake_done` 假完成结构闸置于 `pre_send_gate` 之后。

## 7.13 `send_chat_result` 呈现归一化链（`ai_core/delivery.py`）

所有出站 AI 文本统一按序经过：`_strip_tool_call_artifacts` → `_strip_special_control_tokens` → `_resolve_and_deliver_leaked_handles` → 遗留结构块兜底 → `angle_bracket_guard` 漏网 sanitize（`<br>`→`\n`，保留代码块原样）→ `_normalize_html_linebreaks` → `<meme:…>` 解析 → `_strip_persona_markdown` →（`ooc_check=True` 时）末端 OOC 兜底 → 超长文本本地转图 → 空行 `\n\s*\n` 拆条发送。

- **`send_message_by_ai` 对齐与节流**：文本分支同样走 `send_chat_result(..., ooc_check=False)`，并受 `(session_id, turn_id)` 维度的 `PER_TURN_SEND_MESSAGE_LIMIT=2` 硬限流（超限拒发提示改走正文）。
- **泄漏句柄补发（`_resolve_and_deliver_leaked_handles`）**：若模型把 `res_xxx` / `img_xxx` 写进正文且除句柄外不足 120 字（未真正交付内容），自动将所指图片或内联文本补发，再彻底抹除一切残留句柄（补发异常不阻断发送）。
- **超长文本本地转图与 `render_agent` 边界**：呈现层严禁暗拉 `render_agent`（`AGENTS.md §1.14`）；日常多数据出图由模型在 `RENDER_CLAUSE_WHEN_ALLOWED` 引导下调 `create_subagent(agent_profile="render_agent")` + `render_chart_spec` / `render_html_to_image` 完成。仅当开启 `render_long_markdown_as_image` 且单轮达 `markdown_image_hard_ceiling`（默认 800 字；代码块为主时放宽至 ≥1600 字）才走本地 `render_md_to_bytes` 转长图，失败退回空行拆条。新增策略打回一律挂 `output_gate`，新增通道变换一律挂 `send_chat_result`。
