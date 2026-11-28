"""
Buildin Tools 模块 —— 框架内置 AI 工具集中入口

本模块**只负责导入并 re-export 工具函数**，让其在框架启动时被 ``@ai_tools(...)``
装饰器执行、登记到全局 ``_TOOL_REGISTRY``。真正的工具实现散落在各子文件
（``file_manager.py`` / ``command_executor.py`` / ``scheduler.py`` 等）。

## 一、工具分类（category）与"框架保底池"的关系

工具是否属于"框架通道核"由 ``MAIN_AGENT_CORE_TOOLS`` 名单决定（群/私同一份）：

- ``get_main_agent_tools()``     → 加载通道核（发现 / 回想 / 委派 / 发送 /
                                   一次性与周期提醒入口）。列出/改/删/暂停、
                                   web_search、self 信息、命令执行不进核，由状态信号、
                                   本句检索或 ``find_tools`` 补上。
- ``search_tools(query=...)``    → 在未暴露工具里做向量检索（含未进核的 self/buildin）；
                                   ``meta`` / ``plugin_dev`` 永不被检索。
- ``tool_health``                → 按"用户名下持久实体"把能力族精确补进工具列表。
- ``create_subagent`` 默认子代理 → 默认装配 ``default`` 分类 + ``buildin`` 部分。

要让一个新工具进入通道核，把它的名字加进 ``MAIN_AGENT_CORE_TOOLS``（并想清楚 schema 税）。
要让新工具仅在向量检索命中时出现，不要进该名单即可。

## 二、按 category 列出所有内置工具

下表是当前 ``buildin_tools/*.py`` + ``state_store/*.py`` + ``planning/kanban_tools.py``
注册到全局注册表的完整工具清单，**真实分类来源是装饰器声明**——若实现里改了
分类而本文档没同步，请以 ``register.py`` 的 ``_TOOL_REGISTRY`` 为准。

### 2.1 ``category="self"`` —— 仅主人格保底（不会装配进能力代理）
这些是"只能由主人格直接调用"的工具：副作用强、面向用户。通道核收发送类 self
以及一次性/周期提醒入口；列出/改/删/暂停仍注册为 self，由状态信号或 find_tools 带出。

| 工具 | 来源 | 说明 |
|---|---|---|
| ``send_message_by_ai`` | ``message_sender.py`` | 主动以当前人格口吻发消息给主人（**仅主人格可用，能力代理禁用**） |
| ``schedule_task`` | ``scheduler.py`` | 定时任务统一入口（once/interval/recurring，通道核入口） |

> ``create_subagent`` / ``evaluate_agent_mesh_capability`` 为 ``common``。
> 好感度由框架每轮结算，没有增量工具；绝对值覆盖仅主人 ``set_user_favorability``。

### 2.2 ``category="buildin"`` —— 主人格 + 能力代理都保底
"任何任务都可能需要"的基础能力。能力代理经 ``task_basics`` 能力族拿到大部分。

- ``run_code``（``run_code.py``）：沙箱 Python。只 ``await`` 本轮已暴露且
  ``code_callable`` 的查询/读取工具；发消息和写入在代码外直调
- ``search_cognition``（``rag_search.py``）：回想（记忆 / 偏好 / 知识 / 落盘 / 产物 / 近窗 / 记录 / 图片 / 表情）
- ``read_handle``（``planning/tool_output_tools.py``）：统一读句柄（已删除 ``read_persisted_output``）
- ``web_search_tool``（``web_search.py``）：按设置选择提供方进行 Web 搜索
- ``web_fetch_tool``（``web_fetch.py``）：抓取网页并转 Markdown
- ``get_self_info``（``self_info.py``）：取完整自我认知（身份 / 能力 / 主人）
- ``get_self_persona_info``（``self_info.py``）：查 Persona 资源（立绘/头像/音频/配置/角色卡）
- ``read_image``（``image_reader.py``）：按图片ID取回群聊图片并转述（永冻通道核，常驻可见）
- ``read_video``（``video_reader.py``）：按视频ID取回。通道核默认在有视频且模型声明
  video 时露出；未声明时 ``find_tools`` 仍能召回
- ``state_get`` / ``state_set``（``state_store/tools.py``）：高频持久键值
  （``state_list`` / ``state_delete`` / ``state_append`` 在 common，按能力族召回）

### 2.2.1 ``category="planning"`` —— 状态驱动 + 向量检索按需（**非保底**）
长任务编排 / 产物 / 结构化集合工具。**刻意不进保底池**——这 15 个重型 schema 每轮常驻会
显著抬高 Token 并稀释工具选择精度。改由 ``tool_health`` 按"用户名下的持久实体"
精确召回 + ``search_tools()`` 向量检索按需加载（命中后按 ``capability_domain`` 整族展开）：

- ``register_kanban_task`` / ``respawn_subtask`` / ``fail_task_tree``
  （``planning/kanban_tools.py``，``capability_domain="长期任务编排"``）：
  存在活跃(running/waiting_approval) Kanban 任务时随状态带出；审批只认私聊确认码
  或审批中心，``check_approval`` 只在本会话挂着审批时可见
- ``artifact_put`` / ``artifact_get`` / ``artifact_list`` / ``artifact_get_recent``
  （``planning/kanban_tools.py``，``capability_domain="产物"``）：同上随活跃任务带出
  （兜底 A-1「追问产物原文必须能调 ``artifact_get_recent``」）
- ``record_put`` / ``record_get`` / ``record_list`` / ``record_append`` /
  ``record_update`` / ``record_delete`` / ``record_summary``
  （``state_store/record_tools.py``，``capability_domain="结构化记录"``）：
  当前作用域已有 ``record:*`` 集合时随状态带出

### 2.3 ``category="common"`` —— 向量检索按需加载（非保底）
用户明确表达需求时才会被 ``search_tools()`` 命中并加载。

- ``create_subagent``（``subagent.py``，``capability_domain="长期任务编排"``）：
  派子 Agent 跑即时多步任务（不进 Kanban 任务树）
- ``evaluate_agent_mesh_capability``（``planning/kanban_tools.py``，
  ``capability_domain="长期任务编排"``）：Kanban 任务树前置评估
- ``search_image``（``rag_search.py``）：图片资源向量检索（主人格隐藏，走 ``search_cognition``）
- ``get_user_avatar``（``avatar_tools.py``）：按用户ID取头像，注册 RM 后返回
  ``img_xxx``（再交给 ``read_image`` 看 / ``send_message_by_ai`` 发）
- ``update_self_note``（``self_info.py``）：写 self_note
  （``capability_domain="自我认知"``）
- ``set_user_favorability``（``favorability_manager.py``）：绝对值设置好感度
- ``remember_user_alias``（``identity_tools.py``，``capability_domain="用户档案"``）：
  记群成员称呼（受保护称谓仅 PM=0 可注册）
- ``state_delete`` / ``state_append``（``state_store/tools.py``，
  ``capability_domain="持久状态"``）：低频持久键值删除 / 追加
- ``install_skill``（``skill_installer.py``，``capability_domain="技能管理"``）：
  从 git 仓库 / zip 直链 / SKILL.md 直链安装技能到 SKILLS_PATH 并热重载
  （``check_pm`` 限主人 + ``visible_when`` 对非主人隐藏）
- ``collect_meme`` / ``search_meme``（``meme_tools.py``，``capability_domain="表情"``）：
  收藏当前消息图片 / 检索表情库（``search_meme`` 对主人格隐藏）
- ``list_scheduled_tasks`` / ``query_scheduled_task`` / ``modify_scheduled_task``
  （``scheduler.py``）：定时任务管理（只读 / 改）按需
- ``cancel_scheduled_task`` / ``pause_scheduled_task`` / ``resume_scheduled_task``
  （``scheduler.py``）：定时任务停 / 起按需

### 2.4 ``category="media"`` —— 资料出图（主人格不保底，归 ``render_agent``）
| 工具 | 来源 | 说明 |
|---|---|---|
| ``render_html_to_image`` | ``html_render_tools.py`` | 自写 HTML 出图（多数据点主路径） |
| ``render_card`` | ``html_render_tools.py`` | 结构化 JSON 固定布局 → 图片 |
| ``render_markdown_to_image`` | ``html_render_tools.py`` | Markdown → 图片 |
| ``find_images`` | ``image_finder.py`` | 按搜索词找配图，下载校验后返回 ``img_`` 句柄 |

> 以上同属 ``capability_domain="资料出图"``，由能力代理 ``render_agent`` 白名单持有；
> 主人格经 exclusive 剥离后**不应**直调，应
> ``create_subagent(agent_profile="render_agent", task=事实包)``。

### 2.5 ``category="default"`` —— 沙盒 / 子 Agent 专用
``@ai_tools()`` 不传 category 即落入 ``"default"``。这些工具不在保底池，
但会被 ``create_subagent`` 装配 + 由能力代理（``code_agent`` 等）通过显式
白名单引用。

- ``read_file_content`` / ``write_file_content`` / ``diff_file_content`` /
  ``list_directory`` / ``execute_file``（``file_manager.py``）：
  Artifact Workspace 沙盒文件操作。``execute_file`` 仅主人可执行
  （``check_high_risk_operator``，无 Event 也拒绝）
- ``execute_shell_command``（``command_executor.py``）：沙盒 shell，
  同样只认主人名单，不认任务行上的 ``user_pm``
- ``_get_current_date``（``get_time.py``）：当前日期时间（注册名带下划线前缀）
- ``move_file`` / ``copy_file`` / ``pack_to_zip``（``file_operations.py``）：
  artifacts 路径内文件移动（不可覆盖）/ 复制 / 打包 zip

> 注：``dynamic_tool_discovery.py`` 里的 ``discover_tools`` / ``list_available_tools``
> 当前注释掉了 ``@ai_tools``，未在注册表中——通过 Python import 暴露给框架内部使用。

### 2.6 ``category="plugin_dev"`` —— 插件开发代理专用（**强权限 · 不进任何保底池**）
``plugin_developer.py`` 里让 AI「自助编写并热加载一个 GsCore 插件」的工具集。它们被
``rag.tools.NON_SEARCHABLE_TOOL_CATEGORIES`` 登记为「永不可检索」——既不进主人格保底
池(self/buildin)、也**永不**被任何 Agent 的向量检索召回；**只**由
``capability_agents`` 的 ``plugin_developer_agent`` 画像在 ``tool_names`` 里显式装配
（``runner._resolve_tools`` 按名取，无视 category）。每个工具都 ``check_func=check_pm``——
**仅主人 (PM=0)** 可触发；插件代码全程在工作区读写（用 file_manager 工具），仅
``copy_to_plugin_dir`` 经主人审批后才落 ``plugins/``。

- ``scaffold_plugin``：在工作区生成嵌套加载骨架（含可加载的业务示例）
- ``validate_plugin``：对工作区里插件所有 ``.py`` 做 ``py_compile`` 语法自检
- ``copy_to_plugin_dir``：非阻塞发起安装审批，主人同意后把工作区插件装进 ``plugins/``
- ``load_plugin_into_core``：复用 ``reload_plugin_async`` 把（全新 / 改动后的）插件热加载进框架
- ``test_plugin_command``：**功能自测**——实跑插件某条命令（MockBot 拦截下发、只回收产出），
  回复主人前确认命令真能跑出预期结果
- ``search_skill_docs``：**查文档首选**——对启动时挂载进知识库的 .agents/skills 全部开发文档做混合检索
  （dense+BM25）；可选 ``skill=`` 限定到某一份（如 ``gscore-plugin-development``）
- ``read_plugin_dev_guide``：确定性阅读 ``gscore-plugin-development`` SKILL（目录 / 整章，亦作 RAG 关闭时的兜底）

## 三、能力代理的"任务基础族"

``agent_node/tool_packs.py`` 的 ``task_basics`` 能力族（原 ``runner._ALWAYS_TOOLS``）
是内置能力节点默认挂载的工具族（节点 ``tool_packs`` 声明，webconsole 可见可卸）：

``artifact_put`` / ``artifact_get`` / ``artifact_list`` + ``state_*`` +
``record_*`` + ``search_cognition`` + ``web_search_tool`` / ``web_fetch_tool``。

注意：``send_message_by_ai`` 不在此列——能力代理只对主人格交付结果，由
交互完成后回灌主 session 由主人格收尾；能力代理不持有对用户直发通道。
"""

