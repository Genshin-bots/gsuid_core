import time
import asyncio
import importlib
from shutil import move
from typing import List

from sqlmodel import SQLModel

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.server import on_core_shutdown, on_core_start_before
from gsuid_core.data_store import get_res_path
from gsuid_core.global_val import global_val_path

from .bind import DatabaseBind, iter_database_binds, run_migration_statements
from .base_models import DB_PATH, db_url, engine, async_maker

CORE_DATABASE_MODEL_MODULES = (
    "gsuid_core.utils.database.models",
    "gsuid_core.utils.database.auth_models",
    "gsuid_core.utils.database.global_val_models",
    "gsuid_core.message_history.cache",
    "gsuid_core.utils.upload.ledger",
)

AI_DATABASE_MODEL_MODULES = (
    "gsuid_core.ai_core.database.models",
    "gsuid_core.ai_core.database.outbound",
    "gsuid_core.ai_core.state_store.models",
    "gsuid_core.ai_core.statistics.models",
    "gsuid_core.ai_core.scheduled_task.models",
    "gsuid_core.ai_core.planning.models",
    "gsuid_core.ai_core.planning.tool_output_store",
    "gsuid_core.ai_core.command_exec.models",
    "gsuid_core.ai_core.approval.models",
    "gsuid_core.ai_core.budget.models",
    "gsuid_core.ai_core.memory.database.models",
    "gsuid_core.ai_core.memory.database.preference",
    "gsuid_core.ai_core.meme.database_model",
    "gsuid_core.ai_core.meme.pack_model",
    "gsuid_core.ai_core.cognition.nodes",
    "gsuid_core.ai_core.memory.ingestion.tool_trace",
    "gsuid_core.ai_core.mcp.credential_store",
)


