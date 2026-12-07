"""自我认知（Self-Cognition）模块

落实 plans/agent_design_review.md 第 4 章 + C3：让 Bot "知道自己是什么样的人"、
"和当前对话者的关系"、"自己能做什么"。

架构约束（约束 1）：自我认知的**演化层绝不写入 persona 目录文件**——
那会触发 ai_router 的人格热重载、滚动销毁会话短期记忆。本模块把演化层存于
通用持久化 state_store（scope=`self:{bot_id}`）。承诺 / 话题 / 反思进 session
的 system 前缀；学到的偏好按当前说话人拼在 user 尾，不进共享 system。
宪法层身份仍由 persona markdown 静态 system_prompt 承担。

self_model 结构（存于 state_store）::

    {
        "commitments": [str],  # 对用户作出的承诺
        "preferences_learned": [str],  # 观察 / 被告知的偏好（称呼、禁忌等）
        "recurring_topics": [str],  # 反复出现的话题
        "self_notes": [str],  # 复盘反思
    }
"""

import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence
from datetime import datetime, timezone

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key, self_scope_key, self_scope_read_keys
from gsuid_core.ai_core.memory.retrieval.event_time import (
    preference_written_on,
    one_off_schedule_expired,
    looks_like_one_off_relative_schedule,
)

if TYPE_CHECKING:
    from gsuid_core.ai_core.relationship import RelationshipView

# state_store 中自我模型的 state_key
_SELF_MODEL_KEY = "self_model"
# 每个列表字段保留的最大条目数（写入限流：超出丢弃最早条目）
_MAX_ITEMS_PER_FIELD = 20
# 单条笔记最大字符数
_MAX_NOTE_CHARS = 200
# self_model 的合法列表字段
_FIELDS = ("commitments", "preferences_learned", "recurring_topics", "self_notes")
_ONTOLOGY_FIELD = "self_ontology"
# 笔记里点名的用户。短数字（日期、版本）不算；紧跟昵称后的括号 4 位以上数字视作用户 ID。
_PINNED_SPEAKER_RE = re.compile(r"\d{5,}|[0-9A-Fa-f]{16,}")
_PAREN_SPEAKER_ID_RE = re.compile(r"[\u4e00-\u9fffA-Za-z_]{1,20}[(（](\d{4,})[)）]")
_USER_MENTION_RE = re.compile(r"(?:用户ID[:：\s]*|用户[:：\s]*)([a-zA-Z0-9_\-]+)")
# 主人常驻自述槽（如常住地）。
_STANDING_PREF_CONTEXTS = frozenset({"location"})


def default_self_ontology() -> str:
    from gsuid_core.config import core_config

    raw = core_config.get_config("framework_aliases")
    aliases = [str(a) for a in raw] if isinstance(raw, list) and raw else ["GsCore", "gsuid_core"]
    names = "、".join(aliases) if aliases else "GsCore、gsuid_core"
    return (
        f"- 「{names}」是宿主框架；被提起时用角色口吻转述，禁技术腔介绍架构。\n- 「插件」是能力，masters 为最高信任。"
    )


async def ensure_self_ontology(bot_id: str, persona_name: str) -> str:
    """框架写入本体知识；空则填默认模板。"""
    from gsuid_core.ai_core.state_store import state_mutate, state_get_value
    from gsuid_core.ai_core.persona_reset.guard import is_scope_frozen, is_persona_frozen

    scope = _self_scope(bot_id, persona_name)
    raw = await state_get_value(scope, _SELF_MODEL_KEY)
    if isinstance(raw, dict) and _ONTOLOGY_FIELD in raw:
        val = raw[_ONTOLOGY_FIELD]
        text_val = ""
        if isinstance(val, str) and val.strip():
            text_val = val.strip()
        elif isinstance(val, list) and val and isinstance(val[0], str) and val[0].strip():
            text_val = val[0].strip()
        if text_val:
            # 旧版冗长模板自动换成紧凑版
            if "群友讨论这些名字" in text_val or "群里的 bot 统计" in text_val:
                text_val = default_self_ontology()
                if is_persona_frozen(persona_name) or is_scope_frozen(scope):
                    return text_val

                def _mutate_refresh(current: Any) -> Dict[str, object]:
                    model = _self_model_state(current)
                    model[_ONTOLOGY_FIELD] = text_val
                    return model

                await state_mutate(scope, _SELF_MODEL_KEY, _mutate_refresh)
            return text_val
    text = default_self_ontology()
    if is_persona_frozen(persona_name) or is_scope_frozen(scope):
        return text

    def _mutate(current: Any) -> Dict[str, object]:
        model = _self_model_state(current)
        model[_ONTOLOGY_FIELD] = text
        return model

    await state_mutate(scope, _SELF_MODEL_KEY, _mutate)
    return text


