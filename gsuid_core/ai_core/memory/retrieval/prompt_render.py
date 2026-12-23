"""记忆上下文结构与提示词渲染。

负责将双路检索得到的事实边、事件线索、偏好规则、语义类目与对话片段
按预算裁剪、去敏及顺序重组后格式化为注入模型的记忆上下文文本。
"""

from __future__ import annotations

import re
import time
from typing import Callable, Optional, Sequence, TypedDict
from datetime import datetime, timezone
from dataclasses import field, dataclass

from gsuid_core.ai_core.time_display import to_display
from gsuid_core.ai_core.content_guard import wrap_untrusted
from gsuid_core.ai_core.control.lines import (
    MEMORY_STAGING_NOTE,
    MEMORY_CONFLICT_NOTE,
    MEMORY_RUMOR_DENIED_TAG,
    MEMORY_RETRACTED_EDGE_TAG,
    MEMORY_SUPERSEDED_EDGE_TAG,
    MEMORY_TIMELINE_ORDER_NOTE,
    MEMORY_RUMOR_UNCONFIRMED_TAG,
)
from gsuid_core.ai_core.memory.config import memory_config
from gsuid_core.ai_core.memory.privacy import is_assistant_episode
from gsuid_core.ai_core.memory.ingestion.algebra import _DANGLING_FACT_RE
from gsuid_core.ai_core.memory.retrieval.relevance import is_relevant

from .types import (
    Edge,
    Entity,
    Episode,
    RetrievalMeta,
    ThreadSummary,
    MemoryEventCue,
)
from .event_time import effective_event_at, event_at_from_text

_SINGLE_VALUE_PROFILE_SLOTS = frozenset({"residence", "job", "commute", "schedule", "car_plan"})

MemoryIntent = str
_UNTRUSTED_WRAP_OVERHEAD = len(wrap_untrusted("memory_recall", ""))
_POINT_LOOKUP_EP_BUDGET = 8000
_TS_MAX = 4_102_444_800.0

_TRIVIA_FACT_RE = re.compile(r"(提及|提到|询问|聊到|讨论|说起|谈到)")
_IDENTITY_FACT_KEYWORDS = ("本人是", "就是", "叫做", "别名")
_TEMPLATE_DATE_RE = re.compile(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}日?|\d{1,2}月\d{1,2}日")
_TEMPLATE_TIME_RE = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
_TEMPLATE_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_TEMPLATE_PUNCT_RE = re.compile(r"[\s，,。\.！!？\?：:；;、（）()\[\]【】「」『』\"'`~·—\-_]+")
_DIALOGUE_EP_CAP = 520
_DIALOGUE_FALLBACK_LINES = 4
_DIALOGUE_FALLBACK_CHARS = 320

_SENSITIVE_FACT_RE = re.compile(
    r"催婚|相亲|离婚|分手|出轨|怀孕|堕胎|"
    r"工资|薪资|月薪|年薪|收入|欠钱|欠款|负债|贷款|房贷|房租|"
    r"抑郁|焦虑症|生病|住院|确诊|病历|"
    r"住址|家庭地址|身份证|手机号|电话号|银行卡"
)

_EPISODE_STOP_WORDS = frozenset(
    {
        "今天",
        "昨天",
        "明天",
        "现在",
        "刚才",
        "如何",
        "怎样",
        "什么",
        "查查",
        "帮我",
        "一下",
        "问问",
        "可以",
        "没有",
        "一个",
        "很多",
        "觉得",
        "怎么",
    }
)


class PreferencePrompt(TypedDict):
    """注入 Prompt 的单条偏好规则。"""

    id: Optional[str]
    target_context: str
    preference_rule: str
    polarity: str
    is_correction: bool


def _get_sensitive_extra_terms() -> list[str]:
    from gsuid_core.ai_core.configs.ai_config import ai_config

    extra = ai_config.get_config("memory_sensitive_extra_terms").data
    if isinstance(extra, list):
        return [str(w).strip() for w in extra if str(w).strip()]
    return []


def _sensitive_fact_hit(fact: str, extra_terms: Sequence[str] = ()) -> bool:
    from gsuid_core.ai_core.content_guard import normalize_for_match

    normalized = normalize_for_match(fact)
    if _SENSITIVE_FACT_RE.search(normalized) or _SENSITIVE_FACT_RE.search(fact):
        return True
    return any(w in fact or w in normalized for w in extra_terms)


def fact_dedup_sig(fact: str) -> str:
    """规范化事实前 24 字指纹，供长期记忆块去重。"""
    return fact.strip().lower().replace(" ", "")[:24]


def _fact_mentions_speaker(edge: Edge, speaker_ids: set[str] | set[object]) -> bool:
    blob = f"{edge['source_name'] or ''}|{edge['fact'] or ''}"
    for sid in speaker_ids:
        s = str(sid).strip()
        if not s:
            continue
        if s.isdigit():
            if re.search(rf"(?<!\d){re.escape(s)}(?!\d)", blob):
                return True
        elif s in blob:
            return True
    return False


def coalesce_ts(edge: Edge) -> float:
    if "event_at_ts" in edge:
        event_ts = edge["event_at_ts"]
        if isinstance(event_ts, (int, float)) and event_ts > 0:
            return float(event_ts)
    valid = edge["valid_at_ts"]
    return float(valid) if valid else 0.0


def _ts_to_dt(ts: float | int | None) -> datetime | None:
    if not isinstance(ts, (int, float)) or ts <= 0 or ts > _TS_MAX:
        return None
    return to_display(float(ts)).replace(tzinfo=None)


def clock_utc_ts(now: datetime | None = None) -> float:
    """将可选检索/评测时钟折算为 UTC Unix 时间戳，缺省回落真实墙钟。"""
    if now is None:
        return time.time()
    utc_dt = now.astimezone(timezone.utc) if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return utc_dt.timestamp()


def _is_calendar_date_stamp(raw: str) -> bool:
    """识别纯日期或由日历日期序列化出的零点 naive 串，避免负时区偏移前一天。"""
    if "T" not in raw and " " not in raw and ":" not in raw:
        return True
    if len(raw) == 19 and raw.endswith("00:00:00") and raw[10] in (" ", "T"):
        return True
    return False


