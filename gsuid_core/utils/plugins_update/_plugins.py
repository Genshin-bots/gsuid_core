import os
import ast
import time
import uuid
import shutil
import asyncio
import subprocess
from typing import Dict, List, Union, Optional
from pathlib import Path
from weakref import WeakKeyDictionary
from dataclasses import dataclass

import aiohttp

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.server import _DefHook, core_start_def, core_shutdown_def
from gsuid_core.supervisor import mark_pending_dep_sync
from gsuid_core.utils.zip_safe import (
    MAX_UPLOAD_BYTES,
    AsyncChunkReader,
    UnsafeArchiveError,
    remove_tree,
    single_root,
    stream_to_file,
    extract_zip_safe,
)
from gsuid_core.plugin_registry import (
    SSH_PREFIX,
    GITHUB_HOST,
    CORE_PLUGIN_NAME,
    SSH_GITHUB_TEMPLATE,
    plugin_registry,
    close_probe_client,
    classify_git_source,
    detect_plugin_layout,
    is_valid_plugin_entry,
    is_loadable_plugin_dir,
    resolve_plugin_on_disk,
    resolve_plugin_path_sync,
    resolve_target_mirror_mode,
    validate_mirror_prefix_async,
    validate_installable_plugin_name,
)
from gsuid_core.utils.plugins_config.gs_config import core_plugins_config

from .api import CORE_PATH, PLUGINS_PATH, plugins_lib
from .utils import check_start_tool
from .git_async import (
    run_git,
    git_pull,
    git_clone,
    git_fetch,
    git_clean_xdf,
    git_reset_hard,
    git_diff_commits,
    git_is_valid_repo,
    git_set_local_config,
    git_get_current_branch,
    git_unset_local_config,
)
from .reload_plugin import reload_plugin_async

plugins_list: Dict[str, Dict[str, str]] = {}

AUTO_RELOAD_FAIL_PREFIX = "❌ [自动重载失败]"


def extract_update_failure(result: str | list[str]) -> str | None:
    """从 update_plugins / update_from_git_async 返回值中提取失败信息，成功返回 None。"""
    if isinstance(result, str):
        text = result.strip()
        if not text:
            return "插件更新失败"
        if text.startswith("✅"):
            return None
        return text
    if not result:
        return "插件更新失败"
    first = result[0].lstrip()
    if first.startswith("❌") or first.startswith("更新失败"):
        return "\n".join(result)
    last = result[-1].lstrip()
    if last.startswith(AUTO_RELOAD_FAIL_PREFIX):
        return result[-1]
    return None


def _is_mirror_not_synced_error(message: str) -> bool:
    """
    判断 git 错误是否表示镜像源（cnb/gitcode）尚未同步该插件。

    典型现象：
    - 镜像源仓库不存在：404 / "repository not found"
    - 镜像源对未登录用户返回 401，触发 git 凭证提示，被 GIT_TERMINAL_PROMPT=0
      抑制后报 "terminal prompts disabled" / "could not read username"
    - 镜像源鉴权失败：403 / "authentication failed" / "permission denied"

    此类错误代表「镜像源就是没这个仓库」，应当 fallback 到 GitHub 源。
    网络抖动 / 超时 / DNS 等临时错误不在此列，避免无意义回退。
    """
    msg_lower = message.lower()
    not_synced_keywords = (
        "repository not found",
        "not found",
        " 404",
        "(404)",
        " 401",
        "(401)",
        " 403",
        "(403)",
        "authentication failed",
        "permission denied",
        "access denied",
        "forbidden",
        "credential",
        "username",
        "could not read",
        "terminal prompts disabled",
    )
    return any(kw in msg_lower for kw in not_synced_keywords)