def _self_scope(bot_id: str, persona_name: str) -> str:
    """构造 Bot 自身的 state_store scope（与记忆 SELF scope 同形，按人格隔离）。"""
    return self_scope_key(bot_id or "default", persona_name)


def _normalize_self_model(raw: Any) -> Dict[str, List[str]]:
    """把 state_store 读出的原始值规整为 self_model 列表字段。"""
    model: Dict[str, List[str]] = {f: [] for f in _FIELDS}
    if not isinstance(raw, dict):
        return model
    for field in _FIELDS:
        value = raw[field] if field in raw else None
        if isinstance(value, list):
            model[field] = [str(x) for x in value if isinstance(x, str) and x.strip()]
    return model


def _self_model_state(current: Any) -> Dict[str, object]:
    """读-改-写时保留 self_ontology，避免列表字段 mutate 把本体知识整包抹掉。"""
    model: Dict[str, object] = dict(_normalize_self_model(current))
    if not isinstance(current, dict) or _ONTOLOGY_FIELD not in current:
        return model
    val = current[_ONTOLOGY_FIELD]
    if isinstance(val, str) and val.strip():
        model[_ONTOLOGY_FIELD] = val.strip()
    elif isinstance(val, list) and val and isinstance(val[0], str) and val[0].strip():
        model[_ONTOLOGY_FIELD] = val[0].strip()
    return model


async def get_self_model(bot_id: str, persona_name: str) -> Dict[str, List[str]]:
    """读取 Bot 的演化层自我模型，不存在时返回空结构。"""
    from gsuid_core.ai_core.state_store import state_get_value

    raw = await state_get_value(_self_scope(bot_id, persona_name), _SELF_MODEL_KEY)
    return _normalize_self_model(raw)


async def add_self_note(
    bot_id: str,
    persona_name: str,
    content: str,
    field: str = "self_notes",
    *,
    scope_key: str = "",
    owner_user_id: str = "",
) -> bool:
    """向自我模型的指定字段追加一条记录（会话级 scope 隔离，防止跨群广播）。

    走 state_mutate 乐观锁完成读-改-写，并做写入限流：单条截断、列表去重、
    每字段最多保留 ``_MAX_ITEMS_PER_FIELD`` 条（超出丢弃最早条目），
    避免用户玩笑刷爆 self_model。
    """
    from gsuid_core.ai_core.state_store import state_mutate

    if field not in _FIELDS:
        logger.warning(i18n_t("log.ai.selfcog_invalid_self_model_field", field=field))
        return False
    content = (content or "").strip()
    if not content:
        return False
    content = content[:_MAX_NOTE_CHARS]

    # 写入安全闸：拦截修改全局说话规矩的注入攻击，防止持久化污染自我模型。
    from gsuid_core.ai_core.interaction_scaffold import is_persistent_style_rule

    if field == "preferences_learned" and is_persistent_style_rule(content):
        logger.warning(i18n_t("log.ai.selfcog_refused_persist_persistent_inject", p0=content[:60]))
        return False

    resolved_scope = scope_key.strip()
    owner_uid = owner_user_id.strip()
    stored_text = content
    if field == "preferences_learned" and owner_uid and owner_uid not in content:
        stored_text = f"用户({owner_uid})：{content}"[:_MAX_NOTE_CHARS]

    def _mutate(current: Any) -> Dict[str, object]:
        model = _self_model_state(current)
        raw_items = model[field]
        items: list[str] = [x for x in raw_items if isinstance(x, str)] if isinstance(raw_items, list) else []
        if stored_text in items:
            items.remove(stored_text)
        items.append(stored_text)
        if len(items) > _MAX_ITEMS_PER_FIELD:
            items = items[-_MAX_ITEMS_PER_FIELD:]
        model[field] = items
        return model

    # 群/私聊会话内写入的承诺与反思落在本会话 scope，不污染全局 self:{bot}:{persona}
    target_state_scope = (
        resolved_scope
        if (resolved_scope and field in ("commitments", "self_notes"))
        else _self_scope(bot_id, persona_name)
    )
    from gsuid_core.ai_core.persona_reset.guard import is_scope_frozen, is_persona_frozen

    if is_persona_frozen(persona_name) or is_scope_frozen(target_state_scope):
        return False
    await state_mutate(target_state_scope, _SELF_MODEL_KEY, _mutate)
    from gsuid_core.ai_core.cognition.distill import distill_self_note

    await distill_self_note(
        note=stored_text,
        note_type=field,
        bot_id=bot_id,
        persona_name=persona_name,
        scope_key=resolved_scope,
        owner_user_id=owner_uid,
    )
    logger.debug(
        i18n_t(
            "log.ai.selfcog_bot_id_self_model_field",
            bot_id=bot_id,
            field=field,
            content=stored_text,
        )
    )
    return True