exec_list = [
    # 索引迁移：model 把 idx_group_id 重命名为带表前缀的 idx_core{user,group}_group_id
    # create_all 不补老表索引；下方按方言给对应语法，不适用方言由 trans_adapter 吞错
    "CREATE INDEX IF NOT EXISTS idx_coreuser_group_id ON coreuser (group_id);",
    "CREATE INDEX IF NOT EXISTS idx_coregroup_group_id ON coregroup (group_id);",
    # SQLite 全局唯一：一条 DROP 同时覆盖两表上的 idx_group_id
    "DROP INDEX IF EXISTS idx_group_id;",
    # MySQL 索引属于表：必须逐表 DROP
    "ALTER TABLE coreuser DROP INDEX idx_group_id;",
    "ALTER TABLE coregroup DROP INDEX idx_group_id;",
    # PG 索引在 schema 下（绝大多数部署为 public）；两表共享同一索引名
    "DROP INDEX IF EXISTS public.idx_group_id;",
    # 孤儿索引清理：老 exec_list 留的 idx_user_name / idx_group_name，model 不再声明
    "DROP INDEX IF EXISTS idx_user_name;",
    "ALTER TABLE coreuser DROP INDEX idx_user_name;",
    "DROP INDEX IF EXISTS public.idx_user_name;",
    "DROP INDEX IF EXISTS idx_group_name;",
    "ALTER TABLE coregroup DROP INDEX idx_group_name;",
    "DROP INDEX IF EXISTS public.idx_group_name;",
    # i18n 用户语言偏好列：旧库补齐（NULL 表示跟随全局 LANGUAGE），向后兼容
    "ALTER TABLE coreuser ADD COLUMN language TEXT DEFAULT NULL;",
    # 星布谷地 UID 列
    "ALTER TABLE gsbind ADD COLUMN pp_uid VARCHAR DEFAULT NULL;",
    "ALTER TABLE gsuser ADD COLUMN pp_uid VARCHAR DEFAULT NULL;",
    "ALTER TABLE Subscribe ADD COLUMN uid TEXT DEFAULT NULL;",
    "ALTER TABLE Subscribe ADD COLUMN WS_BOT_ID TEXT DEFAULT NULL;",
    "ALTER TABLE Subscribe ADD COLUMN extra_data TEXT DEFAULT NULL;",
    "ALTER TABLE Subscribe ADD COLUMN msg_id TEXT DEFAULT NULL;",
    "ALTER TABLE CoreTraffic ADD COLUMN total_count INT DEFAULT 0;",
    "ALTER TABLE CoreTraffic ADD COLUMN total_time FLOAT DEFAULT 0.0;",
    "ALTER TABLE CoreTraffic ADD COLUMN max_time FLOAT DEFAULT 0.0;",
    "ALTER TABLE CoreTraffic ADD COLUMN max_runtime FLOAT DEFAULT 0.0;",
    "ALTER TABLE CoreTraffic ADD COLUMN max_wait_time FLOAT DEFAULT 0.0;",
    "ALTER TABLE CoreTraffic ADD COLUMN max_runtime_func TEXT DEFAULT '';",
    "CREATE INDEX ix_subscribe_task_name ON Subscribe (task_name);",
    "CREATE INDEX ix_subscribe_uid ON Subscribe (uid);",
    "CREATE INDEX ix_subscribe_task_name_uid ON Subscribe (task_name, uid);",
    "ALTER TABLE aischeduledtask ADD COLUMN structured_context TEXT DEFAULT NULL;",
    "ALTER TABLE aischeduledtask ADD COLUMN last_result_summary TEXT DEFAULT NULL;",
    "ALTER TABLE aischeduledtask ADD COLUMN weekdays_only BOOLEAN DEFAULT FALSE;",
    # C1 跨发言者 Edge 归并：旧库 aimemedge 表补齐 mention_count 列（向后兼容）
    "ALTER TABLE aimemedge ADD COLUMN mention_count INTEGER DEFAULT 1;",
    # C11 记忆生命周期：旧库 aimemedge 表补齐时效衰减相关列（向后兼容）
    "ALTER TABLE aimemedge ADD COLUMN decay_score FLOAT DEFAULT 1.0;",
    "ALTER TABLE aimemedge ADD COLUMN last_accessed TIMESTAMP DEFAULT NULL;",
    # §3.2① Episode 冷热分集合：旧库 aimemepisode 表补齐归档标记列（向后兼容，默认热）
    "ALTER TABLE aimemepisode ADD COLUMN is_archived BOOLEAN DEFAULT FALSE;",
    "ALTER TABLE aimemepisode ADD COLUMN session_id VARCHAR(36) DEFAULT NULL;",
    "ALTER TABLE aimemepisode ADD COLUMN turn_index INTEGER DEFAULT 0;",
    "CREATE INDEX IF NOT EXISTS ix_mem_episode_scope_session ON aimemepisode (scope_key, session_id, valid_at);",
    "ALTER TABLE aimemsession ADD COLUMN title TEXT DEFAULT NULL;",
    "ALTER TABLE aimemsession ADD COLUMN title_qdrant_id VARCHAR(36) DEFAULT NULL;",
    "ALTER TABLE aimemsession ADD COLUMN thread_id VARCHAR(36) DEFAULT NULL;",
    "ALTER TABLE aimemthread ADD COLUMN title_source VARCHAR(16) DEFAULT 'opener';",
    "CREATE INDEX IF NOT EXISTS ix_mem_session_thread ON aimemsession (thread_id);",
    "ALTER TABLE aimemevent ADD COLUMN stated_at TIMESTAMP DEFAULT NULL;",
    "ALTER TABLE aimemevent ADD COLUMN event_at TIMESTAMP DEFAULT NULL;",
    "ALTER TABLE aimemevent ADD COLUMN thread_id VARCHAR(36) DEFAULT NULL;",
    "ALTER TABLE aimemevent ADD COLUMN turn_episode_id VARCHAR(36) DEFAULT NULL;",
    "ALTER TABLE aimemevent ADD COLUMN mention_count INTEGER DEFAULT 1;",
    "ALTER TABLE aimemevent ADD COLUMN last_mentioned_at TIMESTAMP DEFAULT NULL;",
    "ALTER TABLE aimemevent ADD COLUMN qdrant_id VARCHAR(36) DEFAULT NULL;",
    "CREATE INDEX IF NOT EXISTS ix_mem_event_thread ON aimemevent (thread_id, stated_at);",
    "ALTER TABLE aimemedge ADD COLUMN expired_at TIMESTAMP DEFAULT NULL;",
    "ALTER TABLE aimemconflict ADD COLUMN relation VARCHAR(16) DEFAULT 'contradicts';",
    "ALTER TABLE aimemthread ADD COLUMN watermark_valid_at TIMESTAMP DEFAULT NULL;",
    "ALTER TABLE aimemsession ADD COLUMN title_source VARCHAR(16) DEFAULT 'opener';",
    # Kanban 任务树字段（每条 ALTER 都是幂等的，失败 pass；旧库新加列即可向后兼容）
    "ALTER TABLE aiagenttask ADD COLUMN agent_profile VARCHAR DEFAULT '';",
    "ALTER TABLE aiagenttask ADD COLUMN parent_task_id VARCHAR DEFAULT NULL;",
    "ALTER TABLE aiagenttask ADD COLUMN root_task_id VARCHAR DEFAULT '';",
    "ALTER TABLE aiagenttask ADD COLUMN node_kind VARCHAR DEFAULT 'root';",
    "ALTER TABLE aiagenttask ADD COLUMN dependency_task_ids JSON DEFAULT '[]';",
    "ALTER TABLE aiagenttask ADD COLUMN failure_reason TEXT DEFAULT NULL;",
    "ALTER TABLE aiagenttask ADD COLUMN respawn_count INTEGER DEFAULT 0;",
    "ALTER TABLE aiagenttask ADD COLUMN params_override JSON DEFAULT '{}';",
    "ALTER TABLE aiagenttask ADD COLUMN input_artifact_ids JSON DEFAULT '[]';",
    "ALTER TABLE aiagenttask ADD COLUMN output_artifact_id VARCHAR DEFAULT NULL;",
    "ALTER TABLE aiagenttask ADD COLUMN failure_policy VARCHAR DEFAULT 'notify_persona';",
    "ALTER TABLE aiagenttask ADD COLUMN workspace_policy VARCHAR DEFAULT 'artifact_only';",
    # Kanban 周期触发字段（2026-05-22 复盘修订）：模板根 + 克隆实例语义
    "ALTER TABLE aiagenttask ADD COLUMN recurring_trigger VARCHAR DEFAULT NULL;",
    "ALTER TABLE aiagenttask ADD COLUMN template_subtask_id VARCHAR DEFAULT NULL;",
    "ALTER TABLE aiagenttask ADD COLUMN recurring_until TIMESTAMP DEFAULT NULL;",
    "ALTER TABLE aiagenttask ADD COLUMN template_root_id VARCHAR DEFAULT NULL;",
    "ALTER TABLE aiagenttask ADD COLUMN recurring_status VARCHAR DEFAULT '';",
    "ALTER TABLE aiagenttask ADD COLUMN fire_count INTEGER DEFAULT 0;",
    # 子任务级 not_before：支持"等开盘 / 等下班"延后语义（2026-05-24 复盘新增）
    "ALTER TABLE aiagenttask ADD COLUMN not_before TIMESTAMP DEFAULT NULL;",
    # 任务派发时的权限等级（对齐 Event.user_pm），供子代理验证权限使用。
    "ALTER TABLE aiagenttask ADD COLUMN user_pm INTEGER DEFAULT 6;",
    # 触发来源审计：创建时写入；历史任务保持空，UI 显示「未记录」而不是猜。
    "ALTER TABLE aiagenttask ADD COLUMN trigger_source VARCHAR DEFAULT '';",
    "ALTER TABLE aiagenttask ADD COLUMN trigger_actor VARCHAR DEFAULT '';",
    "ALTER TABLE aiagenttask ADD COLUMN trigger_ref VARCHAR DEFAULT '';",
    # 历史周期实例可精确回填（根级指向模板 / 子任务级指向模板子任务）
    "UPDATE aiagenttask SET trigger_source = 'recurring', trigger_ref = template_root_id "
    "WHERE template_root_id IS NOT NULL AND template_root_id <> '' "
    "AND (trigger_source IS NULL OR trigger_source = '');",
    "UPDATE aiagenttask SET trigger_source = 'recurring', trigger_ref = template_subtask_id "
    "WHERE template_subtask_id IS NOT NULL AND template_subtask_id <> '' "
    "AND (trigger_source IS NULL OR trigger_source = '');",
    # 旧任务（最早 C5 长任务）的 root_task_id 默认空——一次性把 root_task_id=id
    # 写回，让它们退化为"只有根节点的退化树"，统一进 Kanban 渲染。
    "UPDATE aiagenttask SET root_task_id = id WHERE root_task_id IS NULL OR root_task_id = '';",
    # 缓存Token统计：旧库补齐缓存读写Token列（向后兼容）
    "ALTER TABLE aidailystatistics ADD COLUMN total_cache_read_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN total_cache_write_tokens INTEGER DEFAULT 0;",
    # 效率：User Turn / Agent Run（旧库幂等补列）
    "ALTER TABLE aidailystatistics ADD COLUMN user_turn_count INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN agent_run_count INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN root_agent_run_count INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN nested_agent_run_count INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN user_turn_agent_run_count INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN user_turn_input_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN user_turn_output_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN user_turn_cache_read_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aidailystatistics ADD COLUMN user_turn_cache_write_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aitokenusagebytype ADD COLUMN cache_read_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aitokenusagebytype ADD COLUMN cache_write_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aitokenusagebytype ADD COLUMN request_count INTEGER DEFAULT 0;",
    "ALTER TABLE aitokenusagebymodel ADD COLUMN cache_read_tokens INTEGER DEFAULT 0;",
    "ALTER TABLE aitokenusagebymodel ADD COLUMN cache_write_tokens INTEGER DEFAULT 0;",
    # 延迟样本数：区间平均延迟要按样本数加权（每日样本量实测能差两个数量级），
    # 没有它就只能拿每日均值取算术平均。老库这一列是 0，即不参与加权。
    "ALTER TABLE aidailystatistics ADD COLUMN latency_sample_count INTEGER DEFAULT 0;",
    # 统计模块两张按日聚合表的 date 索引：它们是本模块唯一没有唯一约束、也就没有
    # 附带索引的按日表，BETWEEN + ORDER BY date 原来要全表扫再排一次。
    "CREATE INDEX IF NOT EXISTS idx_aidailystatistics_date ON aidailystatistics (date);",
    "CREATE INDEX IF NOT EXISTS idx_airagmissstatistics_date ON airagmissstatistics (date);",
    # 小时级性能统计表 aihourlyperformance 为全新表，由 SQLModel create_all 全量
    # 建表，无需逐列 ALTER；以下仅补齐"运行过开发期中间版本（缺均值采样列）"的库
    "ALTER TABLE aihourlyperformance ADD COLUMN ttft_sum_ms FLOAT DEFAULT 0.0;",
    "ALTER TABLE aihourlyperformance ADD COLUMN ttft_sample_count INTEGER DEFAULT 0;",
    "ALTER TABLE aihourlyperformance ADD COLUMN tps_sum FLOAT DEFAULT 0.0;",
    "ALTER TABLE aihourlyperformance ADD COLUMN tps_sample_count INTEGER DEFAULT 0;",
    # FileOS 去重列（旧库幂等补齐）
    "ALTER TABLE aitooloutputrecord ADD COLUMN content_hash VARCHAR DEFAULT '';",
    "CREATE INDEX IF NOT EXISTS ix_aitooloutputrecord_content_hash ON aitooloutputrecord (content_hash);",
    # 关系温度引擎：可解释性(last_*) + 日预算(daily_*) + 闲置衰减基准。
    # (user_id,bot_id) 去重与唯一索引在 ai_core/relationship/migration.py（需要日志与顺序）
    "ALTER TABLE userfavorability ADD COLUMN last_delta INTEGER DEFAULT 0;",
    "ALTER TABLE userfavorability ADD COLUMN last_reason VARCHAR DEFAULT '';",
    "ALTER TABLE userfavorability ADD COLUMN last_eval_at INTEGER DEFAULT 0;",
    "ALTER TABLE userfavorability ADD COLUMN daily_gain INTEGER DEFAULT 0;",
    "ALTER TABLE userfavorability ADD COLUMN daily_loss INTEGER DEFAULT 0;",
    "ALTER TABLE userfavorability ADD COLUMN daily_ymd VARCHAR DEFAULT '';",
    "ALTER TABLE userfavorability ADD COLUMN last_positive_interact_at INTEGER DEFAULT 0;",
    # 多人格隔离：关系温度按 (user,bot,persona) 分桶 + 双边契约与私聊互惠列
    "ALTER TABLE userfavorability ADD COLUMN persona_name VARCHAR(64) DEFAULT '';",
    "ALTER TABLE userfavorability ADD COLUMN interaction_vibe VARCHAR(160) DEFAULT '';",
    "ALTER TABLE userfavorability ADD COLUMN shared_callbacks TEXT DEFAULT '[]';",
    "ALTER TABLE userfavorability ADD COLUMN last_vibe_distill_count INTEGER DEFAULT 0;",
    "ALTER TABLE userfavorability ADD COLUMN last_proactive_dm_at INTEGER DEFAULT 0;",
    "ALTER TABLE userfavorability ADD COLUMN dm_unanswered_streak INTEGER DEFAULT 0;",
    "CREATE INDEX IF NOT EXISTS ix_userfavorability_persona_score ON userfavorability (persona_name, favorability);",
    # 认知节点行级属主字段，防止群内成员越权召回他人任务摘要与产物。
    "ALTER TABLE aicognode ADD COLUMN owner_user_id VARCHAR DEFAULT '';",
    "CREATE INDEX IF NOT EXISTS ix_aicognode_owner_user_id ON aicognode (owner_user_id);",
    "ALTER TABLE aicognode ADD COLUMN canon VARCHAR DEFAULT '';",
    "CREATE INDEX IF NOT EXISTS ix_aicognode_canon ON aicognode (canon);",
    # 知识分片：chunk 0 留原文，换切法才能重切。create_all 不给旧表补列。
    "ALTER TABLE aiknowledgechunk ADD COLUMN origin TEXT DEFAULT '';",
    "ALTER TABLE aiknowledgechunk ADD COLUMN chunker_id VARCHAR(32) DEFAULT '';",
    "ALTER TABLE aimemerecord ADD COLUMN pending_pack_id VARCHAR(36) DEFAULT '';",
    "ALTER TABLE aimemerecord ADD COLUMN assign_default_pack BOOLEAN DEFAULT 0;",
    "ALTER TABLE aimemerecord ADD COLUMN title VARCHAR(64) DEFAULT '';",
    "ALTER TABLE aimemerecord ADD COLUMN ocr_text VARCHAR(256) DEFAULT '';",
    "ALTER TABLE aimemerecord ADD COLUMN usage_hint VARCHAR(512) DEFAULT '';",
    "ALTER TABLE aimemerecord ADD COLUMN enabled BOOLEAN DEFAULT TRUE;",
    # 旧库的自主行动审计没有会话号。create_all 不给已有表补列。
    "ALTER TABLE aiautonomyactivity ADD COLUMN session_id VARCHAR(256) DEFAULT '';",
    # 确认码审批。create_all 不给已有表补列。空哈希的旧行保持原行为。
    "ALTER TABLE aiapprovalrequest ADD COLUMN confirm_code_hash VARCHAR(64) DEFAULT '';",
    "ALTER TABLE aiapprovalrequest ADD COLUMN dedupe_key VARCHAR(512) DEFAULT '';",
    "ALTER TABLE aiapprovalrequest ADD COLUMN effect TEXT DEFAULT '';",
    "ALTER TABLE aiapprovalrequest ADD COLUMN expires_at INTEGER DEFAULT 0;",
    "ALTER TABLE aiapprovalrequest ADD COLUMN operator_user_pm INTEGER DEFAULT 6;",
    "CREATE INDEX IF NOT EXISTS ix_aiapprovalrequest_dedupe_key ON aiapprovalrequest (dedupe_key);",
    "CREATE INDEX IF NOT EXISTS ix_aiapprovalrequest_expires_at ON aiapprovalrequest (expires_at);",
    "CREATE INDEX IF NOT EXISTS ix_aiapprovalrequest_confirm_code_hash ON aiapprovalrequest (confirm_code_hash);",
    # AI 记忆 v2.1 无损增量列与复合索引（幂等补齐；MySQL 不支持 TEXT 字面量默认值，附 NULL 兜底 + 回填）
    "ALTER TABLE aimementity ADD COLUMN aliases_json TEXT DEFAULT '[]';",
    "ALTER TABLE aimementity ADD COLUMN aliases_json TEXT NULL;",
    "UPDATE aimementity SET aliases_json = '[]' WHERE aliases_json IS NULL;",
    "ALTER TABLE aimementity ADD COLUMN pending_aliases_json TEXT DEFAULT '[]';",
    "ALTER TABLE aimementity ADD COLUMN pending_aliases_json TEXT NULL;",
    "UPDATE aimementity SET pending_aliases_json = '[]' WHERE pending_aliases_json IS NULL;",
    "ALTER TABLE aimementity ADD COLUMN avatar_url TEXT DEFAULT '';",
    "ALTER TABLE aimementity ADD COLUMN avatar_url TEXT NULL;",
    "UPDATE aimementity SET avatar_url = '' WHERE avatar_url IS NULL;",
    "CREATE INDEX IF NOT EXISTS ix_mem_entity_scope_user ON aimementity (scope_key, user_id);",
    "CREATE INDEX ix_mem_entity_scope_user ON aimementity (scope_key, user_id);",
    "ALTER TABLE aimemthread ADD COLUMN participant_uids_json TEXT DEFAULT '[]';",
    "ALTER TABLE aimemthread ADD COLUMN participant_uids_json TEXT NULL;",
    "UPDATE aimemthread SET participant_uids_json = '[]' WHERE participant_uids_json IS NULL;",
    "ALTER TABLE aimemthread ADD COLUMN episode_count INTEGER DEFAULT 0;",
    "CREATE INDEX IF NOT EXISTS ix_mem_thread_scope_status_last ON aimemthread (scope_key, status, last_at);",
    "CREATE INDEX ix_mem_thread_scope_status_last ON aimemthread (scope_key, status, last_at);",
    # 产出物与工具落盘按生成时间倒序分页与来源/类型筛选复合索引（双语句兼容 SQLite/PG 与 MySQL）
    "CREATE INDEX IF NOT EXISTS ix_aiagentartifact_created_id ON aiagentartifact (created_at, id);",
    "CREATE INDEX ix_aiagentartifact_created_id ON aiagentartifact (created_at, id);",
    "CREATE INDEX IF NOT EXISTS ix_aiagentartifact_from_created ON aiagentartifact (from_profile, created_at);",
    "CREATE INDEX ix_aiagentartifact_from_created ON aiagentartifact (from_profile, created_at);",
    "CREATE INDEX IF NOT EXISTS ix_aiagentartifact_kind_created ON aiagentartifact (artifact_kind, created_at);",
    "CREATE INDEX ix_aiagentartifact_kind_created ON aiagentartifact (artifact_kind, created_at);",
    "CREATE INDEX IF NOT EXISTS ix_aitooloutputrecord_created_id ON aitooloutputrecord (created_at, id);",
    "CREATE INDEX ix_aitooloutputrecord_created_id ON aitooloutputrecord (created_at, id);",
    "CREATE INDEX IF NOT EXISTS ix_aitooloutputrecord_tool_created ON aitooloutputrecord (tool_name, created_at);",
    "CREATE INDEX ix_aitooloutputrecord_tool_created ON aitooloutputrecord (tool_name, created_at);",
    "ALTER TABLE coremessagecache ADD COLUMN recalled BOOLEAN DEFAULT FALSE;",
    "CREATE INDEX IF NOT EXISTS ix_coremessagecache_session_msg_id ON coremessagecache (session_id, msg_id);",
    "CREATE INDEX ix_coremessagecache_session_msg_id ON coremessagecache (session_id, msg_id);",
]


