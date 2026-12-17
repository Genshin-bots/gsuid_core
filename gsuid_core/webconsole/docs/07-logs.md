# 7. 日志 API - /api/logs

## 7.1 获取日志列表
```
GET /api/logs
```

**Query 参数**：
- `date`: 日期 YYYY-MM-DD，默认今天（与 start_date/end_date 互斥）
- `start_date`: 开始日期 YYYY-MM-DD，与 end_date 配合使用进行多日期搜索
- `end_date`: 结束日期 YYYY-MM-DD，与 start_date 配合使用进行多日期搜索
- `level`: 级别筛选 (info/warn/error/debug)
- `source`: 来源筛选 (api/auth/database/scheduler/core)
- `search`: 文本搜索，匹配日志内容（支持模糊匹配）
- `page`: 页码，默认1
- `per_page`: 每页数量，默认50

**使用示例**：
```bash
# 单日期搜索
GET /api/logs?date=2024-01-01

# 日期范围搜索
GET /api/logs?start_date=2024-01-01&end_date=2024-01-07

# 日期+等级+文本组合搜索
GET /api/logs?date=2024-01-01&level=error&search=数据库连接失败

# 多日期范围+文本搜索
GET /api/logs?start_date=2024-01-01&end_date=2024-01-07&level=warn&search=超时
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "count": 100,
        "rows": [
            {
                "id": 1,
                "log_id": 42,
                "date": "2024-01-01",
                "timestamp": "2024-01-01 12:00:00",
                "level": "info",
                "source": "core",
                "message": "日志内容",
                "details": null
            }
        ],
        "page": 1,
        "per_page": 50
    }
}
```

**响应字段说明**：
- `id`: 分页后的序号（页面内递增）
- `log_id`: 日志在当天日志文件中的原始行号（用于上下文查询的定位标识）
- `date`: 日志所属日期，格式 YYYY-MM-DD（用于上下文查询的定位标识）
- 其余字段同前

---

## 7.2 获取可用日期列表
```
GET /api/logs/available-dates
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": ["2024-01-01", "2023-12-31"]
}
```

---

## 7.3 获取日志来源
```
GET /api/logs/sources
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": ["api", "auth", "database", "scheduler", "core"]
}
```

---

## 7.4 获取日志统计
```
GET /api/logs/stats
```

**Query 参数**：同 7.1

**使用示例**：
```bash
# 单日期统计
GET /api/logs/stats?date=2024-01-01

# 多日期范围统计
GET /api/logs/stats?start_date=2024-01-01&end_date=2024-01-07

# 带筛选条件的统计
GET /api/logs/stats?date=2024-01-01&level=error&search=失败
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "total": 100,
        "total_pages": 2,
        "per_page": 100,
        "info_count": 80,
        "warn_count": 15,
        "error_count": 5,
        "debug_count": 0
    }
}
```

---

## 7.5 获取日志上下文
```
GET /api/logs/context
```

当用户通过搜索定位到某条关键日志后，可使用此接口获取该日志前后的上下文日志，帮助快速理解关键日志的发生背景。

**Query 参数**：
- `log_id`: **必填**，目标日志的原始行号（来自 `/api/logs` 返回的 `log_id` 字段）
- `date`: **必填**，目标日志所在日期，格式 YYYY-MM-DD（来自 `/api/logs` 返回的 `date` 字段）
- `before`: 获取目标日志之前的日志条数，默认10，最大100
- `after`: 获取目标日志之后的日志条数，默认10，最大100

**使用示例**：
```bash
# 获取 log_id=42 前后各10条日志
GET /api/logs/context?log_id=42&date=2024-01-01

# 获取 log_id=42 前各5条、后各20条日志
GET /api/logs/context?log_id=42&date=2024-01-01&before=5&after=20

# 获取 log_id=100 前各50条日志（不获取后续日志）
GET /api/logs/context?log_id=100&date=2024-01-01&before=50&after=0
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "target": {
            "log_id": 42,
            "date": "2024-01-01",
            "timestamp": "2024-01-01 12:00:00",
            "level": "error",
            "source": "core",
            "message": "数据库连接失败"
        },
        "before_logs": [
            {
                "log_id": 41,
                "date": "2024-01-01",
                "timestamp": "2024-01-01 11:59:58",
                "level": "info",
                "source": "core",
                "message": "正在尝试连接数据库..."
            }
        ],
        "after_logs": [
            {
                "log_id": 43,
                "date": "2024-01-01",
                "timestamp": "2024-01-01 12:00:02",
                "level": "warn",
                "source": "core",
                "message": "将在5秒后重试连接"
            }
        ],
        "before_count": 10,
        "after_count": 10,
        "total_in_date": 500,
        "has_more_before": true,
        "has_more_after": true
    }
}
```

