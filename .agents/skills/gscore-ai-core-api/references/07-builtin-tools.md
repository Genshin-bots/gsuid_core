# 七、内置工具大全

所有内置工具均注册在全局工具注册表，插件可复用底层函数或由 AI 按需调用。完整导入路径见 [§1.10 内置工具](./01-import-cheatsheet.md)，分类与永冻通道核装配机制见 [§3 工具分类系统](./03-tool-categories.md)。

---

## 7.1 Self 工具（`category="self"`）

仅主 Agent 可执行（子 Agent 禁用）。好感度由框架每轮自动结算，无增量工具；仅主人可通过 §7.3 `set_user_favorability` 设定绝对值。

**已废弃工具对照**：

| 旧名 | 现行替代 |
|------|----------|
| `query_user_memory` | `search_cognition` |
| `update_user_favorability` | 框架 `settle_turn` 自动结算；主人设绝对值用 `set_user_favorability` |
| `read_persisted_output` | `read_handle` |
| `set_session_reply_mute` / `clear_session_reply_mute` | 主人命令 `ban` / `禁言`（`core_ai_control`），非 Agent 工具 |

### `create_subagent` — 委派子 Agent / 能力代理

```python
@ai_tools(category="common", capability_domain="长期任务编排")  # 常驻 MAIN_AGENT_CORE_TOOLS
async def create_subagent(
    ctx: RunContext[ToolContext],
    task: str,
    agent_profile: str = "",   # node_id 或可被 resolve_node 解析的自然语言提示
    source_seq: int = 0,
) -> str
```

| `agent_profile` | 用途 |
|-----------------|------|
| `""`（空） | 泛化 Plan-and-Solve 子 Agent |
| `research_agent` | 外部检索 → 结构化事实包（带来源与时点） |
| **`render_agent`** | **多数据点美观出图主路径**（禁止主人格自写 HTML 调 `render_*`） |
| 插件节点（如 `coder_agent` / `stock_report_agent`） | 代码工程或业务专域（由插件 `register_agent_node` 注册） |

`task` 须自带完整事实包或目标实体；派给 `render_agent` 时须注明「禁止再检索」（详见 [`gscore-plugin-development` §14](../../gscore-plugin-development/references/14-ai-capability-profile.md)）。

### `send_message_by_ai` — 主动发送消息与媒体

```python
@ai_tools(category="self", code_callable=False)
async def send_message_by_ai(
    ctx: RunContext[ToolContext],
    text: str = "",                                     # 文本内容
    image_ids: Optional[Union[List[str], str]] = None,  # 图片资源 ID / URL（最多 9 张）
    video_id: str = "",                                 # 视频资源 ID
    audio_id: str = "",                                 # 音频资源 ID
    user_id: Optional[str] = None,                      # 目标用户 ID，默认当前对话者
    image_id: Optional[Union[List[str], str]] = None,   # 兼容旧参数，等同 image_ids
    file_ids: Optional[Union[List[str], str]] = None,   # 文件句柄（fil_/res_，最多 3 个，单文件 ≤10MB）
) -> str
```

> **输出闸门与限流**：`text` 出站前强制过 `output_gate.pre_send_gate(channel="tool")`（拦截 `<br>` / `<bubble/>` 等非法尖括号及 OOC 出戏），通过后走 `send_chat_result(..., ooc_check=False)` 归一化，并受单轮 `PER_TURN_SEND_MESSAGE_LIMIT=2` 节流约束（见 [`gscore-development` §7.12–7.13](../../gscore-development/references/07-tool-registry-and-agent.md)）。

### `schedule_task` — 定时任务统一创建入口

```python
@ai_tools(category="self", code_callable=False)
async def schedule_task(
    ctx: RunContext[ToolContext],
    mode: Literal["once", "interval"],  # "once" 一次性 / "interval" 循环
    task_prompt: str,                   # 到点执行的提醒指令
    run_time: str = "",                 # mode="once" 触发时间 "YYYY-MM-DD HH:MM:SS"
    start_time: str = "",               # mode="interval" 首次触发时间
    interval_value: int = 0,            # mode="interval" 间隔数值（最小等价 5 分钟）
    interval_type: str = "minutes",     # "minutes" / "hours" / "days"
    max_executions: int = 10,           # 循环最大执行次数（上限 150）
    weekdays_only: bool = False,        # 仅工作日执行
    source_seq: int = 0,
) -> str
```

