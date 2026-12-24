# 记忆系统（schema_v2 + 实体接地）

> 记忆系统采用四张核心表 + 偏好表、两阶段摄入（`WindowRouter` + 五态代数）、极简 H05 事实注入、以及 `search_cognition` 联邦深度回想。
> 旧的 `AIMemSession` / `AIMemTurnGist` / `AIMemEvent` / `AIMemConflict` / `AIMemCategory*` /
> `AIMemHierarchicalGraphMeta` 已物理删除，旧 System-2 图遍历与分层类目树不再存在。

---

## 1. 总体链路

```
入站消息
  ├─ TurnRouter（一次无思考低档调用）→ TurnRouteDecision
  │    intent / memory_intent / soft_speak / is_live_lookup / needs_committed_work
  ├─ MemoryObserver（富元数据 + 环形窗口）
  └─ IngestionWorker（按 scope 缓冲，容量 / 空闲 / 最长驻留出口）
       ├─ Pass 1 WindowRouter：话题分诊 → 多 Episode 或 open_lines
       └─ Pass 2 Algebra：实体（7 类 entity_kind + 开放 tags）/ 五态边 / 偏好 / 故事线里程碑

检索与注入
  ├─ H05 自动注入（kits/memory.py）：is_pure_chitchat_query() 短路零问号纯寒暄；
  │    主查结构化事实边（include_episodes=False, include_entities=False, inject_preferences=False），
  │    经 format_retrieved_memory() 注入 ≤5 条高置信线索（无 Reranker 时按 0.55 纯稠密阈值门控）；
  │    当结构化注入边不足 2 条且 Qdrant 就绪时，按高精度精排门槛（≥0.68）补查 ≤2 条人类原话片段（附 episode: 句柄）；
  │    仅对实际进入 Prompt 的边（injected_edge_ids）异步刷新 last_accessed
  └─ 按需深查（cognition/facade.py::search_cognition）：
       支持 entity_kind 跨任意时间跨度检索（Qdrant target_entity_kind / entity_kind 下推 + SQL 补路）、
       date_from / date_to 半开日期区间查询与 detail="index" 高密度紧凑目录，
       并纳入 archived 故事线与 CogKind.JOURNAL 手账及月度归档
```

**已下线 / 不再保留**：正则意图分类、System-2 LLM 问答、分层图定时重建、`AIMemCategory` 真实表、`anchor_lore`（人物锚点）、`inject_memory_slice`、`evidence_mode` 配置项。

**时间与来源约定**：core 内部的 naive datetime 一律按 UTC 理解；模型看到的当前时间、记忆日期与定时任务时间按 AI 配置 `display_timezone` 转换。修改 `display_timezone` 后，已创建的待执行定时任务会按新时区重新解释其存储时间，建议在没有待执行任务时修改。生活手账在读取视图、归档句柄与稳定上下文块中附带来源标注，说明它是助手过往回答与行动记录，不是用户事实。

---

## 2. 数据模型（四表 + 偏好）

| 表 | 作用 | 关键字段 |
|----|------|----------|
| `AIMemThread` | 故事线 / 专题 | `scope_key`、`title`、`aliases`、`summary`、`status`、`first_at`、`last_at`、`milestone_count`、`participant_uids_json` |
| `AIMemEpisode` | 原始对话片段 | `scope_key`、`content`、`speaker_ids`、`valid_at`、`session_id`、`turn_index`、`thread_id`、`qdrant_id` |
| `AIMemEntity` | 具名实体 | `scope_key`、`name`、`summary`（说话人 `<= 80` 字 / 非说话人 `<= 120` 字）、`tag`（开放上位词 JSON，上限 8 个）、`entity_kind`（`speaker`/`person`/`project`/`item`/`org`/`concept`/`event`）、`user_id`、`is_speaker`、`qdrant_id` |
| `AIMemEdge` | 五态事实边 | `scope_key`、`fact`、`source_entity_id`、`target_entity_id`、`edge_kind`、`slot_key`、`resolution_state`、`superseded_by_id`、`contradicts_edge_id`、`thread_id`、`source_episode_id`、`event_at`、`valid_at`、`invalid_at`、`expired_at`、`last_accessed` |
| `AIMemPreference` | 用户偏好 | `user_id`、`target_context`、`preference_rule`、`polarity`、`is_correction` |

