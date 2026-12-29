"""Worker 上报给宿主的插件能力目录（PluginCatalog）结构定义，全量强类型零 Any。"""

from __future__ import annotations

from typing import Dict, List, Literal, Optional

from msgspec import Struct

VisibleRule = Literal[
    "always",
    "admin_only",
    "master_operator",
    "capability_only",
    "has_image",
    "has_video",
    "has_url",
    "timeline_query",
    "custom_fallback_visible",
    "worker_predicate",
]

TriggerKind = Literal[
    "command",
    "prefix",
    "suffix",
    "keyword",
    "fullmatch",
    "regex",
    "file",
    "meta",
    "message",
]

AreaKind = Literal["GROUP", "DIRECT", "ALL", "SV"]
SvAreaKind = Literal["GROUP", "DIRECT", "ALL"]


class PluginMetaDescriptor(Struct, frozen=True):
    name: str
    pm: int = 6
    priority: int = 5
    enabled: bool = True
    area: AreaKind = "SV"
    black_list: List[str] = []
    white_list: List[str] = []
    bot_white_list: List[str] = []
    bot_black_list: List[str] = []
    prefix: List[str] = []
    force_prefix: List[str] = []
    disable_force_prefix: bool = False
    allow_empty_prefix: bool = True
    alias: List[str] = []


class TriggerSpec(Struct, frozen=True):
    trigger_id: str
    sv_name: str
    plugin_name: str
    type: TriggerKind
    keyword: str
    prefix: str = ""
    block: bool = False
    to_me: bool = False
    aside: Optional[bool] = None
    command_key: str = ""
    to_ai_doc: Optional[str] = None
    to_ai_covers: List[str] = []
    to_ai_aliases: List[str] = []
    to_ai_timeout: Optional[float] = 60.0
    to_ai_background: bool = False
    to_ai_background_grace: float = 5.0
    to_ai_keywords: List[str] = []


class SvSpec(Struct, frozen=True):
    name: str
    plugin_name: str
    pm: int = 6
    priority: int = 5
    enabled: bool = True
    area: SvAreaKind = "ALL"
    black_list: List[str] = []
    white_list: List[str] = []
    aside: Optional[bool] = None
    triggers: List[TriggerSpec] = []


class ToolParamSpec(Struct, frozen=True):
    name: str
    kind: Literal["positional_or_keyword", "keyword_only", "var_positional", "var_keyword"] = "positional_or_keyword"
    required: bool = True
    has_default: bool = False
    default_json: Optional[str] = None


class ToolSpec(Struct, frozen=True):
    name: str
    plugin: str
    description: str
    schema_brief: str = ""
    category: str = "default"
    capability_domain: Optional[str] = None
    covers: List[str] = []
    aliases: List[str] = []
    params: List[ToolParamSpec] = []
    json_schema_json: str = "{}"
    timeout: Optional[float] = 60.0
    approval: Optional[str] = None
    background: bool = False
    background_grace: float = 5.0
    code_callable: bool = True
    track_health: bool = True
    raw_passthrough: bool = False
    hide_from_main: bool = False
    skip_persist: bool = False
    pm: int = 6
    has_check_func: bool = False
    visible_rule: VisibleRule = "always"


class EntitySpec(Struct, frozen=True):
    id: str
    plugin: str
    title: str
    content: str
    tags: List[str] = []
    source: str = "plugin"
    entity: Optional[str] = None


class ImageEntitySpec(Struct, frozen=True):
    id: str
    plugin: str
    path: str
    tags: List[str] = []
    content: str = ""
    source: str = "plugin"


class AliasSpec(Struct, frozen=True):
    scope: str
    alias: str
    canonical: str