> 定时任务不做静态敏感词库拦截，低俗谐音与钓鱼请求由 `system_prompt` 合规层统一拒止（见 [`gscore-development` §12.22](../../gscore-development/references/12-developer-pitfalls.md)）。

---

## 7.1.1 定时任务管理工具（`category="self"`）

创建入口 `schedule_task` 常驻通道核（覆盖口语化提醒请求）；列举、查询与变更工具同属 `self`（仅主 Agent 可调），由状态种子或 `find_tools` → `call_tool` 按需调用。数据模型见 [§9 Scheduled Task](./09-scheduled-tasks.md)。

```python
@ai_tools(category="self")
async def list_scheduled_tasks(ctx: RunContext[ToolContext]) -> str

@ai_tools(category="self")
async def query_scheduled_task(ctx: RunContext[ToolContext], task_id: str) -> str

@ai_tools(category="self", code_callable=False)
async def modify_scheduled_task(
    ctx: RunContext[ToolContext],
    task_id: str,
    task_prompt: Optional[str] = None,
    run_time: Optional[str] = None,
    max_executions: Optional[int] = None,  # 仅循环任务有效
    weekdays_only: Optional[bool] = None,
) -> str

@ai_tools(category="self", code_callable=False)
async def cancel_scheduled_task(ctx: RunContext[ToolContext], task_id: str) -> str

@ai_tools(category="self", code_callable=False)
async def pause_scheduled_task(ctx: RunContext[ToolContext], task_id: str) -> str

@ai_tools(category="self", code_callable=False)
async def resume_scheduled_task(ctx: RunContext[ToolContext], task_id: str) -> str
```

---

## 7.2 Buildin 工具（`category="buildin"`）

框架级基础工具。其中 `search_cognition`、`read_handle`、`read_life_journal`、`web_search_tool`、`read_image`、`run_code`、`load_skill` 常驻 `MAIN_AGENT_CORE_TOOLS` 永冻通道核；`attach_article`、`web_fetch_tool`、`record_meme`、`get_self_info`、`state_*` 等经 `find_tools` + `call_tool` 按需调用。多数据点出图见 §7.4 `media` + `render_agent`。

### `search_cognition` — 统一回想（记忆 / 偏好 / 知识 / 落盘 / 产物 / 近窗 / 记录 / 图片 / 表情）

```python
@ai_tools(category="buildin", capability_domain="回想")
async def search_cognition(
    ctx: RunContext[ToolContext],
    query: str = "",
    kinds: Optional[str | list[str]] = None,  # 逗号分隔或列表过滤；留空全查
    limit: int = 64,
    offset: int = 0,
    intent: Optional[str] = None,
    entity_kind: Optional[str] = None,
    source_seq: int = 0,
    date_from: Optional[str] = None,  # YYYY-MM-DD，含当日（显示时区）
    date_to: Optional[str] = None,    # YYYY-MM-DD，含当日；内部转 UTC 半开区间
    detail: str = "auto",             # auto / index（单行目录，单页≤60）/ full
) -> str
```

- `date_from` / `date_to` 可单侧给出，格式错误或起晚于止直接返回提示；日期区间、`entity_kind`、`detail="index"` 均属结构化浏览，此时 `query` 可留空，且不跑知识库 / 落盘 / 产物 / 节点后端。换查询条件沿用旧 `offset` 时自动回到首页；同条件缓存失效则按原 `offset` 续翻。
- 主人格唯一回想入口（不查实时外网）。命中公共认知枢纽时附带**路径卡**（挂件目录 + 本环境事实）；指向唯一栏目单篇时同次内联全文（≤6000 字，超出调 `read_handle`）；只问正式名或同 slot 多篇仅返路径卡。
- 插件与手动知识只读，全文句柄为 `kb_plugin:{id}` / `kb_kbdoc:{doc_id}`；`to_` 落盘仅列于路径卡，正文须经 `read_handle` 校验属主 ACL。底层门面 `cognition.facade.search_cognition` 返回 `List[CognitiveHit]`，展开失败 fail-open。
- **不可信包裹**：命中列表与路径卡群事实包裹 `wrap_untrusted("memory_recall", …)`，内联全文包裹 `knowledge_article`；同轮相同 `query` 重入直接短路复用摘要。

