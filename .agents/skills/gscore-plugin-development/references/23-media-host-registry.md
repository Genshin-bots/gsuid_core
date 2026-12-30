# 标准图床与媒体托管扩展指南（`register_image_host` / `register_media_host`）

GsCore 内置标准化的图床与媒体托管注册通道（`gsuid_core.utils.upload`）。业务插件只需实现一个驱动类并调用 `register_image_host()`（或等价别名 `register_media_host()`），即可无缝接入框架的：

- **统一 WebConsole 管理面板**（「框架配置 → 媒体与图床」）：自动展示来源插件与插件图标、就绪状态、实时熔断/成功率/耗时，以及内联编辑配置与测试上传；
- **单源多账户 / 多 Key 支持**：声明 `config_schema` 后，部署者可在控制台为同一个插件源自由新建、克隆、删除多套账户配置，且每个账户独立参与调度与熔断；
- **多策略调度与容灾**：优先级主备（含同优先级分流）、顺序轮转、平滑加权轮转、随机、加权随机、自动 Failover 与实例级三态错误熔断；
- **Hub 即时热重载**：配置保存立即生效，支持 `on_profile_updated` / `on_profile_removed` 连接池热刷新钩子；
- **统一自动清理台账**：驱动只需声明 `supports_delete=True`、`supports_auto_delete=True` 并在上传时返回 `delete_token`，框架自动落库记录到期时间并定期调用 `delete()`（按聊天/Markdown 用途分别配置延迟、失败退避重试、重启不丢）；
- **图片 / 视频 / 音频 / 文件泛化**：按 `supported_media_kinds` 能力声明，自动承接对应媒体类型的外链转换。

---

## 1. 命名与防冲突约定

- 注册时传入简短清晰的 `name`（例如 `"cnb"`、`"lsky"`、`"r2"`）；文档建议插件间尽量避免重名。
- 框架内部始终以 **`插件名 / 名称`**（如 `CNBUpload/cnb`）作为驱动唯一键 `driver_key`，以 **`插件名 / 名称#账户ID`** 作为实例唯一键 `instance_id`。即便两个不同插件都注册 `name="cnb"`，也不会互相覆盖。
- `plugin_name` 可留空，由框架自动按调用栈识别来源插件；禁止注册到保留命名空间 `GsCore`。

---

## 2. 接入模式 A：支持多账户 / 多 Key（推荐）

传入 `config_schema`（使用标准 `GsStrConfig` / `GsIntConfig` / `GsBoolConfig` 等）即可自动启用「多账户 / 多 Key」能力；若同时传入 `default_config_source`（插件原有 `StringConfig`），默认实例会直接双向同步原插件配置，不复制密钥。

