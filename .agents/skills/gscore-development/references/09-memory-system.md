# 九、记忆系统（Mnemis 检索与认知联邦）

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[八、主动发言与任务编排](./08-heartbeat-scheduled-planning.md) · **下一章**：[十、RAG 知识库与嵌入](./10-rag-knowledge-embedding.md)

记忆系统（`ai_core/memory/`）让 AI"记住"群聊与私聊中发生的事。本章覆盖摄入、H05 极简事实注入、联邦按需检索、偏好记忆与存量迁移。

## 9.1 设计理念（先建立心智）

- **Observer 与发言决策正交**：AI 读所有消息构建认知，但不因此回复任何一条。**即使 Persona
  纯静默，记忆仍在后台积累**。
- **双轨检索分工**：H05 自动注入经纯寒暄白名单短路后，仅注入 ≤5 条高置信结构化事实；深度多跳、Episode 原文、跨类图谱、归档故事线与手账归档统一按需走 `search_cognition`（`cognition/facade.py`）。旧 System-2 分层类目遍历已于 `schema_v2` 物理删除。
- **Scope Key 隔离**：群组间严格隔离，同时支持用户跨群全局画像。
- **门控纯规则零 LLM**：摄入质量门控与纯寒暄短路 100% 规则实现，绝不调 LLM。

**核心数据流**：

```
用户消息 → handler.py（observe 入队）
        → handle_ai / kits/memory.py（H05：is_pure_chitchat_query 短路 → dual_route_retrieve 仅查结构化事实边 ≤5 条）
        → AI 回复 / 按需 search_cognition（含 entity_kind 跨期检索 + archived 故事线 + JOURNAL 归档）
        → IngestionWorker 后台消费 → WindowRouter + 五态 Algebra（实体7类 + 开放 tags + 边富化向量）→ SQLAlchemy + Qdrant
```

**时间与来源约定**：core 内部的 naive datetime 一律按 UTC 理解；模型看到的当前时间、记忆日期与定时任务时间按 AI 配置 `display_timezone` 转换。生活手账在读取视图、归档句柄与稳定上下文块中附带来源标注，说明它是助手过往回答与行动记录，不是用户事实。

## 9.2 Scope Key 隔离（`memory/scope.py`）

所有记忆节点带 `scope_key`：

| ScopeType | 格式 | 说明 |
|-----------|------|------|
| `GROUP` | `group:{group_id}` | 群组级，群内共享 |
| `USER_GLOBAL` | `user_global:{user_id}` | 用户跨群全局画像 |
| `USER_IN_GROUP` | `user_in_group:{user_id}@{group_id}` | 用户在特定群的局部档案 |
| `SELF` | `self:{bot_id}` | Bot 自身情景记忆与自我模型 |

> **助手发言归属（2026-11 更新，反转 C6）**：Bot 自身发言（`__assistant_*`）与会话空闲摘要
> 写回**本群 `group:` scope**（私聊写对应 `user_global:`），不再写 `self:`——避免跨群私聊
> 检索时把群记忆带进私聊。`self:{bot_id}` 仅保留自我模型等 Bot 全局内容；升级前的旧 `self:*`
> 记忆由水位线迁移隔离（见 `migrations/cross_group_isolation_v1.py`）。
> 隔离靠 SQL `WHERE scope_key = ?` + Qdrant payload filter + `memory/privacy.py` 读取侧白名单。

> **会话默认 scope 用 `scope_key_for_conversation(group_id, user_id)`**（2026-07-12 新增）：
> "群→`group:` / 私聊→`user_global:`" 的三元式曾在 ai_router/subagent/kanban_tools/observer
> 各复制一份——摄入与检索两侧映射不一致会让命名空间悄然分裂（群画像"无故消失"且无报错）。
> 新代码一律调 helper；三处旧复制（subagent/kanban_tools/observer）待统一。

