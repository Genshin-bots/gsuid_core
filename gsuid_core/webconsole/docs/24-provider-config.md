# 24. Provider Config API - /api/provider_config

Provider Config API 用于统一管理 OpenAI、Anthropic、Gemini 与 Google Cloud Vertex AI 格式的 AI 模型配置，支持高级/低级任务配置切换。

> **架构说明**：框架不再使用 "current provider" 的概念。每个任务级别（high/low）可以独立选择配置，provider 类型由配置名自动判断。

## 配置名称格式

配置名称采用 `"provider++config_name"` 格式（例如 `"openai++MiniMAX"`）：

- **provider**: `"openai"` / `"anthropic"` / `"gemini"` / `"vertex"`
- **config_name**: 配置文件名称（不含扩展名）
- **分隔符**: `"++"`
- **兼容旧格式**: 不含 `"++"` 的名称默认按 `"openai"` provider 处理

> **注意**：配置文件名称本身不允许包含 `"+"` 字符，因为 `"+"` 是 provider 与配置名称的分隔符。

---

## 24.1 获取 Provider 列表

```
GET /api/provider_config/providers
```

**请求头**：
```
Authorization: Bearer <token>
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "providers": [
            {
                "id": "openai",
                "name": "OpenAI 兼容格式",
                "description": "支持 OpenAI、Azure、第三方兼容 API",
                "config_count": 2,
                "configs": ["openai++openai_config", "openai++azure_config"]
            },
            {
                "id": "anthropic",
                "name": "Anthropic 格式",
                "description": "支持 Claude 系列模型",
                "config_count": 1,
                "configs": ["anthropic++claude_config"]
            }
        ]
    }
}
```

**响应字段说明**：
| 字段 | 类型 | 说明 |
|------|------|------|
| providers | array | Provider 列表 |
| providers[].id | string | Provider 标识符 |
| providers[].name | string | Provider 显示名称 |
| providers[].description | string | Provider 描述 |
| providers[].config_count | number | 该 provider 下的配置文件数量 |
| providers[].configs | string[] | 配置文件名列表 |

---

## 24.2 获取任务级别配置

```
GET /api/provider_config/task_config/{task_level}
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| task_level | string | 任务级别（high/low） |

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "task_level": "high",
        "current_config": "openai++gpt-4o-config",
        "current_provider": "openai",
        "config_detail": {
            "name": "openai++gpt-4o-config",
            "provider": "openai",
            "config_name": "gpt-4o-config",
            "config": {
                "base_url": {
                    "title": "OpenAI API基础URL",
                    "desc": "指定OpenAI API的基础URL",
                    "data": "https://api.openai.com/v1",
                    "options": ["https://api.openai.com/v1", "..."]
                },
                "api_key": {
                    "title": "API密钥",
                    "desc": "指定API密钥",
                    "data": ["sk-xxx"],
                    "options": ["sk-"]
                },
                "model_name": {
                    "title": "模型名称",
                    "desc": "指定模型名称",
                    "data": "gpt-4o",
                    "options": ["gpt-4o", "gpt-4o-mini"]
                }
            }
        }
    }
}
```

---

## 24.3 清除任务级别配置

```
DELETE /api/provider_config/task_config/{task_level}
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| task_level | string | 任务级别（high/low） |

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "task_level": "high",
        "config_name": ""
    }
}
```

**使用场景**：当前端需要删除正在激活的配置文件时，应先调用此接口清除对应的任务级别配置（将配置名置空），然后再执行删除操作。具体流程：

1. **有其他可用配置**：先调用 `POST /api/provider_config/task_config/{task_level}` 切换到另一个配置，再删除原配置
2. **没有其他可用配置**：先调用 `DELETE /api/provider_config/task_config/{task_level}` 清除任务配置，再删除配置文件

---

## 24.4 设置任务级别配置

