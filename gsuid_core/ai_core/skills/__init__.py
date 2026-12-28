"""Skills 模块 —— 自研轻量 SKILL.md 加载、索引与管理。

将 ``data/ai_core/skills/`` 与插件注册目录中的 Markdown skill 解析为强类型
``Skill``，配合中文工具 ``load_skill``（常驻）与 ``list_skills`` /
``read_skill_resource`` / ``run_skill_script``（按需经 ``call_tool`` 调用）。
"""

from gsuid_core.ai_core.skills.loader import (
    Skill,
    SkillScript,
    SkillResource,
    format_skills_index,
    load_skills_from_directories,
)
from gsuid_core.ai_core.skills.resource import (
    SKILLS_PATH,
    CORE_SKILL_PLUGIN,
    SKILLS_STATE_PATH,
    skills,
    disabled_skills,
    plugin_skill_dirs,
    skill_source_plugin,
    load_disabled_skills,
)
from gsuid_core.ai_core.skills.operations import (
    SkillToggleResult,
    install_skill,
    is_plugin_skill,
    get_skill_source,
    is_skill_enabled,
    set_skill_enabled,
    get_enabled_skills,
    is_skill_authorized,
    save_disabled_skills,
    readonly_skill_message,
    get_skill_markdown_path,
    register_builtin_core_skills,
    register_plugin_skill_directory,
)

__all__ = [
    "Skill",
    "SkillResource",
    "SkillScript",
    "SkillToggleResult",
    "CORE_SKILL_PLUGIN",
    "SKILLS_PATH",
    "SKILLS_STATE_PATH",
    "skills",
    "disabled_skills",
    "plugin_skill_dirs",
    "skill_source_plugin",
    "load_disabled_skills",
    "save_disabled_skills",
    "format_skills_index",
    "load_skills_from_directories",
    "install_skill",
    "get_skill_markdown_path",
    "register_plugin_skill_directory",
    "register_builtin_core_skills",
    "is_plugin_skill",
    "get_skill_source",
    "readonly_skill_message",
    "is_skill_enabled",
    "is_skill_authorized",
    "get_enabled_skills",
    "set_skill_enabled",
]