### `read_handle` — 统一深读句柄（全文 / 委派状态）

```python
@ai_tools(category="buildin", capability_domain="产物", code_callable=True)
async def read_handle(
    ctx: RunContext[ToolContext],
    handle_id: str = "",
    offset: int = 0,
    limit: int = 8000,
    handle_ids: list[str] | None = None,
    query: str = "",
    source_seq: int = 0,
) -> str
```

实现于 `planning/tool_output_tools.py`，统一解析 `to_` / `sa_` / `res_` / `img_` / `dlg_` / `note:` / `journal:` / `thread:` / `episode:` / `kb_plugin:` / `kb_kbdoc:` 句柄并执行属主 ACL（私聊读群 `thread:` / `episode:` 仅限参与人且自动裁剪他人原话）。`list/grep_persisted_outputs`、`search_image`、`search_meme`、`artifact_get` 对主人格隐藏（`visible_to_capability_only`）。

### `attach_article` — 向公共认知枢纽挂载文章

```python
@ai_tools(category="buildin", capability_domain="回想")
async def attach_article(
    ctx: RunContext[ToolContext],
    node_query: str,     # 优先复用已有正式名枢纽；零命中且过公共名词门才新建 world:agent:…
    title: str,
    content: str,
    slot: str = "补充",  # 仅限：概要 / 细则 / 资料 / 补充
) -> str
```

仅写公共枢纽：插件/手动文（`writable=false`）硬拒改写；仅同标题且 `source=agent` + `kbdoc:` 可覆盖，网页落盘（`to_`）须换标题新建；SQL 分片打 `hub:{正式名}` 标签供 `rebuild_cognition_mount` 回挂（启动扫描不从 agent 文新建枢纽）。个人账号进度等环境事实严禁写入公共百科。

### `web_search_tool` & `web_fetch_tool` — 联网搜索与网页抓取

```python
@ai_tools(category="buildin", timeout=100.0)
async def web_search_tool(
    ctx: RunContext[ToolContext],
    query: str,
    limit: Optional[int] = None,  # None 默认 10
) -> str

@ai_tools(category="buildin", visible_when=context_has_url, timeout=100.0)
async def web_fetch_tool(ctx: RunContext[ToolContext], url: str) -> str
```

- **搜索**：调度 `web_search()`，主用默认 **AnySearch**（免 Key 可匿名），支持 Firecrawl / DeepSeek / Tavily / Exa / Jina（`s.jina.ai`）/ Keenable / Parallel / SpecStream / TinyFish / MCP；按 `websearch_provider` + `websearch_lb_strategy`（默认 `error_switch`）在抛错或空结果时自动切源。结果落 FileOS（短标题取 `query`），过公共名词门的 `query` 弱挂 `world:web:…` 供后续 `search_cognition` 命中（SERP 不晋升百科）。
- **抓取**：默认 **Jina Reader**（`r.jina.ai`，Key 可选），支持 DeepSeek / Exa Contents / AnySearch Extract / Keenable Fetch / `local` 直连（`webfetch_*` 配置同构）；返回带 `[source=web|staleness_risk=high]` 时效标记。详见 [§11.3](./11-mcp-image-search-and-meme.md)。

### `run_code` — Monty 沙箱 Python 批量汇总

```python
@ai_tools(category="buildin", timeout=None, code_callable=False)
async def run_code(ctx: RunContext[ToolContext], code: str) -> str
```

在独立 Monty worker 子进程执行 Python，串联调用本轮已暴露且 `code_callable=True` 的工具（只读工具默认 `True`；发消息、出图、委派、外部副作用工具须显式 `code_callable=False`）。以最后一行表达式作为返回值（`print` 不返回），墙钟上限 230s。

### `get_self_info` — 获取完整自我认知

```python
@ai_tools(category="buildin")
async def get_self_info(ctx: RunContext[ToolContext]) -> str
```

返回身份、框架信息、按分类汇总的已注册能力边界、主人列表与当前语境标签。

### `state_set` / `state_get` / `state_delete` / `state_list` / `state_append` — 跨会话键值状态