```
POST /api/provider_config/task_config/{task_level}
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| task_level | string | 任务级别（high/low） |

**请求体**：
```json
{
    "config_name": "anthropic++claude-config"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| config_name | string | 配置文件名，支持 `"provider++config_name"` 格式或纯配置名（默认 openai） |

> **说明**：
> - 推荐使用 `"provider++config_name"` 格式，如 `"openai++gpt-4o-config"`、`"anthropic++claude-config"`
> - 兼容旧格式：纯配置名（如 `"gpt-4o-config"`）默认按 `"openai"` provider 处理

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "task_level": "high",
        "config_name": "anthropic++claude-config",
        "provider": "anthropic"
    }
}
```

---

## 24.5 获取所有配置摘要

```
GET /api/provider_config/all_configs
```

**请求头**：
```
Authorization: Bearer <token>
```

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "configs": [
            {
                "name": "openai++openai_config",
                "provider": "openai",
                "config_name": "openai_config",
                "model_name": "gpt-4o-mini",
                "base_url": "https://api.openai.com/v1"
            },
            {
                "name": "anthropic++claude_config",
                "provider": "anthropic",
                "config_name": "claude_config",
                "model_name": "claude-sonnet-4-20250514",
                "base_url": "https://api.anthropic.com"
            }
        ],
        "high_level_config": "openai++gpt-4o-config",
        "low_level_config": "openai++openai_config"
    }
}
```

**响应字段说明**：
| 字段 | 类型 | 说明 |
|------|------|------|
| configs | array | 所有配置摘要列表 |
| configs[].name | string | 完整配置名（`provider++config_name` 格式） |
| configs[].provider | string | provider 类型 |
| configs[].config_name | string | 配置文件名（不含 provider 前缀） |
| configs[].model_name | string | 配置的模型名称 |
| configs[].base_url | string | 配置的 API 基础 URL |
| high_level_config | string | 当前高级任务配置（`provider++name` 格式） |
| low_level_config | string | 当前低级任务配置（`provider++name` 格式） |

---

## 24.6 获取配置详情

```
GET /api/provider_config/config/{provider}/{config_name}
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| provider | string | provider 类型（openai/anthropic/gemini/vertex） |
| config_name | string | 配置文件名（不含扩展名） |

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "name": "openai++openai_config",
        "provider": "openai",
        "config_name": "openai_config",
        "config": {
            "base_url": {
                "title": "OpenAI API基础URL",
                "desc": "指定OpenAI API的基础URL",
                "data": "https://api.openai.com/v1",
                "options": ["https://api.openai.com/v1", "..."]
            },
            "api_key": {
                "title": "API密钥",
                "desc": "指定API密钥",
                "data": ["sk-xxx"],
                "options": ["sk-"]
            },
            "model_name": {
                "title": "模型名称",
                "desc": "指定模型名称",
                "data": "gpt-4o",
                "options": ["gpt-4o", "gpt-4o-mini"]
            }
        }
    }
}
```

---

## 24.7 创建或更新配置

```
POST /api/provider_config/config/{provider}/{config_name}
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| provider | string | provider 类型（openai/anthropic/gemini/vertex） |
| config_name | string | 配置文件名（不含扩展名） |

**请求体**：
```json
{
    "config": {
        "base_url": {
            "data": "https://api.openai.com/v1"
        },
        "api_key": {
            "data": ["sk-xxx"]
        },
        "model_name": {
            "data": "gpt-4o"
        }
    }
}
```

> **说明**：请求体中的 `config` 对象只需包含要更新的字段。每个字段的值可以是直接值（如 `"gpt-4o"`）或包含 `"data"` 键的对象（如 `{"data": "gpt-4o"}`）。后端只更新配置模板中存在的字段，不存在的字段会被自动跳过。

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "name": "openai++openai_config",
        "provider": "openai",
        "config_name": "openai_config"
    }
}
```

---

## 24.8 创建默认配置

```
POST /api/provider_config/config/{provider}/{config_name}/create_default
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| provider | string | provider 类型（openai/anthropic/gemini/vertex） |
| config_name | string | 配置文件名（不含扩展名） |

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "name": "openai++new_config",
        "provider": "openai",
        "config_name": "new_config"
    }
}
```

---

## 24.8.1 复制配置

```
POST /api/provider_config/config/{provider}/{config_name}/copy
```

把源配置的 JSON 文件原样复制成新文件。密钥不经过读取接口（读取时会打码），所以复制必须走这个接口，不能用「读详情再创建」。当前正在被高级/低级任务使用的配置也可以复制。目标名称已存在时失败，不会覆盖。

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| provider | string | provider 类型（openai/anthropic/gemini/vertex） |
| config_name | string | 源配置文件名（不含扩展名） |