**响应字段说明**：
- `target`: 目标日志的完整信息
- `before_logs`: 目标日志之前的日志列表（按时间正序排列，最近的在前）
- `after_logs`: 目标日志之后的日志列表（按时间正序排列）
- `before_count`: 实际返回的前置日志条数
- `after_count`: 实际返回的后置日志条数
- `total_in_date`: 该日期当天的日志总条数
- `has_more_before`: 前方是否还有更多日志（用于前端判断是否显示"加载更多"按钮）
- `has_more_after`: 后方是否还有更多日志

**错误响应**：
```json
// 日期不存在
{"status": 404, "msg": "该日期的日志不存在", "data": null}

// log_id 不存在
{"status": 404, "msg": "未找到指定的日志条目", "data": null}
```

**前端集成建议**：
1. 在日志搜索结果列表中，每条日志记录都包含 `log_id` 和 `date` 字段
2. 用户点击某条日志的"查看上下文"按钮时，调用此接口传入对应的 `log_id` 和 `date`
3. 利用 `has_more_before` / `has_more_after` 字段实现"加载更多"的无限滚动体验
4. 可通过增大 `before` / `after` 参数值实现分页式上下文加载

---

## 7.6 实时日志流
```
GET /api/logs/stream
```

使用 Server-Sent Events (SSE) 实时推送日志内容。

**Query 参数**：
- `level`: 允许推送的日志级别列表，支持重复参数。默认为 `DEBUG`、`INFO`、`ERROR`。传 `all` 时推送全部级别日志。

> **推送策略**：服务端仅推送 `level` 列表中指定的级别日志。默认推送 DEBUG/INFO/ERROR，前端如需切换级别可断开并使用新的 `level` 参数重连 SSE。

**使用示例**：
```bash
# 默认：仅推送 DEBUG、INFO、ERROR
GET /api/logs/stream

# 推送全部级别日志
GET /api/logs/stream?level=all

# 自定义级别组合：推送 DEBUG、INFO、WARNING、ERROR
GET /api/logs/stream?level=DEBUG&level=INFO&level=WARNING&level=ERROR

# 仅推送 ERROR 和 CRITICAL
GET /api/logs/stream?level=ERROR&level=CRITICAL
```

**SSE 数据格式**：
```json
data: {"level": "DEBUG", "message": "...", "message_type": "html", "timestamp": "05-28 10:00:00"}

data: {"level": "INFO", "message": "...", "message_type": "html", "timestamp": "05-28 10:00:01"}
```

**前端接入示例**：
```javascript
// 默认连接（DEBUG/INFO/ERROR）
const eventSource = new EventSource('/api/logs/stream');

// 自定义级别连接
const levels = ['DEBUG', 'INFO', 'WARNING', 'ERROR'];
const eventSource = new EventSource(`/api/logs/stream?${levels.map(l => `level=${l}`).join('&')}`);

eventSource.onmessage = (event) => {
    const log = JSON.parse(event.data);
    appendLogToConsole(log); // 服务端已过滤，直接显示
};
```

> **注意（issue #283）**：本接口是 SSE，浏览器 `EventSource` 一定会带
> `Accept-Encoding: gzip`，且 JS 侧无法去掉——所以**任何压缩 / 缓冲层都会让实时性失效**。
> 应用层依赖 starlette ≥ 0.46（`GZipMiddleware` 会跳过 `text/event-stream`，#2871；
> 1.5.0 起还会逐块 flush，#3419），`tests/test_sse_gzip_bypass.py` 钉住了该行为；
> 若经 Nginx 等反代，还需对 `/api/logs/stream` 关闭 `proxy_buffering` 与 `gzip`
> （端点已发 `X-Accel-Buffering: no` 和 `Cache-Control: no-transform` 作为提示）。
> 排查见 `gscore-deploy` Skill 的 16.12b。

---

## 7.7 获取可用日志级别
```
GET /api/logs/levels
```