```python
from __future__ import annotations

import httpx

from gsuid_core.utils.plugins_config.models import GSC, GsStrConfig
from gsuid_core.utils.upload import (
    BaseImageHostDriver,
    ImageHostCapabilities,
    ImageHostConfigError,
    ImageHostContext,
    ImageHostRejectedError,
    ImageHostTransientError,
    ImageUploadRequest,
    ImageUploadResult,
    register_image_host,
)

from .config import CNB_CONFIG  # 插件原有的 StringConfig


class CNBHostDriver(BaseImageHostDriver):
    def is_configured(self, ctx: ImageHostContext) -> tuple[bool, str]:
        token = str(ctx.config["token"] or "").strip() if "token" in ctx.config else ""
        repo = str(ctx.config["repo"] or "").strip() if "repo" in ctx.config else ""
        if not token or not repo:
            return False, "请填写 CNB Token 与仓库路径"
        return True, ""

    async def upload(self, req: ImageUploadRequest, ctx: ImageHostContext) -> ImageUploadResult:
        token = str(ctx.config["token"] or "").strip()
        repo = str(ctx.config["repo"] or "").strip()
        if not token or not repo:
            raise ImageHostConfigError("CNB 配置不完整")
        if len(req.data) > 10 * 1024 * 1024:
            raise ImageHostRejectedError("文件超过 CNB 单图 10MB 限制")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    f"https://api.cnb.cool/{repo}/-/upload/imgs",
                    headers={"Authorization": f"Bearer {token}"},
                    files={"file": (req.filename, req.data, req.content_type)},
                )
        except httpx.HTTPError as exc:
            raise ImageHostTransientError(f"CNB 请求异常: {exc}") from exc

        if resp.status_code in (401, 403):
            raise ImageHostConfigError(f"CNB 鉴权失败 (HTTP {resp.status_code})")
        if resp.status_code >= 500 or resp.status_code == 429:
            raise ImageHostTransientError(f"CNB 上游繁忙 (HTTP {resp.status_code})")

        payload: object = resp.json()
        url = payload["url"] if isinstance(payload, dict) and "url" in payload and isinstance(payload["url"], str) else ""
        if not url:
            raise ImageHostTransientError("CNB 响应缺少 url 字段")
        delete_token = (
            payload["hash"] if isinstance(payload, dict) and "hash" in payload and isinstance(payload["hash"], str) else None
        )
        return ImageUploadResult(url=url, delete_token=delete_token)

    async def delete(self, delete_token: str, ctx: ImageHostContext) -> bool:
        # 文件已删除或本就不存在均返回 True；返回 False 或抛异常将触发台账退避重试
        token = str(ctx.config["token"] or "").strip() if "token" in ctx.config else ""
        if not token or not delete_token:
            return False
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.delete(
                f"https://api.cnb.cool/delete/{delete_token}",
                headers={"Authorization": f"Bearer {token}"},
            )
        return resp.status_code in (200, 204, 404)


CNB_SCHEMA: dict[str, GSC] = {
    "token": GsStrConfig("CNB Token", "个人访问令牌", "", secret=True),
    "repo": GsStrConfig("目标仓库", "格式如 org/repo", ""),
}

# 插件顶层导入期注册即可（reload_plugin 时幂等注销并重新注册）
register_image_host(
    name="cnb",
    display_name="CNB 图床",
    description="通过 CNB 仓库托管图片资源，支持配置多个仓库与 Token 轮转",
    driver=CNBHostDriver(),
    capabilities=ImageHostCapabilities(
        kind="remote",
        supported_media_kinds=("image",),  # 若也支持视频/文件，可填 ("image", "video", "file")
        supports_delete=True,
        supports_auto_delete=True,
        max_file_bytes=10 * 1024 * 1024,
        supported_mimes=("image/png", "image/jpeg", "image/gif", "image/webp"),
    ),
    config_schema=CNB_SCHEMA,
    default_config_source=CNB_CONFIG,
    default_config_keys=("token", "repo"),  # 白名单：仅暴露图床相关键
    default_label="默认 CNB 仓库",
    default_priority=20,
    default_weight=40,
)
```

---

## 3. 接入模式 B：单实例极简接入

如果插件不打算支持多账户，仅需接入自身已有 `StringConfig`，不传 `config_schema` 即可：

```python
register_image_host(
    name="my_cdn",
    display_name="自建图床",
    driver=MySimpleDriver(),
    default_config_source=MY_PLUGIN_CONFIG,
    default_config_keys=("api_url", "api_token"),
)
```

---

## 4. 驱动方法、异常分级与自动清理规范

1. **驱动可实现的方法（`BaseImageHostDriver` / `BaseMediaHostDriver`）**：
   - `upload(req, ctx)`（**必填**）：执行上传并返回含合法 `http(s)://` URL 的 `ImageUploadResult`（支持删除时一并返回 `delete_token`）。框架会统一按控制台「单次上传超时」包裹 `asyncio.wait_for`。
   - `is_configured(ctx) -> tuple[bool, str]`：判断当前账户必填配置是否就绪；返回 `(False, "原因")` 时不参与调度并在控制台标示「未配置」。
   - `delete(delete_token, ctx) -> bool`：同时用于**日常延迟自动清理**、**业务插件调用 `delete_media()`** 以及**控制台「测试上传」清理**。文件已删除或本就不存在均应返回 `True`；返回 `False` 或抛异常将由台账退避重试。
   - `auto_delete_delay(req, ctx, default_sec) -> int | None`：可选覆写。框架已在账号策略中内置独立的「自动清理」开关（驱动无需在 `config_schema` 重复声明）；只有需要自定义延迟或特殊条件（例如本地托管 6 小时兜底）时才需覆写，返回 `None` 表示本次不自动删。
   - `health_check(ctx) -> ImageHostHealthResult | None`：仅当 `supports_health_check=True` 时由控制台「测试上传」调用；**不支持 `image` 的纯视频/文件驱动应实现此方法**，否则默认测试会上传 2×2 PNG。
   - `on_profile_updated(ctx)` / `on_profile_removed(instance_id)`：在 Hub 修改或删除实例、或插件卸载/热重载时调用，用于优雅关闭或重建连接池。**同一驱动实例被旗下所有账户共享，内部缓存必须以 `ctx.instance_id` 为键隔离**。