- `resolution_state` 允许 `active / staging / superseded / contradicted / retracted`。
- `staging` = 转述、传闻、第三人称未证实信息；本人自述直接 `active`。
- `superseded` 保留 `invalid_at` 与 `superseded_by_id`；`retracted` 表示明确取消/撤回旧计划且无替代新值；`contradicted` 双边互相记录 `contradicts_edge_id`，不设 `invalid_at`。
- `AIMemThread` 是**追加式里程碑脊柱**：`AIMemEdge.edge_kind == "milestone"` 的边按 `event_at` 追加，不改写旧里程碑。
- Episode 关联实体通过 `mem_episode_entity_mentions` 多对多表。

SQLite 另有 FTS5 虚表 `aimemepisode_fts`（`unicode61`），用于 Episode 词面召回；非 SQLite 退化为参数化 LIKE。

---

## 3. 前置路由 TurnRouter

`gsuid_core/ai_core/classifier/turn_router.py`

- CLASSIFY 点位**只调用一次** `route_turn()`，结果写入 `AgentHookContext.route_decision`。
- 模型走 `task_kind=TASK_TURN_ROUTER`（低档，可在控制台按任务覆盖），并以 `thinking=False` 运行，隔离用户为聊天配置的 `max` 思考档。
- 输出：`intent`、`memory_intent`、`soft_speak`、`is_live_lookup`、`needs_committed_work`、`time_start/end`。
- 离线 / 超时 / 非法 JSON → `structural_route()`：
  - 空串 → `闲聊 / none`
  - 句末问号 → `问答 / point_latest`
  - 上一轮用过工具且 ≤24 字 → `工具 / point_latest`
  - 其余 → `闲聊 / none`
- 下游 `handle_ai`（软触发与群聊收件箱轮直读 `route_decision.soft_speak`）、MemoryKit、ScaffoldKit、Visibility、`search_cognition` 只消费结论，不再扫文本猜语义。

前置单轮路由已全部收敛至 `classifier/turn_router.py`（无旧兼容壳）。

---

## 4. 两阶段摄入

### 4.1 观察与窗口

`memory/observer.py` 的 `ObservationRecord` 记录：

- `speaker_id` / `speaker_name` / `message_id`
- `reply_to_msg_id` / `reply_preview` / `at_targets`
- `timestamp` / `timestamp_ms` / `command_hit` / `raw_content`

`_ScopeWindowBuffer` 按 scope 维护（默认值来自 `memory_config`）：

- 容量 `window_max_messages`（默认 50 条）或累计字符达 `WINDOW_MAX_CHARS`（默认 8000 字且至少 2 条）立即 flush
- 空闲 `window_idle_seconds`（默认 480s）且至少 6 条 flush
- 窗口最老消息 `window_max_age_seconds`（默认 3600s）强制 settle
- `flush_all()` 在关闭 / 评测前强制 settle
- 并发 LLM 槽上限默认 `llm_semaphore_limit = 3`，可在启动前通过 `GSUID_MEMORY_LLM_SEMAPHORE`（1 到 32）覆盖
- 历史回放（local-test 评测专用）：`split_observe_windows()` 按与生产一致的条数 / 字符预算（`WINDOW_MAX_CHARS = 8000`）/ 静默间隔 / 最长驻留基于消息时间戳切窗，由 `IngestionWorker.ingest_replay_window()` 复用同一并发槽同步执行 Pass 1 + Pass 2；生产助手可见回复经 `MemoryKit.observe_assistant_reply`（H08 `AFTER_RUN`）与入站共享 `memory_session` 范围与凭据/PII 脱敏规则，带 `is_assistant_context=True` 入窗落入 `Episode`（可被回忆，严禁抽为用户事实）

### 4.2 Pass 1 WindowRouter

`memory/ingestion/window_router.py`