返回可用的日志级别列表，供前端实时日志级别下拉选择器使用。

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": [
        {"label": "全部", "value": "all"},
        {"label": "TRACE", "value": "trace"},
        {"label": "DEBUG", "value": "debug"},
        {"label": "INFO", "value": "info"},
        {"label": "SUCCESS", "value": "success"},
        {"label": "WARNING", "value": "warning"},
        {"label": "ERROR", "value": "error"},
        {"label": "CRITICAL", "value": "critical"}
    ]
}
```

---

## 7.7.1 日志控制台配置

用于跨设备/会话持久化用户在前端日志控制台选择的级别偏好（例如 `LogContext` 中选定的可见级别）。其工作模式与 [`ThemeContext`](../src/contexts/ThemeContext.tsx) 主题配置一致：读取时补默认值，写入时落盘到本地 JSON。

### 字段说明

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `visible_levels` | `string[]` | 否 | `["debug", "info", "warning", "error"]` | 用户希望显示的日志级别 `value` 列表。空数组/缺省时由后端返回默认值。值必须落在 `GET /api/logs/levels` 返回的 `value` 集合中（不含 `all`，`all` 是前端 UI 标志，非真实级别）。 |

> **存储位置**：`data/logs/configs/logs_config.json`（`gsuid_core.data_store.LOGS_CONFIG_PATH`），目录不存在时会自动创建。

### 7.7.1.1 获取日志控制台配置

```
GET /api/logs/config
```

**认证**：需要（`Authorization` 头，参见 [01-auth.md](./01-auth.md)）

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "visible_levels": ["debug", "info", "warning", "error"]
    }
}
```

**说明**：
- 读取时若存储中没有 `visible_levels`（旧版本后端持久化数据或新部署），返回时会自动补默认值 `["debug", "info", "warning", "error"]`，避免前端拿到 `undefined` 触发回退逻辑。
- 存储中包含非法 `value`（如 `all`、未在 `GET /api/logs/levels` 中出现的字符串）时，会在响应时剔除，确保返回内容始终是合法集合的子集。

### 7.7.1.2 保存日志控制台配置

```
PUT /api/logs/config
```

**认证**：需要（`Authorization` 头，参见 [01-auth.md](./01-auth.md)）

**Content-Type**：`application/json`

**请求体**：
```json
{
    "visible_levels": ["debug", "info", "warning"]
}
```

**响应**：
```json
{
    "status": 0,
    "msg": "saved",
    "data": {
        "visible_levels": ["debug", "info", "warning"]
    }
}
```

**字段约束**：
- `visible_levels` 必须是 `string[]`，每个元素应是 `GET /api/logs/levels` 返回的合法 `value`（小写、不含 `all`）。
- 后端会做合法性校验，剔除不在白名单内的值；数组可以为空（表示用户主动全不选）。
- 不允许出现 `all` 这个特殊值（它是前端 UI 标志，非真实级别），后端会自动忽略。

**错误码**：

| `status` | `msg` | 场景 |
| --- | --- | --- |
| `0` | `ok` / `saved` | 成功 |
| `1` | `保存失败` | 服务端写入磁盘失败 |
| `401` | `unauthorized` | 未登录或 token 失效 |
| `422` | （FastAPI 默认） | 请求体 JSON 格式不合法（缺 `visible_levels` 时回退为空数组） |
| `500` | `internal error` | 服务端异常 |

---

## 7.8 追踪日志 API

> **适用范围**：仅追踪**命令执行路径**（用户发送 `/command` 或消息触发插件函数）。AI 核心路径（LLM 调用、tool use 等）有独立的 `ai_session_logs_api`，不走此追踪系统。
>
> HTTP `/api` 请求追踪是另一套账本，见 [45-http-traces.md](./45-http-traces.md)；不要把 HTTP 流量写入本节的 `logs/traces/` 或 `/api/traces*`。

### 存储架构

| 层级 | 内容 | 用途 |
|------|------|------|
| 内存（仅执行中） | `TraceLogEntry` 列表 | **正在执行中**追踪的实时查询；命令一结束即落盘并从内存移除，不做内存保留 |
| JSONL 目录 | `logs/traces/YYYY-MM-DD/index.jsonl` + `{ab}.jsonl` + `count`（非今天日历旁路；与 HTTP 同一套分片；旧整日 jsonl 仍可读） | 已完成追踪目录索引 |
| daily log | 每条 JSON 带 `trace_id` 字段 | 完整日志持久化，供扫描提取 |

> 已完成追踪不再驻留内存：查询其详情时从 JSONL（元数据）+ daily log（完整日志，按 `trace_id` 扫描重建）读取。异常退出导致未正常结束的 running 追踪，由后台任务按 `stale_running_sec`（默认 1h）兜底回收。
>
> 每日 00:03，`clean_log` 按 `ScheduledCleanLogDay` 删除日期早于「今天减去该天数」的日目录和旧单日 jsonl。`0` 不删。HTTP 追踪目录用同一规则。

### 7.8.1 获取追踪列表（统一入口）
```
GET /api/traces?date=2026-05-28&page=1&per_page=100
```

