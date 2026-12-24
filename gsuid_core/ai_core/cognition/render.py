"""认知检索块渲染、问句覆盖度提示与 ``kinds`` 别名解析。"""

from __future__ import annotations

import re
from typing import Set, Dict, List, FrozenSet

from gsuid_core.ai_core.cognition.types import (
    WORK_KINDS,
    MEDIA_KINDS,
    MEMORY_KINDS,
    CogKind,
    CognitiveHit,
)

# 工具回执：高置信片段最多摊开这么多条，其余进「未展开」。
_EPISODE_EXPAND_CAP = 12

# 单字功能词不拿去再搜。内容单字（配、加）要留，否则奇数长度的末字会消失。
_CJK_FUNCTION = frozenset(
    "的了是在有和与或及把被这那我你他她它们啊呢吧吗不也就都很还又再最更已正在从到对为以而但若则过"
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _coverage_token_worth_reporting(tok: str) -> bool:
    """中文实词含内容单字。按 ``len >= 4`` 会让中文问句永远不报。"""
    if any(c.isdigit() for c in tok):
        return True
    if not tok.isascii():
        return len(tok) >= 2 or tok not in _CJK_FUNCTION
    return len(tok) >= 4


def _coverage_token_covered(tok: str, blob: str) -> bool:
    """短语按每个词都在判定。整串子串会把语序不同误报成缺失。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_query import token_in_text

    if " " in tok:
        return all(token_in_text(w, blob) for w in tok.split())
    return token_in_text(tok, blob)


def _cjk_content_terms(span: str) -> list[str]:
    """中文按分词出实词。定长二字会切出非词，并丢掉奇数长度的末字。"""
    import jieba

    out: list[str] = []
    for raw in jieba.lcut(span):
        if not isinstance(raw, str):
            continue
        word = raw.strip()
        if not word or not any("\u4e00" <= ch <= "\u9fff" for ch in word):
            continue
        if len(word) == 1 and word in _CJK_FUNCTION:
            continue
        out.append(word)
    return out


def _coverage_terms(query: str) -> list[str]:
    """覆盖提示用的实词。中文走分词，不按定长切。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens

    terms: list[str] = []
    seen: set[str] = set()
    for tok in query_tokens(query):
        if " " in tok or not tok.isascii():
            continue
        key = tok.lower()
        if key in seen:
            continue
        seen.add(key)
        terms.append(tok)
    for match in _CJK_RUN_RE.finditer(query or ""):
        for piece in _cjk_content_terms(match.group(0)):
            if piece in seen:
                continue
            seen.add(piece)
            terms.append(piece)
    return [tok for tok in terms if _coverage_token_worth_reporting(tok)]


def _coverage_note(query: str, shown_lines: List[str]) -> str:
    """问句实词在已展示片段里的缺口。全中不报，避免每轮加噪。"""
    toks = _coverage_terms(query)
    if not toks or not shown_lines:
        return ""
    blob = " ".join(shown_lines).lower()
    missed = [t for t in toks if not _coverage_token_covered(t, blob)]
    if not missed:
        return ""
    listed = "、".join(missed[:6])
    return (
        f"（你问的 {len(toks)} 个词里有 {len(missed)} 个没出现在上面这些内容里：{listed}；"
        f"换个说法、或直接拿这些词再搜一次，更可能捞到你真正要找的；若复查后仍无对应记录，请直接说明缺记录，切勿用相近项替代作答。）"
    )


def render_cognition_block(
    query: str,
    hits: List[CognitiveHit],
    *,
    header: str = "认知检索",
    hint_query: str = "",
    coverage_note: bool = False,
    episode_expand_cap: int = _EPISODE_EXPAND_CAP,
) -> str:
    """把命中渲染成注入块。**空结果只回一行**。

    历史上空结果要拼「知识库段 + 落盘段 + 过时声明」三大段，
    调错库的代价比不调更高——模型于是宁愿用参数知识糊弄过去。

    ``coverage_note`` 打开时追加实词命中缺口。只给检索工具回执开：每轮记忆注入
    块是目录卡，不是覆盖度报告，加这行只会让每轮都变长。
    """
    if not hits:
        # 空结果只给简洁停搜提示，避免诱导模型反复换词刷 search_cognition。
        return (
            f"【{header}】{query[:30]!r}：库里没有相关记录。"
            "不要反复换词重搜；仅外部实时事实改查外网，专域信息改用对应能力，过往对话无此记录请直接说明未提及。"
        )
    lines = [f"【{header}】query={(hint_query or query)[:30]!r} 命中 {len(hits)}"]
    weak_n = 0
    shown = 0
    ep_shown = 0
    has_episode_handle = False
    shown_lines: List[str] = []
    has_strong_ep = any(h.kind is CogKind.EPISODE and h.high_confidence for h in hits)
    has_any_strong = any(h.high_confidence for h in hits)
    for hit in hits:
        show = hit.high_confidence or (hit.kind is CogKind.EPISODE and not has_strong_ep) or (not has_any_strong)
        if hit.kind is CogKind.EPISODE and show and ep_shown >= episode_expand_cap:
            weak_n += 1
            continue
        if show:
            shown += 1
            if hit.kind is CogKind.EPISODE:
                ep_shown += 1
                if hit.handle.startswith("episode:"):
                    has_episode_handle = True
            rendered = hit.render_line(shown)
            lines.append(rendered)
            shown_lines.append(rendered)
        else:
            weak_n += 1
    if weak_n:
        lines.append(f"（另有 {weak_n} 条弱相关，未展开。）")
    if not has_any_strong and shown > 0:
        lines.append("（注意：以上仅为低相关度弱匹配，不一定包含目标信息；若未找到确切记录请如实说明，切勿张冠李戴。）")
    if has_episode_handle:
        lines.append(
            "（长片段预览含 … 且带 episode: 句柄时，若需完整列表、数值或原话细节，请调 read_handle 展开全文。）"
        )
    if coverage_note:
        # 覆盖度打已剥触发词的问句。原句里的唤醒词结果里本来就没有。
        scored = hint_query if hint_query else query
        note = _coverage_note(scored, shown_lines)
        if note:
            lines.append(note)
    lines.append("（实时数请走数据工具。）")
    return "\n".join(lines)


_KIND_GROUP_ALIASES: Dict[str, FrozenSet[CogKind]] = {
    "memory": MEMORY_KINDS,
    "note": frozenset({CogKind.SELF_NOTE}),
    "journal": frozenset({CogKind.SELF_NOTE, CogKind.JOURNAL}),
    "work": WORK_KINDS,
    "fileos": frozenset({CogKind.TOOL_OUTPUT}),
    "media": MEDIA_KINDS,
}


def kinds_from_names(names: Set[str]) -> FrozenSet[CogKind]:
    """把外部传入的字符串集合解析成 ``CogKind``（含 memory/note/work/media 分组别名）。"""
    valid: Set[CogKind] = set()
    for name in names:
        normalized = name.strip().lower()
        if normalized in _KIND_GROUP_ALIASES:
            valid.update(_KIND_GROUP_ALIASES[normalized])
            continue
        for kind in CogKind:
            if kind.value == normalized:
                valid.add(kind)
    return frozenset(valid)