# 工具装饰器
from gsuid_core.ai_core.register import ai_tools

# 通用持久状态存储工具 - 跨会话的结构化键值存储
from gsuid_core.ai_core.state_store import (
    state_get,
    state_set,
    record_get,
    record_put,
    state_list,
    record_list,
    state_append,
    state_delete,
    record_append,
    record_delete,
    record_update,
    record_summary,
)

# 命令执行器（主人专属 buildin）- 分析/审批/受管执行的系统命令通道
# 靠 visible_when 对非主人隐藏；3 个审批类工具平时隐藏,仅 run_command 常驻主人可见。
from gsuid_core.ai_core.command_exec.tools import (
    run_command,
    check_command_available,
)

# Kanban 任务编排工具 - 多代理协作任务树
from gsuid_core.ai_core.planning.kanban_tools import (
    artifact_get,
    artifact_put,
    artifact_list,
    fail_task_tree,
    respawn_subtask,
    artifact_get_recent,
    register_kanban_task,
    evaluate_agent_mesh_capability,
)

# AI日期工具 - 获取当前日期时间
from gsuid_core.ai_core.buildin_tools.get_time import (
    get_current_date,
    _get_current_date,
)

# 沙箱 Python：模型写的代码在 Monty worker 子进程里跑
from gsuid_core.ai_core.buildin_tools.run_code import run_code