def _parse_git_error(message: str, plugin_name: str, operation: str = "pull") -> List[str]:
    """
    解析 git 错误信息，返回用户友好的提示和解决方案。

    Args:
        message: git 命令返回的原始错误信息
        plugin_name: 插件名称
        operation: 操作类型，"pull" 或 "fetch"

    Returns:
        包含错误描述和解决方案的字符串列表
    """
    msg_lower = message.lower()
    prefix = f"更新插件 {plugin_name} 失败"

    # 合并冲突
    if any(kw in msg_lower for kw in ["conflict", "merge", "automatic merge failed", "cannot be resolved"]):
        return [
            f"❌ {prefix}",
            "📋 原因：本地代码与远程代码存在合并冲突",
            "💡 解决：使用「强制更新」或「强行强制更新」覆盖本地修改",
        ]

    # 本地有未提交的修改
    if any(
        kw in msg_lower
        for kw in [
            "your local changes to the following files would be overwritten",
            "please commit your changes or stash them",
            "entry '.*' not uptodate",
            "dirty",
        ]
    ):
        return [
            f"❌ {prefix}",
            "📋 原因：本地存在未提交的修改，无法自动合并",
            "💡 解决：使用「强制更新」丢弃本地修改，或手动 stash 后重试",
        ]

    # 分支分叉
    if any(kw in msg_lower for kw in ["diverged", "need to specify how to reconcile", "refusing to merge unrelated"]):
        return [
            f"❌ {prefix}",
            "📋 原因：本地与远程分支历史分叉，无法自动合并",
            "💡 解决：使用「强制更新」重置到远程版本",
        ]

    # 网络错误
    if any(
        kw in msg_lower
        for kw in [
            "could not resolve host",
            "connection refused",
            "network is unreachable",
            "connection timed out",
            "failed to connect",
            "couldn't connect to server",
        ]
    ):
        return [
            f"❌ {prefix}",
            "📋 原因：网络连接失败，无法访问远程仓库",
            "💡 解决：检查网络连接，或配置 Git 镜像源加速访问",
        ]

    # SSL / 证书错误
    if any(kw in msg_lower for kw in ["ssl", "certificate", "cert"]):
        return [
            f"❌ {prefix}",
            "📋 原因：SSL 证书验证失败",
            "💡 解决：检查系统时间是否正确，或尝试更新 CA 证书",
        ]

    # 远程仓库不存在 / URL 错误
    if any(
        kw in msg_lower
        for kw in [
            "repository not found",
            "does not appear to be a git repository",
            "not found",
            "404",
        ]
    ):
        return [
            f"❌ {prefix}",
            "📋 原因：远程仓库地址无效或仓库已被删除",
            "💡 解决：检查插件仓库地址是否正确，可能需要重新安装插件",
        ]

    # 认证 / 权限错误
    if any(
        kw in msg_lower
        for kw in [
            "permission denied",
            "authentication failed",
            "403",
            "401",
            "credential",
            "fatal: could not read",
            "username",
        ]
    ):
        return [
            f"❌ {prefix}",
            "📋 原因：仓库认证失败，可能是私有仓库需要登录凭证",
            "💡 解决：检查 Git 凭证配置，或确认仓库访问权限",
        ]

    # 超时
    if "timeout" in msg_lower:
        return [
            f"⏭️ 跳过更新插件 {plugin_name}",
            "⚠️ git 操作超时，可能需要 git 凭证或网络不稳定",
        ]

    # 磁盘空间不足
    if any(kw in msg_lower for kw in ["no space left", "disk full", "not enough space"]):
        return [
            f"❌ {prefix}",
            "📋 原因：磁盘空间不足",
            "💡 解决：清理磁盘空间后重试",
        ]

    # 通用兜底
    return [
        f"❌ {prefix}",
        f"📋 原因：{message[:100]}",
        "💡 解决：尝试「强制更新」，若仍失败请检查控制台日志",
    ]


is_install_dep = core_plugins_config.get_config("AutoInstallDep").data
is_reload: bool = core_plugins_config.get_config("AutoReloadPlugins").data


async def check_plugin_exist(name: str):
    name = name.lower()

    if name in ["core_command", "gs_test"]:
        return "❌ 内置插件不可删除！"

    direct = await resolve_plugin_on_disk(name)
    if direct is not None:
        return direct.path

    entries = await plugin_registry.list_plugins(scope="plugin", include_disabled=True, fresh=True)
    for item in entries:
        if item.name.lower().strip("_") == name:
            return item.path
    for item in entries:
        if name in item.name.lower():
            return item.path
    return None


def _remove_plugin_path(path: Path) -> tuple[bool, str]:
    """同步删除插件目录 / 文件，返回 (是否为目录, 错误信息)。

    rmtree + chmod 重试都是阻塞调用，调用方必须放进 asyncio.to_thread（见 §4.2）。
    """
    name = path.name
    was_dir = path.is_dir()
    if not was_dir:
        path.unlink()
        return False, ""
    locked_msg = f"⚠️ 插件目录 {name} 部分文件被锁定,请手动删除或重启后重试!"

    # Windows下处理被锁定的文件
    def onerror(func, path, exc):
        """处理删除文件时的权限错误"""
        import stat

        # 检查文件是否只读
        if not os.access(path, os.W_OK):
            # 尝试移除只读属性
            try:
                os.chmod(path, stat.S_IWUSR)
                func(path)
            except Exception:
                pass  # 忽略二次错误
        else:
            raise exc

    try:
        shutil.rmtree(path)
    except PermissionError:
        try:
            shutil.rmtree(path, onerror=onerror)
            if path.exists():
                _try_manual_delete(path)
        except Exception:
            return True, locked_msg
    if path.exists():
        return True, locked_msg
    return True, ""


async def uninstall_plugin(path: Path):
    name = path.name
    if not await asyncio.to_thread(path.exists):
        return f"❌ 插件 {name} 不存在!"

    from gsuid_core.server import read_meta_plugin_info
    from gsuid_core.meta_plugins import unregister_meta_plugin

    # meta 信息必须在删除前读完
    meta_info = await asyncio.to_thread(read_meta_plugin_info, path)
    was_dir, err = await asyncio.to_thread(_remove_plugin_path, path)
    if err:
        return err

    warn = ""
    if meta_info is not None:
        unregister_meta_plugin(name)
        logger.warning(t("log.plugin.uninstall_meta_warn", plugin_name=name))
        warn = f"⚠️ 已卸载基础设施插件 {name}，依赖它的插件下次调用会失败。\n"

    try:
        from gsuid_core.help.utils import clean_plugin_help

        clean_plugin_help(name)
    except Exception as e:
        logger.warning(t("log.plugin.gscore_fail_help_cache", plugin_name=name, e=e))

    refresh_key = path.stem if not was_dir else path.name
    await plugin_registry.refresh_one(refresh_key, with_commit=False)

    kind = "目录" if was_dir else "文件"
    return f"{warn}✅ 插件{kind} {name} 删除成功!"