def format_episode_display_time(raw: str, *, now: datetime | None = None) -> tuple[str, datetime | None]:
    """把存储为 UTC 的 Episode valid_at 转为显示时区时间戳；纯日期不做偏移。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import parse_episode_valid_at

    body = (raw or "").strip()
    if not body:
        return "", None
    parsed = parse_episode_valid_at(body)
    if parsed is None:
        return body[:19].replace("T", " "), None
    if _is_calendar_date_stamp(body):
        return parsed.strftime("%Y-%m-%d"), parsed
    display_dt = to_display(parsed).replace(tzinfo=None)
    return display_dt.strftime("%Y-%m-%d %H:%M:%S"), display_dt


def _edge_date_prefix(e: Edge) -> str:
    """仅保留与主日期不同的补充日期标签，显式标明「提及/发生」避免模型二次推算。"""
    said = _ts_to_dt(e["valid_at_ts"] if "valid_at_ts" in e else None)
    if said is None:
        return ""
    said_str = said.strftime("%Y-%m-%d")
    stamp = coalesce_ts(e)
    stamp_str = to_display(stamp).strftime("%Y-%m-%d") if 0 < stamp <= _TS_MAX else ""
    parts: list[str] = []
    if said_str and said_str != stamp_str:
        parts.append(f"[提及:{said_str}] ")
    ev = event_at_from_text(e["fact"] or "", said)
    if ev.date() != said.date():
        ev_str = ev.strftime("%Y-%m-%d")
        if ev_str != stamp_str:
            parts.append(f"[发生:{ev_str}] ")
    return "".join(parts)


def _template_jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return (len(a & b) / union) if union else 0.0


def _extract_fact_anchors(pairs: Sequence[tuple[Edge, str]]) -> frozenset[str]:
    """从本轮入围核心事实抽取三级锚点词（完整实体名 + 去实体名后的显著词），防人名被拆成噪点二元组。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens

    anchors: set[str] = set()
    for edge, fact in pairs:
        body = fact
        for field_name in ("source_name", "target_name"):
            if field_name in edge:
                raw_name = str(edge[field_name] or "").strip()
                if len(raw_name) >= 2 and raw_name not in _EPISODE_STOP_WORDS:
                    anchors.add(raw_name.casefold())
                    body = body.replace(raw_name, " ")
        for tok in query_tokens(body):
            low = tok.casefold()
            if len(low) >= 2 and low not in _EPISODE_STOP_WORDS:
                anchors.add(low)
            if len(anchors) >= 32:
                return frozenset(anchors)
    return frozenset(anchors)


def _join_lines_budget(lines: Sequence[str], max_chars: int) -> str:
    taken = _take_lines(list(lines), max_chars, sep_len=1)
    if taken and len(taken[0]) > max_chars:
        return taken[0][: max(1, max_chars - 1)] + "…"
    return "\n".join(taken)