# Subagent工具 - 创建子Agent完成特定任务
from gsuid_core.ai_core.buildin_tools.subagent import create_subagent

# 元执行器 - 按名调用 find_tools 发现的非核心工具，不改会话 tools[]
from gsuid_core.ai_core.buildin_tools.call_tool import call_tool

# 声明式图表原语（方案八）：chart_spec → 内联 SVG，供 render_agent 出真图表
from gsuid_core.ai_core.buildin_tools.chart_svg import render_chart_spec

# 定时任务工具 - 管理定时/循环任务（增删改查启停）
from gsuid_core.ai_core.buildin_tools.scheduler import (
    schedule_task,
    list_scheduled_tasks,
    pause_scheduled_task,
    query_scheduled_task,
    cancel_scheduled_task,
    modify_scheduled_task,
    resume_scheduled_task,
)

# 自我信息工具 - 获取自身Persona信息与完整自我认知
from gsuid_core.ai_core.buildin_tools.self_info import (
    get_self_info,
    get_self_persona_info,
)

# 网页抓取工具 - 抓取网页内容并转换为Markdown
from gsuid_core.ai_core.buildin_tools.web_fetch import web_fetch_tool

# 表情包工具 - 收藏/搜索表情包
from gsuid_core.ai_core.buildin_tools.meme_tools import (
    search_meme,
    collect_meme,
)