def import_database_models() -> None:
    """导入数据库表模型，确保 create_all 能看到完整 metadata。

    AI 总开关关闭时不导入 AI 表模型，也不创建 AI 相关表；对应的 AI 启动/关闭
    Hook 也应跳过持久化逻辑，避免访问不存在的 AI 表。
    """
    modules: List[str] = list(CORE_DATABASE_MODEL_MODULES)
    try:
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if ai_config.get_config("enable").data:
            modules.extend(AI_DATABASE_MODEL_MODULES)
    except Exception as e:
        logger.warning(t("log.database.ai_read_fail_create", e=e))

    for module_name in modules:
        try:
            importlib.import_module(module_name)
        except Exception as e:
            logger.warning(t("log.database.module_name_import_fail_skip", module_name=module_name, e=e))


async def ensure_core_database_tables() -> None:
    """确保核心数据库表已创建。

    该函数必须在任何会读写数据库的启动前 Hook 之前执行，否则如
    load_global_val 读取 CoreDataSummary 时会因表尚未创建而失败。
    """
    import_database_models()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    for bind in iter_database_binds(include_core=False):
        if not bind.initialized:
            continue
        try:
            await bind.create_tables()
        except Exception as exc:
            logger.error(t("log.database.plugin_db_create_fail", name=bind.name, e=exc))
    try:
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if ai_config.get_config("enable").data:
            from gsuid_core.ai_core.planning.outputs_fts import init_outputs_fts_storage

            await asyncio.to_thread(init_outputs_fts_storage)
    except Exception as exc:
        logger.warning(t("log.ai.outputs_fts_op_fail", e=exc))
    logger.info(t("log.database.create_ok"))