```python
@ai_tools(category="buildin")
async def state_set(
    ctx: RunContext[ToolContext],
    key: str,                        # 建议格式 "插件名:业务名"（禁写 "record:" 前缀）
    value: str,                      # JSON 字符串
    scope: str = "auto",             # "auto"(群->group:{id}, 私->user:{id}) | "user:{id}" | "group:{id}" | "global"
    ttl_days: Optional[int] = None,
) -> str

@ai_tools(category="buildin")
async def state_get(ctx: RunContext[ToolContext], key: str, scope: str = "auto") -> str

@ai_tools(category="buildin")
async def state_delete(ctx: RunContext[ToolContext], key: str, scope: str = "auto") -> str

@ai_tools(category="buildin")
async def state_list(ctx: RunContext[ToolContext], prefix: str = "", scope: str = "auto") -> str

@ai_tools(category="buildin")
async def state_append(
    ctx: RunContext[ToolContext], key: str, item: str, scope: str = "auto",
    max_length: Optional[int] = None, ttl_days: Optional[int] = None,
) -> str  # 列表原子追加，避免 get→set 竞态
```

插件可直接调底层 `from gsuid_core.ai_core.state_store import state_get_value, state_set_value, ...`。`record:` 前缀由 `record_*` 集合工具独占，`state_set`/`state_append`/`state_delete` 会拦截该前缀写入。

---

## 7.3 Common 工具（`category="common"`）

经向量/BM25 检索与 `find_tools` + `call_tool` 按需调用。

### 档案、概览、Persona 与指令查询

```python
@ai_tools(category="common", capability_domain="记忆概览", code_callable=True)
async def get_period_overview(
    ctx: RunContext[ToolContext],
    start_date: str = "",  # YYYY-MM-DD，默认 end_date 往前 30 天
    end_date: str = "",    # YYYY-MM-DD，默认今天
    user_id: str = "",     # 群内查指定成员 UID/昵称；私聊仅限本人
    top_n: int = 10,       # 1–20
) -> str  # 纯 SQL 聚合活跃趋势、成员排行、高频指令、核心故事线(thread:)与手账索引(journal:)，亦入 INTERNAL_DATA_PACK

@ai_tools(category="common", capability_domain="用户档案", code_callable=True)
async def lookup_person_memory(
    ctx: RunContext[ToolContext],
    person_query: str,             # 昵称、外号、UID 或「我」
    include_history: bool = False, # 是否含历史变更与归档故事线
) -> str  # 群聊查本群成员近一年统计/属性/关系/故事线；私聊仅查本人跨群档案；亦入 INTERNAL_DATA_PACK

@ai_tools(category="common", capability_domain="用户档案", code_callable=True)
async def list_group_members(
    ctx: RunContext[ToolContext],
    query: str = "",               # 可选筛选词（按昵称、外号或 UID 子串过滤）
    limit: int = 50,               # 1–100
) -> str  # 仅群聊可用；返回本群成员昵称、UID、已确认称呼与历史观察外号；亦入 INTERNAL_DATA_PACK

@ai_tools(category="common", capability_domain="用户档案", code_callable=False)
async def remember_user_alias(
    ctx: RunContext[ToolContext],
    alias: str,                    # 称呼/外号（禁止纯数字、纯标点、泛称代词）
    user_id: Optional[str] = None, # 被指称者 UID（自称可省略）
    replace: bool = False,         # True 时独占改绑（改绑他人或覆盖其他成员在称呼表/实体表的旧绑定需 PM ≤ 3）
) -> str  # 写入群确定性称呼表与实体外号（写失败自动回滚）；受保护称谓仅 PM=0 可注册，普通成员撞他人昵称需 PM ≤ 3

@ai_tools(category="common", capability_domain="用户档案", code_callable=False)
async def forget_user_alias(
    ctx: RunContext[ToolContext],
    alias: str,                    # 要移除的称呼/外号
    user_id: Optional[str] = None, # 仅解绑本人可由普通成员调用；解绑他人或全群清除需 PM ≤ 3
) -> str  # 同步移除群确定性称呼表、实体外号与待证实队列（不误伤无 UID person 实体）；受保护称谓仅 PM=0 可删除

@ai_tools(category="common", capability_domain="用户档案", check_func=_set_favor_master_only)
async def set_user_favorability(
    ctx: RunContext[ToolContext], value: int, user_id: Optional[str] = None
) -> str  # 仅主人可用，按 FAVOR_FLOOR..FAVOR_CEIL 钳制设定好感绝对值

@ai_tools(category="common")
async def get_self_persona_info(
    ctx: RunContext[ToolContext],
    info_type: Literal["config", "image", "avatar", "audio"],
    persona_name: str,
) -> str  # 读取指定 Persona 的 config.json 或立绘/头像/语音文件路径

@ai_tools(category="common", capability_domain="机器人指令")
async def list_plugin_commands(ctx: RunContext[ToolContext], keyword: str = "") -> str
# 返回普通成员可见的插件触发器清单（支持空格/逗号多词 OR 过滤；留空列前 40 条）
```

