# 三、插件加载与配置系统

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[二、启动时序与生命周期](./02-startup-lifecycle.md) · **下一章**：[四、事件处理与触发器流转](./04-event-trigger-flow.md)

本章讲插件怎么被发现/装依赖/import，以及配置系统（核心配置 + 插件配置 + SV 配置）怎么
组织、怎么热重载。改插件加载逻辑、动配置结构、加配置热重载前必读。

## 3.1 插件加载总流程（`server.py::load_plugins`）

```python
async def load_plugins(self, dev_mode=False):
    install_ai_off_heavy_gate()
    refresh_installed_dependencies()
    # 插件加载分为依赖收集、合并安装、导入注册与配置持久化四阶段
```

五阶段流程：
1. **阶段一（磁盘发现）**：扫描 `buildin_plugins/` 与 `plugins/`，解析 `pyproject.toml`（`PluginManifest`）并收集 PyPI 依赖。
2. **阶段 1.5（必需依赖自愈）**：汇总各启用插件声明的 `require_plugins`（按规范键归并、同 ID 取最大 `min_version`），只要声明即对官方商店白名单内的缺失依赖自动克隆（保留仓库名大小写，超时同 `GIT_CLONE_TIMEOUT` 且取消自动清理半成品目录）、对低于 `min_version` 的 Git 依赖执行安全 `git pull` 并重扫模块与新增子依赖；非商店第三方 `repo` 在启动期强制跳过不装。`--dev` 模式下若 `-dev` 插件声明了必需依赖，自愈拉取后同样会按发现结果载入以保证该插件可运行。
3. **阶段二（合并安装 PyPI 依赖）**：调用 `flush_pending_installs()` 合并执行一次安装（覆盖刚补装的依赖插件）。
4. **阶段三（拓扑顺序导入）**：对 `meta_groups` 与 `regular_groups` 各自按 `require_plugins` 执行 Kahn 拓扑排序（无依赖保原序、遇环打告警回退），先导入 meta 并挂全子模块别名，再导入常规插件。
5. **阶段四（持久化配置）**：调用 `plugin_config_store.save_all()` 与 `lazy_write_config()`。

> AI 总开关关闭时，`install_ai_off_heavy_gate()` 拦住 `onnxruntime` / `fastembed`（插件顶上
> import 得到占位模块，真正调用才报错）。**`playwright` 不进闸**：插件浏览器渲染仍可用。


> **关键设计**：依赖**先收集后合并安装**。早期每个插件单独跑一次安装，首次启动很慢；
> 现在合并成一次。索引只用 `UV_DEFAULT_INDEX`（未设置或空白则交给 uv / pip 自身配置，默认官方 PyPI），
> 失败不换源。
>
> `core_start_def` 集合**不在** `load_plugins()` 内触发，而是由 `app_life.lifespan` 在 WS
> 启动后 `asyncio.create_task(core_start_execute())` 跑（见 [§02](./02-startup-lifecycle.md)）。

## 3.2 插件发现与分类

```
gsuid_core/
├── plugins/                # 用户插件目录
│   ├── plugin_a/__init__.py        # 单插件包
│   ├── plugin_b/__full__.py        # 全量加载（加载文件夹内所有 .py）
│   ├── plugin_c/__nest__.py        # 嵌套加载
│   └── single_plugin.py            # 单文件插件
└── buildin_plugins/        # 内置插件目录
```

| 文件存在 | 加载方式 | 说明 |
|----------|----------|------|
| `__init__.py` | 单插件包 | 文件夹作为单个插件包 |
| `__full__.py` | 全量加载 | 加载文件夹内所有 `.py` 模块 |
| `__nest__.py` | 嵌套加载 | 嵌套模式 |
| `*.py`（单文件） | 单文件插件 | 直接作为插件导入 |

判定逻辑在 `load_plugin()`：目录下优先 `__full__.py`（全量）→ `__nest__.py`/`plugin/plugin.py`
（嵌套）→ `__init__.py`（单包）；非目录则单文件。

### 3.2.1 基础设施插件（meta plugin）

仍在 `plugins/` 里，和普通插件同一套安装 / 配置 / WebConsole。发现期若存在
`__meta_plugin__.py`，或 `pyproject.toml` 写了 `[tool.gsuid] kind = "meta"`，则：

1. `--dev` 下**仍加载**（不像常规插件那样要求 `-dev` 后缀）
2. **先于**所有常规插件 `cached_import`
3. 导入后把 `*.api` 模块登记到 `gsuid_core.meta_plugins`（`provides` 默认目录名，可在
   `[tool.gsuid] provides = "mail"` 覆盖）

