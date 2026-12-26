# 三、启动 Core

> **返回主入口**：[`../SKILL.md`](../SKILL.md) · **上一章**：[二、源码部署安装](./02-install.md) · **下一章**：[四、配置体系总览](./04-config-overview.md)

启动命令的**四种写法**完全等价，按你安装时用的包管理器选对应一条即可。
所有命令都需要在**仓库根目录**（含 `pyproject.toml`）执行。

## 3.0 启动命令速查

```sh
# 1) uv（推荐）
uv run core

# 2) poetry
poetry run core

# 3) pdm
pdm run core

# 4) 直接 python（兜底，不推荐）
python -m gsuid_core.core
```

第一次启动会：

1. 创建 `data/` 目录与 `data/config.json`（含随机 `REGISTER_CODE`）
2. 初始化 SQLite 数据库 `data/GsData.db`
3. 加载 `gsuid_core/plugins/` 下所有插件
4. 启动 WebSocket 服务 + WebConsole
5. 注册 APScheduler 定时任务（含自动更新 / 自动清理日志 / AI 定时任务）

## 3.1 命令行参数

源码 [`gsuid_core/core.py`](../../../gsuid_core/core.py) 的 `serve()` 支持（守护父进程原样转交这些参数）：

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `--dev` | flag | `False` | 启用开发模式（影响插件加载行为、日志详细度） |
| `--port PORT` | str | `None` | 临时覆盖 `config.json` 的 `PORT`（**不写回文件**） |
| `--host HOST` | str | `None` | 临时覆盖 `config.json` 的 `HOST`（**不写回文件**） |
| `--force-in-process` | flag | `False` | 紧急回退：强制所有插件在主进程运行并禁止在线切入独立子进程（**不写回文件**） |

```sh
# 监听所有网卡、端口 9527
uv run core --host 0.0.0.0 --port 9527

# 开发模式
uv run core --dev
```

> 命令行覆盖优先级：CLI > `config.json` > 默认值。
>
> `HOST` 特殊值映射（见 `core.py:108-110`）：
>
> | 写入值 | 实际行为 |
> |--------|----------|
> | `localhost` / `127.0.0.1` / `::1` | 仅本机可连 |
> | `0.0.0.0` | 监听全部网卡（公网部署必须） |
> | `all` / `none` / `dual` / 空字符串 | 等价于 `0.0.0.0` |

## 3.1.1 本地评测 / 实机 e2e（不要 `--dev`）

跑 `eval/agent` 或测生产插件行为时，必须加载全部插件，并打开本地测试网关：

```powershell
$env:GSUID_LOCAL_TEST_MODE="1"
$env:GSUID_LOCAL_TEST_TOKEN="<与评测相同的 token>"
$env:PYTHONUTF8="1"
$env:NO_PROXY="localhost,127.0.0.1"
uv run core --port 8765
```

`--dev` 只加载目录名 endswith `-dev` 的插件，普通插件会全部跳过。Windows 必须带
`NO_PROXY`，否则系统代理会把本机 Qdrant / `chat_with_history` 打成 502。

评测：

```powershell
python -m eval.agent.run --base-url http://127.0.0.1:8765 --token $env:GSUID_LOCAL_TEST_TOKEN --k 1
```

## 3.2 启动日志识别

正常启动会看到类似：

```
📀 [数据库] 开始初始化...
[GsCore] 启动WS服务中...
.------..------..------..------..------..------..------.
|G.--. ||S.--. ||-.--. ||C.--. ||O.--. ||R.--. ||E.--. |
... (ASCII 艺术)
          🌱 [早柚核心] 已启动! 版本 0.10.7 ！
🚀 [GsCore] 启动完成, 耗时: 1.23s, 版本: 7
📦 插件: 5 | 🛠️ 服务: 18 | ⚡ 触发器: 42
```

> AI 启用后会多一行：
> `🧠 AI工具: 12 | 🔗 Trigger工具: 5 | 🎭 人格: 3 | 📋 配置文件: 2`

