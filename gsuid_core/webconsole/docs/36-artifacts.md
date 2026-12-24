# Artifact Hub API - `/api/ai/artifacts`

> 后端实现：`gsuid_core/webconsole/artifacts_api.py`（2026-05-22 落地，v2 多代理协作）
>
> 数据来源：`gsuid_core/ai_core/planning/models.py` 的 `AIAgentArtifact` 表。
>
> 关联文档：[35-kanban.md](./35-kanban.md) / [37-workspace.md](./37-workspace.md)

「Artifact Hub」是 v2 多代理任务树之间传递结构化产出的总账。每条 artifact 有
唯一 `res_xxx` 句柄、归属一棵任务树（`root_task_id`）下的某个节点（`task_id`），
落盘路径形如 `data/ai_core/artifacts/<root>/<task>/<res_id>/payload.<ext>`。

**类型（`artifact_kind`）**：

| 值 | 来源 | 说明 |
|----|------|------|
| `output` | LLM 工具 `artifact_put` | 子任务的主交付物 |
| `workspace_file` | 命令工具执行后自动扫描 | 命令在 workspace 写入的文件 |
| `log` | （保留） | 中间日志 |
| `report` | （保留） | 报告类 |
| `patch` | webconsole / 上传 / 主动审查 | 待应用的代码 patch |

**inline vs 落盘**：≤4KB 文本走 `payload_inline`（直接返回），更大走
`payload_path` 落盘（用 raw 端点下载）。

---

## 1. 列表

`GET /api/ai/artifacts` 按 `created_at` 从新到旧返回一页。调用必须带下面三种过滤之一。同时带 `task_id` 和 `root_task_id` 时，Core 只按 `task_id` 过滤。

```
GET /api/ai/artifacts?root_task_id=task_xxx&limit=50&offset=0
GET /api/ai/artifacts?task_id=task_yyy&limit=50&offset=0
GET /api/ai/artifacts?scope=all&from_profile=stock_agent&limit=50&offset=0
```

- `task_id`：该任务自己的产出物。
- `root_task_id`：该任务树下的产出物。
- `scope=all`：全部产出物。网页 `/ai-artifacts` 用这个。
- `from_profile`：按产出代理（From）过滤，可与上述任一分支叠加。留空表示不限。
- `artifact_kind`：按产出类型（`output` / `workspace_file` / `log` / `report` / `patch` / `draft`）过滤。
- `keyword`：关键词搜索。默认（`search_body=false`）走 SQL `LIKE`（转义 `%`/`_`，支持精确子串匹配 `summary` / `id` / `root_task_id` / `task_id` / `from_profile`）。
- `search_body`：默认 `false`。设为 `true` 且独立 FTS5 索引（`data/ai_core/outputs_fts.db`）就绪时，走全文索引检索元数据与文本正文（自动跳过图片/二进制）；索引未就绪时自动回退 SQL。
- `created_from` / `created_to`：按生成时间过滤（支持 `YYYY-MM-DD` 或 ISO 时间串，`created_to` 仅日期时包含当日结束）。

分页参数：

- `limit`：本页条数。默认 500，最小 1，最大 2000。看板不传 `limit` 时仍一次取最多 500 条。
- `offset`：跳过的条数。默认 0。
- `include_expired`：默认 `false`。`false` 时不返回已过期行。`expires_at` 为空的行保留。

```jsonc
{
  "data": {
    "count": 50,
    "total": 120,
    "limit": 50,
    "offset": 0,
    "has_more": true,
    "search_engine": "sql",
    "index_status": {
      "ready": true,
      "indexing": false,
      "failed": false,
      "indexed_artifacts": 120,
      "indexed_tool_outputs": 80,
      "total_artifacts": 120,
      "total_tool_outputs": 80
    },
    "items": [
      {
        "id": "res_a1b2c3d4e5f6",
        "root_task_id": "task_xxx",
        "task_id": "task_yyy",
        "parent_task_id": "task_xxx",
        "from_profile": "internal_reporter",
        "artifact_kind": "output",
        "mime": "text/markdown",
        "summary": "周报草稿 v1",
        "size_bytes": 1234,
        "has_inline": true,
        "has_payload_path": false,
        "payload_path": "",
        "created_at": "2026-05-22T10:11:12",
        "expires_at": "2026-06-21T10:11:12"
      }
    ]
  }
}
```