> 🔴 **调用点回退 `group_id` 会直接击穿这套 scope 语义**（2026-07-15 修）。
> `observe()` / `dual_route_retrieve()` 按 **`GROUP if group_id else USER_GLOBAL`** 分支定 scope，
> 所以**私聊必须传 `group_id=None`**。而 `handler.py` / `handle_ai.py` 的 **4 个**调用点都写着
> `group_id=str(event.group_id or event.user_id)`——私聊时 group_id 变成非空的 user_id，
> 记忆被写进一个谁也不认的幻影 `group:{user_id}`。
>
> 下游**全都按"私聊 group_id=None"设计**（`AIMemPreference` 写死「主存 USER_GLOBAL」、
> `dual_route_retrieve` 注释着「私聊 → user_global 是主 scope」），**只有调用点在回退**——
> 于是偏好记忆永远为空。四处已统一传 `None`，`tests/test_memory_ingestion_durability.py`
> 用 AST 锁死该写法不得复活。

## 9.3 Observer 观察者管道（`memory/observer.py`）

通过 `queue.Queue`（**线程安全**，非 `asyncio.Queue`）传递观察记录。

```python
@dataclass
class ObservationRecord:
    raw_content: str; speaker_id: str; group_id: str; scope_key: str
    timestamp: datetime; message_type: str   # group_msg / private_msg
    value_tier: str                           # C1：HIGH / LOW
```

**C1 摄入质量门控**（`_gate()`，100% 纯规则零 LLM）：① 过滤噪声；② 打 `value_tier`。

| 规则 | 说明 |
|------|------|
| 自身消息过滤 | `speaker_id == bot_self_id` 不入队 |
| 黑名单群组 | `group_id in observer_blacklist` 不入队 |
| 命令回显过滤 | 正则命中"请输入正确/功能名称"等框架报错回显 → 丢 |
| 注入特征过滤 | "忘记所有指令"/"ignore previous instructions" → 丢 |
| 复读/刷屏过滤 | 与本 scope 最近 12 条完全相同 → 丢（保留首次） |
| 重要性分级 | 含姓名自述/称呼偏好/承诺/数字日期 → HIGH；纯寒暄且 <10 字且无实体 → LOW；其余 HIGH |

`value_tier=LOW` 的记录 IngestionWorker 只写 Episode、跳过 Entity/Edge 抽取。

**三个入队点**（分属两条记忆路径 `memory_mode`，注意去重）：

1. `handler.py` 消息入口 —— **被动感知**：记所有群友发言。门控 `"被动感知" in memory_mode`。
2. `handle_ai.py` 入口 —— **主动会话**：记触发者发言。**去重**：`"主动会话" in memory_mode and
   "被动感知" not in memory_mode`（否则 ① 已记过会二次写入）。
3. `bot.py` 发送路径 —— **主动会话**：记 Bot 自身回复。`speaker_id=f"__assistant_{bot_id}__"`，
   `observe()` 据前缀路由到 SELF scope。

## 9.4 Ingestion 摄入引擎（`memory/ingestion/`）

`IngestionWorker`（`worker.py`）从队列消费，按 `scope_key` 分组缓冲，命中任一出口即 flush。
**flush 是唯一的落库时机，缓冲区在进程内存里**——出口设计直接决定"崩一次丢多少"。

| 参数 | 默认 | 说明 |
|------|------|------|
| `idle_flush_seconds` | 180 | **静默落库**：该 scope 静默这么久即 flush（0=关） |
| `batch_interval_seconds` | 7200（2h） | 聚合窗口**上限**，刷屏 scope 的兜底出口 |
| `batch_max_size` | 80 | 单次最大聚合条数 |
| `llm_semaphore_limit` | 3 | 并发 LLM 上限；启动前可用 `GSUID_MEMORY_LLM_SEMAPHORE`（1 到 32）覆盖 |

> 🔴 **落库必须与攒批解耦**（2026-07-15）。旧实现只有「攒满 80 条」「距上次 flush 满 2 小时」
> 两个出口，于是一段几轮的对话要在**内存里躺两小时**，core 一重启就永久消失。实测生产库里
> **真实 QQ 流量的 Episode 数为 0**——能持久化的全部来自 webconsole / 评测端点，因为只有
> `chat_with_history` 与 `batch_observe` 显式调了 `worker.flush_all()`。
>
> `idle_flush_seconds` 按**「对话静默」而非固定周期**触发：对话持续产生新消息 → 不算静默
> → 不 flush，**批量抽取效率不受影响**；对话结束 3 分钟后落库，最长在险时间 2h → 3min。
> 新增任何"先攒后落"的缓冲时先问一句：**进程被 kill -9 会丢多少？** 攒批是为了省 LLM 调用，
> 不是为了省磁盘。