def _try_manual_delete(path: Path):
    """手动尝试删除目录内容"""
    import stat

    for item in path.rglob("*"):
        try:
            if item.is_file():
                os.chmod(item, stat.S_IWUSR)
                item.unlink()
            elif item.is_dir():
                os.chmod(item, stat.S_IWUSR)
                shutil.rmtree(item, ignore_errors=True)
        except Exception:
            pass
    # 最后尝试删除根目录
    try:
        os.chmod(path, stat.S_IWUSR)
        path.rmdir()
    except Exception:
        pass


@dataclass(frozen=True)
class InstallResult:
    retcode: int
    stdout: str
    stderr: str


# 传入一个path对象
def run_install(path: Optional[Path] = None) -> InstallResult:
    tools = check_start_tool()
    if tools == "python":
        logger.warning(t("log.plugin.pip_pdm_poetry_install"))
        return InstallResult(-200, "", "")

    if path is None:
        path = CORE_PATH

    # 检测path是否是一个目录
    if not path.is_dir():
        raise ValueError(f"{path} is not a directory")

    # 异步执行poetry install命令，并返回返回码
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf8"

    if tools == "uv":
        # 运行中 core.exe 被占用，重装项目本身会 os error 5，连新依赖一起装不上
        CMD = "uv sync --inexact --no-install-project"
    else:
        CMD = f"{tools} install"

    proc = subprocess.run(
        CMD,
        cwd=path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=True,
        env=env,
        encoding="utf-8",
        text=True,
    )

    output = proc.stdout  # 获取输出
    error = proc.stderr  # 获取错误信息

    logger.info(output)
    if error:
        logger.error(error)

    retcode = -1 if proc.returncode is None else proc.returncode
    if "No dependencies to install or update" in output:
        retcode = 200
    return InstallResult(retcode, output, error)


def check_retcode(retcode: int) -> str:
    if retcode == 200:
        return "无需更新依赖！"
    elif retcode == 0:
        return "新增/更新依赖成功!"
    else:
        return f"更新失败, 错误码{retcode}"


# Rust 的 io::Error 固定带 " (os error N)" 后缀，数字码不随系统语言变化；带括号避免 os error 50 误命中
_LOCKED_KEYWORDS = ("(os error 5)", "(os error 32)", "access is denied", "拒绝访问", "used by another process")


def is_locked_install_failure(result: InstallResult) -> bool:
    """Windows 上运行中的 core 占着 .pyd/.dll，uv 删不掉；这类失败能延后到重启再装。"""
    if result.retcode in (0, 200):
        return False
    text = result.stderr.lower()
    return any(keyword in text for keyword in _LOCKED_KEYWORDS)


def handle_install_result(result: InstallResult) -> str:
    """装依赖结果 → 用户文案；只有 uv 用户撞文件锁时登记到重启补装。"""
    if result.retcode in (0, 200):
        return check_retcode(result.retcode)
    if check_start_tool() == "uv" and is_locked_install_failure(result):
        mark_pending_dep_sync("locked files")
        return "⏳ 依赖被运行中的 core 占用，已登记，core 重启时自动安装"
    return check_retcode(result.retcode)


async def update_all_plugins(level: int = 0) -> List[str]:
    log_list: List[str] = []
    entries = await plugin_registry.list_plugins(scope="plugin", git_only=True, fresh=True)
    for entry in entries:
        log_list.extend(await update_from_git_async(level, entry.path))
    return log_list


def _is_plugin(plugin: Path) -> bool:
    return is_valid_plugin_entry(plugin, scope="plugin") and plugin.is_dir()


async def set_proxy_all_plugins(proxy: Optional[str] = None) -> List[str]:
    from .git_mirror import get_current_mirror_mode, set_all_plugins_mirror_detailed

    mirror_prefix = proxy if proxy is not None else core_plugins_config.get_config("GitMirror").data
    mirror_type = get_current_mirror_mode() if proxy is None else "auto"
    items = await set_all_plugins_mirror_detailed(mirror_prefix, mirror_type=mirror_type)
    return [item.message for item in items]


async def refresh_list() -> List[str]:
    refresh_list = []
    async with aiohttp.ClientSession(trust_env=True) as session:
        logger.trace(t("log.plugin.plugins_lib", plugins_lib=plugins_lib))
        async with session.get(plugins_lib) as resp:
            _plugins_list: Dict[str, Dict[str, Dict[str, str]]] = await resp.json()
            raw_plugins = _plugins_list["plugins"]
            for i in raw_plugins:
                if i.lower() not in plugins_list:
                    refresh_list.append(i)
                    logger.debug(t("log.plugin.event_info", i=i))
                plugins_list[i.lower()] = raw_plugins[i]
            plugin_registry.reclassify_with_store(raw_plugins)
    return refresh_list


async def get_plugins_list() -> Dict[str, Dict[str, str]]:
    if not plugins_list:
        await refresh_list()
    return plugins_list


async def get_local_plugins_list() -> Dict[str, Dict[str, str]]:
    """获取本地已安装的插件列表（含单下划线禁用插件，供展示与卸载）。"""
    local_plugins: Dict[str, Dict[str, str]] = {}
    entries = await plugin_registry.list_plugins(scope="plugin", include_disabled=True, fresh=True)
    for entry in entries:
        branch = entry.git.branch if entry.git is not None and entry.git.branch else "main"
        local_plugins[entry.key] = {
            "name": entry.name,
            "link": str(entry.path),
            "info": f"本地插件：{entry.name}",
            "branch": branch,
        }
    return local_plugins