- 输入：本窗对话 + 最近活跃 Thread 卡片（含标题、最多 60 字滚动摘要与按 UTC 计算的距今活跃小时数）；按窗口人类发言主语种自动选择中文或英文静态提示词（`prompts.py::detect_dialogue_language`），保持固定系统前缀命中 provider 缓存。
- 输出：`clusters[]`（行号区间、`action=discard|episode_only|extract`、`thread_ref`、`topic_title`）、`open_lines[]` 与可选 `suspected_bots[]`（兼容「昵称(user_id)」形态提取纯 ID）。
- 规则：`open_lines` 只能是窗口尾部最多 8 行连续行（允许与 `clusters` 重叠，由 `worker` 按 `defer_count` 顺延）；模型漏行按 `episode_only` 收口，含实质问答/建议的对话严禁判 `discard`；独立话题须拆成不同 cluster，单窗小话题禁建微故事线。
- `max_tokens = 12000`（预留 thinking 模型 reasoning 预算，避免复杂窗口截断）；LLM 不可用 / 超时（45s）/ 非法输出 → 整窗 `episode_only`，**不会**回退到固定 JSON 抽取。

### 4.3 Pass 2 Algebra

`memory/ingestion/algebra.py`（`max_tokens = 12000`，兼容 thinking 模型 reasoning 开销；按本聚类主语种自动匹配中/英静态提示词，要求同语种输出并折算相对日期写入 `event_date`、复用预取槽位、禁抽纯咨询行为边与过往事件 `ttl_days`）

0. 预取旧边（`_prefetch`）与群成员名册：合并说话人最近 50 条活跃边与按当前窗口人类发言向 Qdrant `memory_edges` 语义召回的 Top-30 相关旧边（去重封顶 80 条；离线/无向量时退回纯 SQL 最近 80 条），确保跨多周状态变更能命中旧 E 编号执行 `SUPERSEDE / RETRACT`；群聊同时按窗口内容优先注入最多 40 人的 `[群成员名册]`，防止缺席群友被张冠李戴。

1. 解析实体（名称、7 类 `entity_kind`、受控摘要及非说话人 1–4 个开放上位词 `tags`），经 `AIMemEntity.extract_and_upsert` 两阶段去重写入。
2. 解析边操作：
   - `ADD` → 新建边
   - `MERGE(target)` → 合并事实、`mention_count + 1` 并保留富化边向量 `index_text` / `target_entity_kind` / `expired_at_ts`
   - `SUPERSEDE(old)` → 新边 `active`，旧边 `superseded` + `invalid_at` + `superseded_by_id`
   - `RETRACT(old)` → 旧边 `retracted` + `invalid_at`
   - `CONTRADICT(old)` → 双边 `contradicted`，互相记录 `contradicts_edge_id`
3. 边向量统一通过 `vector/ops.py::build_edge_vector_payload` 富化非说话人锚点实体摘要与上位词（展示仍保留原 `fact`）。
4. `provenance_tier`：本人自述或 `subject_user_id` 为空 → `active`；他人转述 → `staging`。
5. 偏好写入 `USER_GLOBAL` scope。
6. `milestone` 边绑定 `thread_id`、`event_at`、`source_episode_id`，并按消息真实 UTC 时间初始化新建故事线 `first_at / last_at` 与单调推进 `last_at / mention_count / n_sessions / milestone_count`。
7. Pass 2 整体受 `sqlite_write_gate` 保护，单条坏输出只丢该条；全链路 Qdrant `valid_at_ts / invalid_at_ts` 统一按 UTC 转换。
8. 群成员称呼权威隔离：Pass 2 后台抽取的外号通过统一校验（真实人类 UID、非助手、非消息 ID、纯数字/纯标点/泛称代词过滤、本群昵称去重、跨成员撞名拦截）后，**只写入 `AIMemEntity`**（`record_entity_alias` 默认 `sync_group_profile=False`）作检索弱线索，并统一经跨 2 窗佐证（`corroboration`）后晋升（已移除单窗词法直晋正则，提示词不再要求冗余 `evidence` 字段），绝不自动写入 `group_profile.member_alias_ids`。`group_profile` 权威称呼表仅由显式工具（`remember_user_alias` / `forget_user_alias`）与控制台人工治理维护，变更即时刷新 `mention_resolver` 缓存并支持写失败回滚；受保护称谓仅 `PM=0` 可增删，独占改绑他人/跨成员已有绑定、冒用他人昵称或全群清除/解绑他人均需 `PM ≤ 3`，无 `user_id` 删除不误伤无 UID 的 `person` 实体。

---

## 5. 检索与 H05 自动注入