2. **统一持久化延迟删除（驱动无需自写 `asyncio.sleep`）**：
   - 框架将待删记录持久化到 `mediahostpendingdelete` 表，由后台协程每 10 秒巡检到期项并调用 `delete()`，失败按指数退避重试（最多 6 次）并在进程重启或插件重载后继续清理。
   - 控制台「测试上传」传入 `req.purpose == "health_check"`，测试完立即尝试 `delete()`，不写入延迟台账。
3. **按异常类型区分故障语义（防止误熔断）**：
   - `ImageHostConfigError`：Token 无效、未填必填项 → 调度器跳过，**不触发熔断**。
   - `ImageHostRejectedError`：单文件太大、不支持 GIF/视频 → 调度器跳过换兼容源，**不触发熔断**。
   - `ImageHostTransientError`：超时、5xx、429 限流、网络错误 → 触发 Failover 换源，并**计入该实例的熔断计数**（未捕获的其他异常也会视为瞬时故障计入熔断）。
4. **注册进阶参数与独立进程说明**：
   - `driver` 可传驱动实例或零参工厂函数（首次使用时懒创建）；`default_key_map` 可把 `config_schema` 逻辑键映射到 `default_config_source` 中的原配置键。
   - 调用 `register_image_host` / `register_media_host` 的插件由静态预检保持主进程运行（与 `register_embedding_provider` 一致）。

---

## 5. 其他插件调用标准媒体转链接与主动删除 API

任意业务插件可直接复用框架的多源调度、容灾与自动清理能力，无需关心底层用的是 R2、SM.MS 还是第三方图床插件：

```python
from gsuid_core.utils.upload import delete_media, upload_file, upload_image, upload_media, upload_video

img_res = await upload_image(png_bytes, scope="remote")
vid_res = await upload_video(video_path, scope="remote")
file_res = await upload_file(pdf_bytes, filename="report.pdf", scope="all")
url = img_res.url

# 业务提前不再需要该文件时，可立即删除并自动撤销框架台账里的待删记录
await delete_media(img_res)
```

> 注：「全部失败时退回本地托管（PicSrv）」兜底仅在 `scope="all"`（平台设为「自动外链 (`link`)」）且本地实例未熔断时生效；`scope="remote"`（`link_remote`）不越权切回本机，失败时按 `base64` 或报错处理。

---

## 6. 适配器插件注册新 Bot 平台（`register_bot_platform`）

若插件接入了框架未内置的新聊天平台（如 `heybox` / `matrix` 等），可在顶层调用 `register_bot_platform(...)`：

```python
from gsuid_core.utils.upload import register_bot_platform

register_bot_platform(
    bot_id="heybox",
    display_name="小黑盒",
    default_send_mode="link_remote",
    send_modes=("link_remote", "link", "base64"),  # 可按平台实际能力裁剪可选模式
    supports_markdown=True,
    supports_buttons=True,
    supports_template=False,
)
```

- 自动同步进 `send_pic_config`（保留用户历史选择，重启/热重载零丢失）并呈现在「媒体与图床 → 图片发送方式」（附来源插件标识与图标）；
- 开启 `supports_markdown` / `supports_buttons` / `supports_template` 时同步扩展 `bm_config` 平台选项，自动呈现在「消息与交互 → Markdown 与交互按钮平台矩阵」；
- 禁止覆盖框架内置平台或其他插件已占用的 `bot_id`；插件热重载时幂等更新；前端不允许手工添加自定义 `bot_id`。