加载后把 `api` 及其已加载的**全部子模块**同步挂到 `sys.modules[<目录名>]` / `sys.modules[<目录名>.*]`，并安装 `_MetaAliasFinder` 将运行期惰性导入的 `<目录名>.*` 重定向回真实长路径模块，避免二次执行触发 SQLModel 重复注册；卸载或热重载时由 `_drop_aliases` 统一清扫所有 `<目录名>.*` 键。`import_api()` 只查询已登记加载的元插件，不会对磁盘上未加载目录做隐式导入。
运行期热安装/热重载（`reload_plugin_async`）在导入前自动 `flush_pending_installs()`，导入后若检测到
`SQLModel.metadata` 新增表则自动执行 `ensure_core_database_tables()` 及该插件的 `@on_core_start_before` 钩子。
热重载与切入独立进程前的全局清理（`_clean_plugin_global_state`，由 `reload_plugin.py` 与 `supervisor._evict_in_process_plugin` 共用）按 `in sys.modules` / `is_module_loaded` 懒调用注销插件的配置按钮（含路由锚点保序）、状态面板、内存 `all_config_list`（不删磁盘 JSON；`ConfigSetManager` 构造期锁定归属，避免核心管理器懒查时误归属插件）、多语言 `locales`（`_prepare_reload` 传 `register_locales=False` 避免中止重载污染词典，重导入前统一单次重扫），以及 AI 侧 MCP 三钩子（按值同步归属以兼容绑定方法）、归因解析器、任务类型、周期前置门、审批领域/完全访问解析器（内置 4 域受 `_BUILTIN_CATEGORIES` 保护）、静态能力族（独立进程 `ai_bridge` 与 `worker_ai_shim` 同步传递 `plugin_name` 并在卸载时清理）、套件候选表 `_KITS`（非互斥槽仅在彻底清空后回落默认套件）与嵌入 Provider。归属判定统一走 `caller_resolve.PluginOwner` / `capture_plugin_owner` 三态模型（`is_core` / `plugin` / `fallback_module`），且 `module_belongs_to_plugin` 显式排除非插件的 `gsuid_core.*` 内核模块，防止同名插件误删内核注册项。`button_action.py` 走 `dependencies=[Depends(require_admin)]` 而不顶层导入 `session_store`，配合 `isolation_check` 的 `B_ROUTE_NAMESPACE` 静态预检与 `RemoteStringConfigProxy` 落盘回读按钮状态，保证独立 Worker 可安全运行。
安装预检（`install_plan._build_raw_pyproject_urls`）与 `clone_plugin_only` 保持同一分支语义：空值或商店历史默认值 `"main"` 统一归一为默认分支并优先探测远端 `HEAD`（同时复用同一缓存键），再回退 `main`/`master`；组合安装（`install_plugin_bundle`）在克隆落盘后以本地 `pyproject.toml` 对比预检计划（`has_post_clone_manifest_delta`），仅当预检未命中远端 TOML 或落盘清单存在新增/升级依赖与新推荐项时触发补检，既防分支/缓存滞后漏装强依赖，又避免正常路径重复构建计划或误拦已批准第三方依赖。
这是**运行时别名**，不是把插件装进 site-packages。`--dev` 只给目录名以 `-dev`
结尾的插件改模块名前缀；未带后缀的 meta 仍用 `plugins.<目录>.<目录>.*`，避免和
`<目录>-dev` 开发副本抢键。

调用方怎么写见插件开发 §1.6：硬依赖 `from gscore_mail.api import send`；软依赖
`import_api` 后再同样 import。类型在插件自己的 `api` 上。框架不承载某个插件的
`Protocol`。`category="meta"` 是 AI 工具特权分类，和基础设施插件无关。

> 详细评估见 [`plans/meta_plugin_loading_feasibility_20260819.md`](../../../plans/meta_plugin_loading_feasibility_20260819.md)。

## 3.3 依赖管理

`check_pyproject()` 支持两种格式：PEP 621（`[project]` 表）与 Poetry（`[tool.poetry]` 表）。