## 3.3 守护进程 / 后台运行

### 3.3.1 Linux / macOS（systemd）

`/etc/systemd/system/gsuid_core.service`：

```ini
[Unit]
Description=GsCore
After=network.target

[Service]
Type=simple
User=gsbot
WorkingDirectory=/home/gsbot/gsuid_core
ExecStart=/home/gsbot/.local/bin/uv run core
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now gsuid_core
sudo systemctl status gsuid_core
sudo journalctl -u gsuid_core -f    # 实时日志
```

### 3.3.2 supervisor

`/etc/supervisor/conf.d/gsuid_core.conf`：

```ini
[program:gsuid_core]
command=/home/gsbot/.local/bin/uv run core
directory=/home/gsbot/gsuid_core
user=gsbot
autostart=true
autorestart=true
stdout_logfile=/var/log/gsuid_core.out.log
stderr_logfile=/var/log/gsuid_core.err.log
environment=PYTHONUNBUFFERED=1
```

### 3.3.3 Windows（计划任务 / NSSM）

- **临时后台**：`start /B uv run core`（但终端关掉会被杀）。
- **推荐 NSSM**（Service Wrapper）：
  ```bat
  nssm install GsCore "C:\Users\Wuyi\AppData\Roaming\uv\uv.exe" "run core"
  nssm set GsCore AppDirectory "E:\MyPyProject\gsuid_core"
  nssm set GsCore AppStdout "E:\MyPyProject\gsuid_core\data\logs\service.out.log"
  nssm set GsCore AppStderr "E:\MyPyProject\gsuid_core\data\logs\service.err.log"
  nssm start GsCore
  ```

### 3.3.4 Docker

见 [十二、Docker 部署 §12.4](./12-docker.md#124-容器生命周期管理)。

## 3.4 关闭 / 重启

启动后可以用 Bot 命令关 Core（master 权限）：

| 命令 | 行为 |
|------|------|
| `core重启` | 跑完关机钩子后退出，守护父进程原地拉起新的 core（网页控制台的「重启」相同） |
| `gs关闭Core` | 保存状态后 `os._exit(0)`（依赖 systemd / Docker `--restart always` 自动拉起） |

> `core重启` 默认行为：
>
> - `core` 启动后有两个进程：守护父进程，和它拉起的 core 子进程。父进程一直是终端的
>   前台任务，所以重启之后在终端按 Ctrl+C 仍能关掉 core。
> - 不依赖 Docker / systemd。Docker 里重启不会让容器退出。
> - 用 `uv run core` 启动时，守护父进程在拉起新 core 之前先执行一次
>   `uv sync --inexact --no-install-project`。`core更新` 拉到的新依赖在这一步装上。
>   用 `python -m gsuid_core.core`、`pdm run`、`poetry run` 启动时不做这一步。
> - 打开 `is_use_custom_restart_command` 后，`core重启` 改为杀掉当前进程，再执行
>   `restart_command`。用 pm2 / systemd 托管、想让托管程序接手重启时才需要打开。

源码位置：
- `gsuid_core/buildin_plugins/core_command/core_restart/__init__.py`
- `gsuid_core/buildin_plugins/core_command/core_restart/restart.py`

## 3.5 启动失败常见原因（速查）

| 现象 | 原因 |
|------|------|
| `ModuleNotFoundError: gsuid_core` | 你不在仓库根目录 |
| `Address already in use` | 8765 被占用，改 `PORT` 或 `core --port` |
| `Permission denied: 8765` | Linux 1024 以下端口需 root |
| 启动后立刻退出 | 看 `data/logs/` 最近日志；通常是依赖缺失 |
| 启动成功但 WS 连不上 | `HOST` 没改 / 防火墙 / `WS_TOKEN` 不一致 |
| 数据库初始化报 `greenlet DLL load failed` | 见 [故障排查 §16.5](./16-troubleshooting.md#165-greenlet--sqlalchemy-报错) |

完整排查见 [十六、故障排查清单](./16-troubleshooting.md)。