# RAG检索工具 - 知识库查询，支持类别/插件筛选
from gsuid_core.ai_core.buildin_tools.rag_search import (
    search_image,
    search_cognition,
)

# Web 搜索工具
from gsuid_core.ai_core.buildin_tools.web_search import web_search_tool

# 中文技能读写与脚本执行工具（load_skill 进通道核，其余按需经 call_tool 调用）
from gsuid_core.ai_core.buildin_tools.skill_tools import (
    load_skill,
    list_skills,
    run_skill_script,
    read_skill_resource,
)

# 用户头像工具 - 按用户ID取头像并注册到RM，返回图片ID
from gsuid_core.ai_core.buildin_tools.avatar_tools import get_user_avatar
from gsuid_core.ai_core.buildin_tools.chat_history import read_chat_history

# 文件管理工具 - 读写执行文件和diff对比
from gsuid_core.ai_core.buildin_tools.file_manager import (
    execute_file,
    list_directory,
    diff_file_content,
    read_file_content,
    write_file_content,
)

# HTML渲染与图片检索工具 - 将HTML/Markdown/结构化卡片渲染为图片 / 搜索网络配图
# （外链/icon/资源图在 render_html_to_image 内自动嵌 data URI，无独立嵌图工具）
from gsuid_core.ai_core.buildin_tools.image_finder import (
    find_images,
    search_web_images,
)