依赖安装流程：`normalize_name()` 规范化（小写、`-_.` 互换）→ 在 `ignore_dep` 列表则跳过 →
未安装则入队 → 已装但版本不符则检查更新 → `install_packages()` 按 `UV_DEFAULT_INDEX` 安装一次。
PATH 上有 `uv` 时执行 `uv pip install --python <当前解释器> --default-index <索引>`，否则执行
`python -m pip install --index-url <索引>`。未设置或空白时不传索引参数，由 uv / pip 读自己的配置
（`uv.toml`、`UV_INDEX_URL`、`pip.conf` 等），都没有配置时就是官方 PyPI。失败不换源。

```python
ignore_dep = {"python", "fastapi", "pydantic", "gsuid-core", "toml", "packaging"}
```

> 基础依赖（`ignore_dep`）永不被插件触发安装，避免插件声明的版本约束把框架核心包降级。

## 3.4 模块导入与循环导入（`cached_import`）

```python
def cached_import(self, module_name, filepath, _type):
    if module_name in _module_cache: return _module_cache[module_name]
    spec = importlib.util.spec_from_file_location(module_name, filepath)
    module = importlib.module_from_spec(spec)
    sys.modules[module_name] = module      # 先放入 sys.modules（处理循环导入）
    try:
        spec.loader.exec_module(module)    # 执行模块 → 触发 @sv.on_command 等装饰器
    except Exception:
        del sys.modules[module_name]       # 失败清理 dirty module
        raise
    _module_cache[module_name] = module
```

> **要点**：模块**先注册进 `sys.modules` 再执行**，这样 A import B、B 回头 import A 时拿到的是
> placeholder 而非重新加载，避免循环导入死锁。import 失败会清掉半加载模块，防止脏状态。
> 触发器的注册副作用（`@sv.on_xxx` / `@ai_tools`）正是在 `exec_module` 这一刻发生的。
> 若模块在 `exec_module` 期间自替换 `sys.modules[module_name]`（如指向规范包），`cached_import`
> 会同步回读 `sys.modules[module_name]` 写入 `_module_cache`。当直接父包在 `sys.modules`
> 中已以别名指向规范包且规范子包解析出的源文件路径与 `filepath` 一致（`os.path.samefile`）时，
> `cached_import` 直接复用或经规范名导入子包并共享同一模块对象（冷导入照常计入耗时与 RSS，
> 路径不匹配或父包非包时安全回退 `spec_from_file_location`），避免子模块重复执行。

## 3.5 配置系统总览

GsCore 有**三层配置**，物理上分开存储：

| 层 | 类 | 存储 | 内容 |
|----|----|----|----|
| 核心配置 | `CoreConfig` | `data/config.json` | HOST/PORT/masters/WS_TOKEN/log… |
| 插件配置 | `PluginConfigStore` | `data/plugins_configs/<plugin>.json` | 每个插件一份独立 JSON |
| SV 配置 | `SV` | 嵌在插件配置的 `sv` 键 | 服务模块级开关/权限 |
| AI 配置 | `ai_config`（`StringConfig`） | `data/ai_core/...json` | AI 总开关/模型/记忆/嵌入… |

### 3.5.1 核心配置 `CoreConfig`

```python
CONFIG_DEFAULT = {
    "HOST": "localhost", "PORT": "8765", "ENABLE_HTTP": False,
    "WS_TOKEN": "", "TRUSTED_IPS": ["localhost", "::1", "127.0.0.1"],
    "masters": [], "superusers": [], "REGISTER_CODE": _generate_register_code(),
    "misfire_grace_time": 90, "log": {...},
    "enable_empty_start": True, "command_start": [],
    "sv": {},
}
```

加载流程：`CoreConfig.__init__` → 若存在旧 `gsuid_core/config.json` 则 `shutil.copy2` 迁到
`data/config.json` 并删源（一次性迁移）→ 不存在则写默认 → `update_config()` 读 + **合并默认
（填补缺失项）**。

> **Breaking Change（历史）**：`plugins` key 已从 `config.json` 移除，每个插件配置改为独立
> `data/plugins_configs/<plugin>.json`。改核心配置结构时，新增项放进 `CONFIG_DEFAULT` 即可
> （`update_config` 会自动给老用户补上）。

### 3.5.2 插件配置 `PluginConfigStore`

```python
class PluginConfigStore:
    def __init__(self):
        self._migrate_from_config()  # 启动时把旧 config.json["plugins"] 拆成独立 JSON 并移除该 key
        self._load_all()             # 加载 data/plugins_configs/*.json 到内存缓存
    def get_all(self) -> Dict[str, dict]: ...   # 与旧 config_plugins 兼容
    def save(self, plugin_name): ...            # 持久化单个插件配置
    def save_all(self): ...                      # 持久化所有
```