### 1.1 From 去重列表

`GET /api/ai/artifacts/from-profiles?include_expired=false` 返回当前出现过的
`from_profile` 与条数（按条数倒序），以及 `artifact_kinds` 类型候选列表，供网页 `/ai-artifacts` 下拉补全：

```jsonc
{
  "data": {
    "count": 2,
    "items": [
      { "from_profile": "stock_agent", "count": 42 },
      { "from_profile": "research_agent", "count": 7 }
    ],
    "artifact_kinds": ["output", "report"]
  }
}
```

---

## 2. 详情 + 预览

```
GET /api/ai/artifacts/{res_id}?keyword=...
```

返回元数据 + `payload_preview`（inline 整段；或落盘前 8000 字预览）+ `payload_kind`（`text` / `image` / `binary`，图片与二进制不产出文本预览）+ `match_snippets`（传 `keyword` 时的正文命中片段，最多 5 段）：

```jsonc
{
  "data": {
    "id": "res_...",
    "summary": "...",
    "has_inline": true,
    "payload_preview": "# 本周热点\n- 话题1...\n",
    // 触发来源审计（读取产生它的任务；历史任务为空字符串）
    "trigger_source": "scheduled_task",   // chat / autonomy / proactive / scheduled_task / subagent / kanban / webconsole / recurring / other
    "trigger_actor": "scheduled_executor",
    "trigger_ref": "sched_task_xxx_1710000000",
    "recurring_trigger": null
  }
}
```

`trigger_source` 等字段由 `AIAgentTask` 的审计列派生；历史周期实例只有根任务带
`template_root_id`，详情接口会自动回退到根任务补齐。周期实例自身不存 cron 规则，
`recurring_trigger` 由接口顺着 `trigger_ref` 回读模板补出。

---

## 3. 下载原始 payload

```
GET /api/ai/artifacts/{res_id}/raw
```

仅当 `has_payload_path=true` 时返回 `FileResponse`，`Content-Type` 取 `mime` 字段。
inline 类型应直接用详情端点。

---

## 4. 删除

```
DELETE /api/ai/artifacts/{res_id}
```

同时清理落盘文件（若存在）和数据库行。前端应弹确认。

---

## 5. 延长 TTL

```
POST /api/ai/artifacts/{res_id}/extend-ttl?days=30
```

把 `expires_at` 重设为"now + days"。每日 04:00 由定时任务自动清理过期行、落盘文件与 FTS5 侧库索引。

---

## 5.1 全文索引状态与手动对账

- `GET /api/ai/outputs/index-status`（`require_auth`）：纯内存读取 `index_status`（`ready` / `indexing` / `failed` / 已索引与总数），供控制台低开销轮询进度，不触发 SQL 查询。
- `POST /api/ai/outputs/index-reconcile`（`require_admin`）：后台异步启动 FTS5 双向对账，供启动对账失败后重试；接口在返回前同步置 `indexing: true`、`failed: false`，便于前端立即进入轮询态。

---

## 6. 前端界面建议

### 6.1 任务详情里的 Artifact Tab

- 表格：`res_id` 短句柄（前 8 位）+ `artifact_kind` 图标 + `summary` + 来源画像 +
  大小 + 时间。
- 行点击展开 inline / 预览；落盘文件展示「下载」按钮。
- `from_profile` 用与画像表一致的颜色 Tag。

### 6.2 跨树查询禁止说明

- 后端 API 不限制跨任务树查询 artifact（管理员视角），但 **LLM `artifact_get`
  工具会按 `root_task_id` 校验**——前端只是查看，不会让 AI 越界读到别人任务树的
  产出。

### 6.3 安全提示

- inline 内容可能含敏感数据（如评估结果里出现的用户句柄、生成的报告）；
  前端展示时遵从用户授权层级。
- `extend-ttl` 端点最大 365 天，避免无限延长导致磁盘占用失控。