# 图片读取工具 - 按图片ID取回群聊图片并转述为文字（保底）
from gsuid_core.ai_core.buildin_tools.image_reader import read_image

# 生活手账工具 - 按隐私边界读自我探索、昨日回顾与本群/本人行动流水
from gsuid_core.ai_core.buildin_tools.life_journal import read_life_journal

# 视频读取工具 - 通道核；有视频且模型声明 video 才露
from gsuid_core.ai_core.buildin_tools.video_reader import read_video

# 控制面工具 - 查在途委派 / 对框架校验申辩（非用户可见通道）
from gsuid_core.ai_core.buildin_tools.control_tools import (
    check_delegation,
    dispute_directive,
)

# 统一审批交互工具。裁决走私聊确认码或审批中心。
from gsuid_core.ai_core.buildin_tools.approval_tools import (
    ask_user,
    ask_user_form,
    check_approval,
    request_user_approval,
    list_pending_approvals,
    request_master_approval,
)

# A-4：群成员称呼 / 身份确定性记忆与人物档案
from gsuid_core.ai_core.buildin_tools.identity_tools import (
    remember_user_alias,
)
from gsuid_core.ai_core.buildin_tools.memory_dossier import (
    lookup_person_memory,
)

# 消息发送工具 - 主动发送消息
from gsuid_core.ai_core.buildin_tools.message_sender import (
    send_message_by_ai,
)
from gsuid_core.ai_core.buildin_tools.cognition_write import attach_article

# 文件操作工具 - artifacts 路径内的文件移动/复制/打包 zip
from gsuid_core.ai_core.buildin_tools.file_operations import (
    copy_file,
    move_file,
    pack_to_zip,
)
from gsuid_core.ai_core.buildin_tools.memory_timeline import (
    read_session,
    search_turns,
    recall_session,
)

# 技能安装工具 - 从 git/zip/SKILL.md 直链安装技能到 SKILLS_PATH 并热重载（限主人）
from gsuid_core.ai_core.buildin_tools.skill_installer import install_skill

# 命令执行工具
from gsuid_core.ai_core.buildin_tools.command_executor import execute_shell_command

# 插件开发工具 - 让「插件开发代理」在工作区脚手架/自检，审批后热加载一个 GsCore 插件
# （category="plugin_dev"，仅 plugin_developer_agent 画像显式装配；全部 check_pm 限主人）
from gsuid_core.ai_core.buildin_tools.plugin_developer import (
    scaffold_plugin,
    validate_plugin,
    search_skill_docs,
    copy_to_plugin_dir,
    test_plugin_command,
    load_plugin_into_core,
    pull_installed_plugin,
    read_plugin_dev_guide,
)
from gsuid_core.ai_core.buildin_tools.html_render_tools import (
    render_card,
    render_html_to_image,
    render_markdown_to_image,
)

# 好感度管理工具 - 管理用户好感度
from gsuid_core.ai_core.buildin_tools.favorability_manager import (
    set_user_favorability,
)