- **H05 自动注入（`kits/memory.py`）**：
  - 旁听与 `is_pure_chitchat_query()`（零问号纯寒暄/应答）直接跳过检索；
  - 实义轮并发查询结构化事实边（`include_episodes=False, include_entities=False, inject_preferences=False`）与近 48h 词面相关自身出站记录（`OutboundAudit.search_recent_scored`，按 `group_id`/`direct:{user_id}` 与 `bot_self_id` 双重隔离，跳过已出现在当前线程视图中的记录）；
  - `format_retrieved_memory()` 通过 `to_prompt_text(..., dense_only_floor=0.55, max_facts=min(5, fact_max_inject), include_episodes=False)` 仅注入最多 5 条高置信事实，单说话人偏好独立走 `speaker_preference` 尾块；
  - `MemoryKit.retrieve()` 仅对实际进入 Prompt 的 `mem.injected_edge_ids` 后台刷新 `last_accessed`。
- **深度检索 `dual_route_retrieve(..., memory_intent=...)`（`memory/retrieval/dual_route.py`）**：

| memory_intent | Episode | Edge |
|---------------|---------|------|
| `none` | 不重检索，仅偏好 + 高频实体卡 | 无 |
| `point_latest` | FTS5 + 稠密 + 近邻扩展 | 只取 `active` / `contradicted`；同 slot 有 `active` 时丢弃 `staging` / `superseded` / `retracted`；按 `event_at, valid_at` 倒序 |
| `version_diff` | 常规召回 | 展开 `superseded` / `retracted` 版本链，按 `valid_at` 升序 |
| `timeline_order` | Thread 里程碑脊柱 + Episode 时间轴；无 Thread 时按 session 分桶升序 | 里程碑 + 相关事实，按时间升序 |
| `broad_summary` | 线程/会话均衡节选，保留原文（含 `archived` 故事线） | `active` 属性/关系骨架，不含 `milestone` |