**Query 参数**：
- `date`: 日期 YYYY-MM-DD，默认今天。用于扫描 JSONL 已完成追踪。
- `page`: 页码，从 1 起，默认 1；超出末页时夹到末页
- `per_page`: 每页条数，默认 100，夹取 `[1, 100]`

合并内存中的 **running** 追踪和 JSONL 中的 **completed** 追踪，过滤后分页。前端点击 `trace_id` 后可调用 `GET /api/traces/{trace_id}` 查看详情。

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "rows": [
            {
                "trace_id": "a1b2c3d4-xxx",
                "command": "签到",
                "plugin": "GenshinUID",
                "user_id": "12345",
                "group_id": "67890",
                "start_time": 1748356800.123,
                "duration_ms": 3000,
                "log_count": 15,
                "status": "completed"
            }
        ],
        "count": 1,
        "page": 1,
        "per_page": 100
    }
}
```

**字段说明**：
- `status`: `running` 表示仍在执行中，`completed` 表示已结束
- `duration_ms`: 已完成时有值，running 时为 `null`
- `plugin`: 触发命令所属插件名；无法归属时为空串，旧记录缺该字段时按空串处理

### 7.8.2 获取追踪详情
```
GET /api/traces/{trace_id}?date=2026-05-28
```

优先查内存；未命中时扫描 daily log 按 `trace_id` 提取完整日志。

**Query 参数**：
- `date`: 日期 YYYY-MM-DD，默认今天。用于定位 JSONL 目录和 daily log 文件。

**响应**（running 状态）：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "trace_id": "e5f6g7h8-xxx",
        "command": "我的自选",
        "plugin": "SayuStock",
        "user_id": "12345",
        "group_id": "67890",
        "bot_id": "Bot",
        "session_id": "Bot%%%67890%%%12345",
        "start_time": 1748356900.456,
        "status": "running",
        "logs": [
            {"timestamp": "05-28 10:01:30", "level": "trace", "event": "[核心执行] 函数 xxx 开始执行"},
            {"timestamp": "05-28 10:01:31", "level": "info", "event": "[命令触发] ..."}
        ]
    }
}
```

**响应**（completed 状态）：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "trace_id": "a1b2c3d4-xxx",
        "command": "签到",
        "plugin": "GenshinUID",
        "user_id": "12345",
        "group_id": "67890",
        "bot_id": "Bot",
        "session_id": "Bot%%%67890%%%12345",
        "start_time": 1748356800.123,
        "duration_ms": 3000,
        "log_count": 15,
        "status": "completed",
        "logs": [
            {"timestamp": "05-28 10:00:00", "level": "trace", "event": "[核心执行] 函数 xxx 开始执行"},
            {"timestamp": "05-28 10:00:01", "level": "info", "event": "[命令完成] 签到成功"}
        ]
    }
}
```

**查询路径**：
1. 内存未命中 → 查 JSONL 目录确认元数据 → 从 daily log 扫描提取完整日志
2. 即使追踪仍在执行中（status=running），也可通过 `trace_id` 持续查询获取最新日志

**错误响应**：
```json
{"status": 404, "msg": "追踪不存在", "data": null}
```

### 7.8.3 获取每日命令数（日历选择器）
```
GET /api/traces/daily_counts?days=60
```

返回最近 N 天**每天去重后的命令数**，用于前端日历选择器判断哪些日期可点击：`count == 0` 的日期当天没有任何命令记录，**不可点击**。

> 路由说明：该固定路径声明在 `/api/traces/{trace_id}` 之前，避免被当作 `trace_id` 误匹配。

**Query 参数**：
- `days`: 回溯天数，默认 `60`（约两个月），服务端自动夹取到 `[1, 366]`。

**统计口径**：
- 数据源为 JSONL 目录（`logs/traces/YYYY-MM-DD/index.jsonl`，旧整日文件仍可读），按 `trace_id` 去重计数，同一追踪的 `running -> completed` 多条记录只算一次。
- **今天的计数实时可见**：running 追踪在开始时即写入 JSONL running 标记，无需等命令结束；今天每次扫 index。
- **非今天**读 `{date}/count` 旁路（带 index/legacy 大小指纹）；源文件变了会重扫并回写。
- 当天无命令（JSONL 文件不存在）→ 计数为 `0`。

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": [
        {"date": "2026-04-07", "count": 0},
        {"date": "2026-04-08", "count": 12},
        {"date": "2026-06-05", "count": 2}
    ]
}
```