# 动态工具发现 - 允许AI搜索和发现可能需要的新工具
# find_tools 为已注册的 meta 工具（渐进式工具暴露），按需由 gs_agent 注入主 Agent。
from gsuid_core.ai_core.buildin_tools.dynamic_tool_discovery import (
    find_tools,
    discover_tools,
    list_available_tools,
)

__all__ = [
    # 工具装饰器
    "ai_tools",
    # 认知检索（主人格唯一「回想」动词）+ RAG 图片检索
    "search_cognition",
    "search_image",
    "recall_session",
    "search_turns",
    "read_session",
    "read_chat_history",
    "attach_article",
    # 图片读取工具（按ID取图转述，保底）
    "read_image",
    # 视频读取工具（按ID惰性取回，保底）
    "read_video",
    # 用户头像工具（按ID取头像，返回RM图片ID）
    "get_user_avatar",
    # Web搜索工具
    "web_search_tool",
    "run_code",
    # 网页抓取工具
    "web_fetch_tool",
    # 消息发送工具
    "send_message_by_ai",
    # 命令执行工具
    "execute_shell_command",
    # 命令执行器（主人专属 buildin）
    "run_command",
    "check_command_available",
    # 统一审批交互（审批中心 LLM 侧）
    "check_approval",
    "list_pending_approvals",
    "ask_user",
    "ask_user_form",
    "request_user_approval",
    "request_master_approval",
    # 好感度管理工具（仅主人绝对值覆盖；增量由框架结算）
    "set_user_favorability",
    # 群成员称呼 / 身份与人物档案
    "remember_user_alias",
    "lookup_person_memory",
    # 表情包工具
    "collect_meme",
    "search_meme",
    # AI日期工具
    "get_current_date",
    "_get_current_date",
    # Subagent工具
    "create_subagent",
    # 控制面工具
    "check_delegation",
    "dispute_directive",
    # 自我信息工具
    "get_self_persona_info",
    "get_self_info",
    # 文件管理工具
    "read_file_content",
    "write_file_content",
    "execute_file",
    "diff_file_content",
    "list_directory",
    # 文件操作工具（artifacts 路径内移动/复制/打包 zip）
    "move_file",
    "copy_file",
    "pack_to_zip",
    # 定时任务工具
    "schedule_task",
    "list_scheduled_tasks",
    "query_scheduled_task",
    "modify_scheduled_task",
    "cancel_scheduled_task",
    "pause_scheduled_task",
    "resume_scheduled_task",
    # 技能工具与安装工具
    "load_skill",
    "list_skills",
    "read_skill_resource",
    "run_skill_script",
    "install_skill",
    # 动态工具发现与零缓存击穿执行器
    "find_tools",
    "call_tool",
    "read_life_journal",
    "discover_tools",
    "list_available_tools",
    # 插件开发工具（plugin_developer_agent 专用）
    "scaffold_plugin",
    "validate_plugin",
    "pull_installed_plugin",
    "load_plugin_into_core",
    "test_plugin_command",
    "read_plugin_dev_guide",
    "search_skill_docs",
    "copy_to_plugin_dir",
    # 通用持久状态存储工具
    "state_get",
    "state_set",
    "state_delete",
    "state_list",
    "state_append",
    # 通用结构化集合工具（具名集合 + 记录原语）
    "record_put",
    "record_get",
    "record_list",
    "record_append",
    "record_update",
    "record_delete",
    "record_summary",
    # HTML渲染与图片检索工具
    "find_images",
    "search_web_images",
    "render_card",
    "render_chart_spec",
    "render_html_to_image",
    "render_markdown_to_image",
    # Kanban 任务编排工具
    "evaluate_agent_mesh_capability",
    "register_kanban_task",
    "respawn_subtask",
    "fail_task_tree",
    "artifact_put",
    "artifact_get",
    "artifact_list",
    "artifact_get_recent",
]