async def overwrite_self_model_field(
    bot_id: str,
    persona_name: str,
    field: str,
    items: List[str],
) -> bool:
    """整字段覆盖 self_model（C10 调试台人工修正跑偏的自我认知用）。

    与 add_self_note 的"追加"不同，本函数直接替换整个字段，受同样的去重与
    条目上限限流保护。

    Args:
        bot_id: 机器人 ID
        field:  目标字段，须为 _FIELDS 之一
        items:  新的字段内容列表

    Returns:
        是否写入成功
    """
    from gsuid_core.ai_core.state_store import state_mutate

    if field not in _FIELDS:
        logger.warning(i18n_t("log.ai.selfcog_invalid_self_model_field", field=field))
        return False
    cleaned: List[str] = []
    for raw in items:
        text = (raw or "").strip()[:_MAX_NOTE_CHARS]
        if text and text not in cleaned:
            cleaned.append(text)
    cleaned = cleaned[-_MAX_ITEMS_PER_FIELD:]

    def _mutate(current: Any) -> Dict[str, object]:
        model = _self_model_state(current)
        model[field] = cleaned
        return model

    from gsuid_core.ai_core.persona_reset.guard import is_scope_frozen, is_persona_frozen

    scope = _self_scope(bot_id, persona_name)
    if is_persona_frozen(persona_name) or is_scope_frozen(scope):
        return False
    await state_mutate(scope, _SELF_MODEL_KEY, _mutate)
    logger.info(
        i18n_t(
            "log.ai.selfcog_bot_id_self_field",
            bot_id=bot_id,
            field=field,
            p0=len(cleaned),
        )
    )
    return True


async def retrieve_self_episodes(bot_id: str, persona_name: str, limit: int = 3) -> str:
    """检索 Bot 自身的情景记忆（"我之前说过/做过什么"），返回可注入文本（C3-c）。

    取 SELF scope 下最近的 Episode。仅在用户消息含回指词（"你之前/你不是说/
    上次你/你说过"）时由 handle_ai 调用，避免常态化开销。

    Args:
        bot_id: 机器人 ID
        limit:  返回的 Episode 数量上限

    Returns:
        以 `【我之前说过/做过】` 开头的文本块；无记录时返回空串。
    """
    from datetime import datetime, timezone

    from sqlmodel import col, select

    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode
    from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

    scope_keys = self_scope_read_keys(bot_id or "default", persona_name)
    watermark_ts = await ensure_isolation_watermark_ts()
    try:
        async with async_maker() as session:
            stmt = select(AIMemEpisode).where(col(AIMemEpisode.scope_key).in_(scope_keys))
            if watermark_ts > 0.0:
                # AIMemEpisode.valid_at 以 UTC naive 落库，必须转 UTC 避免东八区 8 小时错位
                wm_utc_naive = datetime.fromtimestamp(watermark_ts, tz=timezone.utc).replace(tzinfo=None)
                stmt = stmt.where(col(AIMemEpisode.valid_at) >= wm_utc_naive)
            result = await session.execute(stmt.order_by(col(AIMemEpisode.valid_at).desc()).limit(limit))
            rows = list(result.scalars().all())
    except Exception as e:
        logger.debug(i18n_t("log.ai.selfcog_self_episodic_memory_fail", e=e))
        return ""

    if not rows:
        return ""

    lines: List[str] = ["【我之前说过/做过】"]
    for ep in rows:
        ts = ep.valid_at.strftime("%m-%d %H:%M") if ep.valid_at else ""
        content = ep.content[:150].replace("\n", " ")
        lines.append(f"[{ts}] {content}")
    return "\n".join(lines)