async def get_plugins_url(name: str) -> Optional[Dict[str, str]]:
    """获取插件的 URL 信息，支持大小写不敏感匹配。"""
    if not plugins_list:
        await refresh_list()

    # 精确匹配（大小写敏感）
    if name in plugins_list:
        return plugins_list[name]

    # 大小写不敏感匹配
    name_lower = name.lower()
    for _n in plugins_list:
        if name_lower == _n.lower():
            return plugins_list[_n]

    # 包含匹配（大小写敏感）
    for _n in plugins_list:
        if name in _n:
            return plugins_list[_n]

    # 包含匹配（大小写不敏感）
    for _n in plugins_list:
        if name_lower in _n.lower():
            return plugins_list[_n]

    return None


async def load_installed_plugin(plugin_name: str) -> str:
    """插件目录已落地后，热加载它并返回统一结果文案。"""
    # 安装完成后直接调用 reload_plugin_async 完成首次加载并触发启动钩子。
    retcode = await reload_plugin_async(plugin_name)
    if not retcode.lstrip().startswith("✨"):
        cached = plugin_registry.get(plugin_name)
        if cached is not None and cached.load_status != "failed":
            plugin_registry.mark_load_result(plugin_name, "failed", retcode)
        return f"❌ 插件{plugin_name}已安装, 但加载失败, 可尝试[core重启]:\n{retcode}"
    return f"✅ 插件{plugin_name}安装并加载成功!"


async def install_plugins(plugins: Dict[str, str]) -> str:
    from .git_async import git_set_remote_url
    from .git_mirror import get_current_mirror_mode

    git_mirror: str = core_plugins_config.get_config("GitMirror").data.strip()
    mirror_mode = get_current_mirror_mode()
    if git_mirror and git_mirror.lower().startswith(SSH_PREFIX):
        git_mirror = SSH_PREFIX
    elif git_mirror:
        mirror_err = await validate_mirror_prefix_async(git_mirror)
        if mirror_err is not None:
            logger.warning(
                t(
                    "log.plugin.git_mirror_probe_blocked",
                    plugin_name=plugins["link"].strip(),
                    target_url=git_mirror,
                    reason=mirror_err,
                )
            )
            git_mirror = ""

    raw_link = plugins["link"].strip().rstrip("/")
    plugin_name = raw_link.split("/")[-1]
    if plugin_name.lower().endswith(".git"):
        plugin_name = plugin_name[:-4]

    from gsuid_core.utils.path_safety import PathEscapeError, safe_join, is_safe_filename

    if not is_safe_filename(plugin_name):
        return f"❌ 非法插件目录名: {plugin_name}"
    try:
        path = safe_join(PLUGINS_PATH, plugin_name)
    except PathEscapeError:
        return f"❌ 非法插件目录名: {plugin_name}"

    resolved_mode = resolve_target_mirror_mode(git_mirror, mirror_mode)
    if resolved_mode == "mirror" and not plugin_registry.has_store_catalog:
        await plugin_registry.ensure_store_catalog_loaded(timeout=4.0)

    # 始终保留原始规范上游地址，供非官方仓直连与官方镜像未同步回退
    fallback_git_path = raw_link if raw_link.lower().endswith(".git") else f"{raw_link}.git"
    classified = classify_git_source(raw_link, plugin_name=plugin_name, catalog=plugin_registry.catalog)
    is_github_upstream = classified.upstream_host.lower() == GITHUB_HOST and bool(
        classified.upstream_owner and classified.upstream_repo
    )

    used_mode = "default"
    used_prefix = ""
    if git_mirror and is_github_upstream:
        if resolved_mode == "ssh":
            git_path = SSH_GITHUB_TEMPLATE.format(
                owner=classified.upstream_owner,
                repo=classified.upstream_repo,
            )
            used_mode = "ssh"
        elif resolved_mode == "proxy":
            proxy_prefix = git_mirror.strip().rstrip("/") + "/"
            git_path = f"{proxy_prefix}{classified.upstream_url}.git"
            used_mode = "proxy"
            used_prefix = proxy_prefix
        elif resolved_mode == "mirror" and classified.source_kind == "official":
            # 扁平镜像仅作用于官方商店同源插件，Fork / 第三方 / 非 GitHub 严禁劫持
            mirror_prefix = git_mirror.strip().rstrip("/") + "/"
            git_path = f"{mirror_prefix}{classified.upstream_repo}"
            used_mode = "mirror"
            used_prefix = mirror_prefix
        else:
            git_path = fallback_git_path
    else:
        git_path = fallback_git_path

    enable_mirror_fallback = used_mode == "mirror" and git_path != fallback_git_path

    logger.info(t("log.plugin.git_path_git_path_start", git_path=git_path))
    if path.exists():
        return "❌ 该插件已经安装过了!"

    branch = plugins["branch"] if plugins["branch"] != "main" else None

    success, message = await git_clone(git_path, path, branch=branch, depth=1)
    used_fallback = False
    if not success and enable_mirror_fallback:
        if _is_mirror_not_synced_error(message):
            logger.warning(
                t(
                    "log.plugin.git_mirror_plugin_name",
                    git_mirror=git_mirror,
                    plugin_name=plugin_name,
                    p0=message[:120],
                    fallback_git_path=fallback_git_path,
                )
            )
            success, message = await git_clone(fallback_git_path, path, branch=branch, depth=1)
            used_fallback = True
            if success:
                used_mode = "default"
                used_prefix = ""
                try:
                    ok, set_msg = await git_set_remote_url(path, fallback_git_path)
                    if ok:
                        logger.info(t("log.plugin.plugin_name_remote_url_github", plugin_name=plugin_name))
                    else:
                        logger.warning(
                            t(
                                "log.plugin.plugin_name_remote_url_set",
                                plugin_name=plugin_name,
                                set_msg=set_msg,
                            )
                        )
                except Exception as e:
                    logger.warning(t("log.plugin.plugin_name_remote_url", plugin_name=plugin_name, e=e))
        else:
            logger.info(t("log.plugin.fail_error_sync_fallback", p0=message[:120]))

    if not success:
        if used_fallback:
            return f"❌ 插件{plugin_name}安装失败：镜像源 {git_mirror} 与 GitHub 源均不可用，最后错误: {message}"
        return f"❌ 插件{plugin_name}安装失败: {message}"

    # 持久化真实上游与镜像模式到 .git/config，避免后续切源丢作者或误判自建镜像为 Fork
    if classified.upstream_url:
        await git_set_local_config(path, "gscore.upstreamUrl", classified.upstream_url)
    await git_set_local_config(path, "gscore.mirrorMode", used_mode)
    if used_prefix:
        await git_set_local_config(path, "gscore.mirrorPrefix", used_prefix)
    else:
        await git_unset_local_config(path, "gscore.mirrorPrefix")
    await plugin_registry.refresh_one(plugin_name, with_commit=True)

    if used_fallback:
        logger.info(t("log.plugin.plugin_name_github", plugin_name=plugin_name))
    else:
        logger.info(t("log.plugin.plugin_name_2", plugin_name=plugin_name))
    return await load_installed_plugin(plugin_name)


