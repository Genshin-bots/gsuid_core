"""记忆检索统一相关度门（单出口判定）。

满足任一条件即判定相关：
1. 单项带 ``rerank_score`` 时：``rerank_score >= floor``（以精排分为准）；
2. 单项无 ``rerank_score`` 时：回退 ``dense_score >= floor``（原始稠密余弦分）；
3. 词面命中：剥离说话人昵称/ID 与人格唤醒词后，命中 ≥ 2 个不同实词、
   ≥ 1 个长度 ≥ 3 专名，或当整句仅剩 1 个非停用词核心实词（含 2 字中文词）且命中时放行。
"""

from __future__ import annotations

import re
from typing import Sequence

from gsuid_core.ai_core.entity_index import strip_surfaces
from gsuid_core.ai_core.memory.config import memory_config
from gsuid_core.ai_core.memory.retrieval.lexical_query import (
    _QUERY_STOPWORDS,
    token_in_text,
    strip_clock_lines,
)

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_ASCII_TOKEN_RE = re.compile(
    r"[A-Za-z]{3,}(?:-[A-Za-z]{2,})+|"
    r"[A-Za-z]+\d+[A-Za-z0-9+\-#]*|"
    r"\d+[A-Za-z]+[A-Za-z0-9+\-#]*|"
    r"[A-Za-z]{3,}|"
    r"[A-Z]{2,}(?:-[A-Z0-9]{2,})*|"
    r"\d{2,}"
)

_ZH_STOPWORDS = frozenset(
    {
        "今天",
        "昨天",
        "明天",
        "后天",
        "前天",
        "现在",
        "刚才",
        "刚刚",
        "以前",
        "之前",
        "之后",
        "以后",
        "最近",
        "早上",
        "上午",
        "中午",
        "下午",
        "晚上",
        "早上好",
        "早安",
        "晚安",
        "午安",
        "晚上好",
        "中午好",
        "下午好",
        "你好",
        "您好",
        "拜拜",
        "再见",
        "收到",
        "明白",
        "了解",
        "辛苦了",
        "大家",
        "咱们",
        "我们",
        "你们",
        "他们",
        "她们",
        "自己",
        "别人",
        "什么",
        "怎么",
        "怎样",
        "怎么样",
        "如何",
        "为什么",
        "哪里",
        "哪个",
        "哪些",
        "多少",
        "几个",
        "是不是",
        "有没有",
        "可以",
        "可以吗",
        "不能",
        "不要",
        "不用",
        "不是",
        "没有",
        "已经",
        "还是",
        "或者",
        "因为",
        "所以",
        "但是",
        "如果",
        "虽然",
        "不过",
        "然后",
        "而且",
        "就是",
        "一下",
        "一个",
        "一些",
        "一点",
        "一样",
        "一起",
        "一直",
        "一般",
        "知道",
        "觉得",
        "认为",
        "感觉",
        "希望",
        "想要",
        "需要",
        "应该",
        "可能",
        "大概",
        "帮我",
        "帮忙",
        "请问",
        "问问",
        "查查",
        "看看",
        "说说",
        "聊聊",
        "告诉",
        "告诉我",
        "记得",
        "还记得",
        "哈哈",
        "哈哈哈",
        "谢谢",
        "好的",
        "好吧",
        "不错",
        "没事",
        "真的",
        "确实",
        "其实",
        "这样",
        "那样",
        "这么",
        "那么",
        "东西",
        "事情",
        "时候",
        "地方",
        "问题",
        "意思",
    }
)

_ZH_SINGLE_STOP = frozenset(
    "的了是在有和与跟把被让给向从到对为以按就也都还又再才最很太更挺真好"
    "不没无非别勿莫要会能可该应得想爱怕敢叫使令做干弄搞看听说讲问找走来去"
    "我你他她它咱谁哪这那其每各几么吗呢吧啊呀哦嗯哈呗嘛啦哇呐哟呵嘿喂唉哎"
    "个着过之而且或但却因若如"
)


def _strip_query_noise(
    query: str,
    *,
    speaker_names: Sequence[str] = (),
    persona_surfaces: Sequence[str] = (),
    min_remaining: int = 2,
) -> str:
    body = strip_clock_lines(query or "")
    if not body:
        return ""
    surfaces = [s.strip() for s in (*speaker_names, *persona_surfaces) if isinstance(s, str) and len(s.strip()) >= 2]
    if surfaces:
        stripped = strip_surfaces(body, surfaces)
        if len(stripped.strip()) >= min_remaining:
            body = stripped
    return body.strip()


def extract_query_content_tokens(
    query: str,
    *,
    speaker_names: Sequence[str] = (),
    persona_surfaces: Sequence[str] = (),
) -> list[str]:
    """剥离说话人与人格唤醒词后提取实词（中文分词 + ASCII/数字专名）。"""
    import jieba

    cleaned = _strip_query_noise(
        query,
        speaker_names=speaker_names,
        persona_surfaces=persona_surfaces,
        min_remaining=1,
    )
    if not cleaned:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for m in _ASCII_TOKEN_RE.finditer(cleaned):
        tok = m.group(0)
        key = tok.casefold()
        if key in seen or key in _QUERY_STOPWORDS:
            continue
        seen.add(key)
        tokens.append(tok)
    for m in _CJK_RUN_RE.finditer(cleaned):
        pending_chars: list[str] = []

        def _flush_pending() -> None:
            if len(pending_chars) >= 2:
                merged = "".join(pending_chars)
                if merged not in _ZH_STOPWORDS and merged not in seen:
                    seen.add(merged)
                    tokens.append(merged)
            pending_chars.clear()

        for piece in jieba.lcut(m.group(0)):
            if not isinstance(piece, str):
                continue
            word = piece.strip()
            if len(word) == 1 and word not in _ZH_SINGLE_STOP:
                pending_chars.append(word)
                continue
            _flush_pending()
            if len(word) < 2 or word in _ZH_STOPWORDS or word in seen:
                continue
            if len(set(word)) == 1 and word[0] in _ZH_SINGLE_STOP:
                continue
            seen.add(word)
            tokens.append(word)
        _flush_pending()
    return tokens