### 图片与表情

- **发表情协议**：主人格无 `send_meme` 工具；在回复正文单独写一行 `<meme:情绪>` 或 `<meme:情绪 场景>`，由呈现层解析选图发送并记史为 `[表情:情绪]`。

```python
@ai_tools(category="common")
async def collect_meme(ctx: RunContext[ToolContext], url: str, tags: Optional[str] = None) -> str

@ai_tools(category="common", visible_when=visible_to_capability_only)
async def search_image(
    ctx: RunContext[ToolContext], query: str, limit: int = 10, score_threshold: float = 0.45
) -> str  # 主人格隐藏（回想走 search_cognition(kinds="image")）

@ai_tools(category="common", visible_when=visible_to_capability_only)
async def search_meme(ctx: RunContext[ToolContext], query: str) -> str  # 主人格隐藏
```

---

## 7.4 Media 工具（`category="media"`）—— 资料出图（归 `render_agent`）

同属 `capability_domain="资料出图"`，由 `render_agent` 白名单持有，交互主人格经 exclusive 剥离后不直调，统一走 `create_subagent(agent_profile="render_agent", task=事实包)`。

### `render_html_to_image` — 自由 HTML 出图

```python
@ai_tools(category="media", capability_domain="资料出图", code_callable=False)
async def render_html_to_image(
    ctx: RunContext[ToolContext],
    html_content: str,
    image_format: Literal["png", "jpeg"] = "png",
    max_width: int = 840,
) -> str | bytes
```

- 引擎为无 JS 的 `pytakumi`（2x 像素比，逻辑宽 840，嵌图最长边 1280px，全宽大图 ≤3 处，高宽比 ≤3.8）；原生 `<table>` 自动经 `table_rewrite` 转 flex 网格；支持 `https` / `icon:mdi/xxx?color=hex` / `img_` / `res_` 嵌入。
- 含 `gs-` 类时自动注入 `render_kit.py` 组件库（`<div class="gs-page layout-xxx theme-xxx">`，8 套主题 `paper/ocean/forest/sunset/sakura/violet/slate/ink`；8 种版式 `feature/gallery/magazine/dashboard/ranking/compare/timeline/brief`）。
- **照片闸门**：`render_embed_images` 开启时，`feature/gallery/magazine` 或未声明版式的 HTML 必须先调 `find_images` 写入 `img_` 句柄，否则拒渲。规范详见 [`docs/TAKUMI_HTML_GUIDE.md`](../../../../docs/TAKUMI_HTML_GUIDE.md)。

### `find_images` — 搜索并校验配图（仅 `render_agent` 可见）

```python
@ai_tools(category="media", capability_domain="资料出图", code_callable=False)
async def find_images(
    ctx: RunContext[ToolContext],
    queries: list[str],  # 最多 10 个，格式「范围词 对象名」
    per_query: int = 2,  # 最多 4
) -> str
```

按 `ai_config.render_image_sources` 顺序依次尝试 `插件图库`（`ai_image` 登记，向量召回 + 首词后词面校验）→ `Firecrawl`（v2 免 Key 免费档）→ `360`（免 Key）→ `Tavily`（配 Key 时启用），凑够即停。自动下载校验尺寸（短边 ≥240、长边 ≥400、宽高比 0.4–2.8）、去重缩放至 1280px 并登记 30 分钟有效的 `img_` 句柄。

### `render_chart_spec` — 声明式图表转内联 SVG