async def _compute_live_recurring_topics(scope_key: str, top_n: int = 5) -> List[str]:
    """从 group_profile 的累计 tag 频次读取本 scope 的常见话题；无记录时返回空列表。"""
    if not scope_key:
        return []
    try:
        from gsuid_core.ai_core.memory.group_profile import get_context_tags
    except ImportError:
        return []
    return await get_context_tags(scope_key, top_n=top_n)


_SELF_MODEL_BLOCK_MAX_CHARS = 600
_SELF_MODEL_ITEM_DISPLAY_MAX = 120
_SELF_MODEL_INJECT_ITEMS_MAX = 3


def _dedup_recent_notes(items: Sequence[str], *, limit: int = _SELF_MODEL_INJECT_ITEMS_MAX) -> list[str]:
    """倒序选取近期非重复笔记（跳过相似刷屏条），保持旧→新顺序返回。"""
    kept_rev: list[str] = []
    for raw in reversed(items):
        cleaned = " ".join((raw or "").split()).strip()
        if not cleaned:
            continue
        clipped = (
            cleaned
            if len(cleaned) <= _SELF_MODEL_ITEM_DISPLAY_MAX
            else (cleaned[: _SELF_MODEL_ITEM_DISPLAY_MAX - 1] + "…")
        )
        if _rule_subsumed(clipped, kept_rev):
            continue
        kept_rev.append(clipped)
        if len(kept_rev) >= limit:
            break
    kept_rev.reverse()
    return kept_rev


async def build_self_cognition_context(
    bot_id: str,
    persona_name: str,
    rel: Optional["RelationshipView"] = None,
    scope_key: Optional[str] = None,
    include_relationship: bool = True,
) -> str:
    """构造自我认知上下文段（C3-a）。

    内容 = 演化层 self_model 摘要（bot/scope 级，稳定）+ 当前对话者关系（per-user）。

    ``include_relationship``（§优化 O-3 缓存）：
      - True（per-turn 注入）：含关系行；关系随当前对话者 / zone 变化。
      - False（建 session 时进 system_prompt）：仅 self_model 块、**不含**关系行——
        群聊 session 整群共享，关系是 per-user 的、不能冻进共享前缀，由
        ``build_relationship_context`` 每轮单独注入 user 侧。

    Args:
        bot_id:    机器人 ID
        rel:       当前对话者的关系视图（``include_relationship=False`` 时不需要）
        scope_key: 本轮对话所在 scope（如 ``group:xxx`` / ``user_global:xxx``）。
            提供时，``recurring_topics`` 会优先从该 scope 的 group_profile 标签累计
            实时计算（top 5）——比静态 self_model.recurring_topics 更贴近当前会话。

    Returns:
        可直接注入的文本块；无任何可注入内容时返回空串。
    """
    model = await get_self_model(bot_id, persona_name)
    scoped_commitments: list[str] = list(model["commitments"])
    scoped_notes: list[str] = list(model["self_notes"])
    if scope_key and not scope_key.startswith("self:"):
        from gsuid_core.ai_core.state_store import state_get_value

        scoped_raw = await state_get_value(scope_key, _SELF_MODEL_KEY)
        if isinstance(scoped_raw, dict):
            sm = _normalize_self_model(scoped_raw)
            scoped_commitments.extend(x for x in sm["commitments"] if x not in scoped_commitments)
            scoped_notes.extend(x for x in sm["self_notes"] if x not in scoped_notes)
    lines: List[str] = ["【关于我自己（仅供参考）】"]
    ontology = await ensure_self_ontology(bot_id, persona_name)
    if ontology:
        lines.append("【我是什么】")
        lines.append(ontology)

    recent_commitments = _dedup_recent_notes(scoped_commitments)
    if recent_commitments:
        lines.append(f"我的承诺: {'；'.join(recent_commitments)}")
    # 学到的偏好按当前说话人放在 user 尾，不进共享 system（换人会打掉前缀缓存）。

    # recurring_topics：优先使用群画像累计标签，缺失时回退至静态配置。
    live_topics = await _compute_live_recurring_topics(scope_key) if scope_key else []
    # 过滤掉作为"话题"误注入的 schema 类型标签（Person/Game/Product… 不是话题）
    _SCHEMA_TAGS = {"Person", "Game", "Character", "Event", "Product", "Organization", "Location"}
    final_topics = [t for t in (live_topics or model["recurring_topics"][-5:]) if t not in _SCHEMA_TAGS]
    if final_topics:
        lines.append(f"反复出现的话题: {'、'.join(final_topics)}")
    recent_notes = _dedup_recent_notes(scoped_notes)
    if recent_notes:
        lines.append(f"我最近的反思: {'；'.join(recent_notes)}")

    # 只剩标题行（无演化数据、又不含关系）时无可注入内容
    if len(lines) <= 1 and not (include_relationship and rel is not None):
        return ""
    body = "\n".join(lines)
    rel_line = rel.line if (include_relationship and rel is not None) else ""
    body_budget = _SELF_MODEL_BLOCK_MAX_CHARS - (len(rel_line) + 1 if rel_line else 0)
    if body_budget <= 1:
        return rel_line[:_SELF_MODEL_BLOCK_MAX_CHARS]
    if len(body) > body_budget:
        body = body[: body_budget - 1] + "…"
    return f"{body}\n{rel_line}" if rel_line else body