Flush：生产助手可见回复经 `MemoryKit` H08（与入站共享 `memory_session` 范围与凭据/PII 脱敏）以 `is_assistant_context=True` 入窗（同窗落库可供回想、禁作事实源）；`_ScopeWindowBuffer` 支持条数 / `WINDOW_MAX_CHARS=8000` 字预算 / 空闲 / 最长驻留四出口 → `create_episode()` → Pass 1 `WindowRouter`（按主语种自动路由中/英静态 Prompt，`max_tokens=12000`，禁将实质问答判 `discard`，收紧微故事线建线门槛，超时 45s）→ Pass 2 五态 `Algebra`（`_prefetch` 合并最近 50 条活跃边 + Qdrant 语义 Top-30 相关旧边，按主语种自动路由中/英静态 Prompt，要求同语种输出、复用槽位、折算相对日期写 `event_date`、禁抽纯咨询边与过往事件 `ttl_days`）→ `AIMemThread` 里程碑追加与真实 UTC `first_at`/`last_at` 单调推进。

- **按需检索与跨期概览要点（`cognition/memory_backend.py`、`buildin_tools/memory_period.py`、`planning/handle_resolver.py`）**：
  - `_search_memory` 通过 `_interleave_memory_bag` 按语义类型分桶轮转归并，防止大量低分 `FACT` 在 `_fuse_ids` 截断前饿死高相关 `EPISODE`；长 `EPISODE` 在 Qdrant 写入时按说话人角色（`human` / `assistant`）分离切块（`max_chunks=48`，`chunk 0 = episode_id`，携带 `episode_id` 与 `speaker_role` 索引，主路以 `must_not=[speaker_role=="assistant"]` 兼顾未回填存量老库零漏召回），检索按父 `episode_id` 去重并在命中非首子块时补取配对人类 `chunk 0` 开场锚点（`280` 字），首 8 槽助手片段上限 3 条；本地 `LocalRerankerProvider` 独立做温度对数几率校准与 `360` 字限长，远程 `RemoteRerankerProvider` 保持原始刻度与完整上下文；`search_cognition` 支持 `date_from`/`date_to`（半开 UTC 区间并下推 `OutboundAudit`）与 `detail="index"`（单页帽 `12500` 字 / 60 条，按会话分层等距抽样、秒级 `as_of`、`user_global:` 配对 `↳ 助手要点:`，常规页帽 `5200` 字）；`point_latest`/`version_diff` 补路按隐私裁剪后 IDF 特异性与最早/最新锚点配对（零正则冲突伪事实）；`read_handle("episode:<id>")` 在 `user_global:` 拼接同秒分块与 `+5s` 紧邻助手回复（受 `clock_at` 截断）；`skip_observe` 只读轮跳过观察/手账/疲倦/FileOS 落盘，`search_turns`/`read_session`/`recall_session` 标记 `skip_persist=True`；`clock_at` 截断统一覆盖时间线工具与 FileOS/Artifacts/CogNodes/History A/OutboundAudit；`lexical_pack::pack_sum_episodes` 按多词覆盖与语义信号轮转防泛词饿死主题词，`read_handle` 随 `buildin_tools` 同步登记；
  - `broad_summary` 在由新到旧故事线上等距抽样并优先有里程碑/摘要主干线；常规故事线检索按多片段/跨会话/里程碑成熟度加权压低一次性微故事线；故事线命中批量附带最新里程碑（空摘要自动用里程碑或关联事实兜底）并带 `thread:<id>` 句柄，经 `read_handle("thread:<id>")` 按同群 / 私聊参与人 ACL 展开里程碑、事实与代表性片段（私聊读群线自动过滤非本人关联边、隐去群级摘要并裁剪他人发言）；
  - 分页渲染（`rag_search.py::line_pages`）将单页故事线占比限制为 `THREAD_PER_PAGE=3`（存在非故事线命中时），防止旧故事线占满 `OTHER_PAGE=10` 挤掉近期事实；
  - 跨期统计与宏观盘点统一走 `get_period_overview`（纯 SQL 聚合 `AIGroupUserActivityStats`、`CoreDataAnalysis`、`AIMemThread` 重要度排序含里程碑、`AIMemEntity` 连接度与手账归档索引；群内查单人跳过无 `group_id` 隔离的 `CoreDataAnalysis(USER)` 防跨群泄露）；`sleep_extract.transition_threads` 在休眠/归档流转时自动合成空摘要并分批自愈存量空摘要线；
  - 多成员档案按人独立配额防高活跃成员挤空沉默成员，并支持 SQL 直查 `masters` 称谓；自身账号 ID 短路基于原句与 `member_query`；`read_chat_history` 将说话人 ID 精确匹配与正文搜索分离，`role == "assistant"` 归属 `bot_self_id`。

