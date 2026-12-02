import json
from pathlib import Path

from .loader import Skill, load_skills_from_directories
from ..resource import SKILLS_PATH

# 框架内置文档技能复用 ai_skill() 接口时使用的来源标识
CORE_SKILL_PLUGIN: str = "GsCore"
# 技能启停状态持久化路径（置于 skills 目录外，避免被目录扫描器误识别）
SKILLS_STATE_PATH: Path = SKILLS_PATH.parent / "skills_state.json"


def load_disabled_skills(state_path: Path | None = None) -> set[str]:
    """从状态文件读取已停用的技能名集合（缺文件或格式异常时返回空集）。"""
    target = state_path if state_path is not None else SKILLS_STATE_PATH
    if not target.is_file():
        return set()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(raw, dict) or "disabled" not in raw:
        return set()
    items = raw["disabled"]
    if not isinstance(items, list):
        return set()
    return {item.strip() for item in items if isinstance(item, str) and item.strip()}


skills: dict[str, Skill] = load_skills_from_directories([SKILLS_PATH])
# 已在控制台停用的技能名集合（对本地/插件/框架内置技能统一生效）
disabled_skills: set[str] = load_disabled_skills()

# 插件与框架经 ai_skill() 注册的 skill 目录（非 data 目录）。
# 元素为 (绝对路径, 来源名)，供 _rebuild_skills 重扫与来源判定复用。
plugin_skill_dirs: list[tuple[Path, str]] = []
# skill 名 -> 来源名（非 data 来源入表；data 目录来源不入表）。
# webconsole 据此将插件/框架内置 skill 标记为只读（不可删除或改写，可启停）。
skill_source_plugin: dict[str, str] = {}
