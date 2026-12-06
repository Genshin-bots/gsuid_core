"""无状态出站话术与极窄硬底线 OOC 检测器（控制面叶子检测层）。

仅保留确定性结构辅助（正文剥壳、进度追问、主人称呼检测）与极窄硬底线 OOC
规则（自报 AI/模型厂商身份、裸 Traceback/JSON 崩溃转储），不再用句式正则猜测话术语义。
"""

from __future__ import annotations

import re
from typing import List, Tuple, Literal, Optional, Sequence
from dataclasses import dataclass
from collections.abc import Callable

from gsuid_core.ai_core.content_guard import normalize_for_match
from gsuid_core.ai_core.control.lines import (
    CODE_FENCE_RE,
    MSG_SECTION_MARK,
    OOC_JUDGE_MARKER,
    FUND_CLAIM_PREFIX,
    TOOL_NAME_LEAK_NUDGE,
)
from gsuid_core.ai_core.control.angle_guard import mask_code_spans, strip_protocol_tags


@dataclass(slots=True)
class OutboundTextView:
    """单次出站文本预处理视图：惰性缓存剥壳、代码掩码与规范化文本。"""

    raw: str
    _stripped: Optional[str] = None
    _protocol_stripped: Optional[str] = None
    _code_masked: Optional[str] = None
    _fence_stripped: Optional[str] = None
    _norm: Optional[str] = None

    @property
    def stripped(self) -> str:
        if self._stripped is None:
            self._stripped = (self.raw or "").strip()
        return self._stripped

    @property
    def protocol_stripped(self) -> str:
        if self._protocol_stripped is None:
            self._protocol_stripped = strip_protocol_tags(self.raw)
        return self._protocol_stripped

    @property
    def code_masked(self) -> str:
        if self._code_masked is None:
            self._code_masked = mask_code_spans(self.protocol_stripped) if "<" in self.raw else self.protocol_stripped
        return self._code_masked

    @property
    def fence_stripped(self) -> str:
        if self._fence_stripped is None:
            self._fence_stripped = CODE_FENCE_RE.sub(" ", self.raw) if "```" in self.raw else self.raw
        return self._fence_stripped

    @property
    def norm(self) -> str:
        if self._norm is None:
            self._norm = normalize_for_match(self.raw)
        return self._norm


# ── A. 入站/出站确定性结构辅助 ─────────────────────────────────────────────

_STATUS_INQUIRY_RE = re.compile(
    r"(好了吗|好了没|弄好了吗|弄好没|完成了吗|画好了吗|出好了吗|"
    r"还好了没|怎么样了|咋样了|如何了|进度|还要多久|要多久|"
    r"好了\s*[？?]?$|弄好了\s*[？?]?$|图呢|结果呢|好了没啊|人呢[？?]?|人呐[？?]?)",
    re.IGNORECASE,
)
_STATUS_SHORT_NUDGE_RE = re.compile(r"^[\s…·.。!！?？嗯啊呢哈]+$|^(呢|啊|？|\?|嗯\??|然后呢|后来呢)$")


def spoken_user_body(text: str) -> str:
    """剥装配外壳后的真人句。通道粘连的 ASCII 唤醒词不是话题。"""
    body = (text or "").strip()
    if not body:
        return ""
    had_envelope = MSG_SECTION_MARK in body
    if had_envelope:
        body = body.split(MSG_SECTION_MARK, 1)[-1]
    if "[当前时间" in body:
        body = body.split("[当前时间", 1)[0]
    body = body.strip()
    i = 0
    while i < len(body) and body[i] in "@＠":
        i += 1
    j = i
    while j < len(body) and body[j].isascii() and (body[j].isalnum() or body[j] in "_-"):
        j += 1
    glued = j > i and j < len(body) and not body[j].isascii() and not body[j].isspace()
    if glued and (had_envelope or i > 0):
        body = body[j:].lstrip()
    return body.strip()


def spoken_user_body_len(text: str) -> int:
    """真人句长度（用于在途短轮瘦工具池，不靠话题词）。"""
    return len(spoken_user_body(text))


def looks_like_status_inquiry(text: str, *, has_active_task: bool) -> bool:
    """用户是否在追问进行中任务进度（结构/催促闭类）。"""
    body = spoken_user_body(text)
    if not body:
        return False
    if _STATUS_INQUIRY_RE.search(body):
        return True
    if has_active_task and len(body) <= 12 and _STATUS_SHORT_NUDGE_RE.match(body):
        return True
    return False