迁移时会先备份 `config.json → data/config_backup.json`（若不存在）再拆分。

### 3.5.3 SV 配置注册（`sv.py`）

```python
class Plugins:   # 单例：name 已存在则复用，否则从 plugins_sample deepcopy 一份并 save
class SV:
    def __init__(self, name="", ...):
        plugin_config = config_plugins[self.self_plugin_name]   # 从 PluginConfigStore 缓存取
        self.sv = plugin_config.get("sv", {}).get(name, {})     # SV 级配置嵌在插件配置的 sv 键下
```

`SV` 自动从调用栈推断归属的 `Plugins`。SV 级别的 `enabled` / `pm`（权限等级）用于触发器
匹配与 `to_ai` 工具的权限检查（见 [§04](./04-event-trigger-flow.md) 与 [§07](./07-tool-registry-and-agent.md)）。

## 3.6 配置热重载

`StringConfig.set_config` 改内存后**立即持久化**：

```python
def set_config(self, key, value):
    if key in self.config_list:
        self.config[key].data = value   # 1. 改内存
        self.write_config()             # 2. 立即落盘 json.dump
        return True
    return False
```

**热重载矩阵**（AI / Persona 相关）：

| 配置项 | 热重载 | 生效时机 |
|--------|--------|----------|
| `enable`（AI 总开关） | ✅ | 下次消息处理（`handle_ai` 函数内动态读取） |
| `ai_black_list` / `ai_white_list` | ✅ | 下次消息处理 |
| `scope` / `target_groups` | ✅ | 下次会话匹配 |
| `ai_mode` | ✅ | 下次消息处理 |
| `keywords` | ✅ | 下次消息处理 |
| `inspect_interval` | ⚠️ 需重启巡检 | API 里自动 `stop_for_persona` + `start_for_persona` |
| `high_level_provider_config_name` / `low_level_provider_config_name`（切换高/低级任务模型） | ✅ | **存活会话下次 run 即时热替换**：`GsCoreAIAgent.refresh_model_if_changed()` 在 `run()` 内用「全名 + 内容指纹」双键比对（`model_config_name` + `model_config_fingerprint`），任一变了就就地换 `self.model`（**保留对话历史**，并关闭旧模型 HTTP 客户端释放连接池），无需 `coreclear` |
| 同一配置文件内改字段（`model_name` / `base_url` / `model_effort` / `request_method` / `usage_stats_mode`） | ✅ | 全名不变但内容指纹变（`get_model_fingerprint_for_task()` 对激活配置 dict 取 sha256），存活会话下次 run 同样热替换；新建 Session 则每次 `get_model_for_task()` 动态读最新 |
| `request_method`（OpenAI 请求方式：`chat_completions` ↔ `responses`） | ✅ | 仅 OpenAI provider；`get_openai_model_by_name()` 据此构造 `OpenAIChatModel`(/v1/chat/completions) 或 `OpenAIResponsesModel`(/v1/responses)，对 Agent 接口一致，TTFT/TPS/工具调用/日志全部复用 |
| `remote_web_search`（OpenAI / Anthropic：`off` / `on`，默认 `on`） | ✅ | OpenAI：`request_method=responses` 且开关 on 时挂 pydantic-ai `WebSearch`；`chat_completions` 无视开关、永远本地。Anthropic：Messages API 无 Chat/Responses 分叉，开关 on 即挂 hosted `web_search` |
| `usage_stats_mode`（流式 usage 统计模式：`auto`/`incremental`/`cumulative`） | ✅ | 仅 OpenAI provider；auto 按 base_url 白名单 + 在线探测识别「每 chunk 累计 usage」的 vLLM 系网关，防 token 统计膨胀（见 [§12.17](./12-developer-pitfalls.md)） |
| `DataRetentionDays`（`GsCore数据看板配置`，`data/configs/dashboard_config.json`） | ✅ | 每日 `00:02` 的 `clear_cache` 动态读取，修改即生效（默认 `1000`，`0` 永久保留） |
| Persona `system_prompt` | ✅ | 改 persona 文件后 mtime 检测自动重载（见 [§06](./06-ai-session-and-persona.md)） |

> **写新配置项时的约定**：默认值放进对应 `setup_config()` / `CONFIG_DEFAULT`；只要消费侧
> 是"每次用时读"而非"启动时缓存进模块变量"，就自动获得热重载。`inspect_interval` 例外是
> 因为它绑定了一个 APScheduler job，必须显式重建。