def _is_proper_long_token(tok: str) -> bool:
    if not tok.isascii():
        return len(tok) >= 3
    if any(ch.isdigit() for ch in tok):
        return len(tok) >= 3
    if any(ch.isupper() for ch in tok):
        return len(tok) >= 3
    return len(tok) >= 4


def lexical_match_ratio(
    query: str,
    text: str,
    *,
    speaker_names: Sequence[str] = (),
    persona_surfaces: Sequence[str] = (),
    tokens: Sequence[str] | None = None,
) -> float:
    """词面匹配覆盖率：未过相关度门返回 0.0，通过时返回命中实词占比 (0, 1]。"""
    if not text.strip():
        return 0.0
    toks = (
        list(tokens)
        if tokens is not None
        else extract_query_content_tokens(
            query,
            speaker_names=speaker_names,
            persona_surfaces=persona_surfaces,
        )
    )
    if not toks:
        return 0.0
    blob = text.casefold()
    matched: list[str] = [tok for tok in toks if token_in_text(tok, blob)]
    if not matched:
        return 0.0
    if len(matched) >= 2 or len(toks) == 1 or any(_is_proper_long_token(tok) for tok in matched):
        return len(matched) / len(toks)
    return 0.0


def has_lexical_relevance(
    query: str,
    text: str,
    *,
    speaker_names: Sequence[str] = (),
    persona_surfaces: Sequence[str] = (),
) -> bool:
    """词面相关判定：命中 ≥ 2 个不同实词、≥ 1 个专名，或单实词查询唯一核心词命中。"""
    if not query.strip() or not text.strip():
        return False
    return (
        lexical_match_ratio(
            query,
            text,
            speaker_names=speaker_names,
            persona_surfaces=persona_surfaces,
        )
        > 0.0
    )


_CHITCHAT_STRIP_RE = re.compile(r"[\s,，.。!！?？~～、…·\-_—\"'“”‘’()（）\[\]【】]+")
# 仅封闭纯寒暄/应答词表（白名单，最长优先）：严禁用「停用词扣空」反推闲聊，防误杀短问句/单字实词/双字母缩写。
_PHATIC_TOKENS: tuple[str, ...] = tuple(
    sorted(
        (
            "早上好",
            "中午好",
            "下午好",
            "晚上好",
            "辛苦了",
            "早安",
            "午安",
            "晚安",
            "你好",
            "您好",
            "拜拜",
            "再见",
            "谢谢",
            "感谢",
            "好的",
            "好哒",
            "好呀",
            "好耶",
            "收到",
            "明白",
            "了解",
            "加油",
            "thanks",
            "hello",
            "okay",
            "hey",
            "bye",
            "thx",
            "hi",
            "ok",
            "早",
            "嗨",
        ),
        key=len,
        reverse=True,
    )
)
_PHATIC_REPEAT_CHARS: frozenset[str] = frozenset("哈嘿呵嘻呜嗯哦噢啊哇呀啦嘛呢吧")


def is_pure_chitchat_query(
    query: str,
    *,
    speaker_names: Sequence[str] = (),
    persona_surfaces: Sequence[str] = (),
) -> bool:
    """严格白名单判定纯寒暄/应答（零问号且整句 100% 由寒暄/语气词组成），严禁误杀短问句。"""
    raw_body = strip_clock_lines(query or "")
    if "?" in raw_body or "？" in raw_body:
        return False
    cleaned = _strip_query_noise(
        raw_body,
        speaker_names=speaker_names,
        persona_surfaces=persona_surfaces,
        min_remaining=0,
    )
    compact = _CHITCHAT_STRIP_RE.sub("", cleaned)
    if not compact:
        return True
    if len(compact) > 12 or any(ch.isdigit() for ch in compact):
        return False
    low = compact.casefold()
    pos = 0
    while pos < len(low):
        matched = False
        for tok in _PHATIC_TOKENS:
            if low.startswith(tok, pos):
                pos += len(tok)
                matched = True
                break
        if matched:
            continue
        if low[pos] in _PHATIC_REPEAT_CHARS:
            pos += 1
            continue
        return False
    return True


def is_relevant(
    *,
    query: str,
    text: str,
    dense_score: float | None = None,
    rerank_score: float | None = None,
    floor: float | None = None,
    dense_only_floor: float | None = None,
    speaker_names: Sequence[str] = (),
    persona_surfaces: Sequence[str] = (),
) -> bool:
    """统一相关度门：有精排分看精排，无精排分看稠密余弦（可设更高纯稠密门），再看词面命中。"""
    threshold = memory_config.memory_relevance_floor if floor is None else floor
    if rerank_score is not None:
        if rerank_score >= threshold:
            return True
    elif dense_score is not None:
        dense_gate = max(threshold, dense_only_floor) if dense_only_floor is not None else threshold
        if dense_score >= dense_gate:
            return True
    return has_lexical_relevance(
        query,
        text,
        speaker_names=speaker_names,
        persona_surfaces=persona_surfaces,
    )