- **Entity 两阶段去重**（`models.py::AIMemEntity.extract_and_upsert`）：Phase 1 精确名称 + `are_entity_kinds_compatible` 兼容矩阵匹配（禁止 `speaker`/`person` 与非人物实体合并）；未命中 Phase 2 Qdrant `name_dense` 向量相似，`similarity >= dedup_similarity_threshold(0.92)` 合并。**Phase 2 在写锁外** `prefetch_hybrid_name_ids`，锁内只 SQL 写（防持锁做 embed）。
- **群成员称呼权威隔离与名册**（`identity.py` / `group_profile.py` / `buildin_tools/identity_tools.py`）：`MemAlgebra` 群聊抽取前置 `[群成员名册]`（缺席被提及成员优先于活跃发言人，仅按 UID/展示名/已确认称呼排序，单次查询复用于落库）；后台外号经 `alias_rejection_reason` 统一校验（纯数字/纯标点/泛称/受保护称谓/唤醒词）、本人昵称去重（严格本群 `CoreUser`）与跨成员撞名拦截后**只写 `AIMemEntity`**（`record_entity_alias` 默认 `sync_group_profile=False`），统一经跨 2 窗佐证（`corroboration`）后晋升（已移除单窗词法直晋正则与 `evidence` 死契约），绝不自动晋升进 `group_profile.member_alias_ids`（`system_prompt` 权威称呼表与 `mention_resolver` 仅接受显式工具 `remember_user_alias` / `forget_user_alias` 与控制台编辑）。`PROTECTED_ALIASES` 统一收口于 `identity.py`；`remember_user_alias(replace=True)` 覆盖他人或任何成员在称呼表/实体表中已有绑定、普通成员撞他人昵称，以及 `forget_user_alias` 全群清除/解绑他人均需 `PM ≤ 3`（受保护称谓仍仅 `PM=0`），跨库写失败回滚 `group_profile`；`remove_member_alias` 与实体 `aliases`/`pending_aliases` 均按 `_normalize_surface_key` 归一化等价处理，控制台仅在无归一化等价键残留时同步移除 `group_profile`；`remove_entity_alias` 无 `user_id` 时仅扫 `speaker` 或有 UID 实体并同步刷新 `mention_resolver` 缓存，`list_group_members` 提供按需群成员名册（亦入 `INTERNAL_DATA_PACK`）。
- **Edge 五态与写锁**（`algebra.py`）：语义等价只 `MERGE` 累加 `mention_count` 并同步最新富化边向量与 `expired_at_ts`；有依据变更走 `SUPERSEDE`；明确取消无替代走 `RETRACT`；矛盾/本人否认传闻走 `CONTRADICT` 双边互相挂接。
- **SQLite 写队列**（`utils/database/write_gate.py`）：`sqlite_write_gate` 串行化 Episode / Entity /
  Edge / Preference / `touch_accessed` / `touch_applied` / 生命周期写；LLM 与向量在锁外。

> 🟡 **评测回灌提供两条本地受控路径**（默认 404，需 `GSUID_LOCAL_TEST_MODE=1`）：
> 1. `batch_observe`（granular Episode + 窗口化抽取，大语料回灌/图谱评测，详见 [§12.20](./12-developer-pitfalls.md)）；
> 2. `replay_observe` + `replay_observe/ready`（`split_observe_windows` + `IngestionWorker.ingest_replay_window`，严格复用生产窗口切分、Pass 1/Pass 2 与 assistant 仅上下文语义，供 `eval/run_eval.py longmem ingest-prod` 端到端验证生产链路）。