- **联邦按需工具 `search_cognition`（`cognition/facade.py`）**：
  - 传 `entity_kind` 时按实体大类跨任意时间跨度检索（非空 `query` 时 Qdrant 下推 `target_entity_kind` / `entity_kind` 并抑制非记忆后端与无关偏好，无 `query` 时全时段近期 + 等距抽样）；
  - 群成员档案按 SQL 直查 `masters` 称谓并与普通成员解析合并，多成员场景按人独立配额（近期保鲜 + 高频核心），避免高活跃群友挤空沉默成员；
  - 自身账号 ID 识别基于剥离说话人前的原句与 `member_query`，仅纯身份自查且含 `CogKind.ENTITY` 时短路（问历史/多主体继续常规检索）；
  - `broad_summary` 在由新到旧故事线上等距抽样并隔离至兜底池，`timeline_order` 维持由旧到新；支持 `archived` 故事线与 `CogKind.JOURNAL` 当前分片及月度归档检索；
  - 记忆后端返回前按语义类型分桶轮转归并（`_interleave_memory_bag`），防止上百条低分 `FACT` 在 `_fuse_ids` 截断前饿死高相关 `EPISODE`；
  - 超长非文档 `EPISODE` 写入 Qdrant 时按说话人角色（`human` / `assistant`）分离切块（`EPISODE_VECTOR_CHUNK_CHARS = 700`、人类块 `500` 字、上限 `max_chunks = 48`，首块 `point_id = episode_id`，其余块以确定性 UUID5 携带 `episode_id` 与 `speaker_role` 索引）；主路检索用 `must_not=[speaker_role=="assistant"]` 兼顾角色隔离与未回填存量老库零漏召回，命中非首子块时自动补取配对人类 `chunk 0` 开场锚点（`280` 字），首 8 槽助手片段上限 3 条防淹没用户原话，并挂载 `episode:<id>` 句柄供 `read_handle` 展开全文（遵守群隔离、水位线前 `self:` 与群聊私聊行级裁剪 ACL；合成 `fact-sheet` 保留 1200 字内联且不挂伪句柄）；
  - 精排校准区分本地与远程提供方（`rag/reranker.py::calibrate_rerank_score`）：仅对校准表内的 `LocalRerankerProvider` 模型做温度对数几率压平（未知本地模型与 `RemoteRerankerProvider` 保持原值），按容器 CPU 亲和核数配置 ONNX 线程（最小 1 核）并仅对本地模型限长 `360` 字；`_rerank_episodes` 以查询实词密度居中截窗（`cap = 32`），`_rerank_edges` 严格遵守 `min_edge_rerank_score` 不回填未重排尾部；
  - `search_cognition` 支持 `date_from`/`date_to`（半开 UTC 区间 `[start, end_excl)`，支持单侧开区间并同步下推 `OutboundAudit`，校验格式与起止顺序）与 `detail="index"`（高密度单行目录：单页上限 `12500` 字 / 最多 60 条，SQL 聚合实体度数排序，无关键词或宽泛回顾时按会话分层等距抽样、展示秒级 `as_of`，并在 `user_global:` 配对紧邻助手要点 `↳ 助手要点:`；私聊严守共享群实体隔离边界）；加总打包（`pack_sum_episodes`）按多词覆盖与语义信号在查询词间轮转，避免泛词饿死主题词；常规页字符帽仍为 `5200` 字；
  - `point_latest` / `version_diff` 点查补路按 IDF 特异性与最稀缺查询词的最早/最新时间锚点配对补注至多 5 条隐私裁剪后人类片段（零正则冲突指令）；`read_handle("episode:<id>")` 支持 `user_global:` 同秒分块拼接与 `+5s` 紧邻助手回复展开（受 `clock_at` 截断，排除 `group:` / `self:` / `user_in_group:`）；
  - `skip_observe` 只读轮隔离跳过记忆观察、手账写入、情绪耗能/疲倦提示与 FileOS 落盘（`search_turns` / `read_session` / `recall_session` 标记 `skip_persist=True`）；`clock_at` 截断统一覆盖 `search_turns`（按 `display_timezone` 切日）、`read_session`、`resolve_episode_handle`、FileOS、Artifacts、CogNodes、History A 与 OutboundAudit；
  - 各向同性静态嵌入模型按 `KnownStaticModel.dense_score_scale`（`potion-base/multilingual` 与 `blink-64M(-int8)` 经验标定 `0.55`、`potion-retrieval-32M` `0.70`，来源于同批查询相对 BGE-small 的中位余弦比）经分段单调映射（`<=0.85` 线性缩放、`>0.85` 映射到 `[0.85*scale, 1.0]`，与 `calibrate_dense_score()` 在 `[0, 1]` 互为反函数）统一校准门槛与分值，兼顾召回、高分排序区分度与实体去重（`0.92`）精度；Transformer 模型保持 `1.0`；
  - `search_cognition` 保留校准后过语义地板的片段（`score >= 0.50` 且过相对分地板），将弱锚点与次高分语义片段排入后续翻页（不污染首页）；加总与显式时间窗打包（`lexical_pack.py`）保持时间窗内与相关命中在前、保留周期结束后的高相关回溯总结并统一 UTC naive 比较；`read_handle` 已随 `buildin_tools` 同步登记，避免 `_init_planning` 完成前主会话缺失读句柄工具；
  - 故事线检索按成熟度加权（优先多片段、跨会话、有里程碑的主干线，压低单片段无里程碑微故事线），命中批量附带最新里程碑（空摘要自动用里程碑或关联事实兜底）并附 `thread:<id>` 句柄，可经 `read_handle("thread:<id>")` 按同群/私聊参与人隔离鉴权展开完整里程碑、关联事实与代表性片段（私聊读群线自动过滤非本人关联边、隐去群级摘要并裁剪他人发言）；
  - 分页渲染将单页故事线占比限制为 `THREAD_PER_PAGE = 3`（有非故事线命中时），防止旧故事线占满 `OTHER_PAGE = 10` 挤掉近期事实；
  - 跨期宏观统计与阶段回顾走按需工具 `get_period_overview`（`buildin_tools/memory_period.py`），纯 SQL 聚合 `AIGroupUserActivityStats`、`CoreDataAnalysis`、`AIMemThread`（按重要度排序含里程碑）、`AIMemEntity` 连接度与手账归档索引，明确声明各数据源实际覆盖日期区间并严守群/私隐私边界；
  - `DEFAULT_RECALL_KINDS` 包含 `CogKind.OUTBOUND`，由 `OutboundAudit` 审计后端单路径召回（按 `bot_self_id` 隔离，`_search_nodes` 显式排除 `OUTBOUND` 防双命中）并在首页前排预留槽位，`search_cognition` 将 `出站（可信）` 渲染在长路径卡之前；
  - 召回正文统一经 `wrap_untrusted("memory_recall", ...)` 包裹，遵循 `contradicted` / `staging` / `superseded` / `retracted` 标记。

