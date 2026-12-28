# gscore-sdk

`gscore-sdk` 是 [GsCore（早柚核心）](https://github.com/Genshin-bots/gsuid_core) 的轻量双模插件协议与 SDK 包，核心必装依赖仅 `msgspec`。

使用 `gscore-sdk` 编写的插件无需强耦合宿主内部模块，同一份代码既可在 GsCore 主进程（`in_process`）运行，也可零改动运行在独立插件子进程（`isolated`）中，并支持脱离宿主直接执行纯离线单元测试。

## 安装

```bash
# 仅核心协议与消息模型（仅依赖 msgspec）
pip install gscore-sdk

# 按需安装可选扩展
pip install "gscore-sdk[db,image,web]"
```

## 快速示例

```python
from gscore_sdk import Context, Event, Plugin

plugin = Plugin("demo_plugin", prefix=["/"])


@plugin.on_command("hello", to_ai="向用户打招呼")
async def handle_hello(ctx: Context, ev: Event) -> None:
    await ctx.send(f"你好，{ev.text or '旅行者'}！")


@plugin.on_command("kick_demo")
async def handle_kick(ctx: Context, ev: Event) -> None:
    if ev.at:
        await ctx.kick(ev.at, wait_result=True)  # unsend / ban / kick 均支持 wait_result


@plugin.ai_tool(covers=["双数相加"])
async def demo_add(a: int, b: int) -> str:
    """计算两个整数之和。"""
    return str(a + b)
```

## 离线单元测试（无需启动 GsCore）

```python
import asyncio
from gscore_sdk import MockContext, make_mock_event


async def test_hello() -> None:
    ev = make_mock_event("GsCore", command="hello", user_id="100000001")
    ctx = MockContext(ev)
    await handle_hello(ctx, ev)
    assert ctx.sent_messages == ["你好，GsCore！"]


asyncio.run(test_hello())
```

## 许可证

GPL-3.0-or-later