> 🔴 **IngestionWorker 必须跑在主事件循环**（历史缺陷，必读 [§12](./12-developer-pitfalls.md)）。曾
> 改成独立线程双事件循环（动机"避免 LLM 调用阻塞主循环"是**误判**——LLM 调用是 `await` 的纯
> 网络 I/O，等待期间不占循环）。双循环与主循环共享三个循环亲和资源（pydantic_ai 缓存的
> `httpx.AsyncClient`、全局 SQLAlchemy 引擎、全局 `AsyncQdrantClient`），批次超时的跨循环取消
> 击穿主循环 Proactor（WinError 995 → InvalidStateError → 主循环崩溃 → **WS 全线断连**）。现已
> 回归主循环 `asyncio.create_task`（与 ImageUnderstandWorker 同架构）。**不要再尝试独立线程。**

## 9.5 检索与提示词渲染（`memory/retrieval/` 与 `kits/memory.py`）

- **System-1**（`system1.py`）：对 `memory_episodes` / `memory_entities` / `memory_edges` 分别执行 Dense + BM25 混合检索（支持 `entity_kinds` / `target_entity_kinds` 下推过滤）与私聊跨群属主下推。
- **合并 + Reranker**（`dual_route.py`）：`dual_route_retrieve()` 合并 S1 + FTS5 + 线程时间轴（`thread_recall.py`）→ Reranker 重排（`route_helpers.py`，边精排读取富化 `index_text`）→ `MemoryContext`。
  - **生产 H05 自动注入**（`kits/memory.py::format_retrieved_memory`）：`is_pure_chitchat_query()` 零问号纯寒暄直接跳过；实义轮主查结构化事实边（`include_episodes=False, include_entities=False, inject_preferences=False`），经 `to_prompt_text(..., dense_only_floor=0.55, max_facts=min(5, fact_max_inject))` 仅注 `≤5` 条高置信结构化事实；当注入边不足 2 条且 Qdrant 与精排均就绪时，经 `privacy.py` 单一事实源裁剪（私聊行级切除同群他人原话并补 `[群:]` 标签、群聊走水位线）后按高精度精排门槛（`≥0.68`，`reranker.py` 按本地模型表校准、远程与未知本地模型保持原刻度）补注 `≤2` 条人类原话片段（附 `episode:` 句柄），并并发检索近 48h 同账号（`bot_self_id`）词面相关自身出站审计（已在当前线程视图的跳过）；**仅对实际进入 Prompt 的 `mem.injected_edge_ids` 后台调用 `AIMemEdge.touch_accessed`**。
  - **按需深度检索**（`cognition/facade.py::search_cognition`）：传 `entity_kind` 时关闭非记忆后端并联合 Qdrant `target_entity_kind` + SQL 全时段采样；支持 `date_from`/`date_to` 与 `detail="index"` / `entity_kind` 组合检索（均经 `privacy.py` 单源裁剪与 `scope.clock_at` 截断）；支持 `archived` 故事线与 `CogKind.JOURNAL` 分片/归档检索；`DEFAULT_RECALL_KINDS` 含 `CogKind.OUTBOUND`（唯一走 `OutboundAudit` 审计后端并按 `bot_self_id` 隔离，`_search_nodes` 显式排除 `OUTBOUND` 防双命中）。
  - 排序 / 摘要问句走 **thread recall**（`thread_recall.py`）：混合检索给 session 打分后 SQL 展开用户原文，按 `chrono_diverse` 取样并以编号骨架渲染。

```python
@dataclass
class MemoryContext:
    episodes: list[Episode]; entities: list[Entity]; edges: list[Edge]
    injected_edge_ids: list[str]; retrieval_meta: RetrievalMeta
    def to_prompt_text(
        self,
        max_chars: int,
        *,
        dense_only_floor: float | None = None,
        max_facts: int | None = None,
        include_episodes: bool = True,
        ...,
    ) -> str: ...
```

## 9.6 存量纠偏与接地迁移（`ai_core/migrations/`）

旧 System-2 分层图（`hiergraph.py` / `AIMemCategory*` / `mem_category_entity_members`）已于 `schema_v2` 物理删除，相关前端展示改为虚拟投影。存量数据升级由两个启动后台无损迁移承接（均接入 `shutdown_memory_system` 清理）：

- `memory_nondestructive_v2_1.py`：原子备份 + 畸形 `self:` scope 修复 + 非人类说话人降级 + 补建说话人实体 + 故事线状态归档/休眠流转。
- `memory_entity_grounding_v1.py`：排在 `v2.1` 回刷之后执行（流式分页扫描、写前校验 `_row_diverged` 乐观防并发覆盖），压缩膨胀摘要（说话人 `≤80` / 非说话人 `≤120`）、补全非说话人开放 `tags`、按 `(scope_key, id)` 游标分批重嵌富化边向量，并监听 `enable`/`enable_memory` 运行时开关。