**请求体**：
```json
{ "new_name": "MiniMAX 副本" }
```

`new_name` 不能为空、不能与源名称相同、不能包含 `+`（`+` 是 `provider++config_name` 的分隔符）。

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "name": "openai++MiniMAX 副本",
        "provider": "openai",
        "config_name": "MiniMAX 副本"
    }
}
```

---

## 24.9 删除配置

```
DELETE /api/provider_config/config/{provider}/{config_name}
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| provider | string | provider 类型（openai/anthropic/gemini/vertex） |
| config_name | string | 配置文件名（不含扩展名） |

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": null
}
```

> **前端删除激活配置的推荐流程**：
> 1. 检查该配置是否为当前激活的高级/低级任务配置
> 2. **有其他可用配置**：先调用 `POST /api/provider_config/task_config/{task_level}` 切换到另一个配置，再删除原配置
> 3. **没有其他可用配置**：先调用 `DELETE /api/provider_config/task_config/{task_level}` 清除任务配置（置空），再删除配置文件

---

## 24.10 获取配置可选项

```
GET /api/provider_config/config/{provider}/options
```

**请求头**：
```
Authorization: Bearer <token>
```

**路径参数**：
| 参数 | 类型 | 说明 |
|------|------|------|
| provider | string | provider 类型（openai/anthropic/gemini/vertex） |

**响应**：
```json
{
    "status": 0,
    "msg": "ok",
    "data": {
        "provider": "openai",
        "options": {
            "base_url": [
                "https://api.openai.com/v1",
                "https://api.bltcy.ai/v1"
            ],
            "model_name": [
                "gpt-4o-mini",
                "gpt-4o",
                "gemini-2.5-flash"
            ],
            "embedding_model": [
                "text-embedding-3-small",
                "text-embedding-3-large"
            ],
            "model_support": ["text", "image", "audio", "video"],
            "request_method": ["chat_completions", "responses"],
            "forward_end_user_id": ["off", "hashed", "raw"],
            "session_id_header": [
                "",
                "x-opencode-session",
                "CommandCode-Session-Id",
                "x-session-id",
                "x-session-affinity",
                "session-id"
            ]
        }
    }
}
```

> **`request_method`（仅 openai provider）**：选择 OpenAI 接口风格。`chat_completions`
> 走 `/v1/chat/completions`（通用兼容）；`responses` 走 `/v1/responses`（仅 OpenAI 官方及
> 实现该端点的网关支持）。改动后存活会话下次 run 即热替换，无需 `coreclear`。

> **`forward_end_user_id`**：见下方「终端用户标识透传」。

> **`session_id_header`（全 provider 共有）**：配置每次 LLM 请求携带稳定会话 ID 的 HTTP
> Header 名（如 `x-opencode-session`、`CommandCode-Session-Id`），默认留空不发送；禁止
> 填写 `Authorization`、`User-Agent`、`x-api-key`、`x-cmd-zdr`、`x-goog-user-project`、
> `Content-Type`、`Host` 等协议/鉴权/策略保留头及换行/控制字符（保存接口与运行期均会拒绝）。
> 每个存活会话实例按配置全名（`provider++name`）独立持有 128 位随机纯 ASCII 亲和
> ID（`ses_<32hex>`），清会话、切换人格、重置历史或新建子代理时立即换新，主备故障切换
> 时不同上游不会收到同一关联 ID，不暴露真实群号或用户 ID。同时，框架在 OpenAI / Anthropic
> 客户端、`OpenAIEmbeddingProvider`、模型探测代理（`POST /api/provider_config/models`）
> 与 `upload_media_to_gemini` 默认携带 `User-Agent: GsCore/<version>`；Gemini / Vertex
> 对话请求经 `GsCoreAIAgent` 注入 `user-agent`（`google-genai` 客户端请求会在其前附加
> `google-genai-sdk/<ver> gl-python/<pyver>` 前缀，分片上传 `files.upload` 仅带 `GsCore/<version>`）。

---

## 终端用户标识透传（`forward_end_user_id`）

OpenAI 协议定义了标准的请求体字段 `user`（end-user ID）：请求带上它，上游网关就能把
用量、日志与滥用监控按调用方聚合，而不必给每个调用方单独签发密钥。框架把这个字段接到
了自身的调用归属链路上，逐 provider 配置开关：

| 取值 | 行为 |
|------|------|
| `off`（默认） | 不携带 `user` 字段，与不存在该特性完全一致 |
| `hashed` | 携带 `HMAC-SHA256(salt, 调用方标识)` 的前 32 位十六进制 |
| `raw` | 携带原始调用方标识 |

配套字段 `end_user_id_salt`（`secret`，WebConsole `/ai-config` 默认隐藏、管理员 GET 下发明文）是 `hashed`
模式的盐值。**留空即无密钥摘要**：标识空间小的场景（纯数字账号 / QQ 号）可被枚举反查，
只起混淆作用；需要抗反查请填一段随机字符串。改动盐值会让此前发出的摘要全部失去对应关系，
上游按调用方的历史聚合会断裂。

**开关放在 provider 配置文件而不是全局配置**，因为「该不该把调用方标识发给这个上游」是
逐上游的判断——发给自建网关和发给第三方官方端点显然不是一回事。对外部端点建议保持
`off` 或至多 `hashed`。

**标识从哪来**：框架既有的调用归属三元组 `(group_id, user_id, bot_id)` 中的 `user_id`。
交互链路由 `Event` 解析；后台自主调用（巡检 / 主动发言 / 记忆摄入等）经
`bind_budget_scope` / `set_budget_scope_context` 绑定；嵌套调用沿 contextvar 自动继承。
真正无归属的调用（如共享素材库打标）不携带该字段，由上游归入匿名桶。

**请求体 `user` 字段仅 openai provider 支持**：`user` 是 OpenAI 协议字段，Anthropic /
Gemini / Vertex 没有对等的标准请求体字段，但这四类配置均保留 `forward_end_user_id` 开关，
用于决定是否触发归属解析器并透传 `extra_headers`。

### 鉴权身份 vs 归属标识

自建网关常见两层信息，不要混为一谈：

| 层 | 载体 | 典型用途 |
|----|------|----------|
| **鉴权身份** | `Authorization` 请求头（或 profile 里的 `api_key`） | 网关验签、按人限额、SpendLogs 主键 |
| **归属标识** | 请求体 `user` 字段（由 `forward_end_user_id` 控制） | 日志聚合、滥用监控、与鉴权解耦的观测 |

二者可以一致（`raw` + 用户 JWT 鉴权），也可以分离（服务凭据鉴权 + `raw` 携带真实
`user_id`）。网关日志里应同时能看到「谁通过了鉴权」与「这次调用归谁」——若只见
`end_user=1` 而鉴权仍是 `service`，说明归属已透传、逐 run 凭据尚未挂上，需检查解析器
与 HTTP 入口是否在 `create_task` 边界传递了登录态。

### 服务凭据与逐 run 凭据

profile 里的 `api_key` 是**兜底**：解析器未给出 `extra_headers` 时使用（后台 run、无登录态
的自主任务等）。对接按人鉴权的自建网关时，这把 key 应是**长期有效的服务凭据**，而不是
某个人的短期登录 token。

有登录态的交互 run 可由宿主注册的解析器在 `extra_headers` 里附带调用方凭据；`Authorization`
会覆盖该次请求的 `api_key`，逐 run 生效，模型对象不受污染。解析器只在部分 run 上给出凭据时，
其余 run 自动落回 profile 里的服务凭据。

### 宿主扩展点

需要把框架内部标识映射为上游认得的主体、或附带自定义请求头时，可注册
`gsuid_core.ai_core.configs.attribution.register_attribution_resolver`。解析器返回 `None`
即本次不透传；抛异常会被降级为不透传并打 warning，不会打断一次真实的 run。配置开关仍是
主闸——`off` 的上游即使注册了解析器也不会收到 `user` 字段。

只想追加请求头、标识仍按配置语义走时，调 `default_end_user_id(req)` 拿默认结果填回
`CallAttribution.end_user_id`（`raw`/`hashed` 由配置决定，salt 不经过解析器）：

```python
def resolver(req: AttributionRequest) -> Optional[CallAttribution]:
    credential = lookup_credential(req.user_id)  # 宿主自己的映射
    if credential is None:
        return CallAttribution(end_user_id=default_end_user_id(req))  # 弃权但保留归属
    return CallAttribution(
        end_user_id=default_end_user_id(req),
        extra_headers={"Authorization": f"Bearer {credential}"},
    )