```python
@ai_tools(category="media", capability_domain="资料出图", code_callable=False)
async def render_chart_spec(
    ctx: RunContext[ToolContext],
    type: str,                                   # line / bar / hbar / pie
    data: list[ChartPointInput] | None = None,   # 单系列 [{label, value}, ...]
    series: list[ChartSeriesInput] | None = None,# 多系列 [{name, data, color?}, ...]
    width: int = 640,
    height: int = 360,
    color: str = "",
    dark: bool = True,
    signed: bool = False,                        # True 时柱色按正红(--gs-up)/负绿(--gs-down)
    title: str = "",
    legend: bool = True,
    unit: str = "",                              # 数值单位标签
) -> str
```

因 `pytakumi` 不执行 JS（禁用 echarts/canvas），≥3 个数值点应优先调本工具生成 `<svg>…</svg>` 嵌入 HTML 后交 `render_html_to_image`。**硬规则**：多实体 × 多指标必须用 `series` + 图例（禁拍扁进单柱 label）；`signed` 仅表达正负，系列身份色避开红绿；缺测点断线禁补 `0`；类目标签保留约 18 字。另有 `render_card` / `render_markdown_to_image` 供固定卡片与 Markdown 出图。

---

## 7.5 Default 工具（`category="default"`）

框架内置仅保留时间原语（供能力代理在 `tool_names` 显式声明；文件/沙盒/工程工具由 `GsCoder` 插件提供）：

```python
@ai_tools(code_callable=True)
async def _get_current_date(
    format: Optional[str] = None,
    timezone: Optional[str] = None,       # UTC/PST/PDT/EST/EDT/BJT/CST(按UTC+8)/JST 或 IANA 名（美中传 America/Chicago）
    base_time: Optional[str] = None,      # ISO 或带缩写如 "2026-12-19 16:00 PST"
    offset_hours: float = 0.0,            # ±876000 内
    from_timezone: Optional[str] = None,  # base_time 无时区时生效，默认本机展示时区
) -> str
```

---

## 7.7 Kanban 任务编排工具（`category="buildin"` / `"self"`）

多步多代理协作由 `ai_core/planning` 的 `AIAgentTask`、`AIAgentTaskLog` 与 `AIAgentArtifact` 持久化承载（重启不丢），主 Agent 自主调用以下工具：