def note_applies_to_speaker(note: str, speaker_id: str) -> bool:
    """没点名的笔记人人可见；点了用户 ID 的只给那个人。"""
    pinned = set(_PINNED_SPEAKER_RE.findall(note))
    for m in _PAREN_SPEAKER_ID_RE.finditer(note):
        pinned.add(m.group(1))
    for m in _USER_MENTION_RE.finditer(note):
        pinned.add(m.group(1))
    if not pinned:
        return True
    return speaker_id in pinned


_NEG_MARKERS = (
    "不要",
    "不用",
    "不能",
    "不可",
    "别",
    "勿",
    "禁止",
    "严禁",
    "避免",
    "不",
    "never",
    "don't",
    "dont",
    "avoid",
    "no ",
)


def _has_negation_marker(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in _NEG_MARKERS)


def _rule_subsumed(new_rule: str, existing_rules: Sequence[str]) -> bool:
    """通用子串包含与二元组重叠去重，不依赖任何特定业务词表或正则。"""
    n_clean = "".join(c for c in new_rule.lower() if c.isalnum() or "\u4e00" <= c <= "\u9fff")
    if not n_clean:
        return True
    n_neg = _has_negation_marker(new_rule)
    for ex in existing_rules:
        if _has_negation_marker(ex) != n_neg:
            continue
        e_clean = "".join(c for c in ex.lower() if c.isalnum() or "\u4e00" <= c <= "\u9fff")
        if not e_clean:
            continue
        if n_clean == e_clean:
            return True
        if len(n_clean) >= 2 and n_clean in e_clean:
            return True
        if len(e_clean) >= 2 and e_clean in n_clean:
            return True
        g_n = set(n_clean[i : i + 2] for i in range(len(n_clean) - 1))
        g_e = set(e_clean[i : i + 2] for i in range(len(e_clean) - 1))
        if g_n and g_e and (len(g_n & g_e) / len(g_n | g_e)) >= 0.65:
            return True
    return False


def _pref_tier(ctx: str, is_corr: bool, polarity: str = "do") -> int:
    """偏好优先级分层：纠错 > 否定约束 > 常驻画像 > 通用偏好 > 其它上下文。"""
    if is_corr:
        return 0
    if polarity == "dont":
        return 1
    if ctx in _STANDING_PREF_CONTEXTS:
        return 2
    if ctx == "general":
        return 3
    return 4