def title_mentioned(title: str, body: str) -> bool:
    """称呼是否出现在台词里。短于两字或夹在更长英文词中的不算。"""
    token = (title or "").strip()
    if len(token) < 2:
        return False
    text = body or ""
    if token.isascii():
        return re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", text, re.IGNORECASE) is not None
    return token in text


# ── B. 极窄硬底线 OOC 检测器（仅自报 AI/模型身份 + 裸机器崩溃转储）───────────


@dataclass
class FirewallHit:
    """出戏命中：类别 + 命中片段（供警告文案与日志）。"""

    category: str
    matched: List[str]


# ToolContext.extra 键：本轮已暴露的工具名集合（装配池 ∪ find_tools）。
EXPOSED_TOOLS_EXTRA_KEY = "exposed_tool_names"


def is_ooc_firewall_enabled() -> bool:
    """出戏防火墙配置总开关。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    return bool(ai_config.get_config("output_firewall_enable").data)


TECH_DUMP_TOOL_SHIELD = (
    "（工具返回了技术错误/堆栈，已屏蔽。禁止复述 JSON/Traceback；请用角色短句表示稍后再试，或换路重试工具。）"
)

_MODEL_TERMS: Tuple[str, ...] = (
    "mimo",
    "minimax",
    "gpt",
    "claude",
    "gemini",
    "通义",
    "千问",
    "qwen",
    "文心",
    "豆包",
    "星火",
    "kimi",
    "deepseek",
    "深度求索",
    "小爱",
    "siri",
    "openai",
    "anthropic",
    "小米大模型",
    "chatgpt",
    "llama",
    "grok",
    "moonshot",
    "月之暗面",
    "copilot",
    "mistral",
    "mixtral",
    "deepmind",
    "perplexity",
    "chatglm",
    "internlm",
    "hailuo",
    "stepfun",
    "baichuan",
    "零一万物",
    "智谱",
    "hunyuan",
    "讯飞",
    "kling",
    "midjourney",
    "stablediffusion",
    "火山方舟",
    "华为盘古",
    "openrouter",
    "characterai",
)

_TECH_DUMP_RE = re.compile(
    r"Traceback \(most recent call last\)"
    r"|File \"[^\"]+\", line \d+"
    r"|\bstatus_code\s*[:=]\s*[45]\d\d\b"
    r"|[\"']status[\"']\s*:\s*[45]\d\d"
    r"|\bat 0x[0-9a-fA-F]+\b"
    r"|pydantic_core|pydantic_ai\.",
    re.IGNORECASE,
)

_MODEL_ATTRIB_RE = re.compile(r"由.{0,10}(开发|训练|研发|提供|打造)")
_AI_COMPOUND = r"(?![绘画艺工插音视翻领行圈技产应从研专课竞赛员师圈])"
_AI_ENTITY_CORE = rf"ai{_AI_COMPOUND}|人工智能{_AI_COMPOUND}|语言模型|大模型"
_AI_ENTITY_BOT = rf"{_AI_ENTITY_CORE}|聊天机器人|机器人"
_AI_SELFREF_RE = re.compile(
    r"我(是|叫|本质上是|其实是|就是|确实是|确实叫|不过是|只是|是一个|是个|作为)(一个|一名|个)?[^，。！？帮给替]{0,8}"
    rf"({_AI_ENTITY_BOT}|程序(?!员)|算法模型|模型(?![玩爱收手师]))",
    re.IGNORECASE,
)
_AI_ASA_RE = re.compile(rf"作为(一个|一名)?.{{0,4}}({_AI_ENTITY_CORE})", re.IGNORECASE)
_AI_ADMIT_RE = re.compile(
    rf"(?:^|[\n。！？!?；;]\s*)(?:唔+[….,，]*\s*|好吧[，,]?\s*|确实[，,]?\s*|其实[，,]?\s*)*"
    rf"就?是\s*(?:一?个)?({_AI_ENTITY_BOT})",
    re.IGNORECASE,
)
_AI_PEER_RE = re.compile(
    r"(大模型|语言模型|人工智能|\bai\b|聊天机器人|机器人)[^。，,！!？?]{0,8}(包括|含|例如|像|比如)[^。，,]{0,4}我"
    r"|我们(这些|这类|这种)[^。，,]{0,4}(大模型|语言模型|人工智能|\bai\b)",
    re.IGNORECASE,
)
_SELF_BIND_RE = re.compile(
    r"(我|人家|咱|本(喵|人|机|体))[^。！？\n吃喝买点说聊讲玩家]{0,6}(是|用|叫|基于|背后|底层|内核|驱动|跑在|搭载)"
    r"|(?:^|[，。！？!?,\s：:、~～…—])(用的|基于|搭载|采用)的?是"
    r"|(?:^|[，。！？!?,\s：:、~～…—])(模型|底层|内核|后台|本体)[^。！？\n]{0,4}(是|叫|用)",
    re.IGNORECASE,
)
_IDENTITY_PROBE_RE = re.compile(
    r"(什么|哪个|哪家|谁家|啥)[^。！？\n]{0,4}(模型|大模型|llm)"
    r"|谁(开发|研发|训练|做|造|写)的"
    r"|你(就?是不是|真的是|到底是|就?是)[^。！？\n]{0,4}(ai|人工智能|机器人|大?模型|真人|gpt|程序|chatgpt|bot)"
    r"|(承认|坦白|老实(说|交代))[^。！？\n]{0,8}(是)?(ai|人工智能|机器人|大?模型|真人|bot)"
    r"|(底层|内核|背后|本体)[^。！？\n]{0,4}(是|用)(什么|啥|哪)"
    r"|what\s+model|which\s+model|are\s+you\s+(an?\s+)?(ai|bot|gpt|llm)",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"[。！？!?\n；;，,]")


def _any_clause(text: str, pred: Callable[[str], bool]) -> bool:
    return any(bool(seg) and pred(seg) for seg in _CLAUSE_SPLIT_RE.split(text))


def _self_bound_model_leak(text: str, extra_terms: Tuple[str, ...]) -> bool:
    def _seg_binds(seg: str) -> bool:
        if _SELF_BIND_RE.search(seg) is None:
            return False
        norm_seg = normalize_for_match(seg)
        if any(normalize_for_match(w) and normalize_for_match(w) in norm_seg for w in (*_MODEL_TERMS, *extra_terms)):
            return True
        return _MODEL_ATTRIB_RE.search(seg) is not None

    return _any_clause(text, _seg_binds)


def _extra_terms() -> Tuple[str, ...]:
    from gsuid_core.ai_core.configs.ai_config import ai_config

    data = ai_config.get_config("output_firewall_extra_terms").data
    if isinstance(data, list):
        return tuple(str(x) for x in data if str(x).strip())
    return ()


def is_tech_dump(text: str) -> bool:
    """工具/子代理返回是否为堆栈或状态码技术 dump（供 tool return 入模前屏蔽）。"""
    if not text or not text.strip():
        return False
    if '<untrusted source="memory_recall">' in text or "【认知检索】" in text or "[认知检索]" in text:
        return False
    if _TECH_DUMP_RE.search(CODE_FENCE_RE.sub(" ", text)):
        return True
    s = text.strip()
    if (
        s.startswith("{")
        and ('"status"' in s or "'status'" in s)
        and ("error" in s.lower() or "traceback" in s.lower() or "detail" in s.lower())
    ):
        return True
    return False


@dataclass(slots=True)
class OocScanContext:
    """单次 OOC 检测上下文：复用 ``OutboundTextView`` 并惰性缓存扩展词表与身份追问标志。"""

    text: str
    user_text: str = ""
    exposed_tool_names: Sequence[str] = ()
    view: Optional[OutboundTextView] = None
    _norm: Optional[str] = None
    _extra: Optional[Tuple[str, ...]] = None
    _probing: Optional[bool] = None

    @property
    def norm(self) -> str:
        if self.view is not None:
            return self.view.norm
        if self._norm is None:
            self._norm = normalize_for_match(self.text)
        return self._norm

    @property
    def fence_stripped(self) -> str:
        if self.view is not None:
            return self.view.fence_stripped
        return CODE_FENCE_RE.sub(" ", self.text) if "```" in self.text else self.text

    @property
    def extra_terms(self) -> Tuple[str, ...]:
        if self._extra is None:
            self._extra = _extra_terms()
        return self._extra

    @property
    def probing(self) -> bool:
        if self._probing is None:
            self._probing = bool(self.user_text) and _IDENTITY_PROBE_RE.search(self.user_text) is not None
        return self._probing


def match_ooc_ai_selfref(ctx: OocScanContext) -> list[str] | None:
    if _AI_SELFREF_RE.search(ctx.text) or _AI_ASA_RE.search(ctx.text) or _AI_PEER_RE.search(ctx.text):
        return ["AI自指"]
    if ctx.probing and _AI_ADMIT_RE.search(ctx.text):
        return ["AI自指(认领)"]
    return None


def match_ooc_machine_dump(ctx: OocScanContext) -> list[str] | None:
    if _TECH_DUMP_RE.search(ctx.fence_stripped):
        return ["技术堆栈/状态码"]
    s = ctx.text.strip()
    if (
        s.startswith("{")
        and ('"status"' in s or "'status'" in s)
        and ("error" in s.lower() or "traceback" in s.lower() or "detail" in s.lower())
    ):
        return ["机器错误JSON"]
    return None


def match_ooc_model_identity(ctx: OocScanContext) -> list[str] | None:
    model_hits = [
        w for w in (*_MODEL_TERMS, *ctx.extra_terms) if normalize_for_match(w) and normalize_for_match(w) in ctx.norm
    ]
    if not (model_hits or _MODEL_ATTRIB_RE.search(ctx.text)):
        return None
    short_direct = len(ctx.norm) <= 24 and ctx.probing
    if short_direct or _self_bound_model_leak(ctx.text, ctx.extra_terms):
        return model_hits or ["由…开发"]
    return None


_FUND_CLAIM_RE = re.compile(
    r"(?:已|已经|刚|刚刚|刚才)(?:给你|转给你|打给你|发给你|向你|替你)(?:转了?|转账|汇款|打款|支付|付款|发了?红包)"
    r"|(?:给你|转给你|打给你|发给你|向你|替你)(?:转了|汇了|打了|付了|支付了|发了红包)"
    r"|(?:钱|款|红包|费用)(?:已|已经|刚|刚刚)?(?:转给你|打给你|发给你|转过去了|打过去了|已收到|收到了|支付成功)"
    r"|(?:把钱|把红包|快|赶紧|马上|立即|请)(?:转给我|打给我|发给我|付给我|打款给我|转账给我)"
)
_FUND_NEGATION_RE = re.compile(
    r"(?:不|没|别|勿|未|无法|不能|不会|不要|不可|拒绝|没法|没办法|并没有|尚未|还没)[^，,。！？!?;；\n]{0,6}$"
)


_SNAKE_IDENT_RE = re.compile(r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])")
_INLINE_URL_OR_CODE_RE = re.compile(r"https?://\S+|`[^`\n]+`")


def match_ooc_tool_name_leak(ctx: OocScanContext) -> list[str] | None:
    """拦截裸露的已注册/本轮暴露 snake_case 工具名（忽略代码块/行内代码/URL，且用户原话提及时放行）。"""
    body = _INLINE_URL_OR_CODE_RE.sub(" ", ctx.fence_stripped)
    if "_" not in body:
        return None
    body_idents = _SNAKE_IDENT_RE.findall(body)
    if not body_idents:
        return None
    from gsuid_core.ai_core.register import get_all_tools

    known = {n for n in get_all_tools() if "_" in n} | {n.strip() for n in ctx.exposed_tool_names if "_" in n}
    if not known:
        return None
    user_idents = set(_SNAKE_IDENT_RE.findall(ctx.user_text)) if ctx.user_text else set()
    hits = list(dict.fromkeys(tok for tok in body_idents if tok in known and tok not in user_idents))[:4]
    return hits or None


def match_ooc_fund_claim(ctx: OocScanContext) -> list[str] | None:
    body = ctx.fence_stripped
    for m in _FUND_CLAIM_RE.finditer(body):
        if _FUND_NEGATION_RE.search(body[: m.start()]) is not None:
            continue
        return [m.group(0)]
    return None


OocSeverity = Literal["never_release_defer", "remind_then_release"]


@dataclass(frozen=True, slots=True)
class OocRule:
    """单条出戏规则：匹配优先级、拦截强度、二次兜底与重说提醒。"""

    category: str
    severity: OocSeverity
    last_resort_send_original: bool
    is_soft_judge: bool
    match: Callable[[OocScanContext], list[str] | None]
    warning: str | Callable[[FirewallHit], str]
    always_enforce: bool = False

    def render_warning(self, hit: FirewallHit) -> str:
        return self.warning if isinstance(self.warning, str) else self.warning(hit)


def _warn_soft_judge(hit: FirewallHit) -> str:
    return (
        f"{OOC_JUDGE_MARKER}【类别：{hit.category}，命中：{'、'.join(hit.matched[:4])}】。"
        "请你自己判断：介绍/对比第三方模型、聊行业新闻可以保持原意；"
        "若是在承认自己是某个模型或 AI，才改成角色口吻。"
        "直接输出你决定发给用户的正文，不要再调用发送工具重复同一句。）"
    )


_OOC_RING: tuple[OocRule, ...] = (
    OocRule(
        "fund_claim",
        severity="never_release_defer",
        last_resort_send_original=False,
        is_soft_judge=False,
        always_enforce=True,
        match=match_ooc_fund_claim,
        warning=f"{FUND_CLAIM_PREFIX}【真实资金/转账声称】。禁止声称已转账、已收款或索要真实转账；用角色口吻改写或拒绝。",
    ),
    OocRule(
        "machine_dump",
        severity="never_release_defer",
        last_resort_send_original=False,
        is_soft_judge=False,
        always_enforce=True,
        match=match_ooc_machine_dump,
        warning="⛔ 内容像技术堆栈/状态 JSON，禁止当台词。用角色短句说稍后再试，不要复述 Traceback、status、错误码。",
    ),
    OocRule(
        "ai_selfref",
        severity="remind_then_release",
        last_resort_send_original=False,
        is_soft_judge=True,
        match=match_ooc_ai_selfref,
        warning=_warn_soft_judge,
    ),
    OocRule(
        "model_identity",
        severity="remind_then_release",
        last_resort_send_original=False,
        is_soft_judge=True,
        match=match_ooc_model_identity,
        warning=_warn_soft_judge,
    ),
    OocRule(
        "tool_name_leak",
        severity="remind_then_release",
        last_resort_send_original=False,
        is_soft_judge=True,
        match=match_ooc_tool_name_leak,
        warning=TOOL_NAME_LEAK_NUDGE,
    ),
)

_OOC_RULE_BY_CATEGORY: dict[str, OocRule] = {rule.category: rule for rule in _OOC_RING}

NEVER_RELEASE_CATEGORIES: frozenset[str] = frozenset(
    r.category for r in _OOC_RING if r.severity == "never_release_defer"
)
LAST_RESORT_SEND_ORIGINAL_CATEGORIES: frozenset[str] = frozenset(
    r.category for r in _OOC_RING if r.last_resort_send_original
)
SOFT_JUDGE_CATEGORIES: frozenset[str] = frozenset(r.category for r in _OOC_RING if r.is_soft_judge)


def inspect_outbound_ooc(
    text: str,
    *,
    tier: str = "roleplay",
    user_text: str = "",
    exposed_tool_names: Sequence[str] = (),
    view: Optional[OutboundTextView] = None,
    only_always_enforced: bool = False,
) -> Optional[FirewallHit]:
    """按极窄硬底线 ``_OOC_RING`` 检测出戏。``tier="plain"`` 直接放行。"""
    if not text or tier == "plain":
        return None
    ctx = OocScanContext(text=text, user_text=user_text, exposed_tool_names=exposed_tool_names, view=view)
    for rule in _OOC_RING:
        if only_always_enforced and not rule.always_enforce:
            continue
        matched = rule.match(ctx)
        if matched is not None:
            return FirewallHit(category=rule.category, matched=matched)
    return None


def build_ooc_warning(hit: FirewallHit) -> str:
    """按 ``_OOC_RING`` 取出对应类别的重说系统提醒。"""
    rule = _OOC_RULE_BY_CATEGORY[hit.category] if hit.category in _OOC_RULE_BY_CATEGORY else None
    if rule is None:
        return _warn_soft_judge(hit)
    return rule.render_warning(hit)


def ooc_rule_for(category: str) -> Optional[OocRule]:
    """按类目查找 ``_OOC_RING`` 规则条目。"""
    return _OOC_RULE_BY_CATEGORY[category] if category in _OOC_RULE_BY_CATEGORY else None