class AgentNodeSpec(Struct, frozen=True):
    node_id: str
    display_name: str
    prompt: str
    prompt_style: Literal["roleplay", "plain"] = "plain"
    when_to_use: str = ""
    match_keywords: List[str] = []
    tool_packs: List[str] = []
    tool_names: List[str] = []
    shared_tool_names: List[str] = []
    tool_query: str = ""
    boundary_override: str = ""
    workspace_writable: bool = False
    allow_task_backfill: bool = True
    master_only: bool = False
    wall_clock_budget: Optional[float] = None
    tool_fold_chars: Optional[int] = None
    plugin: str = ""


class PageSpec(Struct, frozen=True):
    plugin: str
    plugin_id: str
    page_id: str
    static_dir: str
    index: str
    title: Dict[str, str]
    description: Dict[str, str]
    confirm_message: Dict[str, str]
    icon: str
    locales_dir: Optional[str] = None


class RouteSpec(Struct, frozen=True):
    path: str
    methods: List[str] = []
    is_websocket: bool = False
    require_auth: bool = False
    require_admin: bool = False
    header_only: bool = False
    plugin_name: str = ""


class AdminColumnSpec(Struct, frozen=True):
    name: str
    title: str
    col_type: str
    nullable: bool = True
    default_json: Optional[str] = None


class AdminTableSpec(Struct, frozen=True):
    plugin_name: str
    table_name: str
    label: str
    pk_name: str = "id"
    db_bind_name: str = "core"
    columns: List[AdminColumnSpec] = []


class ButtonStatusRowSpec(Struct, frozen=True):
    key: str
    label: str


class ButtonConfigSpec(Struct, frozen=True):
    key: str
    title: str
    desc: str
    endpoint: str
    label: str
    level: str
    confirm: str
    status_fields: List[ButtonStatusRowSpec] = []
    show_progress: bool = False
    poll_ms: int = 1000
    state_json: str = "{}"


class ConfigFieldSpec(Struct, frozen=True):
    key: str
    field_type: str
    title: str
    desc: str
    value_json: str
    default_json: str
    secret: bool = False
    options_json: Optional[str] = None
    regex: Optional[str] = None
    max_value: Optional[float] = None
    min_value: Optional[float] = None
    upload_to: Optional[str] = None
    filename: Optional[str] = None
    suffix: Optional[str] = None
    template_json: Optional[str] = None
    button: Optional[ButtonConfigSpec] = None


class ConfigGroupSpec(Struct, frozen=True):
    config_name: str
    plugin_name: str
    config_path: str
    fields: List[ConfigFieldSpec] = []


class HelpSpec(Struct, frozen=True):
    name: str
    help_cmd: str
    icon_png_b64: Optional[str] = None


class SubHelpSpec(Struct, frozen=True):
    child_name: str
    parent_name: str
    help_data_json: str
    prefix: Optional[str] = None


class SkillMetaSpec(Struct, frozen=True):
    plugin_name: str
    skill_dir: str
    python_executable: Optional[str] = None


class MetaServiceSpec(Struct, frozen=True):
    service_name: str
    plugin_name: str
    description: str = ""


class PluginCatalog(Struct):
    plugin_name: str
    plugin_meta: Optional[PluginMetaDescriptor] = None
    svs: List[SvSpec] = []
    tools: List[ToolSpec] = []
    entities: List[EntitySpec] = []
    image_entities: List[ImageEntitySpec] = []
    aliases: List[AliasSpec] = []
    agent_nodes: List[AgentNodeSpec] = []
    pages: List[PageSpec] = []
    routes: List[RouteSpec] = []
    asgi_port: Optional[int] = None
    admin_tables: List[AdminTableSpec] = []
    config_groups: List[ConfigGroupSpec] = []
    helps: List[HelpSpec] = []
    sub_helps: List[SubHelpSpec] = []
    status_keys: List[str] = []
    status_icon_png_b64: Optional[str] = None
    migration_sqls: List[str] = []
    local_db_binds: Dict[str, str] = {}
    skills: List[SkillMetaSpec] = []
    meta_services: List[MetaServiceSpec] = []
    tool_packs: Dict[str, List[str]] = {}
    has_start_before_hooks: bool = False
    has_start_hooks: bool = False
    has_shutdown_hooks: bool = False