## 9.7 数据库模型（`memory/database/models.py`）

记忆系统用 `SQLModel, table=True`（**非** `BaseIDModel`），主键 `uuid.uuid4()`，已合并为四表 + 偏好表：

| 模型 | 表名 | 说明 |
|------|------|------|
| `AIMemThread` | `aimemthread` | 跨 session 故事线脊柱（`status`: `active`/`dormant`/`archived`，含 `participant_uids_json`） |
| `AIMemEpisode` | `aimemepisode` | 原始对话片段；`session_id` / `turn_index` / `thread_id`；索引 `(scope_key, session_id, valid_at)` |
| `AIMemEntity` | `aimementity` | 具名实体节点（唯一约束 `(scope_key, name)`，含 `entity_kind`、`tag`、`aliases_json`） |
| `AIMemEdge` | `aimemedge` | 五态事实边（`fact`/`valid_at`/`invalid_at`/`expired_at`/`decay_score`/`mention_count`/`last_accessed`） |
| `AIMemPreference` | `aimempreference` | SQL-only 用户偏好/纠错规则（见 `memory/database/preference.py`） |

关联表：`mem_episode_entity_mentions`。`session_id` 按 `valid_at` 间隔切分（默认 `session_gap_seconds=1800`）。

> ⚠️ **ORM Relationship 用 `lazy='noload'` 显式加载**，不是 `'selectin'`（历史缺陷 D-17：N+1
> 查询）。向量去重用 `asyncio.gather` 并行而非 O(N) 串行 await（D-15）。

## 9.8 向量存储（`memory/vector/`）

复用 `rag/base.py` 的 Qdrant 客户端 + `embedding_provider`，3 个独立 Collection：
`memory_episodes` / `memory_entities` / `memory_edges`。统一建立 `scope_key`（KEYWORD）与 `valid_at_ts`（FLOAT）Payload 索引，并在 `memory_entities` 补建 `entity_kind`、在 `memory_edges` 补建 `target_entity_kind` keyword 索引（`vector/startup.py`）。用 `client.query_points()`，边向量索引串通过 `build_edge_vector_payload` 统一构造。

控制台 `POST /api/ai/memory/hiergraph/rebuild` 对账 Episode 的全部预期向量分块；任一分块缺失或 chunk 0 的 `chunk_total` 漂移时，先按父 `episode_id` 删除再重写。传 `vectors_only=true` 可跳过 FTS 重建，只补偿 Qdrant 向量。

## 9.9 偏好记忆（Procedural / Preference Memory，2026-06-15，默认开）

与 Episode/Entity/Edge 三层**陈述性**记忆正交，新增 `AIMemPreference` 表（**SQL-only、不写
向量**），承载"针对 Agent 未来行为的纠正 / 偏好规则"（"以后画图用竖图""按我时区"）。

链路：

- **门控探测**（`observer.py`）：纯规则零 LLM 的 `detect_correction_intent()` 命中纠错意图 →
  强制 `HIGH` + 即时 flush。
- **蒸馏门控**：实体抽取 LLM 顺手判 `pref` 布尔位（`prompts/extraction.py` 的
  `PREFERENCE_FLAG_INSTRUCTION`），命中才跑第二次独立蒸馏 LLM
  （`worker._extract_and_upsert_preferences`）。
- **轨迹背景**（`ingestion/tool_trace.py`）：有界 ring buffer 记最近工具调用，供蒸馏把"参数
  传错了"蒸成带具体参数的规则。
- **写入**：`AIMemPreference.upsert()`（语义等价强化 / 极性反转软停用 / 新建）。
- **注入**（`self_cognition.py::load_speaker_preference_tail`）：H05 主记忆块已传 `inject_preferences=False` 并下线 `evidence_mode`；单说话人偏好改为尾块 `speaker_preference` 单出口注入（最多 4 条 `general` 规则，命中能力域时附带域规则，屏蔽 `possession`/one-off 误抽）。显式调用 `dual_route_retrieve(..., inject_preferences=True)` 与 `search_cognition` 时仍可按能力域检索偏好。
- **生命周期**（`lifecycle/consolidation_worker.py`）：按 salience 裁剪，纠错类受保护。
- **清空联动**（`clear_ops.py`）：清空用户记忆一并删偏好规则。