---

## 6. 数据库迁移（schema_v2 与存量接地）

1. `memory/database/migration_v2.py`：在 `init_memory_system()` 最前面执行一次净室建表（四表 + 偏好 + `aimemepisode_fts`，备份 `GsData_pre_v2.db.bak`，删旧 System-2 集合）。
2. `ai_core/migrations/memory_nondestructive_v2_1.py`：零物理删除存量纠偏（修畸形 `self:` scope、非人类说话人降级、补建说话人实体、`Thread` 状态归档/休眠流转）。
3. `ai_core/migrations/memory_entity_grounding_v1.py`：在 `v2.1` 后台回刷完成后执行存量实体接地迁移（必要时原子备份至 `GsData_pre_grounding_v1.db.bak`；压缩超 150 字摘要、补全非说话人开放 `tags`、按 `(scope_key, id)` 游标分批重嵌富化边向量，断点持久化至 `system:migrations` 并接入停机清理）。

**保留**：`AIMemPreference`、`UserFavorability`、`AIPersistentState`、全部插件业务表。

---

## 7. Qdrant 集合

`memory/vector/ops.py` 保留三个活跃集合（`AIMemThread` 故事线仅存 SQLite）：

| 集合 | 向量 | 额外 Payload 索引 |
|------|------|-------------------|
| `memory_episodes` | `dense` + `sparse` | `scope_key`（KEYWORD）、`valid_at_ts`（FLOAT）、`speaker_ids`（KEYWORD）、`session_id`（KEYWORD）、`episode_id`（KEYWORD）、`speaker_role`（KEYWORD） |
| `memory_entities` | `name_dense` + `summary_dense` + `sparse` | `scope_key`（KEYWORD）、`valid_at_ts`（FLOAT）、`entity_kind`（KEYWORD） |
| `memory_edges` | `dense` + `sparse` | `scope_key`（KEYWORD）、`valid_at_ts`（FLOAT）、`target_entity_kind`（KEYWORD） |

`memory_edges` 的 `dense` / `sparse` 均基于富化索引串 `index_text` 计算，展示层仍只输出真实 `fact`。

---

## 8. WebConsole 与前端

- `GET /api/ai/memory/categories`：零 Token 虚拟投影。
  - `virt:L1:attribute|relation|milestone|conflict` → 四大原语
  - `virt:thread:{thread_id}` → 故事线
- `GET /api/ai/memory/categories/{category_id}`：上述虚拟节点详情。
- `GET /api/ai/memory/edges?include_history=true`：包含 staging / superseded。
- `GET /api/ai/memory/threads`：故事线分页。
- `POST /api/ai/memory/hiergraph/rebuild`：零 LLM，重建 FTS 并对账 Qdrant；Episode 任一向量分块缺失、`chunk_total` 漂移或多块缺 `speaker_role` 时先写后删旧子块；查询主路以 `must_not=[speaker_role=="assistant"]` 无损兼容存量无 `speaker_role` 单块。传 `vectors_only=true` 可跳过 FTS，只重建向量。
- `GET /api/ai/memory/episode_rechunk/status` 与 `POST /api/ai/memory/episode_rechunk/start`：探测存量库是否含待按说话人角色重切的历史长混装 Episode，并按需在后台单实例串行全库重切（零 LLM、幂等可重入、不修改 SQLite 原文与事实边），前端 `/ai-memory` 自动探测并点亮引导按钮。
- `POST /api/ai/memory/replay_observe` 与 `GET /api/ai/memory/replay_observe/ready`：仅在 `GSUID_LOCAL_TEST_MODE=1` 开放，用于生产窗口链路历史回放与 worker 就绪轮询。
- 前端 `gsuid_hub` 的 `src/pages/AIMemoryPage.tsx` 已适配虚拟分类、五态边标签、故事线页签与历史边开关。