async def install_plugin(plugin_name: str) -> str:
    url = await get_plugins_url(plugin_name)
    if url is None:
        return f"❌ 不存在插件 {plugin_name}, 请检查名称或使用[刷新插件列表]!"
    return await install_plugins(url)


async def install_plugin_from_url(url: str, branch: Optional[str] = None) -> str:
    """
    直接从用户提供的 git URL 安装插件（不走插件商店白名单）。

    适用于安装未收录在插件商店中的自定义插件、内部仓库或第三方仓库。
    复用 ``install_plugins`` 的 GitMirror 镜像 / fallback / reload 逻辑。

    Args:
        url: git 仓库 URL，支持 HTTP(S) / SSH(SCP) 两种格式
             （如 ``https://github.com/owner/repo.git`` 、
             ``git@github.com:owner/repo.git`` 或
             ``https://gitcode.com/owner/repo``）。
             末尾的 ``.git`` 后缀可选。
        branch: 指定克隆的分支名称，可选；不传则使用仓库默认分支。

    Returns:
        人类可读的结果字符串（成功以 ✅ 开头，失败以 ❌ 开头）。
    """
    from .git_mirror import _extract_repo_name

    # ── 1. 基础校验 ────────────────────────────────────────────
    if not url or not isinstance(url, str):
        return "❌ 请提供有效的 git 仓库 URL"

    url = url.strip()
    if not url:
        return "❌ 请提供有效的 git 仓库 URL"

    valid_prefixes = ("http://", "https://", "ssh://", "git@")
    if not url.startswith(valid_prefixes):
        return "❌ URL 协议不支持, 当前仅支持 http://、https://、ssh://、git@ 开头的 git 仓库"

    # ── 2. 从 URL 提取仓库名作为插件目录名 ─────────────────────
    plugin_name = _extract_repo_name(url)
    if not plugin_name:
        return "❌ 无法从 URL 中提取仓库名, 请检查 URL 是否合法"

    # ── 3. 规范化 URL：去掉尾部斜杠和 .git 后缀，
    #         install_plugins 会按 {link}.git 的格式重新拼装 ──
    clean_url = url.rstrip("/")
    if clean_url.endswith(".git"):
        clean_url = clean_url[:-4]

    # ── 4. 构造 install_plugins 期望的 dict 并复用其完整流程 ──
    plugins_dict: Dict[str, str] = {
        "link": clean_url,
        # 不传 branch 时 install_plugins 会用 None, 走仓库默认分支
        "branch": branch.strip() if branch and branch.strip() else "main",
    }

    logger.info(
        t(
            "log.plugin.url_name_branch",
            url=url,
            plugin_name=plugin_name,
            p0=plugins_dict["branch"],
        )
    )
    return await install_plugins(plugins_dict)


async def check_plugins(plugin_name: str) -> Optional[Path]:
    path = PLUGINS_PATH / plugin_name
    if path.exists():
        if await git_is_valid_repo(path):
            return path
        return None
    else:
        return None


async def check_can_update(repo_path: Path) -> bool:
    """检查仓库是否有可用更新"""
    success, _ = await git_fetch(repo_path)
    if not success:
        return False

    branch = await git_get_current_branch(repo_path)

    # 比较本地和远程的 commit hash
    returncode_local, local_hash, _ = await run_git(repo_path, "rev-parse", "HEAD")
    returncode_remote, remote_hash, _ = await run_git(repo_path, "rev-parse", f"origin/{branch}")

    if returncode_local != 0 or returncode_remote != 0:
        return False

    return local_hash != remote_hash