**能力域精确化（"装配后回传"）**：`GsCoreAIAgent.run()` 装配工具后把本轮工具的
`capability_domain` 集合回填 `self._last_assembled_domains`，经
`get_assembled_capability_domains()` 暴露；`handle_ai` 下一轮检索读回，**只注入"本轮可用工具"
相关的软偏好**，避免无关规则挤占预算 / 分散工具调用注意力。

> ⚠️ **默认开的成本**：开箱启用工具轨迹记录 + 纠错探测 + 第二次蒸馏 LLM + 置顶强约束注入。
> 误抽偏好以强约束置顶可能过度约束工具调用（已有 WebConsole 软停用 + salience 裁剪 + 精确能力
> 域过滤兜底）。`tool_trace` 是进程内存，多实例不共享。

## 9.10 记忆生命周期（C11，`memory/lifecycle/`）

`run_lifecycle_maintenance` 由 APScheduler **每周**触发，纯规则无 LLM：

- **巩固**：`mention_count ≥ 3` 的高频 Edge `decay_score` 回升 1.0。
- **衰减**：14 天未检索且非高频的 Edge `decay_score *= 0.85`。
- **遗忘**：`decay_score < 0.1` 的 Edge 物理删除（SQL + Qdrant）。
- **孤儿实体回收**（遗忘 Edge 后）：非 speaker、无 edge、`updated_at` 超 10 天的孤儿物理删除
  （SQL + Qdrant + 递减分层图计数，按 500 分块）。

`ingestion/edge.py` 增否定极性矛盾检测：同 src/tgt 高相似但极性相反 → 旧 Edge 软删除 + 记
`AIMemConflict`，不向 LLM 堆叠新旧矛盾。

## 9.12 多模态摄入（C9，`memory/ingestion/multimodal.py`）

Observer Hook 检测到图片 → `submit_image_observation` 纯规则过滤（URL 去重 + 按 scope 限流）→
投入独立 `_multimodal_queue`（与文本 `observation_queue` **物理隔离**）→ `ImageUnderstandWorker`
异步调 `understand_image` 转述 → 以 `[图片理解]` 前缀包装成观察记录推入主 `observe()` 管道。
**图片风暴不阻塞文本聊天。**

## 9.13 配置项（`memory/config.py` 与 `configs/ai_config.py`）

全局单例 `memory_config = MemoryConfig()`。要点：`observer_enabled`(True) /
`observer_blacklist` / `ingestion_enabled`(True) / `enable_retrieval`(True) /
`enable_system2`（固定 `False`，兼容保留）/ `enable_user_global_memory`(True) /
`retrieval_top_k`(15) / `memory_inject_max_chars`(2000) / `fact_max_inject`(8，H05 再按 5 条取严) /
`dedup_similarity_threshold`(0.92) / `idle_flush_seconds`(180)（`evidence_mode` 已下线）。

> ⚠️ **本表是 dataclass 字段默认值，不是配置文件里的值**。`batch_max_size` /
> `batch_interval_seconds` 等**不在** `data/ai_core/memory_config.json` 里，改默认值要改代码。
> 这份表历史上与代码漂移过（文档写 1800/30，代码是 7200/80）——**以 `memory/config.py` 为准**。

记忆运行统计集成在 AI Statistics（`record_memory_*`，7 项指标进 `AIDailyStatistics`，见
[§11](./11-statistics-webconsole-database.md)）。

## 9.14 认知枢纽与公共域（2026-08-16）

记忆图谱（`aimem*`）继续**分群**：同名实体在不同 `scope_key` 永远是两行，禁止跨群 merge。
世界知识（百科/手册）不进记忆图，活在认知层的**公共枢纽**上：

| 域 | `AICogNode.scope_key` | 放什么 |
|----|----------------------|--------|
| 公共 | `""` | `ref=world:{plugin}:{正式名}` 枢纽 + `AICogAttachment` 挂件（正文仍在 `_ENTITIES` / `aichunk` / FileOS） |
| 环境 | `group:` / `user_global:` | 本 scope 的 Entity 镜像（`ref=ent:{id}`，`canon` 指向世界枢纽） |