@on_core_start_before(priority=-100)
async def move_database():
    old_path = get_res_path().parent / "GsData.db"
    if old_path.exists() and not DB_PATH.exists():
        logger.warning(t("log.database.log_migrate"))
        move(old_path, db_url)
        logger.warning(t("log.database.migrate_done"))

    legacy = sorted(global_val_path.glob("*.json"))
    if not legacy:
        return
    backup_dir = global_val_path / "_legacy_backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for src in legacy:
        dest = backup_dir / src.name
        if dest.exists():
            dest = backup_dir / f"{src.stem}_{int(time.time())}{src.suffix}"
        move(str(src), str(dest))
        logger.warning(t("log.database.archive_historical_statistics_records", name=src.name, dest=dest))


@on_core_start_before(priority=-95)
async def init_plugin_databases() -> None:
    """初始化所有由插件在 load_gss 阶段注册的独立数据库（单库异常隔离）。"""
    for bind in iter_database_binds(include_core=False):
        try:
            await bind.init()
        except Exception as exc:
            logger.error(t("log.database.plugin_db_init_fail", name=bind.name, e=exc))


@on_core_start_before(priority=-90)
async def create_core_tables():
    from gsuid_core.utils._mihoyo_compat import register_legacy_mihoyo_compat_on_startup_async

    await register_legacy_mihoyo_compat_on_startup_async()
    await ensure_core_database_tables()