async def async_check_plugins(plugin_name: str):
    path = PLUGINS_PATH / plugin_name
    if path.exists():
        try:
            success, _ = await git_fetch(path, timeout=10)
            if not success:
                return 0

            returncode, stdout, _ = await run_git(path, "status")
            if returncode != 0:
                return 0

            if "Your branch is up to date" in stdout:
                return 4
            elif "not a git repository" in stdout:
                return 3
            else:
                return 1
        except Exception as e:
            logger.warning(t("log.plugin.name_plugin", plugin_name=plugin_name, p0=str(e)))
            return 0
    return 3


async def check_status(plugin_name: str) -> int:
    return await async_check_plugins(plugin_name)


def extract_last_url(text: str):
    if "/http" in text:
        parts = text.split("/http")
        url = "http" + parts[-1]
        return url
    elif text.startswith("https://github.com/"):
        return text
    else:
        return None


async def set_proxy(repo: Path, proxy: Optional[str] = None) -> str:
    """设置单个仓库的 git remote URL（使用 GitMirror 镜像源）"""
    from .git_mirror import set_plugin_mirror, get_current_mirror_mode

    mirror_prefix = proxy if proxy is not None else core_plugins_config.get_config("GitMirror").data
    mirror_type = get_current_mirror_mode() if proxy is None else "auto"
    _success, message = await set_plugin_mirror(repo, mirror_prefix, mirror_type=mirror_type)
    return message


async def update_from_git_async(
    level: int = 0,
    repo_like: Union[str, Path, None] = None,
    log_key: List[str] = [],
    log_limit: int = 5,
) -> List[str]:
    """
    异步更新 git 仓库（替代原来的 update_from_git + update_from_git_in_tread）。

    Args:
        level: 更新等级 0=普通, 1=强制(reset --hard), 2=强行强制(clean -xdf + reset)
        repo_like: 仓库路径/名称，None 表示更新 core 本体
        log_key: 过滤 commit message 的关键字
        log_limit: 最大返回日志条数

    Returns:
        日志列表
    """
    # 解析仓库路径
    if repo_like is None:
        repo_path = CORE_PATH
        plugin_name = "早柚核心"
    elif isinstance(repo_like, Path):
        repo_path = repo_like
        plugin_name = repo_like.name
    else:
        checked = await check_plugins(repo_like)
        plugin_name = repo_like
        if not checked:
            logger.warning(t("log.plugin.missing_update_fail"))
            return ["更新失败, 不存在该插件!"]
        repo_path = checked

    # 验证是否是有效的 git 仓库
    if not await git_is_valid_repo(repo_path):
        logger.warning(t("log.plugin.update_fail"))
        return ["更新失败, 该路径并不是一个有效的GitRepo路径, 请使用`git clone`安装插件..."]

    logger.info(t("log.plugin.plugin_name_level", plugin_name=plugin_name, level=level))

    # 先执行 git fetch
    logger.info(t("log.plugin.plugin_name_git_fetch", plugin_name=plugin_name))
    success, message = await git_fetch(repo_path)
    if not success:
        logger.warning(t("log.plugin.git_fetch_message", message=message))
        return _parse_git_error(message, plugin_name, operation="fetch")

    # 获取当前分支
    default_branch = await git_get_current_branch(repo_path)

    # 获取更新前的 commit log 用于差异比较
    commits_diff = await git_diff_commits(
        repo_path,
        "HEAD",
        f"origin/{default_branch}",
        max_count=40,
    )

    # level >= 2: 强行强制更新 - clean -xdf
    if level >= 2:
        logger.warning(t("log.plugin.plugin_name_git_clean_xdf", plugin_name=plugin_name))
        logger.warning(t("log.plugin.update_event"))
        if plugin_name == "早柚核心":
            return ["更新失败, 禁止强行强制更新核心..."]
        await asyncio.sleep(2)
        await git_clean_xdf(repo_path)

    # level >= 1: 强制更新 - reset --hard
    if level >= 1:
        logger.warning(t("log.plugin.plugin_name_git_reset_hard", plugin_name=plugin_name))
        await git_reset_hard(repo_path)

    # 执行 git pull
    success, pull_message = await git_pull(repo_path)
    if not success:
        logger.warning(t("log.plugin.pull_message", pull_message=pull_message))
        return _parse_git_error(pull_message, plugin_name, operation="pull")

    logger.info(t("log.plugin.plugin_name_pull_message", plugin_name=plugin_name, pull_message=pull_message))

    refresh_target = (
        CORE_PLUGIN_NAME
        if repo_like is None
        else await asyncio.to_thread(
            lambda p: CORE_PLUGIN_NAME if p.resolve() == CORE_PATH.resolve() else p.name,
            repo_path,
        )
    )
    await plugin_registry.refresh_one(refresh_target, with_commit=True)

    # 构建更新日志
    log_list: List[str] = []
    if commits_diff:
        log_list.append(f"✅本次插件 {plugin_name} , 更新内容如下：")
        for commit_msg in commits_diff:
            if log_key:
                for key in log_key:
                    if key in commit_msg:
                        log_list.append(commit_msg)
                        if len(log_list) >= log_limit:
                            break
            else:
                log_list.append(commit_msg)
                if len(log_list) >= log_limit:
                    break
    else:
        log_list.append(f"✅插件 {plugin_name} 本次无更新内容！")

    if repo_like is None and is_install_dep:
        if await asyncio.to_thread(check_start_tool) != "uv":
            # poetry / pdm / pip 没有延后补装链路，保持旧的运行中安装，行为不 regress
            result = await asyncio.to_thread(run_install, CORE_PATH)
            log_list.append(await asyncio.to_thread(handle_install_result, result))
        elif commits_diff or level >= 1:
            # 运行中装依赖必撞 Windows 文件锁，改为登记，重启时由 supervisor / 启动前兜底补装
            await asyncio.to_thread(mark_pending_dep_sync, "core update")
            log_list.append("⏳ 依赖已登记，core 重启时自动安装（无需手动操作）")

    # 仅在「确实有新提交」或「强制更新(reset --hard 可能改动工作区, 且为显式操作)」时才重载,
    # 避免无更新的插件被无谓重载 —— 尤其凌晨自动更新会遍历全部插件。
    if (commits_diff or level >= 1) and plugin_name != "早柚核心" and is_reload:
        reload_result = await reload_plugin_async(plugin_name)
        if reload_result.lstrip().startswith("❌"):
            logger.warning(t("log.plugin.auto_reload_fail", plugin_name=plugin_name, result=reload_result))
            detail = reload_result.lstrip().removeprefix("❌").strip()
            log_list.append(f"{AUTO_RELOAD_FAIL_PREFIX}[{plugin_name}] {detail}")
    return log_list