环境→世界只在**完整匹配**到恰好一颗已有枢纽时打 `RELATED`（去空白、CJK 原样、ASCII 小写）。
别名 surface（`lookup_surface` 无歧义命中）直接用正式名再找枢纽；SQL 用 `lower(title)`
对齐 ASCII 大小写（库内 `NorthStation` 对得上查询 `northstation`）。
**不是**记忆去重的 0.92 阈值，也不是子串/向量互链。歧义 surface、短词、解析失败都不连。
群聊抽取**不新建** `world:`；说话人（`is_speaker` / tag Speaker）不拿去连公共层——
摄入钩子与**启动扫描** `scan_entities_to_world` 都跳过。
路径卡里的「本群事实」读 `AIMemEdge.get_for_entities(..., 本轮唯一 scope_key)`，禁止跨群。

知识来源（插件 / 手动导入 / 网页搜索 **query** / `attach_article`）**先查已有再过门新建**：
可索引、别名无歧义、无句读、长度 ≤32。枢纽键是 `world:{插件}:{正式名}`，**不要按标题全球合并**。
跨插件同名（两边都登记「深渊」）各建一颗；只有别名全球唯一属主时，其它插件的文才并进那颗。
正式名来自 `entity` 字段 / 本插件 `ai_alias` / 标题独立段或**前缀主语**上的 tag，**不猜**
「左边是名字、右边是栏目」。未登记且自身含切词符、又不是标题独立段的 tag 不当正式名。
同长多个 tag 时取标题前缀那一个。知识 `plugin` 字符串和 alias 模块名不一致时，表面只被
一个插件登记仍可用那份正式名。文档显式 tag 允许单字 CJK 当挂载主语；聊天扫词与
`lookup_surface` 仍守短词/歧义门。合词 tag、没 tag 也没别名的索引页仍跳过。
写入继续漏不可错；`search_cognition` 展开路径卡时按本群 env 连边排序，没有本群证据就两卡并列，不偷选。
群关系/进度留在记忆边，不升级成公共蓝线。
网页落盘短标题取 `query:`，整页 SERP 只留规则摘要（FileOS + 挂件），禁止把
`<search_results>` 或结果正文当公共名词。

Agent 补文落 SQL 时打标签 `hub:{正式名}`，重建挂载只回挂已有枢纽，**启动扫描不**从 agent
源新建 `world:`（写入当时 `attach_article` / 网页弱挂可以建）。WebConsole 节点详情与
`search` 同一套属主/scope 可见性（`node_visible_to`）。
选定全文只 inline `kb_plugin:` / `kb_kbdoc:`；FileOS `to_` 只出现在路径卡，由
`read_handle` 做属主 ACL。

回想入口仍是 `search_cognition`；每轮自动注入（H05）仅提供 ≤5 条高置信结构化事实
（不查 Episode/Entity，无 Reranker 时按 `H05_DENSE_ONLY_FLOOR=0.55` 门控；单说话人偏好由
`speaker_preference` 单出口注入）。写入侧为非说话人实体抽取开放上位词 `tags` 并对摘要封顶，
边向量统一通过 `build_edge_vector_payload` 富化上位词与锚点简介；`search_cognition` 支持
`entity_kind` 跨任意时间跨度检索，并将 `archived` 故事线与 `CogKind.JOURNAL` 手账归档纳入统一检索。
存量旧数据由启动后台迁移 `migrations/memory_entity_grounding_v1.py`（排在 v2.1 回刷之后、接入停机清理）
无损补全开放标签、压缩膨胀摘要并按游标重嵌富化边。
统一写走 `cognition.remember.MemoryWrite`（落盘 / 任务终态 / 笔记 / record / artifact
都登记同一份元数据，正文不搬家）。`web_search` / `web_fetch` **先写后读**：≥40 字即
同步落 FileOS，当轮可被联邦命中。联邦补路还包括 History A 近窗、`record_*`、图片、表情；
产物摘要有向量索引。主人格不暴露 `list/grep_persisted` / `search_image` / `search_meme` /
`artifact_get`（深读只留 `read_handle`）。详见
[`docs/AI_AGENT_LIFECYCLE_SEQUENCE.md`](../../../../docs/AI_AGENT_LIFECYCLE_SEQUENCE.md) §S.5 / §15.2。