---

## 9. 文件职责索引

| 文件 | 职责 |
|------|------|
| `classifier/turn_router.py` | `TurnRouteDecision` + 前置路由调用 + 结构退化 |
| `kits/memory.py` | H05 极简事实注入与纯寒暄短路、`touch_accessed` 触发 |
| `cognition/facade.py` | `search_cognition` 联邦检索、`entity_kind` 跨期图谱、`JOURNAL` 手账检索 |
| `buildin_tools/memory_period.py` | `get_period_overview` 通用周期概览（纯 SQL 活跃/指令/故事线里程碑/热议实体/手账索引） |
| `buildin_tools/memory_dossier.py` | `lookup_person_memory` 成员长期档案（含活跃统计、里程碑与 `thread:` 句柄） |
| `buildin_tools/identity_tools.py` | `remember_user_alias`（含 `replace` 独占改绑）、`forget_user_alias` 与 `list_group_members` 群成员名册工具 |
| `memory/identity.py` & `memory/group_profile.py` | 群成员身份脊柱、名册构造、称呼权威隔离、跨成员撞名守卫与跨存储称呼删除 |
| `planning/handle_resolver.py` | 统一句柄解析（含 `thread:<id>` 故事线与 `episode:<id>` 原始片段深读及私聊发言裁剪） |
| `memory/observer.py` | 富元数据观察、噪声/命令门控、环形窗口 |
| `memory/ingestion/window_router.py` | Pass 1 话题分诊 |
| `memory/ingestion/algebra.py` | Pass 2 五态代数 + 开放标签 + 偏好 + 线程里程碑 |
| `memory/ingestion/worker.py` | 窗口消费、Episode 落库、Pass 1/2 调度 |
| `memory/database/fts.py` | FTS5 索引 + LIKE 回退 |
| `memory/database/models.py` | 四表 + 偏好 + 业务方法 |
| `memory/vector/ops.py` & `startup.py` | Qdrant 集合初始化、Payload 索引与富化向量读写 |
| `memory/retrieval/dual_route.py` | 检索路由与 `schedule_touch_edges_accessed` |
| `memory/retrieval/prompt_render.py` | 提示词渲染、相关度/隐私过滤与实际入 Prompt 边追踪 |
| `memory/retrieval/relevance.py` | `is_pure_chitchat_query` 与统一相关度门 |
| `memory/retrieval/thread_recall.py` | Thread / session 时间轴召回 |
| `migrations/memory_entity_grounding_v1.py` | 存量实体开放标签接地、摘要压缩与边向量重嵌 |
| `memory/lifecycle/sleep_extract.py` | 睡眠期维护故事线统计、休眠/归档流转及空摘要里程碑自愈回填 |
| `memory/lifecycle/consolidation_worker.py` | 衰减、遗忘、容量裁剪、孤儿 GC、向量对账 |
| `webconsole/ai_memory_api.py` & `ai_memory_curation.py` | 记忆控制台 API（虚拟分类 / 线程 / 五态边 / 实体治理） |

---

## 10. 不变量

1. **TurnRouter 是语义判断的唯一入口**；检索、门控、脚手架只消费结论。
2. **Episode 先持久化**：Pass 2 抽取失败只丢抽取结果，不重试写 Episode。
3. **schema_v2 不允许旧表回灌**：迁移后任何 `AIMemSession` / `AIMemTurnGist` / `AIMemEvent` / `AIMemConflict` / `AIMemCategory` / `AIMemHierarchicalGraphMeta` 引用都是事故。
4. **SQL 是权威，向量是索引**：写入 SQL 后再写 Qdrant；删除两侧同步；`last_accessed` 仅在边真正进入 Prompt 后刷新。
5. **前缀缓存红线**：系统提示运行中不改写；动态记忆只进 user 侧，落盘前剥掉；`evidence_mode` 已下线。
6. **人格 / 能力不锁定**：框架不写死口癖与业务词表；能力由插件 `covers` / `aliases` 自描述。
7. **当轮控制句唯一来源**：`control/lines.py`。
8. **测试隔离与规模**：`tests/` 收集用例 `<= 200`；`isolated_sqlite_db` 隔离 `DB_PATH` / `db_url`，迁移测试禁止触及 `data/`。