async def resolve_plugin_name(plugin_name: str) -> str:
    """把用户输入的插件名(可能是别名 / 大小写不对)解析为实际的插件目录名。

    先按远程插件列表的 alias 归一化, 再对照本地 PLUGINS_PATH 目录名修正大小写;
    解析不到则原样返回。`更新` / `重载插件` 等指令共用此别名逻辑。
    """
    if not plugins_list:
        await refresh_list()

    pn = plugin_name.lower()
    for _n in plugins_list:
        plugin = plugins_list[_n]
        if "alias" in plugin:
            for alias in plugin["alias"]:
                if pn == alias.lower():
                    pn = _n.lower()
                    break

    cached = plugin_registry.get(pn)
    if cached is not None:
        return cached.name
    disk = await resolve_plugin_on_disk(pn)
    if disk is not None:
        return disk.name

    return plugin_name


async def update_plugins(
    plugin_name: str,
    level: int = 0,
    log_key: List[str] = [],
    log_limit: int = 10,
) -> Union[str, List[str]]:
    if not plugin_name:
        return "请后跟有效的插件名称！\n例如：core更新插件genshinuid"

    plugin_name = await resolve_plugin_name(plugin_name)

    log_list = await update_from_git_async(
        level,
        plugin_name,
        log_key,
        log_limit,
    )
    return log_list


# 注册到 on_core_start 钩子，优先级最高(priority=0)：两阶段非阻塞建表
async def _init_plugin_commit_versions() -> None:
    """阶段 A 快速纯盘建表(<10ms)，阶段 B 后台限流并发补全 commit 与按需预热商店索引。"""
    await plugin_registry.refresh_all(with_commit=False)
    plugin_registry.schedule_commit_enrichment()
    plugin_registry.schedule_store_catalog_bootstrap()
    git_count = len(plugin_registry.list_cached(scope="plugin", git_only=True, include_core=True))
    logger.info(t("log.plugin.git_init_plugin_commit", p0=git_count))


# 注册到 on_core_start / on_core_shutdown 钩子
core_start_def.add(_DefHook(priority=0, func=_init_plugin_commit_versions))
core_shutdown_def.add(_DefHook(priority=0, func=close_probe_client))


def get_plugin_commit(plugin_name: str) -> str:
    """获取指定插件的 commit 版本（统一走元信息中心实时快照）。"""
    return plugin_registry.get_commit(plugin_name)


class PluginInstallError(ValueError):
    """从 zip 安装插件时的可预期失败，文案可直接展示给用户。"""


@dataclass(frozen=True)
class ZipInstallResult:
    """从 zip 安装插件的结构化结果。"""

    ok: bool
    msg: str
    plugin_name: str = ""
    installed_on_disk: bool = False


_NAME_ENTRY_DEPTH = 2
_SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        "node_modules",
        "tests",
        "test",
        ".venv",
        "venv",
        ".git",
        "docs",
        "examples",
    }
)
_zip_install_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def _get_zip_install_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if loop not in _zip_install_locks:
        _zip_install_locks[loop] = asyncio.Lock()
    return _zip_install_locks[loop]


def _plugins_name_from_source(source: str, rel_path: str) -> set[str]:
    """从单个入口文件 AST 中收集 ``Plugins(name=...)`` 的字符串字面量。"""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise PluginInstallError(f"插件入口文件 {rel_path} 存在语法错误，无法解析注册名") from exc
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        func_name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if func_name != "Plugins":
            continue
        keyword = next((kw for kw in node.keywords if kw.arg == "name"), None)
        arg = keyword.value if keyword is not None else (node.args[0] if node.args else None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            cleaned = arg.value.strip()
            if cleaned:
                found.add(cleaned)
    return found


def _candidate_init_files(root: Path) -> list[Path]:
    """浅层遍历候选 ``__init__.py``，原地裁剪虚拟环境与测试目录。"""
    candidates: list[Path] = []
    root_resolved = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        current = Path(dirpath)
        rel = current.relative_to(root_resolved)
        depth = 0 if rel == Path(".") else len(rel.parts)
        if depth >= _NAME_ENTRY_DEPTH:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SCAN_DIRS and not d.startswith("."))
        if "__init__.py" in filenames:
            candidates.append(current / "__init__.py")
    return candidates


