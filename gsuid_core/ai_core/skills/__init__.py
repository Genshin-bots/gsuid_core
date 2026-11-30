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
    skills,
    plugin_skill_dirs,
    skill_source_plugin,
)
from gsuid_core.ai_core.skills.operations import (
    install_skill,
    is_plugin_skill,
    get_skill_source,
    get_skill_markdown_path,
    register_plugin_skill_directory,
)

__all__ = [
    "Skill",
    "SkillResource",
    "SkillScript",
    "SKILLS_PATH",
    "skills",
    "plugin_skill_dirs",
    "skill_source_plugin",
    "format_skills_index",
    "load_skills_from_directories",
    "install_skill",
    "get_skill_markdown_path",
    "register_plugin_skill_directory",
    "is_plugin_skill",
    "get_skill_source",
]
