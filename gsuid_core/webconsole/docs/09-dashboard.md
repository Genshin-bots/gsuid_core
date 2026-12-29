# 9. 仪表盘 API - /api/dashboard

## 9.1 获取关键指标
```
GET /api/dashboard/metrics
```

**Query 参数**：
- `bot_id`: Bot ID 筛选，格式 `bot_self_id:bot_id` 或 `all`

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "dau": 100,
        "dag": 50,
        "mau": 1000,
        "mag": 500,
        "retention": "10%",
        "newUsers": 20,
        "churnedUsers": 5,
        "dauMauRatio": "10",
        "dagMagRatio": "10"
    }
}
```

---

## 9.2 获取命令统计
```
GET /api/dashboard/commands
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": [
        {
            "date": "2024-01-01",
            "sentCommands": 500,
            "receivedCommands": 1000,
            "commandCalls": 800,
            "imageGenerated": 100
        }
    ]
}
```

---

## 9.3 获取用户群组数据
```
GET /api/dashboard/users-groups
```

**响应**：30天用户/群组变化趋势数据

---

## 9.4 获取命令排行榜
```
GET /api/dashboard/commands/ranking
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": [
        {
            "command": "帮助",
            "count": 1000
        }
    ]
}
```

---

## 9.5 获取活跃时段数据
```
GET /api/dashboard/active-time
```

**响应**：24小时各时段活跃度数据

---

## 9.6 近 N 天每日命令总数（日历选择器）

```
GET /api/dashboard/daily/command-counts?days=60&bot_id=all
```

供 Dashboard 日期选择器在每个日期格下展示命令数；`count == 0` 的日期前端应禁用，避免点进空详情。

**Query**：
- `days`：回溯天数，默认 60，夹取 `[1, 366]`
- `bot_id`：`all` 或 `bot_self_id:bot_id`

**口径**：仅汇总 `DataType.USER` 的 `command_count`（与 `/daily/commands` 一致，避免 group 双计）。

**响应**：
```json
{
  "status": 0,
  "msg": "ok",
  "data": [
    { "date": "2026-07-01", "count": 128 },
    { "date": "2026-07-02", "count": 0 }
  ]
}
```

`data` 按日期升序、连续补 0。

---

## 9.7 每日命令使用统计

```
GET /api/dashboard/daily/commands?date=2026-07-01&bot_id=all
```

返回指定日期各命令的调用次数排行。`data` 每项包含：

- `command`：插件注册的原始命令关键字
- `count`：当日调用次数
- `plugin`：当前进程注册该命令的插件名；命令未注册或插件已卸载时为空字符串

`plugin` 只表示当前注册关系，不反推历史插件改名。

---

## 9.8 数据保留期限

每日 `00:02` 的清理任务动态读取配置「GsCore数据看板配置 → 数据看板数据保留天数」（`DataRetentionDays`，修改即时热生效，无需重启），按批删除过期的 `CoreDataSummary` 与 `CoreDataAnalysis` 数据：

- 默认 `1000` 天：保留当天及往前 1000 天，删除更早的数据；最大可配置 `36500` 天。
- 配置为 `0`：永久保留，清理任务直接跳过这两张表。
- 作用范围：仅清理 `CoreDataSummary` 与 `CoreDataAnalysis`，不影响 `CoreTraffic`。
- 展示口径：当前看板趋势图仍固定展示近 30 天，日历计数接口 `/api/dashboard/daily/command-counts` 回溯上限为 366 天；延长保留期可保留更长历史，供按日查询、数据库管理页与周期统计工具使用。
