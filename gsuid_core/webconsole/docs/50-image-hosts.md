# 50. 图床与媒体托管 API - `/api/image-hosts`

提供统一的多源、多账户图床与媒体托管（图片 / 视频 / 音频 / 文件）管理接口，所有修改原子落盘并即时热生效。

> **参数规范**：`driver_key`（`插件/名称`）与 `instance_id`（`插件/名称#账户ID`）均通过 JSON Body 传递，避免反向代理对 `/`、`#` 路径编码的截断。

## 接口列表

1. **`GET /api/image-hosts/overview`**（`require_admin_header`）：返回总开关 `enable_pic_srv`、路由策略 `routing`、熔断策略 `circuit_breaker`、全部已注册驱动 `drivers[]`、账户实例 `instances[]`（含来源插件、图标、支持媒体类型、配置字段与实时熔断指标）及孤儿策略 `orphaned_instances[]`。
2. **`PUT /api/image-hosts/policy`**（`require_admin_header`）：保存总开关、路由模式（`priority` / `round_robin` / `weighted_round_robin` / `random` / `weighted_random`）、容灾与熔断开关/阈值，以及各实例 `enabled` / `priority` / `weight`，即时热生效。
3. **`POST /api/image-hosts/instances`**（`require_admin_header`）：为支持多账户的驱动新建或克隆账户实例（克隆时掩码密钥由服务端沿用）。
4. **`PUT /api/image-hosts/instances/config`**（`require_admin_header`）：两阶段校验并保存实例名称与配置，触发驱动 `on_profile_updated` 热换连接池并自动解除熔断。
5. **`POST /api/image-hosts/instances/delete`** / **`DELETE /api/image-hosts/instances`**（`require_admin_header`）：删除自定义账户实例或清理孤儿策略（在线驱动的 `#default` 不可删）。
6. **`POST /api/image-hosts/instances/test`**（`require_admin_header`）：测试连通性上传；统一返回 `status: 0`，以 `data.ok` 表示成败并携带 `latency_ms` / `error` / 最新 `instance` 快照（支持删除时立即清理测试图，错误自动脱敏）。
7. **`POST /api/image-hosts/instances/circuit/reset`**（`require_admin_header`）：手动解除单个或全部熔断状态。

## 本地托管资源读取

- `GET / HEAD /api/image/{image_id}`：本地图片直链（带防嗅探/沙箱头；`GET` 按热配置定时清理，`HEAD` 不触发清理）。
- `GET / HEAD /api/media/{media_id}`：本地视频 / 音频 / 文件流式直链（支持 HTTP `Range`，带 `nosniff` + `CSP sandbox` 响应头，非安全内联类型强制 `attachment` 下载；`GET` 按热配置续期清理，`HEAD` 不触发清理）。