def _target_plugin_binds(plugin_name: str | None) -> tuple[DatabaseBind, ...]:
    binds = iter_database_binds(include_core=False)
    if plugin_name is None:
        return binds
    return tuple(bind for bind in binds if bind.belongs_to_plugin(plugin_name))


def has_pending_plugin_databases(plugin_name: str | None = None) -> bool:
    """是否存在需要在运行期热安装/热重载阶段补初始化、建表或迁移的插件独立数据库。"""
    return any(bind.needs_setup() for bind in _target_plugin_binds(plugin_name))


async def prepare_registered_plugin_databases(plugin_name: str | None = None) -> None:
    """幂等补齐运行期热安装或热重载新增的插件独立数据库初始化、建表与增量迁移。"""
    for bind in _target_plugin_binds(plugin_name):
        if not bind.initialized:
            try:
                await bind.init()
            except Exception as exc:
                logger.error(t("log.database.plugin_db_init_fail", name=bind.name, e=exc))
                continue
        if bind.has_pending_tables():
            try:
                await bind.create_tables()
            except Exception as exc:
                logger.error(t("log.database.plugin_db_create_fail", name=bind.name, e=exc))
        if bind.has_pending_migrations():
            try:
                await bind.run_migrations()
            except Exception as exc:
                logger.error(t("log.database.plugin_db_migrate_fail", name=bind.name, e=exc))