def _excerpt_dialogue_window(
    raw: str,
    *,
    query: str,
    speaker_anchors: frozenset[str],
    fact_anchors: frozenset[str],
    max_chars: int = _DIALOGUE_EP_CAP,
    radius: int = 2,
    fallback_tail_lines: int = _DIALOGUE_FALLBACK_LINES,
    fallback_max_chars: int = _DIALOGUE_FALLBACK_CHARS,
) -> str:
    """多行群聊片段的三级锚点行窗口裁剪；无命中回退末尾最新若干行。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens

    lines = [ln.rstrip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return raw[:max_chars]

    q_anchors = [tok.casefold() for tok in query_tokens(query) if len(tok) >= 2 and tok not in _EPISODE_STOP_WORDS]
    sp_anchors = [s.casefold() for s in speaker_anchors if len(s) >= 2]
    f_anchors = [f for f in fact_anchors if len(f) >= 2]

    scored: list[tuple[float, int]] = []
    for idx, ln in enumerate(lines):
        low = ln.casefold()
        score = 0.0
        q_hits = sum(1 for tok in q_anchors if tok in low)
        if q_hits:
            score += min(q_hits, 3) * 3.0
        if any(sp in low for sp in sp_anchors):
            score += 2.0
        f_score = sum(2.0 if len(tok) >= 4 else 1.0 for tok in f_anchors if tok in low)
        if f_score > 0.0:
            score += min(f_score, 8.0)
        if score > 0.0:
            scored.append((score, idx))

    if not scored:
        tail = lines[-fallback_tail_lines:]
        omitted = len(lines) > len(tail)
        budget = min(max_chars, fallback_max_chars)
        body = _join_lines_budget(tail, max(40, budget - (2 if omitted else 0)))
        return f"…\n{body}" if omitted and body else body

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    chosen_centers: list[int] = []
    for _, idx in scored:
        if all(abs(idx - c) > radius * 2 for c in chosen_centers):
            chosen_centers.append(idx)
            if len(chosen_centers) >= 2:
                break

    intervals: list[tuple[int, int]] = []
    for center in sorted(chosen_centers):
        lo = max(0, center - radius)
        hi = min(len(lines) - 1, center + radius)
        if intervals and lo <= intervals[-1][1] + 1:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], hi))
        else:
            intervals.append((lo, hi))

    out_lines: list[str] = []
    if intervals[0][0] > 0:
        out_lines.append("…")
    for pos, (lo, hi) in enumerate(intervals):
        if pos > 0:
            out_lines.append("…")
        out_lines.extend(lines[lo : hi + 1])
    if intervals[-1][1] < len(lines) - 1:
        out_lines.append("…")
    return _join_lines_budget(out_lines, max_chars)


def _complete_fact_subject(fact: str, source_name: str) -> str:
    fact = fact.strip()
    if not fact:
        return ""
    _identity = any(k in fact for k in _IDENTITY_FACT_KEYWORDS)
    if source_name and source_name not in fact and not _identity:
        subject = f"用户{source_name}" if source_name.isdigit() else source_name
        if subject not in fact:
            fact = f"{subject}{fact}"
    return fact


def compute_edge_confidence(mention_count: Optional[int], decay_score: Optional[float]) -> float:
    mc = mention_count if (mention_count and mention_count > 0) else 1
    corroboration = 1.0 - 0.5**mc
    decay = decay_score if decay_score is not None else 1.0
    decay = min(max(decay, 0.0), 1.0)
    return round(corroboration * decay, 4)


def _edge_stamp(edge: Edge) -> str:
    stamp = coalesce_ts(edge)
    if stamp <= 0 or stamp > _TS_MAX:
        return ""
    return f" · {to_display(stamp).strftime('%Y-%m-%d')}"


def _take_lines(items: list[str], budget: int, *, sep_len: int = 0) -> list[str]:
    out: list[str] = []
    used = 0
    for line in items:
        add = len(line) + (sep_len if out else 0)
        if used + add > budget and out:
            break
        out.append(line)
        used += add
    return out


def _take_even_lines(items: list[str], budget: int) -> list[str]:
    if not items:
        return []
    if sum(len(x) for x in items) <= budget:
        return list(items)
    share = max(1, budget // len(items))
    out: list[str] = []
    used = 0
    for line in items:
        text = line if len(line) <= share else line[:share]
        if used + len(text) > budget and out:
            break
        out.append(text)
        used += len(text)
    return out


def _take_uniform_span_lines(items: list[str], budget: int) -> list[str]:
    """全时段均匀采样（二分中点优先），保留起、中、终各段而不砍掉中段。"""
    n = len(items)
    if n == 0:
        return []
    if sum(len(x) for x in items) <= budget:
        return list(items)
    order: list[int] = [0]
    if n > 1:
        order.append(n - 1)
    queue: list[tuple[int, int]] = [(0, n - 1)] if n > 2 else []
    q_idx = 0
    while q_idx < len(queue):
        lo, hi = queue[q_idx]
        q_idx += 1
        mid = (lo + hi) // 2
        if mid > lo and mid < hi:
            order.append(mid)
            if mid - lo > 1:
                queue.append((lo, mid))
            if hi - mid > 1:
                queue.append((mid, hi))
    keep: set[int] = set()
    used = 0
    for idx in order:
        ln = len(items[idx])
        if used + ln > budget and keep:
            continue
        keep.add(idx)
        used += ln
    return [items[k] for k in range(n) if k in keep]


_POLARITY_CHANGE_MARKERS: tuple[str, ...] = (
    "不要",
    "不用",
    "不能",
    "不可",
    "别",
    "勿",
    "禁止",
    "严禁",
    "避免",
    "不再",
    "没去",
    "不去",
    "没有",
    "取消",
    "放弃",
    "撤销",
    "撤回",
    "退掉",
    "改去",
    "改为",
    "换成",
    "作废",
    "不",
    "never",
    "don't",
    "dont",
    "avoid",
    "cancel",
    "no ",
)
_EP_STAMP_PREFIX_RE = re.compile(r"^(?:\[\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\]\s*)+")
_EP_TAG_PREFIX_RE = re.compile(r"^(?:\[(?:群:[^\]]+|我此前说过|发生\s+[^\]]+|已撤回[^\]]*|已更新[^\]]*)\]\s*)+")
_EP_SPEAKER_PREFIX_RE = re.compile(
    r"^\s*[^\n:：]{1,60}?(?:\((?:用户ID[:：])?[0-9A-Za-z_.-]{1,64}\))?\s*(?:->\s*回复[^\n:：]*|@[^\n:：]*)?[:：]\s*"
)


def _has_polarity_marker(text: str) -> bool:
    low = (text or "").casefold()
    return any(m in low for m in _POLARITY_CHANGE_MARKERS)


def _strip_dates_times(text: str) -> str:
    body = _TEMPLATE_DATE_RE.sub("", text.casefold())
    return _TEMPLATE_TIME_RE.sub("", body)


def is_safe_near_duplicate(a: str, b: str, *, jaccard_floor: float = 0.78) -> bool:
    """唯一安全去重判定：极性/状态变更词不一致绝不合并，数值须一致且高重合。"""
    sa = (a or "").strip()
    sb = (b or "").strip()
    if not sa or not sb:
        return False
    if _has_polarity_marker(sa) != _has_polarity_marker(sb):
        return False
    no_dt_a = _strip_dates_times(sa)
    no_dt_b = _strip_dates_times(sb)
    norm_a = _TEMPLATE_PUNCT_RE.sub("", no_dt_a)
    norm_b = _TEMPLATE_PUNCT_RE.sub("", no_dt_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    if _TEMPLATE_NUM_RE.findall(no_dt_a) != _TEMPLATE_NUM_RE.findall(no_dt_b):
        return False
    if len(norm_a) < 6 or len(norm_b) < 6:
        return False
    ga = frozenset(norm_a[i : i + 2] for i in range(len(norm_a) - 1))
    gb = frozenset(norm_b[i : i + 2] for i in range(len(norm_b) - 1))
    return _template_jaccard(ga, gb) >= jaccard_floor


def _strip_episode_message_prefix(raw: str) -> str:
    body = (raw or "").strip()
    body = _EP_STAMP_PREFIX_RE.sub("", body)
    body = _EP_TAG_PREFIX_RE.sub("", body)
    body = _EP_SPEAKER_PREFIX_RE.sub("", body)
    return body.strip()


def episode_in_thread_view(raw: str, thread_view_text: str) -> bool:
    """若记忆片段单条正文已原样出现在本轮线程视图中，则跳过以防同轮复读。"""
    if not thread_view_text or not raw:
        return False
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) != 1:
        return False
    body = _strip_episode_message_prefix(lines[0])
    return len(body) >= 6 and body in thread_view_text


def _dedup_episodes_keep_newest(episodes: list[Episode]) -> list[Episode]:
    """用 is_safe_near_duplicate 去重片段；真重复保留 valid_at 最新者（平手留更长）。"""
    kept: list[Episode] = []
    for ep in episodes:
        cur_raw = (ep["content"] or "").strip()
        if not cur_raw:
            continue
        cur_ts = (ep["valid_at"] or "").strip()
        merged_idx = -1
        for idx, prev in enumerate(kept):
            prev_raw = (prev["content"] or "").strip()
            if is_safe_near_duplicate(cur_raw, prev_raw):
                merged_idx = idx
                prev_ts = (prev["valid_at"] or "").strip()
                if (cur_ts, len(cur_raw)) > (prev_ts, len(prev_raw)):
                    kept[idx] = ep
                break
        if merged_idx < 0:
            kept.append(ep)
    return kept


def _episode_relevance_scores(ep: Episode) -> tuple[float | None, float | None]:
    rr = float(ep["rerank_score"]) if "rerank_score" in ep else None
    if "dense_score" in ep:
        return float(ep["dense_score"]), rr
    if "score" in ep:
        sc = float(ep["score"])
        # RRF 融合分在 ~0.01..0.05 区间，不是余弦分；>0.1 视为直传相似度分（如测试夹具）。
        if sc > 0.1:
            return sc, rr
    return None, rr


def _filter_point_lookup_episodes(
    episodes: list[Episode],
    query: str,
    *,
    direct_hit_cap: int = 6,
    relevance_floor: float | None = None,
    speaker_names: Sequence[str] = (),
    persona_surfaces: Sequence[str] = (),
    rerank_calibrator: Callable[[float], float] | None = None,
) -> list[Episode]:
    """点查统一走 is_relevant 相关度门 + 安全去重，无命中返回空列表。"""
    if not episodes:
        return []
    if not query.strip():
        return _dedup_episodes_keep_newest(episodes)[:direct_hit_cap]
    from gsuid_core.ai_core.memory.retrieval.lexical_cover import is_ingested_document_episode
    from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import is_fact_sheet

    passed: list[Episode] = []
    for ep in episodes:
        raw = ep["content"] or ""
        if is_fact_sheet(ep) or is_ingested_document_episode(raw):
            passed.append(ep)
            continue
        dense_sc, rerank_sc = _episode_relevance_scores(ep)
        if rerank_sc is not None and rerank_calibrator is not None:
            rerank_sc = rerank_calibrator(rerank_sc)
        if is_relevant(
            query=query,
            text=raw,
            dense_score=dense_sc,
            rerank_score=rerank_sc,
            floor=relevance_floor,
            speaker_names=speaker_names,
            persona_surfaces=persona_surfaces,
        ):
            passed.append(ep)
    return _dedup_episodes_keep_newest(passed)[:direct_hit_cap]


@dataclass
class MemoryContext:
    episodes: list[Episode] = field(default_factory=list)
    entities: list[Entity] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    events: list[MemoryEventCue] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    preferences: list[PreferencePrompt] = field(default_factory=list)
    retrieval_meta: RetrievalMeta = field(
        default_factory=lambda: RetrievalMeta(s1_episodes=0, s2_episodes=0, scope_keys=[])
    )
    retrieval_paths: list[list[dict[str, object]]] = field(default_factory=list)
    threads: list[ThreadSummary] = field(default_factory=list)
    temporal_mode: bool = False
    time_range: Optional[tuple[datetime, datetime]] = None
    seed_ids: list[str] = field(default_factory=list)
    session_scores: dict[str, float] = field(default_factory=dict)
    low_evidence: bool = False
    order_stages: list[Episode] = field(default_factory=list)
    pool_ids: list[str] = field(default_factory=list)
    inject_ids: list[str] = field(default_factory=list)
    injected_edge_ids: list[str] = field(default_factory=list)
    skeleton_ids: list[str] = field(default_factory=list)
    covered: bool = False
    cover_ids: frozenset[str] = field(default_factory=frozenset)
    asker_id: str = ""
    is_private: bool = False
    reserved_episodes: list[Episode] = field(default_factory=list)
    memory_intent: MemoryIntent = "point_latest"

    def _render_events_block(self, intent: str) -> str | None:
        if not self.events or intent not in ("timeline_order", "broad_summary"):
            return None
        from gsuid_core.ai_core.memory.privacy import prefix_group_tag

        ev_lines: list[str] = []
        for ev in self.events[:16]:
            src = ev["source"] if "source" in ev else ""
            if src not in ("llm", "milestone"):
                continue
            stamp = (ev["stated_at"] or ev["event_at"] or "")[:10]
            ev_sk = ev["scope_key"] if "scope_key" in ev else ""
            ev_sum = prefix_group_tag(ev_sk, ev["summary"]) if self.is_private else ev["summary"]
            ev_lines.append(f"{len(ev_lines) + 1}. {stamp} · {ev_sum}")
        if not ev_lines:
            return None
        return "【事件线索】\n" + "\n".join(ev_lines)

    def _render_preferences_block(self, max_chars: int) -> Optional[str]:
        if not self.preferences:
            return None
        pref_budget = int(max_chars * memory_config.preference_inject_budget_ratio)
        pref_lines: list[str] = []
        for p in self.preferences[: memory_config.preference_max_inject]:
            rule = (p["preference_rule"] if "preference_rule" in p else "").strip()
            if not rule:
                continue
            ctx_tag = (p["target_context"] if "target_context" in p else "") or ""
            tag = f"[{ctx_tag}] " if ctx_tag and ctx_tag != "general" else ""
            mark = "（纠正过）" if (p["is_correction"] if "is_correction" in p else False) else ""
            pref_lines.append(f"• {tag}{rule}{mark}")
        taken = _take_lines(pref_lines, pref_budget)
        if not taken:
            return None
        return (
            "【用户偏好/纠错 - 须严格遵守】"
            "（各规则按其触发条件适用；未写明条件的按字面最小范围理解，不扩大化）\n" + "\n".join(taken)
        )

    def _render_threads_block(
        self,
        max_chars: int,
        intent: str,
        *,
        query: str = "",
        speaker_names: Sequence[str] = (),
        persona_surfaces: Sequence[str] = (),
    ) -> str | None:
        if not self.threads or intent != "broad_summary":
            return None
        from gsuid_core.ai_core.memory.retrieval.relevance import extract_query_content_tokens

        thread_budget = int(max_chars * 0.18)
        # 泛问（如「最近在聊什么」）抽不出实词，直接列出活跃故事线；指定主题时再按相关度过滤。
        has_topic_tokens = bool(
            query.strip()
            and extract_query_content_tokens(
                query,
                speaker_names=speaker_names,
                persona_surfaces=persona_surfaces,
            )
        )
        lines: list[str] = []
        for th in self.threads[:6]:
            title = (th["title"] if "title" in th else "").strip()
            summary = (th["summary"] if "summary" in th else "").strip()
            if not title and not summary:
                continue
            if has_topic_tokens and not is_relevant(
                query=query,
                text=f"{title} {summary}",
                speaker_names=speaker_names,
                persona_surfaces=persona_surfaces,
            ):
                continue
            status = th["status"] if "status" in th else "active"
            stamp = (th["last_active_at"] if "last_active_at" in th else "")[:10]
            meta = f"{status}·{stamp}" if stamp else status
            body = f"{title}：{summary}" if (title and summary) else (title or summary)
            lines.append(f"• [{meta}] {body[:140]}")
        taken = _take_lines(lines, thread_budget)
        if not taken:
            return None
        return "【故事线主轴】\n" + "\n".join(taken)

    def _render_edges_block(
        self,
        max_chars: int,
        intent: str,
        priority_speakers: Optional[set[str] | set[object]],
        current_speaker_ids: Optional[set[str] | set[object]],
        query: str,
        *,
        now: datetime | None = None,
        relevance_floor: float | None = None,
        dense_only_floor: float | None = None,
        max_facts: int | None = None,
        facts_header: str | None = None,
        speaker_names: Sequence[str] = (),
        persona_surfaces: Sequence[str] = (),
    ) -> tuple[str | None, frozenset[str]]:
        if not self.edges:
            return None, frozenset()
        fact_budget = int(max_chars * (0.15 if intent == "timeline_order" else 0.45))
        edges = list(self.edges[: memory_config.search_edge_count])

        now_ts = clock_utc_ts(now)

        def _edge_rank(e: Edge) -> tuple[int, int, float, float]:
            is_trivia = 1 if _TRIVIA_FACT_RE.search(e["fact"] or "") else 0
            state = e["resolution_state"] if "resolution_state" in e else "active"
            is_staging = 1 if state == "staging" else 0
            score = float(e["score"]) if "score" in e and e["score"] else 0.0
            ts = coalesce_ts(e)
            age_days = max(0.0, (now_ts - ts) / 86400.0) if ts > 0 and now_ts > 0 else 999.0
            recency_boost = 0.04 if age_days <= 2.0 else (0.02 if age_days <= 7.0 else 0.0)
            speaker_boost = 0.03 if (priority_speakers and e["source_name"] in priority_speakers) else 0.0
            return (is_trivia, is_staging, -round(score + recency_boost + speaker_boost, 3), -ts)

        if intent == "timeline_order":
            edges.sort(key=coalesce_ts)
        elif intent == "version_diff":
            edges.sort(key=lambda e: e["valid_at_ts"] or 0.0)
        else:
            edges.sort(key=_edge_rank)

        from gsuid_core.ai_core.memory.retrieval.lexical_query import looks_like_sum_query, looks_like_count_query

        keep_versions = intent == "version_diff"
        allow_template_fold = not (
            keep_versions
            or intent == "timeline_order"
            or looks_like_count_query(query)
            or looks_like_sum_query(query, memory_intent=intent)
        )
        extra_sensitive = _get_sensitive_extra_terms()

        # 收集矛盾边及其配对边 ID：仅当矛盾对中至少一条与本轮相关时成对保留。
        partner_map: dict[str, str] = {}
        contradicted_ids: set[str] = set()
        for e in edges:
            eid = e["id"]
            st = e["resolution_state"] if "resolution_state" in e else "active"
            cid = e["contradicts_edge_id"] if "contradicts_edge_id" in e and e["contradicts_edge_id"] else ""
            if st == "contradicted":
                if eid:
                    contradicted_ids.add(eid)
                if cid:
                    contradicted_ids.add(cid)
                    if eid:
                        partner_map[eid] = cid
                        partner_map.setdefault(cid, eid)

        def _edge_is_relevant(edge: Edge, fact_text: str) -> bool:
            edge_rerank = float(edge["rerank_score"]) if "rerank_score" in edge else None
            if "dense_score" in edge:
                edge_dense: float | None = float(edge["dense_score"])
            elif "score" in edge and float(edge["score"]) > 0.0:
                edge_dense = float(edge["score"])
            else:
                edge_dense = None
            s_name = str(edge["source_name"] or "") if "source_name" in edge else ""
            t_name = str(edge["target_name"] or "") if "target_name" in edge else ""
            edge_blob = f"{s_name} {t_name} {fact_text}".strip()
            return is_relevant(
                query=query,
                text=edge_blob,
                dense_score=edge_dense,
                rerank_score=edge_rerank,
                floor=relevance_floor,
                dense_only_floor=dense_only_floor,
                speaker_names=speaker_names,
                persona_surfaces=persona_surfaces,
            )

        has_query = bool(query.strip())
        relevant_conflict_ids: set[str] = set()
        if has_query and contradicted_ids:
            for e in edges:
                eid = e["id"]
                state = e["resolution_state"] if "resolution_state" in e else "active"
                if not ((eid and eid in contradicted_ids) or state == "contradicted"):
                    continue
                if state == "retracted" and not keep_versions:
                    continue
                invalid_at = e["invalid_at_ts"]
                if invalid_at and invalid_at < now_ts and not keep_versions:
                    continue
                expired_at = e["expired_at_ts"] if "expired_at_ts" in e else None
                if expired_at and expired_at < now_ts and not keep_versions:
                    continue
                fact_text = _complete_fact_subject(e["fact"], e["source_name"])
                if not fact_text or _DANGLING_FACT_RE.search(fact_text):
                    continue
                if _edge_is_relevant(e, fact_text) and eid:
                    relevant_conflict_ids.add(eid)
                    if eid in partner_map:
                        relevant_conflict_ids.add(partner_map[eid])

        eligible: list[tuple[Edge, str]] = []
        eligible_by_id: dict[str, tuple[Edge, str]] = {}
        seen_facts: set[str] = set()

        for e in edges:
            eid = e["id"]
            state = e["resolution_state"] if "resolution_state" in e else "active"
            if state == "retracted" and not keep_versions:
                continue
            invalid_at = e["invalid_at_ts"]
            if invalid_at and invalid_at < now_ts and not keep_versions:
                continue
            expired_at = e["expired_at_ts"] if "expired_at_ts" in e else None
            if expired_at and expired_at < now_ts and not keep_versions:
                continue
            is_conflict_member = bool(eid and eid in contradicted_ids) or state == "contradicted"
            if e["weight"] < memory_config.min_edge_weight and not is_conflict_member:
                continue
            fact = _complete_fact_subject(e["fact"], e["source_name"])
            if not fact or _DANGLING_FACT_RE.search(fact):
                continue
            if has_query:
                if is_conflict_member:
                    if eid:
                        if eid not in relevant_conflict_ids:
                            continue
                    elif not _edge_is_relevant(e, fact):
                        continue
                elif not _edge_is_relevant(e, fact):
                    continue
            if _sensitive_fact_hit(fact, extra_sensitive) and not (
                current_speaker_ids and _fact_mentions_speaker(e, current_speaker_ids)
            ):
                continue
            sig = fact_dedup_sig(fact)
            if not is_conflict_member and sig in seen_facts:
                continue
            if not is_conflict_member and allow_template_fold:
                ts_cur = coalesce_ts(e)
                dup_idx = -1
                for idx, (prev_e, prev_fact) in enumerate(eligible):
                    if is_safe_near_duplicate(fact, prev_fact):
                        dup_idx = idx
                        if (ts_cur, len(fact)) > (coalesce_ts(prev_e), len(prev_fact)):
                            eligible[idx] = (e, fact)
                            seen_facts.add(sig)
                            if eid:
                                eligible_by_id[eid] = (e, fact)
                        break
                if dup_idx >= 0:
                    continue
            seen_facts.add(sig)
            eligible.append((e, fact))
            if eid:
                eligible_by_id[eid] = (e, fact)

        def _single_slot_key(edge_item: Edge) -> tuple[str, str] | None:
            st = edge_item["resolution_state"] if "resolution_state" in edge_item else "active"
            sk_s = (
                str(edge_item["slot_key"]).strip().lower() if "slot_key" in edge_item and edge_item["slot_key"] else ""
            )
            src_k = (
                str(edge_item["source_id"])
                if "source_id" in edge_item and edge_item["source_id"]
                else (str(edge_item["source_name"]) if "source_name" in edge_item else "")
            )
            ek_s = str(edge_item["edge_kind"]) if "edge_kind" in edge_item else ""
            if (
                st == "active"
                and sk_s in _SINGLE_VALUE_PROFILE_SLOTS
                and src_k
                and edge_item["id"]
                and ek_s in ("", "attribute")
            ):
                return (src_k, sk_s)
            return None

        def _slot_order_key(edge_item: Edge) -> tuple[float, int, float, str]:
            t_idx = int(edge_item["turn_index"]) if "turn_index" in edge_item else 0
            return (float(edge_item["valid_at_ts"] or 0.0), t_idx, coalesce_ts(edge_item), edge_item["id"])

        newest_by_slot: dict[tuple[str, str], tuple[Edge, str]] = {}
        for pair in eligible:
            skey = _single_slot_key(pair[0])
            if skey is None:
                continue
            if skey not in newest_by_slot or _slot_order_key(pair[0]) > _slot_order_key(newest_by_slot[skey][0]):
                newest_by_slot[skey] = pair

        ordered_pairs: list[tuple[Edge, str]] = []
        emitted_ids: set[str] = set()
        max_inject = max_facts if max_facts is not None else memory_config.fact_max_inject
        for e, fact in eligible:
            eid = e["id"]
            if eid and eid in emitted_ids:
                continue
            if len(ordered_pairs) >= max_inject:
                break
            ordered_pairs.append((e, fact))
            if eid:
                emitted_ids.add(eid)
                pid = partner_map[eid] if eid in partner_map else ""
                if pid and pid in eligible_by_id and pid not in emitted_ids:
                    ordered_pairs.append(eligible_by_id[pid])
                    emitted_ids.add(pid)
                # 单值槽位若先入选旧边，把 eligible 中同槽最新边一并拉入配对，防新边排在截断线外被丢弃。
                skey = _single_slot_key(e)
                if skey is not None and skey in newest_by_slot:
                    newest_pair = newest_by_slot[skey]
                    neid = newest_pair[0]["id"]
                    if neid and neid not in emitted_ids:
                        ordered_pairs.append(newest_pair)
                        emitted_ids.add(neid)

        # 仅对单值可变状态槽位的多条活跃属性边按时间倒序相邻排布并标「最新/较早」，避免误伤多值偏好/持有物。
        slot_groups: dict[tuple[str, str], list[str]] = {}
        for e, _ in ordered_pairs:
            skey = _single_slot_key(e)
            if skey is not None:
                slot_groups.setdefault(skey, []).append(e["id"])
        slot_version_tag: dict[str, str] = {}
        multi_slot_keys = {k for k, v in slot_groups.items() if len(v) >= 2}
        if multi_slot_keys:
            by_eid = {e["id"]: (e, f) for e, f in ordered_pairs if e["id"]}
            sorted_groups: dict[tuple[str, str], list[str]] = {}
            eid_to_group: dict[str, tuple[str, str]] = {}
            for gkey in multi_slot_keys:
                g_eids = sorted(
                    slot_groups[gkey],
                    key=lambda x: _slot_order_key(by_eid[x][0]) if x in by_eid else (0.0, 0, 0.0, x),
                    reverse=True,
                )
                sorted_groups[gkey] = g_eids
                for idx_g, geid in enumerate(g_eids):
                    slot_version_tag[geid] = "[最新] " if idx_g == 0 else "[较早] "
                    eid_to_group[geid] = gkey
            reordered_pairs: list[tuple[Edge, str]] = []
            emitted_groups: set[tuple[str, str]] = set()
            for pair in ordered_pairs:
                peid = pair[0]["id"]
                if peid and peid in eid_to_group:
                    gkey = eid_to_group[peid]
                    if gkey not in emitted_groups:
                        emitted_groups.add(gkey)
                        for geid in sorted_groups[gkey]:
                            if geid in by_eid:
                                reordered_pairs.append(by_eid[geid])
                else:
                    reordered_pairs.append(pair)
            ordered_pairs = reordered_pairs

        fact_lines: list[str] = []
        has_conflict = False
        has_staging = False
        for i, (e, fact) in enumerate(ordered_pairs, start=1):
            state = e["resolution_state"] if "resolution_state" in e else "active"
            mark = ""
            if "scope_key" in e and e["scope_key"].startswith("self:"):
                mark = "[自我经历] "
            if e["id"] and e["id"] in slot_version_tag:
                mark += slot_version_tag[e["id"]]
            if state == "contradicted" or (e["id"] and e["id"] in contradicted_ids):
                has_conflict = True
                mark += MEMORY_RUMOR_DENIED_TAG
            elif state == "staging":
                has_staging = True
                mark += MEMORY_RUMOR_UNCONFIRMED_TAG
            elif state == "retracted" and keep_versions:
                mark += MEMORY_RETRACTED_EDGE_TAG
            elif state == "superseded" and keep_versions:
                mark += MEMORY_SUPERSEDED_EDGE_TAG

            is_id = any(k in fact for k in _IDENTITY_FACT_KEYWORDS)
            dt_prefix = _edge_date_prefix(e)
            id_tag = "（记忆·待证）" if is_id else ""
            if self.is_private and "scope_key" in e and e["scope_key"].startswith("group:"):
                from gsuid_core.ai_core.memory.privacy import prefix_group_tag

                rendered_fact = prefix_group_tag(e["scope_key"], fact)
            else:
                rendered_fact = fact
            fact_lines.append(f"• [记录 #{i}{_edge_stamp(e)}] {dt_prefix}{mark}{id_tag}{rendered_fact}")

        taken = _take_lines(fact_lines, fact_budget)
        if not taken:
            return None, frozenset()
        emitted_pairs = ordered_pairs[: len(taken)]
        self.injected_edge_ids = [e["id"] for e, _ in emitted_pairs if e["id"]]
        fact_anchors = _extract_fact_anchors(emitted_pairs)
        header = facts_header or "【核心事实 - 与当前问题相关】"
        if intent == "timeline_order":
            header += MEMORY_TIMELINE_ORDER_NOTE
        if has_conflict:
            header += MEMORY_CONFLICT_NOTE
        if has_staging:
            header += MEMORY_STAGING_NOTE
        return header + "\n" + "\n".join(taken), fact_anchors

    def _format_episode_lines(
        self,
        items: list[Episode],
        *,
        self_mark: bool,
        ep_cap: int,
        doc_cap: int,
        query: str,
        intent: str,
        now: datetime | None = None,
        speaker_anchors: frozenset[str] = frozenset(),
        fact_anchors: frozenset[str] = frozenset(),
    ) -> list[str]:
        from gsuid_core.ai_core.register import service_changed_at
        from gsuid_core.ai_core.memory.retrieval.lexical_cover import is_ingested_document_episode
        from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import is_fact_sheet, parse_episode_valid_at

        dated: list[str] = []
        undated: list[str] = []
        seen_content: set[str] = set()
        for ep in items:
            raw = (ep["content"] or "").strip()
            if len(raw) < 4:
                continue
            if self_mark:
                ep_ts = parse_episode_valid_at(ep["valid_at"] or "")
                if ep_ts is not None and any(
                    svc in raw and ep_ts.replace(tzinfo=timezone.utc).timestamp() < changed
                    for svc, changed in service_changed_at.items()
                ):
                    continue
            if "[决策结论]" in raw or "决策：走 " in raw:
                continue
            key = raw[:80]
            if key in seen_content:
                continue
            seen_content.add(key)
            prefix = "[我此前说过] " if self_mark else ""
            grp_prefix = ""
            if self.is_private and "scope_key" in ep and ep["scope_key"].startswith("group:"):
                from gsuid_core.ai_core.memory.privacy import parse_group_from_scope

                ep_gid = parse_group_from_scope(ep["scope_key"])
                if ep_gid:
                    grp_prefix = f"[群:{ep_gid}] "
            shown = raw[:ep_cap]
            if is_ingested_document_episode(raw):
                undated.append(f"{grp_prefix}{prefix}{raw[:doc_cap]}")
                continue
            if is_fact_sheet(ep):
                shown = raw[:doc_cap]
            elif is_assistant_episode(raw) and len(raw) > ep_cap:
                from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import (
                    excerpt_keep_numbers,
                    excerpt_around_ordinal,
                )

                shown = excerpt_around_ordinal(raw, query, ep_cap)
                if not shown:
                    shown = excerpt_keep_numbers(raw, ep_cap)
            elif "\n" in raw and len(raw) > ep_cap:
                shown = _excerpt_dialogue_window(
                    raw,
                    query=query,
                    speaker_anchors=speaker_anchors,
                    fact_anchors=fact_anchors,
                    max_chars=ep_cap,
                )
            if intent == "broad_summary" and is_assistant_episode(raw):
                from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import excerpt_around_tokens

                shown = excerpt_around_tokens(raw, query, 480) or shown
            retract_prefix = ep["retraction_note"] if "retraction_note" in ep and ep["retraction_note"] else ""
            ts, said = format_episode_display_time(ep["valid_at"] or "", now=now)
            if ts:
                stamp = f"[{ts}] "
                if said is not None:
                    ev = event_at_from_text(raw, said)
                    if ev.date() != said.date():
                        stamp += f"[发生 {ev.strftime('%Y-%m-%d')}] "
                dated.append(f"{retract_prefix}{stamp}{grp_prefix}{prefix}{shown}")
            else:
                undated.append(f"{retract_prefix}{grp_prefix}{prefix}{shown}")
        return dated + undated

    def _split_episode_buckets(
        self,
        query: str,
        now: datetime | None,
    ) -> tuple[list[Episode], list[Episode], list[Episode]]:
        from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens, token_in_text
        from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import parse_episode_valid_at

        eps = list(self.episodes)
        q_toks = query_tokens(query) if query else []
        self_eps = [
            e
            for e in eps
            if (e["scope_key"] or "").startswith("self:")
            and (not q_toks or any(token_in_text(t, e["content"] or "") for t in q_toks))
        ]
        other_eps = [e for e in eps if not (e["scope_key"] or "").startswith("self:")]

        # 生产（now=None）与 aware 时钟统一折成 UTC 对减；合成 naive 时钟直接对减 UTC。
        if now is None:
            clock_utc: datetime | None = datetime.now(timezone.utc)
        elif now.tzinfo is not None:
            clock_utc = now.astimezone(timezone.utc)
        else:
            clock_utc = None

        recent_self: list[Episode] = []
        old_self: list[Episode] = []
        for ep in self_eps:
            ep_utc = parse_episode_valid_at(ep["valid_at"] or "")
            recent = False
            if ep_utc is not None:
                if clock_utc is not None:
                    delta_s = (clock_utc - ep_utc.replace(tzinfo=timezone.utc)).total_seconds()
                else:
                    assert now is not None
                    delta_s = (now - ep_utc).total_seconds()
                recent = 0 <= delta_s <= 2 * 3600
            if recent:
                recent_self.append(ep)
            else:
                old_self.append(ep)
        return other_eps, recent_self, old_self

    def _render_episodes_section(
        self,
        *,
        max_chars: int,
        ep_budget: int,
        intent: str,
        query: str,
        now: datetime | None,
        speaker_anchors: frozenset[str] = frozenset(),
        fact_anchors: frozenset[str] = frozenset(),
        relevance_floor: float | None = None,
        recent_thread_text: str = "",
        speaker_names: Sequence[str] = (),
        persona_surfaces: Sequence[str] = (),
    ) -> tuple[str | None, str | None, str | None]:
        """返回 (顺序骨架块, 值演进块, 主对话片段块) 三个可选片段。"""
        from gsuid_core.ai_core.memory.retrieval.event_time import query_only_item_cap
        from gsuid_core.ai_core.memory.retrieval.lexical_pack import (
            pack_order_dialogue,
            format_order_skeleton,
            apply_query_episode_pack,
            collapse_document_episodes,
        )
        from gsuid_core.ai_core.memory.retrieval.lexical_query import (
            looks_like_set_query,
            looks_like_sum_query,
            looks_like_count_query,
            wants_parallel_document_coverage,
        )
        from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import is_fact_sheet

        cross_session = (
            intent in ("timeline_order", "broad_summary")
            or looks_like_count_query(query)
            or looks_like_sum_query(query, memory_intent=intent)
        )
        other_eps, recent_self, old_self = self._split_episode_buckets(query, now)

        self_budget = 0 if (cross_session or not old_self) else min(int(max_chars * 0.10), max(0, ep_budget // 5))
        recent_budget = 0 if (cross_session or not recent_self) else min(int(ep_budget * 0.25), 400)
        other_budget = max(0, ep_budget - self_budget - recent_budget)
        ep_cap = min(max_chars, 480 if (self.temporal_mode or intent == "timeline_order") else _DIALOGUE_EP_CAP)
        parallel_q = wants_parallel_document_coverage(query, memory_intent=intent) or self.covered
        doc_cap = (
            max_chars
            if (parallel_q or looks_like_set_query(query, memory_intent=intent))
            else min(max_chars, max(ep_cap, 1200))
        )

        if self.temporal_mode and self.time_range is not None:
            t0_raw, t1_raw = self.time_range
            t0 = t0_raw.replace(tzinfo=None) if t0_raw.tzinfo is not None else t0_raw
            t1 = t1_raw.replace(tzinfo=None) if t1_raw.tzinfo is not None else t1_raw

            def _in_win(ep: Episode) -> bool:
                _, dt = format_episode_display_time(ep["valid_at"] or "", now=now)
                return dt is not None and t0 <= dt < t1

            # 窗内优先前置，窗外后置保底，避免时间窗预估偏差导致证据硬丢失
            other_eps = [e for e in other_eps if _in_win(e)] + [e for e in other_eps if not _in_win(e)]

        if intent in ("timeline_order", "broad_summary"):
            ep_cap = min(max_chars, 480 if not self.covered else max(ep_cap, 1200))
        haystack = list(other_eps)

        if self.covered:
            packed = list(haystack)
            cover_first = [ep for ep in packed if "id" in ep and str(ep["id"]) in self.cover_ids]
            rest_pack = [ep for ep in packed if "id" not in ep or str(ep["id"]) not in self.cover_ids]
            packed = cover_first + rest_pack
        else:
            wide_pack = cross_session or looks_like_set_query(query, memory_intent=intent) or parallel_q
            pack_cap = max_chars if wide_pack else _POINT_LOOKUP_EP_BUDGET
            packed = apply_query_episode_pack(
                haystack,
                query,
                temporal_mode=self.temporal_mode,
                time_range=self.time_range,
                char_budget=min(other_budget, pack_cap),
                asker_id=self.asker_id,
                memory_intent=intent,
            )

        if looks_like_set_query(query, memory_intent=intent):
            packed = collapse_document_episodes(packed)
        if cross_session:
            packed = packed[:60]
        if intent in ("timeline_order", "broad_summary"):
            sheet_tail = [e for e in packed if is_fact_sheet(e)]
            core_packed = [e for e in packed if not is_fact_sheet(e)]
            core_packed.sort(key=lambda ep: effective_event_at(ep, display_now=now, localize=True))
            packed = core_packed + sheet_tail

        skeleton_block: str | None = None
        if intent == "timeline_order":
            non_sheet_packed = [e for e in packed if not is_fact_sheet(e)]
            stage_eps = (
                self.order_stages
                if self.order_stages and len(self.order_stages) >= len(non_sheet_packed)
                else non_sheet_packed
            )
            skel = format_order_skeleton(stage_eps, query=query, now=now, localize=True)
            self.skeleton_ids = [e["id"] for e in stage_eps if "id" in e]
            if skel:
                skeleton_block = (
                    "【事件顺序（按时间）】"
                    "（Chronological event sequence; answer strictly following this order）：\n" + "\n".join(skel)
                )
                other_budget = max(0, other_budget - len(skeleton_block) - 2)
            n = query_only_item_cap(query) or len(skel)
            dial_n = max(n * 2, min(n * 3, 24)) if n else 16
            packed = pack_order_dialogue(haystack, query, dial_n)
            self.inject_ids = [e["id"] for e in packed if "id" in e]

        if not self.inject_ids:
            self.inject_ids = [e["id"] for e in packed if "id" in e]

        if recent_thread_text:
            packed = [e for e in packed if not episode_in_thread_view(e["content"] or "", recent_thread_text)]
            recent_self = [e for e in recent_self if not episode_in_thread_view(e["content"] or "", recent_thread_text)]

        user_eps = [e for e in packed if not is_assistant_episode(e["content"] or "")]
        asst_eps = [e for e in packed if is_assistant_episode(e["content"] or "")]

        reserved_block_out: str | None = None
        if (
            self.reserved_episodes
            and intent == "version_diff"
            and not looks_like_count_query(query)
            and not looks_like_sum_query(query, memory_intent=intent)
        ):
            from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import render_value_timeline

            reserve_budget = min(3600, max(0, other_budget // 2))
            reserved_block = render_value_timeline(self.reserved_episodes, query, reserve_budget, now=now)
            if reserved_block:
                reserved_block_out = reserved_block
                other_budget = max(0, other_budget - len(reserved_block) - 2)
                reserved_ids = {ep["id"] for ep in self.reserved_episodes if "id" in ep}
                user_eps = [ep for ep in user_eps if "id" not in ep or ep["id"] not in reserved_ids]

        def _fmt(eps: list[Episode], *, self_mark: bool) -> list[str]:
            return self._format_episode_lines(
                eps,
                self_mark=self_mark,
                ep_cap=ep_cap,
                doc_cap=doc_cap,
                query=query,
                intent=intent,
                now=now,
                speaker_anchors=speaker_anchors,
                fact_anchors=fact_anchors,
            )

        if intent in ("timeline_order", "broad_summary"):
            core_user_eps = [e for e in user_eps if not is_fact_sheet(e)]
            sheet_eps = [e for e in user_eps if is_fact_sheet(e)]
            want_asst = intent == "broad_summary" and bool(asst_eps)
            user_share = (other_budget * 3) // 4 if want_asst else other_budget
            taken = _take_uniform_span_lines(_fmt(core_user_eps, self_mark=False), user_share)
            used_chars = sum(len(x) for x in taken)
            if want_asst and other_budget - used_chars > 120:
                taken = taken + _take_uniform_span_lines(_fmt(asst_eps, self_mark=False), other_budget - used_chars)
                used_chars = sum(len(x) for x in taken)
            if sheet_eps and other_budget - used_chars > 200:
                taken = taken + _take_lines(_fmt(sheet_eps, self_mark=False), other_budget - used_chars)
        elif self.temporal_mode:
            taken = _take_lines(_fmt(user_eps, self_mark=False), other_budget)
        elif not self.covered and (
            looks_like_count_query(query)
            or looks_like_sum_query(query, memory_intent=intent)
            or intent == "version_diff"
        ):
            count_budget = (
                other_budget
                if (looks_like_count_query(query) or looks_like_sum_query(query, memory_intent=intent))
                else min(other_budget, _POINT_LOOKUP_EP_BUDGET)
            )
            taken = _take_lines(_fmt(user_eps, self_mark=False), count_budget)
        else:
            if not self.covered and not cross_session:
                user_eps = _filter_point_lookup_episodes(
                    user_eps,
                    query,
                    relevance_floor=relevance_floor,
                    speaker_names=speaker_names,
                    persona_surfaces=persona_surfaces,
                )
                asst_eps = _filter_point_lookup_episodes(
                    asst_eps,
                    query,
                    relevance_floor=relevance_floor,
                    speaker_names=speaker_names,
                    persona_surfaces=persona_surfaces,
                )
                recent_self = _filter_point_lookup_episodes(
                    recent_self,
                    query,
                    relevance_floor=relevance_floor,
                    speaker_names=speaker_names,
                    persona_surfaces=persona_surfaces,
                )
                old_self = _filter_point_lookup_episodes(
                    old_self,
                    query,
                    relevance_floor=relevance_floor,
                    speaker_names=speaker_names,
                    persona_surfaces=persona_surfaces,
                )
            ep_taken = _fmt(user_eps, self_mark=False)
            if self.covered and self.cover_ids:
                cover_eps = [ep for ep in user_eps if "id" in ep and str(ep["id"]) in self.cover_ids]
                rest_eps = [ep for ep in user_eps if "id" not in ep or str(ep["id"]) not in self.cover_ids]
                if cover_eps:
                    taken_cover = _take_even_lines(_fmt(cover_eps, self_mark=False), other_budget)
                    rest_budget = max(0, other_budget - sum(len(x) for x in taken_cover))
                    taken_other = taken_cover + _take_lines(_fmt(rest_eps, self_mark=False), rest_budget)
                else:
                    taken_other = _take_even_lines(ep_taken, other_budget)
            else:
                picker = _take_even_lines if self.covered else _take_lines
                taken_other = picker(ep_taken, other_budget)
            rest = other_budget - sum(len(x) for x in taken_other)
            if rest > 80 and asst_eps:
                taken_other.extend(_take_lines(_fmt(asst_eps, self_mark=False), rest))
            taken_recent = _take_lines(_fmt(recent_self, self_mark=True), recent_budget)
            taken_self = _take_lines(_fmt(old_self, self_mark=True), min(self_budget, 400))
            taken = taken_other + taken_recent + taken_self

        ep_block: str | None = None
        if taken:
            ep_header = "【相关对话片段】"
            if intent == "timeline_order":
                ep_header += MEMORY_TIMELINE_ORDER_NOTE
            ep_block = ep_header + "\n" + "\n".join(taken)
        return skeleton_block, reserved_block_out, ep_block

    def to_prompt_text(
        self,
        max_chars: int,
        priority_speakers: Optional[set[str] | set[object]] = None,
        current_speaker_ids: Optional[set[str] | set[object]] = None,
        query: str = "",
        wrap_recall: bool = True,
        now: datetime | None = None,
        memory_intent: str | None = None,
        recent_thread_text: str = "",
        speaker_names: Sequence[str] = (),
        persona_surfaces: Sequence[str] = (),
        relevance_floor: float | None = None,
        dense_only_floor: float | None = None,
        max_facts: int | None = None,
        facts_header: str | None = None,
        include_episodes: bool = True,
    ) -> str:
        intent = memory_intent or self.memory_intent
        parts: list[str] = []
        self.inject_ids = []
        self.injected_edge_ids = []
        self.skeleton_ids = []

        if self.low_evidence:
            parts.append("【检索提示】记忆中没有与该问题直接相关的证据。")

        thread_block = self._render_threads_block(
            max_chars,
            intent,
            query=query,
            speaker_names=speaker_names,
            persona_surfaces=persona_surfaces,
        )
        if thread_block is not None:
            parts.append(thread_block)

        ev_block = self._render_events_block(intent)
        if ev_block is not None:
            parts.append(ev_block)

        pref_block = self._render_preferences_block(max_chars)

        edge_block, fact_anchors = self._render_edges_block(
            max_chars,
            intent,
            priority_speakers,
            current_speaker_ids,
            query,
            now=now,
            relevance_floor=relevance_floor,
            dense_only_floor=dense_only_floor,
            max_facts=max_facts,
            facts_header=facts_header,
            speaker_names=speaker_names,
            persona_surfaces=persona_surfaces,
        )
        if edge_block is not None:
            parts.append(edge_block)

        if self.conflicts:
            conf_lines = [f"• {s[:300]}" for s in self.conflicts[:6]]
            taken = _take_lines(conf_lines, int(max_chars * 0.12))
            if taken:
                parts.append(f"【陈述不一致】{MEMORY_CONFLICT_NOTE}\n" + "\n".join(taken))

        if include_episodes and self.episodes:
            pref_used = (len(pref_block) + 2) if pref_block else 0
            used = sum(len(p) for p in parts) + 2 * len(parts) + pref_used + _UNTRUSTED_WRAP_OVERHEAD
            ep_budget = max_chars - used
            if ep_budget > 120:
                sp_anchors_set: set[str] = set()
                for group_sp in (priority_speakers, current_speaker_ids):
                    if group_sp:
                        for s in group_sp:
                            sv = str(s).strip()
                            if sv:
                                sp_anchors_set.add(sv)
                skel_block, reserved_block, ep_block = self._render_episodes_section(
                    max_chars=max_chars,
                    ep_budget=ep_budget,
                    intent=intent,
                    query=query,
                    now=now,
                    speaker_anchors=frozenset(sp_anchors_set),
                    fact_anchors=fact_anchors,
                    relevance_floor=relevance_floor,
                    recent_thread_text=recent_thread_text,
                    speaker_names=speaker_names,
                    persona_surfaces=persona_surfaces,
                )
                if skel_block is not None:
                    parts.append(skel_block)
                if reserved_block is not None:
                    parts.append(reserved_block)
                if ep_block is not None:
                    parts.append(ep_block)

        blocks: list[str] = [pref_block] if pref_block else []
        if parts:
            recall_text = "\n\n".join(parts)
            marker = "\n...[记忆已截断]"
            budget = max_chars - (len(pref_block) + 2 if pref_block else 0) - _UNTRUSTED_WRAP_OVERHEAD
            if budget <= len(marker):
                recall_text = ""
                self.injected_edge_ids = []
            elif len(recall_text) > budget:
                recall_text = recall_text[: budget - len(marker)] + marker
            if recall_text:
                blocks.append(wrap_untrusted("memory_recall", recall_text) if wrap_recall else recall_text)
        return "\n\n".join(blocks)