def resolve_plugin_register_name(root: Path) -> str:
    """解析插件根内声明的唯一 ``Plugins(name=...)``，缺失或多值一律抛 ``PluginInstallError``。"""
    root_resolved = root.resolve()
    names: set[str] = set()
    for init_file in _candidate_init_files(root_resolved):
        try:
            source = init_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel_path = init_file.relative_to(root_resolved).as_posix()
        names.update(_plugins_name_from_source(source, rel_path))
        if len(names) > 1:
            break

    if not names:
        raise PluginInstallError("插件注册名不能为空（未在 __init__.py 中找到 Plugins(name=...) 声明）")
    if len(names) > 1:
        raise PluginInstallError(f"压缩包内注册了多个插件名（{', '.join(sorted(names))}），请每个插件单独打包")
    return names.pop()


def _rename_into_place(src: Path, dst: Path) -> None:
    """同分区原子移入 plugins/；兼容 Windows 杀软短时占用重试。"""
    for attempt in range(3):
        try:
            os.rename(src, dst)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))


async def install_plugin_from_zip(
    source: AsyncChunkReader | Path,
    *,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
) -> ZipInstallResult:
    """流式接收并校验 zip，落地到 ``plugin_registry.plugins_path`` 后刷新快照并热加载。

    全部解压与结构校验在同分区的 ``__staging-*`` 临时目录完成，失败不留残留；
    使用双下划线前缀确保即使进程异常退出也会被 ``GsServer`` 与 ``plugin_registry`` 忽略。
    """
    target_root = plugin_registry.plugins_path
    buildin_root = plugin_registry.buildin_path
    core_root = plugin_registry.core_path
    lock = _get_zip_install_lock()

    if lock.locked():
        return ZipInstallResult(ok=False, msg="❌ 正在安装其它插件，请稍后再试")

    async with lock:
        staging = target_root / f"__staging-{uuid.uuid4().hex}"
        try:
            await asyncio.to_thread(staging.mkdir, parents=True, exist_ok=True)
            if isinstance(source, Path):
                archive_path = source
            else:
                archive_path = staging / "upload.zip"
                try:
                    written = await stream_to_file(source, archive_path, max_bytes=max_upload_bytes)
                except UnsafeArchiveError as exc:
                    return ZipInstallResult(ok=False, msg=f"❌ {exc}")
                if written <= 0:
                    return ZipInstallResult(ok=False, msg="❌ 上传的文件为空")

            extracted = staging / "extracted"
            try:
                await asyncio.to_thread(extract_zip_safe, archive_path, extracted)
            except UnsafeArchiveError as exc:
                return ZipInstallResult(ok=False, msg=f"❌ {exc}")

            root = await asyncio.to_thread(single_root, extracted)
            try:
                plugin_name = await asyncio.to_thread(resolve_plugin_register_name, root)
            except PluginInstallError as exc:
                return ZipInstallResult(ok=False, msg=f"❌ {exc}")

            name_err = validate_installable_plugin_name(plugin_name)
            if name_err is not None:
                return ZipInstallResult(ok=False, msg=f"❌ {name_err}", plugin_name=plugin_name)

            if not await asyncio.to_thread(is_loadable_plugin_dir, root, plugin_name=plugin_name):
                layout = await asyncio.to_thread(detect_plugin_layout, root, plugin_name=plugin_name)
                if layout == "nested":
                    return ZipInstallResult(
                        ok=False,
                        msg=(
                            f"❌ 嵌套插件目录结构不匹配：注册名为 {plugin_name}，"
                            f"但压缩包内缺少可加载的内层目录 {plugin_name}/__init__.py"
                        ),
                        plugin_name=plugin_name,
                    )
                return ZipInstallResult(
                    ok=False,
                    msg="❌ 压缩包内没有找到可加载的 GsCore 插件（缺少 __init__.py / __full__.py / __nest__.py）",
                    plugin_name=plugin_name,
                )

            conflict = await asyncio.to_thread(
                resolve_plugin_path_sync,
                plugin_name,
                include_core=False,
                include_buildin=True,
                plugins_path=target_root,
                buildin_path=buildin_root,
                core_path=core_root,
            )
            if conflict is not None:
                _conflict_path, conflict_scope = conflict
                if conflict_scope == "buildin":
                    return ZipInstallResult(
                        ok=False,
                        msg=f"❌ {plugin_name} 是内置插件，不能覆盖",
                        plugin_name=plugin_name,
                    )
                return ZipInstallResult(ok=False, msg="❌ 该插件已经安装过了!", plugin_name=plugin_name)

            target = target_root / plugin_name
            if await asyncio.to_thread(target.exists):
                return ZipInstallResult(ok=False, msg="❌ 该插件已经安装过了!", plugin_name=plugin_name)

            try:
                await asyncio.to_thread(_rename_into_place, root, target)
            except FileExistsError:
                return ZipInstallResult(ok=False, msg="❌ 该插件已经安装过了!", plugin_name=plugin_name)

            await plugin_registry.refresh_one(plugin_name, with_commit=False)
            logger.info(t("log.plugin.zip_install_extracted", plugin_name=plugin_name))
            msg = await load_installed_plugin(plugin_name)
            return ZipInstallResult(
                ok=msg.lstrip().startswith("✅"),
                msg=msg,
                plugin_name=plugin_name,
                installed_on_disk=True,
            )
        finally:
            await asyncio.to_thread(remove_tree, staging)