```

解析器是同步旁路，别在里面做 I/O。`extra_headers` 只应指向**明确信任的自建网关**；
对第三方官方端点附带内部凭据等于泄露密钥。

---

## 设计说明

### Provider 概念

Provider 代表 AI 服务提供方的格式类型：
- **openai**：OpenAI 兼容格式，支持 OpenAI API、Azure、第三方兼容 API
- **anthropic**：Anthropic 格式，支持 Claude 系列模型
- **gemini**：Google AI Studio（Generative Language API）原生格式
- **vertex**：Google Cloud Vertex AI 原生格式（支持 Express Mode API Key、Service Account JSON/文件与宿主机 ADC）

### 配置文件目录

- `openai_config/*.json` - OpenAI 兼容格式的配置文件
- `anthropic_config/*.json` - Anthropic 格式的配置文件
- `gemini_config/*.json` - Gemini 原生格式的配置文件
- `vertex_config/*.json` - Google Cloud Vertex AI 格式的配置文件

### 任务级别

- **高级任务 (high)**：复杂推理、工具调用、多轮对话等需要更强模型能力的任务
- **低级任务 (low)**：简单问答、快速响应等只需基础模型能力的任务

用户可以为高级任务和低级任务配置不同的模型，例如：
- 高级任务使用 GPT-4o 或 Claude Sonnet
- 低级任务使用 GPT-4o-mini 或 Claude Haiku

### 删除激活配置的流程

当需要删除当前正在使用的配置文件时，必须遵循以下流程：

1. **有其他可用配置**：先调用 `POST /api/provider_config/task_config/{task_level}` 切换到另一个配置，再删除原配置
2. **没有其他可用配置**：先调用 `DELETE /api/provider_config/task_config/{task_level}` 清除任务配置（将配置名置空），再删除配置文件

如果尝试删除当前激活的配置文件，后端会返回错误：
```json
{
    "status": 1,
    "msg": "无法删除当前激活的配置文件 'openai++gpt-4o-config'，请先切换到其他配置",
    "data": null
}
```

---

## 24.10 OpenAI 兼容接口视频输入配置（全模态模型适配）

针对小米 MiMo、阿里百炼 DashScope 兼容模式、OpenRouter 等全模态模型，OpenAI 配置模板支持配置线协议视频块格式与附加参数：

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| `video_input_format` | string | `file` | `file`：兼容 LiteLLM / Gemini 中转的 `type=file`；`video_url`：生成 `type=video_url` 块（仅 `chat_completions` 生效） |
| `video_fps` | float | `0.0` | `video_url` 模式下视频抽样帧率（FPS）。大于 0 时写入同级 `fps` 字段（如 `2.0`），0 表示不发送 |
| `video_part_extra` | string | `""` | `video_url` 模式下合并进视频块的 JSON 字典。同级合并如 `{"media_resolution":"default"}`；若包含 `video_url` 键且为对象则合并至内部 |
| `video_inline_max_mb` | int | `12` | `video_url` 模式下转为 DataURI 发送的视频原始体积上限（MB）。超过时自动降级为抽帧或占位 |
| `video_url_passthrough` | string | `off` | 是否将原始 http(s) URL 直接填入 `video_url.url`。`off`：先下载转 DataURI（避免临时链接过期导致多轮会话 400 卡死）；`on`：透传 URL |

### 典型场景配置示例

#### 1. 小米 MiMo (mimo-v2.6-pro)
```json
{
    "base_url": "https://api.xiaomimimo.com/v1",
    "model_name": "mimo-v2.6-pro",
    "request_method": "chat_completions",
    "model_support": ["text", "image", "video"],
    "video_input_format": "video_url",
    "video_fps": 2.0,
    "video_part_extra": "{\"media_resolution\":\"default\"}",
    "video_inline_max_mb": 12,
    "video_url_passthrough": "off"
}
```

#### 2. OpenRouter 全模态模型（带内部 processing 参数）
```json
{
    "base_url": "https://openrouter.ai/api/v1",
    "model_name": "...",
    "request_method": "chat_completions",
    "model_support": ["text", "image", "video"],
    "video_input_format": "video_url",
    "video_fps": 2.0,
    "video_part_extra": "{\"video_url\":{\"processing\":\"static\"}}",
    "video_inline_max_mb": 12,
    "video_url_passthrough": "off"
}
```

---

## 24.11 获取厂商与套餐预设列表

```
GET /api/provider_config/presets
```

需要已登录鉴权（`Authorization: Bearer <token>`）。返回声明式厂商、云平台与 Coding Plan / Token Plan 预设模板列表，供前端新建配置时自动填入端点、推荐模型、`model_support`、`session_id_header`（如 OpenCode Go 的 `x-opencode-session`、Command Code GOAT 的 `CommandCode-Session-Id`）及网关适配项（如硅基流动 `usage_stats_mode="cumulative"`、Coding Plan 关闭 `remote_web_search`）。落盘后与手填配置完全同构，运行时无额外耦合。

---

## 24.12 探测可用模型（统一代理 / Vertex 兼容入口）

```
POST /api/provider_config/models
POST /api/provider_config/vertex/models   # 兼容既有 Vertex 调用方
```

需要管理员权限且仅接受请求头鉴权（`require_admin_header`）。统一经后端代理探测 `openai` / `anthropic` / `gemini` / `vertex` 可用模型列表，避开浏览器 CORS、`x-api-key` / `anthropic-version` 预检拦截与 OAuth2 签名限制，且不将 API Key 暴露给浏览器或 URL 查询串（Gemini 使用 `x-goog-api-key` 请求头，并禁用跨源 3xx 重定向）。

**请求体（`/api/provider_config/models`）**：
```json
{
    "provider": "anthropic",
    "base_url": "https://api.commandcode.ai/provider",
    "api_key": ["cmd_sk_xxx"],
    "auth_mode": "api_key",
    "project": "",
    "location": "global",
    "service_account_json": "",
    "config_name": ""
}
```

- `provider`：`openai` / `anthropic` / `gemini` / `vertex`；其中 `auth_mode`、`project`、`location`、`service_account_json` 仅 `vertex` 使用。
- `config_name`：可选，编辑已有配置时传入（支持 `Name` 或 `provider++Name`）用于还原前端打码字段；仅当归一化后的 `base_url` 与已保存配置一致时才允许还原旧凭证（改动 `base_url` 须重填凭证），且 Vertex 模式下仅当 `service_account_json` 与服务端已保存值一致时才允许按本地文件路径读取，禁止探测任意未保存的服务器路径。
- `openai` / `anthropic` / `gemini` 通道统一发送 `User-Agent: GsCore/<version>`；`anthropic` 自动兼容裸前缀（拼 `/v1/models`）与带版本后缀（如 `/v1`、`/v1beta`、`/v1beta1`，拼 `/models`）；`base_url` 允许本机与内网网关地址，但拒绝查询参数、片段或内嵌账号密码。探测错误清洗会脱敏 URL 凭证参数与 `Authorization` / `x-api-key` / `x-goog-api-key`。
- `vertex` 通道经 `google-genai` 列举 `publishers/google/models`（最多翻页 3 页，Gemini 模型置前排序）；`service_account_json` 留空或 `null` 时回退宿主机 ADC，`base_url` 留空或填写官方默认地址 `https://aiplatform.googleapis.com` 均走 SDK 按区域自动路由。

---

## 按任务覆盖模型

默认情况下，每个任务按「高级 / 低级」两档取配置。用户可为单个任务类型改档或指定任意配置文件，也可为单个能力代理（`capability_agent:<node_id>`）单独覆盖。覆盖存在 `ai_config.task_model_overrides`（`{任务ID: [主配置, 备用配置]}`），主配置为 `@high` / `@low` 表示改用该档位，为 `provider++name` 表示指定配置文件。子任务按「自身覆盖 → 父任务（`capability_agent`）覆盖 → 调用方档位」三级回退；覆盖指向的配置文件被删除时自动跳过并回退下一级。

> 这些接口即时落库。前端的整包保存必须跳过 `task_model_overrides` 与 `task_model_graph`，否则旧值会覆盖新值。

### 获取全部任务类型与路由图谱

```
GET /api/ai_task_models
```

返回 `groups`（分组顺序）、`levels`（两档当前主/备配置）、`kinds`（任务列表，含动态投影的可委派能力代理节点）、`orphans`（已保存但当前未登记的任务 ID）、`graph`（星型任务路由图谱拓扑：配置枢纽节点 `nodes`、任务连线 `edges`、已拆分子代理列表 `split_subagents`、任务坐标 `task_positions`）。`kinds[]` 的字段：

| 字段 | 说明 |
|------|------|
| `id` / `title` / `desc` / `group` | 任务 ID、名称、说明、分组 |
| `default_level` | 默认档位 |
| `follows_caller` | 为 true 时档位跟随调用方（如图片理解），`default_level` 仅作展示 |
| `fast` | 走无思考快模型通道 |
| `stats_keys` | 该任务在 `/api/ai/statistics/*` 的 `by_type` 里的记账键（`lower(create_by / stats_chat_type)`），可能多个；按此把用量行 join 回任务，未命中的行按原始键展示 |
| `override` | `{primary, secondary, valid}` 或 null；`valid=false` 表示指向的配置已不存在 |
| `effective` | `{primary, secondary, source, level, inherited_from}`；`source` 为 `default` / `level` / `config`，`inherited_from` 非空表示继承自该父任务覆盖 |
| `parent_id` | 父任务 ID（能力代理子项为 `"capability_agent"`）；顶层任务为 null |
| `node_source` / `plugin` | 能力代理来源（`builtin` / `plugin` / `user` / `mcp`）与宿主插件名；非能力代理子项为 null |

### 设置单个任务

```
PUT /api/ai_task_models/{task_kind}
{"primary": "@low" | "provider++name", "secondary": "" | "provider++name"}
```

主配置为档位记号时忽略 `secondary`（备用随档位走）。未知任务、`follows_caller` 任务（固定跟随调用方，不可覆盖）、配置不存在、备用与主配置相同都返回 `status: 1`。

### 保存任务路由图谱

```
PUT /api/ai_task_models/graph
{
    "nodes": [
        {"id": "slot_high", "primary": "openai++gpt-4o", "secondary": "", "role": "high", "pos": {"x": -295, "y": 0}},
        {"id": "slot_low", "primary": "openai++gpt-4o-mini", "secondary": "", "role": "low", "pos": {"x": 295, "y": 0}}
    ],
    "edges": {"chat": "slot_high", "turn_router": "slot_low"},
    "split_subagents": [],
    "task_positions": {}
}
```

- `nodes[].role` 取值为 `"high"` / `"low"` / `"custom"`（`"high"` 与 `"low"` 各最多一个）；`pos` 与 `task_positions` 坐标必须为有限浮点数。
- 校验所有被连线的配置枢纽均已绑定有效配置（未配置的空枢纽被任务引用时返回 `status: 1`），以 `chat` 所在枢纽同步 `high_level_*`、以 `turn_router` 所在枢纽同步 `low_level_*`（这两个枢纽下称「锚点」），并保留插件临时卸载期间的 `orphans` 覆盖与 `follows_caller` 任务的存量覆盖。
- 覆盖物化按节点身份而非配置值：任务连本档锚点不写覆盖（随槽位动态解析），连对方档位锚点写 `@high` / `@low` 档位引用，连其余节点写显式配置快照。显式配置的显式语义是「冻结」——它只匹配非锚点节点，避免锚点配置随档位变更时误跟随。
- 缺边任务（晚注册 / orphan 重装在先、所连枢纽后被删）在 `GET` 时按覆盖反推连线：档位引用回锚点，显式配置匹配或新建非锚点枢纽；覆盖已失效时回退默认锚点，与运行时解析口径一致。
- 单任务 `PUT / DELETE /api/ai_task_models/{task_kind}` 写入时也会同步更新已持久化的 `task_model_graph`，保持 `GET` 与下次图谱保存一致。

### 清除覆盖

```
DELETE /api/ai_task_models/{task_kind}   # 单个任务恢复默认（同步更新 task_model_graph）
DELETE /api/ai_task_models               # 全部恢复默认（同时清空 task_model_graph）
```

四个写接口都需要管理员权限，成功时返回与 GET 相同结构的最新数据。