**字段说明**：
- `data`: 按日期**升序**（最早在前）的数组，长度恒等于 `days`，每一天都有一项。
- `date`: 日期 `YYYY-MM-DD`。
- `count`: 当天去重后的命令数；`count == 0` 表示该日期不可点击。

**前端用法**：渲染日历时，对每个日期取 `count`，`count > 0` 才允许点击；点击后用该 `date` 调 `GET /api/traces?date=<date>` 拉取当天追踪列表。

---

## 7.9 搜索功能说明

日志搜索功能支持以下组合方式：

| 场景 | 参数组合 |
|------|----------|
| 单日期搜索 | `date` |
| 日期范围搜索 | `start_date` + `end_date` |
| 单日期 + 等级筛选 | `date` + `level` |
| 单日期 + 文本搜索 | `date` + `search` |
| 单日期 + 等级 + 文本 | `date` + `level` + `search` |
| 多日期 + 等级 + 文本 | `start_date` + `end_date` + `level` + `search` |

**注意**：
- `date` 与 `start_date/end_date` 互斥，不能同时使用
- `search` 参数支持模糊匹配，不区分大小写
- 多日期范围搜索时，页码基于所有匹配日志的总数计算
- `per_page` 最大 200。解析在线程池中完成，同一文件按 size/mtime 缓存，避免卡住事件循环

---

## 7.10 错误报告（error_reports）

`logger.save_error_report_processor` 在 `error` / `critical` / `exception` 时把结构化 JSON 写到 `data/logs/error_reports/error_report_YYYY-MM-DD_HH-MM-SS-ffffff.json`。与按级别过滤的每日 `.log` **不是同一份数据**。

### 7.10.1 列表（分页）

```
GET /api/logs/error-reports?page=1&per_page=50&search=&level=
```

**Query 参数**：
- `page`: 页码，从 1 起，默认 1
- `per_page`: 每页条数，默认 50，夹取 `[1, 100]`
- `search`: 可选，匹配 `event` / `pathname` / 文件名（不区分大小写）
- `level`: 可选，按 `_log_level` 筛选（如 `error`）
- `date`: 可选，`YYYY-MM-DD`，只列当天（从文件名提取，不读 JSON）
- `start_date` / `end_date`: 可选，日期范围（与 `date` 互斥，优先范围）

列表按**内容指纹**合并：除 `timestamp` / `_report_timestamp` 外完全相同的报告算一条，`count` 为出现次数。时间不同仍合并。扫描在**单线程 worker**里做，每解析若干文件就让出 GIL；meta 落在 `error_reports/.fingerprint_index.jsonl`，二次打开只 `stat` 不重读 JSON。详情只读最新一份全文。

日期筛选只看文件名里的 `YYYY-MM-DD`。当前筛选范围内再合并，详情里的出现时间与该范围一致。

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "count": 12,
        "rows": [
            {
                "id": "a1b2c3d4e5f678901234567890123456",
                "filename": "error_report_2026-09-14_12-00-00-123456.json",
                "timestamp": "2026-09-14_12-00-00-123456",
                "first_timestamp": "2026-09-10_08-11-22-000000",
                "count": 4,
                "level": "error",
                "event": "数据库连接失败",
                "pathname": "gsuid_core/foo.py",
                "lineno": 42,
                "size": 1024
            }
        ],
        "page": 1,
        "per_page": 50
    }
}
```

列表按文件名倒序（最新在前）。`event` 预览最长 500 字。日期筛选只看文件名里的 `YYYY-MM-DD`，不读文件内容。

```
GET /api/logs/error-reports/available-dates
```

返回有报告的日期数组（新→旧），供日历高亮。该固定路径必须写在 `/{filename}` 之前。

### 7.10.2 详情

```
GET /api/logs/error-reports/{filename}
```

路径参数是列表返回的 **fingerprint**（32 位 hex），也兼容旧的 `error_report_*.json` 文件名（会解析成指纹再合并）。`..` / 绝对路径返回 `status=400`。

可带与列表相同的 `date` / `start_date` / `end_date`，出现时间只含当前筛选范围。

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "fingerprint": "a1b2c3d4e5f678901234567890123456",
        "count": 4,
        "report": {"event": "数据库连接失败", "exception": "..."},
        "occurrences": [
            {"filename": "error_report_2026-09-14_12-00-00-123456.json", "timestamp": "2026-09-14_12-00-00-123456"},
            {"filename": "error_report_2026-09-10_08-11-22-000000.json", "timestamp": "2026-09-10_08-11-22-000000"}
        ]
    }
}
```

`report` 取该组最新一份 JSON。单文件超过 2MB 拒绝读取。