def collect_speaker_preference_rules(
    notes: list[str],
    scoped_rules: Sequence[
        tuple[str, str, bool]
        | tuple[str, str, bool, Optional[datetime]]
        | tuple[str, str, bool, Optional[datetime], str]
    ],
    speaker_id: str,
    *,
    limit: int,
) -> list[str]:
    """SQL 规则先留自述槽和纠错，再补只属于这个说话人的自我笔记。"""
    out: list[str] = []
    seen: set[str] = set()

    def _pref_normalize_fingerprint(text: str, sid: str) -> str:
        cleaned = re.sub(r"^\[[\d.\-]+\]\s*", "", text.strip())
        if sid:
            cleaned = re.sub(rf"用户\s*\(?user_id:\s*{re.escape(sid)}\)?|用户\s*{re.escape(sid)}", "用户", cleaned)
        cleaned = re.sub(r'[\s，。；,;：:！!？?"\'「」()（）]', "", cleaned).lower()
        return cleaned

    def _char_bigrams(s: str) -> set[str]:
        return {s[i : i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else set()

    seen_bigrams: list[set[str]] = []

    def push(text: str) -> None:
        body = text.strip()
        if not body or len(out) >= limit:
            return
        key = _pref_normalize_fingerprint(body, speaker_id)
        if key in seen:
            return
        if any(key in prev or prev in key for prev in seen if len(key) >= 4 and len(prev) >= 4):
            return
        bg = _char_bigrams(key)
        if len(bg) >= 8 and any(len(bg & prev_bg) / min(len(bg), len(prev_bg)) >= 0.55 for prev_bg in seen_bigrams):
            return
        seen.add(key)
        if len(bg) >= 8:
            seen_bigrams.append(bg)
        out.append(body)

    ranked = sorted(
        scoped_rules,
        key=lambda item: (
            _pref_tier(
                item[0],
                item[2],
                item[4] if len(item) > 4 and isinstance(item[4], str) else "do",
            ),
            -(item[3].timestamp() if len(item) > 3 and item[3] is not None else 0),
        ),
    )
    now = datetime.now(timezone.utc)
    seen_by_context: dict[tuple[str, str], list[str]] = {}
    for item in ranked:
        ctx = item[0]
        rule = item[1]
        created_at: datetime | None = item[3] if len(item) > 3 else None
        polarity = item[4] if len(item) > 4 and isinstance(item[4], str) else "do"
        existing_in_ctx = seen_by_context.setdefault((ctx, polarity), [])
        if _rule_subsumed(rule, existing_in_ctx):
            continue
        existing_in_ctx.append(rule)

        tag = f"{ctx}：" if ctx and ctx != "general" else ""
        date_prefix = f"[{preference_written_on(created_at)}] " if created_at is not None else ""
        exp_tag = ""
        if (
            created_at is not None
            and looks_like_one_off_relative_schedule(rule)
            and one_off_schedule_expired(created_at, now=now)
        ):
            exp_tag = "（已过期日程）"
        push(f"{date_prefix}{tag}{rule}{exp_tag}" if (tag or date_prefix or exp_tag) else rule)
    for note in notes:
        if note_applies_to_speaker(note, speaker_id):
            push(note)
    return out


_QUOTE_ANNOT_RE = re.compile(r"\s*[（(]\s*原话\s*[:：][^）)]*[）)]")


def _strip_quote_annotation(rule: str) -> str:
    return _QUOTE_ANNOT_RE.sub("", (rule or "").strip()).strip()


def render_speaker_preference_tail(rules: list[str], *, max_chars: int = 600) -> str:
    """当前说话人的偏好。拼在本轮 user 尾，入史前不留，整条装入不半句截断。"""
    cleaned = [_strip_quote_annotation(r) for r in rules]
    cleaned = [r for r in cleaned if r]
    if not cleaned:
        return ""
    header = "【当前说话人要求与习惯】只约束这一轮说话人；问句里没写到这些词也要遵守："
    lines: list[str] = []
    used = len(header)
    for rule in cleaned:
        line = f"• {rule}"
        add = len(line) + 1
        if lines and used + add > max_chars:
            break
        lines.append(line)
        used += add
    return f"{header}\n" + "\n".join(lines) if lines else ""


_MAX_GENERAL_PREFS = 4
_MAX_DOMAIN_PREFS = 3


async def load_speaker_preference_tail(
    bot_id: str,
    persona_name: str,
    speaker_id: str,
    *,
    existing_text: str = "",
    query: str = "",
    active_domains: Sequence[str] = (),
) -> str:
    """分域偏好唯一注入出口：通用规矩常驻 <=4 条，垂直域命中按需激活 <=3 条。"""
    speaker = speaker_id.strip()
    if not speaker:
        return ""
    from gsuid_core.utils.database.base_models import async_maker

    if async_maker is None:
        return ""
    from gsuid_core.ai_core.kits.memory import relevant_preference_contexts
    from gsuid_core.ai_core.memory.config import memory_config
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_overlaps_text

    model = await get_self_model(bot_id, persona_name)
    general_scoped: list[tuple[str, str, bool, Optional[datetime], str]] = []
    domain_scoped: list[tuple[str, str, bool, Optional[datetime], str]] = []
    applied_ids: list[str] = []

    if memory_config.enable_preference_memory:
        from gsuid_core.ai_core.memory.database.preference import AIMemPreference

        scope = make_scope_key(ScopeType.USER_GLOBAL, speaker)
        cap = max(int(memory_config.preference_max_inject), _MAX_GENERAL_PREFS + _MAX_DOMAIN_PREFS)
        rows = await AIMemPreference.get_active([scope], limit=cap * 4)

        q_clean = (query or "").strip()
        q_low = q_clean.lower()
        active_ctx: set[str] = {d.strip().lower() for d in active_domains if d and d.strip()}
        if q_clean:
            for dom in relevant_preference_contexts(q_clean):
                if dom.strip():
                    active_ctx.add(dom.strip().lower())
        domain_gated = bool(q_clean or active_ctx)

        seen_ids: set[str] = set()
        for row in rows:
            if row.id in seen_ids:
                continue
            seen_ids.add(row.id)
            ctx_val = (row.target_context or "general").strip() or "general"
            rule_text = _strip_quote_annotation(row.preference_rule or "")
            if len(rule_text) < 4 or ctx_val in ("possession", "location"):
                continue
            if existing_text and rule_text in existing_text:
                continue
            entry = (ctx_val, rule_text, row.is_correction, row.created_at, row.polarity)
            if ctx_val == "general":
                general_scoped.append(entry)
                applied_ids.append(row.id)
                continue
            if not domain_gated:
                domain_scoped.append(entry)
                applied_ids.append(row.id)
                continue
            ctx_low = ctx_val.lower()
            matched_domain = (
                ctx_low in active_ctx
                or (q_low and ctx_low in q_low)
                or (row.is_correction and q_clean and query_overlaps_text(q_clean, rule_text))
            )
            if matched_domain:
                domain_scoped.append(entry)
                applied_ids.append(row.id)

    notes = [
        n
        for n in model["preferences_learned"]
        if len(n.strip()) >= 4 and not (existing_text and n.strip() and n.strip() in existing_text)
    ]
    general_rules = collect_speaker_preference_rules(
        notes,
        general_scoped,
        speaker,
        limit=min(_MAX_GENERAL_PREFS, int(memory_config.preference_max_inject)),
    )
    domain_limit = min(_MAX_DOMAIN_PREFS, max(0, int(memory_config.preference_max_inject) - len(general_rules)))
    domain_rules = (
        collect_speaker_preference_rules([], domain_scoped, speaker, limit=domain_limit) if domain_limit > 0 else []
    )
    if applied_ids:
        import asyncio

        from gsuid_core.ai_core.memory.database.preference import AIMemPreference

        touch_ids = applied_ids[: _MAX_GENERAL_PREFS + _MAX_DOMAIN_PREFS]

        async def _touch_applied() -> None:
            await AIMemPreference.touch_applied(touch_ids)

        asyncio.create_task(_touch_applied())
    return render_speaker_preference_tail(general_rules + domain_rules)


def build_relationship_context(rel: "RelationshipView") -> str:
    """当前对话者关系（per-user，每轮注入 user 侧）。

    self_model 块随 session 固化进 system_prompt（缓存友好），但关系是 per-user 的，
    群聊共享 session 下必须每轮按当前对话者单独给出——括号包裹暗示是背景感知。
    文案不再自划档：唯一来源是 ``relationship.zones``（见 ``RelationshipView.line``）。
    """
    parts = [f"（{rel.line}）"]
    if rel.vibe:
        parts.append(f"（你们平时：{rel.vibe}）")
    if rel.callbacks:
        parts.append(f"（你们的老梗：{'；'.join(rel.callbacks)}）")
    return "\n".join(parts)
