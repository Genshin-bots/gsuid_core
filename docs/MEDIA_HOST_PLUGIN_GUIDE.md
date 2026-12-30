# GsCore 图床与媒体托管插件接入指南

本文面向插件开发者，说明如何将第三方图床（如 CNB 图床、兰空 Lsky、Chevereto、私有对象存储等）接入 GsCore 标准媒体托管模块，以及业务插件如何统一调用图片/视频/文件转外链服务。

## 为什么接入标准接口

- **告别 Monkey-Patch**：不再需要覆写 `gsuid_core.segment`，多个图床插件可和平共存。
- **控制台开箱可见**：接入后自动出现在「框架配置 → 媒体与图床」，清晰展示来源插件、插件图标、支持媒体类型、配置项与实时健康/熔断状态。
- **原生多账户、容灾与自动清理**：声明 `config_schema` 后自动获得「多账户 / 多 Key」能力，每个账户独立享有优先级、权重、轮转/随机分发、错误熔断与故障切换；声明 `supports_delete` 与 `supports_auto_delete` 并返回 `delete_token` 即可接入框架持久化延迟删除台账（按聊天/Markdown 用途分别设时长，重启不丢），保存后零重启热生效。
- **统一支持图片 / 视频 / 音频 / 文件**：通过 `supported_media_kinds` 声明支持范围，路由层自动将视频/文件避开纯图床并路由至兼容存储源。

## 驱动与实例身份规则

- **驱动唯一键**：`<plugin_name>/<name>`（如 `CNBUpload/cnb`、`GsCore/s3`）。框架通过调用栈自动识别 `plugin_name`，插件只需取一个语义清晰、尽量不重名的 `name` 即可，跨插件同名绝不冲突。
- **账户实例 ID**：`<plugin_name>/<name>#<profile_id>`（默认实例为 `#default`，控制台新建账户由框架分配短 ID）。

## 快速接入示例

详见编码参考文档 [23-media-host-registry.md](../.agents/skills/gscore-plugin-development/references/23-media-host-registry.md)，核心只需三步：

1. 继承 `gsuid_core.utils.upload.BaseImageHostDriver`（或 `BaseMediaHostDriver`），实现 `upload(req, ctx)` 与 `is_configured(ctx)`（按需实现 `delete`、`auto_delete_delay`、`health_check`、`on_profile_updated`、`on_profile_removed`；支持自动清理时无需自写 `asyncio.sleep`，返回 `delete_token` 由框架台账统一到期调用 `delete()`）。
2. 使用标准异常分级：
   - `MediaHostConfigError`：配置缺失/鉴权无效（跳过，不触发熔断）；
   - `MediaHostRejectedError`：超出文件大小或格式不支持（跳过换源，不触发熔断）；
   - `MediaHostTransientError`：超时/5xx/429/网络异常（触发 Failover 并计入熔断）。
3. 在插件顶层调用 `register_image_host(...)`（或 `register_media_host(...)`）；插件热重载或卸载时框架自动注销驱动并保留用户的编排配置。

## 业务插件调用转外链与主动删除 API

```python
from gsuid_core.utils.upload import delete_media, upload_file, upload_image, upload_media, upload_video

res = await upload_image(png_bytes, scope="remote")
video_res = await upload_video(mp4_path, scope="remote")
file_res = await upload_file(doc_bytes, filename="report.pdf", scope="all")
await delete_media(res)  # 提前立即删除并撤销待删台账
```

## 适配器插件注册新 Bot 平台（扩展发图与 Markdown/按钮矩阵）

新平台适配器插件可调用 `register_bot_platform(...)` 向框架注册自定义 `bot_id`（控制台不支持手动新建，仅支持插件注册），注册后自动出现在「框架配置 → 媒体与图床 → 图片发送方式」，若声明 `supports_markdown` / `supports_buttons` / `supports_template` 还会同步联动「消息与交互」中的 Markdown/按钮平台列表：

```python
from gsuid_core.utils.upload import register_bot_platform

register_bot_platform(
    bot_id="heybox",
    display_name="小黑盒",
    default_send_mode="link_remote",
    send_modes=("link_remote", "link", "base64"),
    supports_markdown=True,
    supports_buttons=True,
)
```