@on_core_start_before(priority=-80)
async def trans_adapter() -> None:
    await run_migration_statements(async_maker, exec_list)
    for bind in iter_database_binds(include_core=False):
        if not bind.initialized:
            continue
        try:
            await bind.run_migrations()
        except Exception as exc:
            logger.error(t("log.database.plugin_db_migrate_fail", name=bind.name, e=exc))


@on_core_shutdown(priority=105)
async def dispose_plugin_databases() -> None:
    """在常规插件与 AI 关停落盘钩子全部完成后，优雅释放所有插件独立数据库引擎。"""
    for bind in iter_database_binds(include_core=False):
        try:
            await bind.dispose()
        except Exception as exc:
            logger.error(t("log.database.plugin_db_dispose_fail", name=bind.name, e=exc))


@on_core_start_before(priority=-60)
async def purge_uuid4_command_stats() -> None:
    """删掉 on_message uuid4 伪命令，且必须在 load_global_val 之前跑完。"""
    from gsuid_core.utils.database.global_val_models import CoreDataAnalysis

    result = await CoreDataAnalysis.purge_uuid4_command_names()
    if result.deleted == 0:
        logger.debug(t("log.database.uuid4_command_purge_skip"))
        return
    logger.warning(
        t(
            "log.database.uuid4_command_purge_done",
            deleted=result.deleted,
            summaries=result.summaries_updated,
        )
    )