| 工具 | 用途 |
|------|------|
| `evaluate_agent_mesh_capability` | 建树前置：由 `capability_evaluator` 评估节点覆盖，返回 `covered` / `missing` / `suggested_subtasks` |
| `register_kanban_task` | 注册任务树（根 + N 子任务节点），事件驱动并发推进 |
| `respawn_subtask` | 复活 `failed` 子任务（最多 3 次后转 `waiting_approval`） |
| `fail_task_tree` | 终结整棵任务树并级联取消未完子任务 |
| `check_approval` | 查看当前会话待审批状态与剩余时间（只读，不批准、不返确认码，见 [§7.10](#710-审批与授权统一审批中心)） |
| `artifact_put` / `artifact_get` / `artifact_list` | 同一 `root_task_id` 任务树内 Artifact Hub 读写（跨树严格隔离） |
| `artifact_get_recent` | 读取根任务最近一份 artifact 原文，供主人格追问溯源 |

- **核心约束**：① `task_id` / `root_task_id` 由框架代管，绝不作为工具参数暴露给 LLM（任务引用走自然语言句柄，产物走 `res_xxx`）；② Kanban 纯事件驱动无定时器，定时触发须先用 `schedule_task` 到点唤醒主人格再建树；③ 子任务由 `run_capability_agent` 派给对应 `agent_profile` 无人格节点，结果回灌主会话统一交付。
- **插件公开门面（主进程 & 独立子进程通用，禁直连 `planning.models` ORM 或私有 `_artifact_access_allowed`）**：
  - `await put_artifact(..., set_as_output=True)`（`gsuid_core.ai_core.planning.workspace`）：登记产物并在 `set_as_output=True` 时自动绑定当前任务的 `output_artifact_id`。
  - `await read_artifact(res_id, ctx=ctx)`（`gsuid_core.ai_core.planning.workspace`）：返回只读 `ArtifactSnapshot | None`；传入 `ctx` 时强制做跨任务树/跨用户鉴权，越权抛 `PermissionError`（独立子进程要求处于活跃 `@ai_tools` 调用内）。
  - `await get_task_status(task_id)`（`gsuid_core.ai_core.planning.kanban`）：只读查询任务状态字符串（不存在返回 `None`）。

---

## 7.8 能力代理（AgentNode task-mode 节点）

Persona 与能力代理统一为 `AgentNode`（`gsuid_core.ai_core.agent_node`）：Persona 目录投影为只读 `source="persona"` 节点，能力节点分 `builtin` / `plugin` / `user` 三源（同 `node_id` 后写覆盖前写），可按 session-mode 或 task-mode 实例化。

- **内置节点**：`research_agent`、**`render_agent`**（`tool_packs=[]` + 渲染白名单，runner 禁向量回填防联网）、`memory_curator`、`scheduler_assistant`（另 `capability_evaluator` 仅供评估，插件勿覆盖）。代码工程（`coder_agent`）与垂直业务节点由各插件注册。

### 7.8.1 插件注册业务节点示例

```python
from gsuid_core.ai_core.agent_node import TASK_BASICS_PACK, AgentNode, register_agent_node

FINANCE_PROMPT = """你是严谨的「量化操盘代理」，无角色人格，只对任务结果负责。
1. 先输出 <TODO_LIST> 拆解 2–5 步，优先调用当前金融专业工具获取行情/估值/资金数据。
2. 结论必须注明数据来源工具与字段数值，禁止仅凭 web_search 新闻标题决策。
3. Kanban 子任务主要产出用 artifact_put 登记 res_ 句柄；实盘下单等高风险动作不自行执行，在摘要列出交主人定夺。
"""

register_agent_node(
    AgentNode(
        node_id="finance_agent",
        display_name="操盘助手",
        when_to_use="需要查行情、做仓位分析、每日复盘的金融任务",
        prompt=FINANCE_PROMPT,
        match_keywords=["炒股", "操盘", "股票", "金融", "行情", "选股"],
        tool_packs=[TASK_BASICS_PACK],
        tool_names=["send_stock_info", "send_my_stock", "send_stock_PB_info", "get_vix_index"],
    )
)
```

### 7.8.2 `AgentNode` 字段与约束

| 字段 | 填写规范 |
|------|----------|
| `node_id` / `display_name` | 稳定唯一 ID（如 `finance_agent`）与控制台展示名 |
| `prompt` / `prompt_style` | 纯职能提示词（禁写角色口吻；**勿手写交付边界**，框架 `compose_task_prompt` 自动叠加，特殊需求用 `boundary_override`）；能力节点保持 `prompt_style="plain"` |
| `when_to_use` / `match_keywords` | 一句话派发判据与自然语言命中词（禁写 `"复盘"`/`"查询"` 等无域泛词） |
| `tool_packs` / `tool_names` / `tool_query` | 常规挂 `[TASK_BASICS_PACK]`（纯渲染传 `[]`）；`tool_names` 只列业务工具与 `_get_current_date`；主人格亦需直调的只读工具须同时列入 `shared_tool_names` |
| `wall_clock_budget` / `tool_fold_chars` | 节点墙钟秒数（建议 `<=720`，`None` 默认 `420s`）；工具回执折叠阈值（默认 `4000`，`0` 不折叠） |
| `salvage_context_builder` | 超时兜底时注入状态快照（涉 I/O 用 `async def`，上限 2000 字） |

> 执行轮数与 Token 走全局 `ai_config` 的 `task_max_iterations` / `task_max_tokens`（节点无 `max_*` 字段）。旧 `register_capability_agent(CapabilityAgentProfile(...))` 仅做兼容转发并打废弃告警，请统一迁移至 `register_agent_node(AgentNode(...))`。

### 7.8.3 注册表公开 API（`gsuid_core.ai_core.agent_node`）

| API | 用途 |
|-----|------|
| `register_agent_node(node)` / `unregister_agent_node(node_id)` | 注册（同名覆盖）或移除节点（严禁直接改内部字典） |
| `resolve_node(hint, default)` / `get_node(node_id)` / `list_nodes(include_persona=False)` | 自然语言解析 `node_id` 与查询节点 |
| `register_tool_pack(name, tool_names, *, plugin_name=None)` | 注册可被 `tool_packs` 挂载的静态工具能力族（热重载与独立进程卸载自动清理；跨插件封装须传 `plugin_name`） |
| `run_capability_agent(node_id, task, ev, bot, ...)` | task-mode 运行入口（位于 `capability_agents`，由调度器调用） |

---

## 7.9 `self_model` 演化层（自我认知 4 字段）

实现于 `gsuid_core/ai_core/self_cognition.py`（存 `state_store` 表 `scope="self:{bot_id}"`, `state_key="self_model"`）。**两段分离注入**（保前缀缓存）：
- **慢变自述块**：`build_self_cognition_context(bot_id, scope_key, include_relationship=False)` 在建 Session 时固化进 `system_prompt` 稳定前缀（按 TTL 原地刷新；`include_relationship` 默认 `True` 兼容旧调用）。
- **单用户关系行**：`build_relationship_context(user_id, favorability)` 在 `handle_ai` 每轮注入 user 消息侧。

| 字段 | 语义与注入条数 | 写入途径 |
|------|----------------|----------|
| `commitments` | 对用户的承诺（取后 5 条） | LLM `update_self_note(note_type="commitment")` / Python `add_self_note(..., field="commitments")` |
| `preferences_learned` | 学到的偏好（取后 5 条） | `note_type="preference"` / `field="preferences_learned"`（带风格注入拦截闸） |
| `recurring_topics` | 高频话题（取后 5 条） | 预留字段，当前仅 WebConsole `overwrite_self_model_field` 整字段覆盖 |
| `self_notes` | 自我反思（取后 3 条） | `note_type="reflection"` / `field="self_notes"` |

**写入限流**：单条 ≤200 字、重复文本移至末尾去重、每字段最多 20 条（超限淘汰最旧）、非法 `field` 返回 `False`。插件示例：

```python
from gsuid_core.ai_core.self_cognition import add_self_note

await add_self_note(bot_id=ev.bot_id, content="用户偏好简洁结论", field="preferences_learned")
```

---

## 7.10 审批与授权（统一审批中心）

所有审批统一走 `gsuid_core.ai_core.approval`（`AIApprovalRequest` 表 + `submit` / `resolve`），仅认**私聊 6 位确认码**或 WebConsole `/api/ai/approvals/*`（群聊回复「同意」无效，默认 10 分钟过期）。

| 组合 | LLM 工具（`capability_domain="审批交互"`） | 语义 |
|------|-------------------------------------------|------|
| `question × user` | `ask_user(question, options, timeout_seconds, default_choice)` | 选项澄清提问，无权限语义 |
| `approval × user` | `request_user_approval(summary)` | 消耗当前用户自身资源前请求授权（可被 user 级「完全访问」豁免，保留审计） |
| `approval × master` | `request_master_approval(summary)` | 敏感权限请求主人审批（永不可豁免） |

### 7.10.1 工具策略门与插件侧 Python API

带消费或敏感副作用的工具只需声明 `approval` 参数即可强制接入策略门（在 `check_func` 后执行；批准后自动回放冻结调用并回灌原会话）：

```python
@ai_tools(category="common", approval="user")  # 或 approval="master"
async def generate_video(ctx: RunContext[ToolContext], prompt: str) -> str:
    """按提示词生成视频（消耗积分，需用户授权）"""
    ...
```

| Python API（`gsuid_core.ai_core.approval`） | 用途 |
|---------------------------------------------|------|
| `set_full_access(user_id, enabled)` / `is_full_access(user_id)` | 读写 user 级「完全访问」豁免开关 |
| `submit(category, title, ev=..., audience=..., ref_key=..., payload=...)` | 提交审批/提问请求，返回含 `short_id` 的记录行 |
| `resolve(request_ref, approved, resolver_user_id, note, via)` | 校验裁决权并触发领域回调 |
| `register_approval_category(name, on_resolve, ttl_seconds, *, plugin_name=None)` | 注册自定义审批域（避开受保护内置 `command_exec` / `kanban_subtask` / `tool_call` / `agent_request`，热重载自动注销） |
| `has_pending(user_id)` | 内存快判是否有待审项（供 `visible_when` 使用） |
