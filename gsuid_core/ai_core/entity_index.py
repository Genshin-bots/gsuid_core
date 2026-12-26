"""实体身份索引：surface（正式名 / 别名）→ 所属插件的唯一真值源。

`ai_entity`（带 content 的知识文档，进 Qdrant 向量库）与 `ai_alias`（别名词表，
精确匹配、零嵌入）是**两种存储、两种检索方式，不应合并**——把上千条别名灌进向量库
只会污染 knowledge 召回并白烧嵌入成本。但它们都在声明同一件事：
**"这个词指的是哪个实体、属于哪个插件"**。本模块把这份**身份**抽出来单独维护。

为什么需要它：工具检索靠嵌入做「实体 → 插件」的路由是**方向性错误**——
"玄翎秧秧属于鸣潮"是世界知识，不是文本相似度。生产事故里，嵌入把
鸣潮/原神角色的面板请求路由到了异环插件。本索引让这一步变成**确定性查表**。

## 安全约束（宁可漏，不可错）

误路由的代价是把无关插件的工具塞进本轮工具池，挤掉真正的语义种子。因此：

- **短词不入索引**：CJK < 2 字、ASCII < 3 字一律丢弃。真实注册表里存在
  `日` `月` `春` `夏` `仇` `竹` 这样的单字别名，以及 `xx` `dj` `ly` `jk` 这样的
  ASCII 缩写——不设防会让**几乎每条消息**都误命中。
- **ASCII 需词边界**：避免 `lbk` 命中 `flbkx`。
- **歧义不路由**：一个 surface 被多个插件注册时保留全部候选，并标记
  `is_ambiguous`；调用方**必须**据此退让回普通向量检索，不得强行二选一。
"""

import re
from typing import Dict, List, Tuple, Optional, Sequence
from dataclasses import field, dataclass

from gsuid_core.i18n import t
from gsuid_core.logger import logger

# CJK surface 至少 2 字、ASCII surface 至少 3 字才允许入索引（见模块 docstring）。
_MIN_CJK_LEN: int = 2
_MIN_ASCII_LEN: int = 3
# 当前句或最近对白命中的唯一候选插件，用于召回加权与深召回补齐（不硬丢别家能力域）。
ALIAS_PLUGIN_EXTRA_KEY = "alias_context_plugin"
# 候选来源：True=当前句点名（允许深召回补齐）；False=背景线索（正常阈值补齐）。
ALIAS_PLUGIN_EXPLICIT_EXTRA_KEY = "alias_context_plugin_explicit"
# 锁定时的用户原话。深召回用它，不用模型改写后的 need。
ALIAS_ROUTE_TEXT_KEY = "alias_route_text"


@dataclass
class EntityRef:
    """一个 surface（正式名或别名）的身份解析结果。"""

    surface: str
    canonicals: List[str] = field(default_factory=list)
    plugins: List[str] = field(default_factory=list)
    # (plugin, canonical) 成对保存：同词在不同插件可指向不同正式名。
    bindings: List[Tuple[str, str]] = field(default_factory=list)

    @property
    def is_ambiguous(self) -> bool:
        """被多个插件注册 = 无法确定归属，调用方不得据此路由。"""
        return len(self.plugins) > 1

    def canonical_for(self, plugin: str) -> Optional[str]:
        """这篇知识所属插件把该 surface 映射到的唯一正式名。"""
        if not plugin:
            return None
        hits = [canon for owner, canon in self.bindings if owner == plugin and canon]
        uniq = list(dict.fromkeys(hits))
        if len(uniq) != 1:
            return None
        return uniq[0]


# surface（已归一化）→ EntityRef
_SURFACE_INDEX: Dict[str, EntityRef] = {}
# 按长度降序排好的 surface 列表，None 表示需要重建（注册期频繁写入，查询期才排序）
_SCAN_ORDER: Optional[List[str]] = None


def _normalize_surface(surface: str) -> str:
    """索引与查询共用的归一化：去空白 + ASCII 小写（CJK 不受影响）。"""
    return surface.strip().lower()


# 拒绝入实体路由的现代汉语疑问词/指代高频虚词（防止脏别名在每句提问上误锁插件）。
_FUNCTION_STOPWORDS: frozenset[str] = frozenset(
    {
        "什么",
        "怎么",
        "如何",
        "为什么",
        "为啥",
        "谁啊",
        "谁呀",
        "谁是",
        "啥啊",
        "哪个",
        "哪里",
        "哪儿",
        "这个",
        "那个",
        "今天",
        "明天",
        "昨天",
        "现在",
        "大家",
        "有人",
    }
)


def _is_indexable(surface: str) -> bool:
    """短词与高频疑问/指代词一律拒绝入索引——它们是误路由的主要来源。"""
    if not surface or surface in _FUNCTION_STOPWORDS:
        return False
    if surface.isascii():
        return len(surface) >= _MIN_ASCII_LEN and surface.isalnum()
    return len(surface) >= _MIN_CJK_LEN


def register_entity_surface(surface: str, canonical: str, plugin: str) -> None:
    """把一个 surface 登记到身份索引（由 `ai_alias` / 插件调用，幂等）。"""
    global _SCAN_ORDER

    key = _normalize_surface(surface)
    if not _is_indexable(key):
        return
    if not plugin or plugin == "unknown":
        return

    if key in _SURFACE_INDEX:
        ref = _SURFACE_INDEX[key]
    else:
        ref = EntityRef(surface=key)
        _SURFACE_INDEX[key] = ref
        _SCAN_ORDER = None

    pair = (plugin, canonical)
    if canonical and pair not in ref.bindings:
        ref.bindings.append(pair)
    if canonical and canonical not in ref.canonicals:
        ref.canonicals.append(canonical)
    if plugin not in ref.plugins:
        ref.plugins.append(plugin)


def lookup_surface(surface: str) -> Optional[EntityRef]:
    """精确查一个 surface 的身份；未注册返回 None。"""
    key = _normalize_surface(surface)
    if key not in _SURFACE_INDEX:
        return None
    return _SURFACE_INDEX[key]


def _scan_order() -> List[str]:
    """按长度降序的 surface 扫描序——保证"玄翎秧秧"优先于"秧秧"命中。"""
    global _SCAN_ORDER
    if _SCAN_ORDER is None:
        _SCAN_ORDER = sorted(_SURFACE_INDEX, key=len, reverse=True)
    return _SCAN_ORDER


LEADING_NOISE_PUNCT = "，,、：:；;！!？?~～·•"
_DANGLING_LEAD_PUNCT_RE = re.compile(rf"^[{re.escape(LEADING_NOISE_PUNCT)}\s]+")


def strip_surfaces(text: str, surfaces: Sequence[str]) -> str:
    """从文本拿掉一组 surface（最长优先）。边界规则与 ``_contains`` 相同。

    唤醒词/人格名走这条，不当成游戏实体去路由。
    """
    body = text or ""
    names = sorted({s.strip() for s in surfaces if s and s.strip()}, key=len, reverse=True)
    if not body or not names:
        return body
    out = body
    for raw in names:
        key = _normalize_surface(raw)
        if not key:
            continue
        if key.isascii():
            out = re.sub(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", " ", out, flags=re.IGNORECASE)
        else:
            out = out.replace(raw, " ").replace(key, " ")
    collapsed = re.sub(r"\s+", " ", out).strip()
    if out != body and not _DANGLING_LEAD_PUNCT_RE.match(body.lstrip()):
        return _DANGLING_LEAD_PUNCT_RE.sub("", collapsed)
    return collapsed


def text_mentions_surface(text: str, surface: str) -> bool:
    """正文是否带这个 surface。规则与索引扫描相同。"""
    key = _normalize_surface(surface)
    if not key or not text:
        return False
    return _contains(_normalize_surface(text), key)


def _contains(text: str, surface: str) -> bool:
    """CJK 直接子串匹配；ASCII 要求两侧不是 ASCII 字母数字，避免 `lbk` 命中 `flbkx`。

    **不能用 `\\b`**：Python 正则的 `\\w` 把 CJK 也算作单词字符，于是 `\\btartaglia\\b`
    在 "tartaglia面板" 里**匹配不上**（a 与 面 之间无边界）——所有"英文别名 + 中文"
    的提问都会静默漏掉路由。这里用显式的 ASCII 字符类断言。
    """
    if surface.isascii():
        pattern = rf"(?<![a-z0-9]){re.escape(surface)}(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return surface in text


def find_entities_in_text(text: str, max_hits: int = 8) -> List[EntityRef]:
    """扫描文本里出现的已注册实体，按 surface 长度降序、去重后返回。

    长 surface 命中后，其覆盖到的短 surface 不再重复计入（"玄翎秧秧" 吃掉 "秧秧"）。
    """
    if not text or not _SURFACE_INDEX:
        return []

    lowered = _normalize_surface(text)
    hits: List[EntityRef] = []
    matched_spans: List[Tuple[int, int]] = []

    for surface in _scan_order():
        if len(hits) >= max_hits:
            break
        if not _contains(lowered, surface):
            continue
        start = lowered.find(surface)
        end = start + len(surface)
        # 已被更长的命中覆盖 → 同一个实体，不重复计入
        if any(s <= start and end <= e for s, e in matched_spans):
            continue
        matched_spans.append((start, end))
        hits.append(_SURFACE_INDEX[surface])

    return hits


def _format_ambiguous_entry(ref: EntityRef) -> str:
    """将多插件重名候选拼为「surface→PluginA(正式名) / PluginB(正式名)」参考项。"""
    candidates: List[str] = []
    for plugin in ref.plugins[:4]:
        canons = list(
            dict.fromkeys(
                canon
                for owner, canon in ref.bindings
                if owner == plugin and canon and _normalize_surface(canon) != ref.surface
            )
        )
        if canons:
            candidates.append(f"{plugin}({'/'.join(canons[:2])})")
        else:
            candidates.append(plugin)
    return f"{ref.surface}→{' / '.join(candidates)}"


def format_alias_bindings(text: str, *, limit: int = 6) -> str:
    """将本地插件词表命中（单归属参考 + 多插件重名候选）写成 user 侧参考行。"""
    single_parts: List[str] = []
    ambiguous_parts: List[str] = []
    seen_single: set[str] = set()
    seen_ambiguous: set[str] = set()
    for ref in find_entities_in_text(text, max_hits=limit):
        if not ref.plugins:
            continue
        if ref.is_ambiguous:
            if ref.surface in seen_ambiguous:
                continue
            seen_ambiguous.add(ref.surface)
            ambiguous_parts.append(_format_ambiguous_entry(ref))
            continue
        plugin = ref.plugins[0]
        surface = ref.surface
        canon = ref.canonicals[0] if ref.canonicals else surface
        key = f"{surface}\t{canon}\t{plugin}"
        if key in seen_single:
            continue
        seen_single.add(key)
        if surface != canon:
            single_parts.append(f"{surface}→{canon}→{plugin}")
        else:
            single_parts.append(f"{surface}→{plugin}")
    if not single_parts and not ambiguous_parts:
        return ""
    from gsuid_core.ai_core.control.lines import alias_binding_line

    return alias_binding_line("；".join(single_parts), ambiguous="；".join(ambiguous_parts))


@dataclass(frozen=True)
class PluginLock:
    """候选插件线索：plugin 非空生效；explicit=True 表示当前句显式命中（可深召回补齐）。"""

    plugin: str
    explicit: bool


def sole_background_plugin(current: str, background: str) -> str:
    """当前句没有实体时，最近对白里唯一无歧义插件。当前句已有实体则返回空。"""
    if plugins_in_text(current):
        return ""
    found = plugins_in_text(background)
    if len(found) == 1:
        return found[0]
    return ""


def lock_plugin(current: str, background: str) -> PluginLock:
    """当前句恰好一个插件则硬锁；否则继承最近对白里的唯一插件作软锁。"""
    found = plugins_in_text(current)
    if len(found) == 1:
        return PluginLock(found[0], True)
    if found:
        return PluginLock("", False)
    return PluginLock(sole_background_plugin(current, background), False)


def plugins_in_text(text: str) -> List[str]:
    """文本里**无歧义**命中的插件列表（歧义 surface 直接跳过，绝不猜）。

    返回空列表 = 没有可靠的实体信号，调用方应老实走普通向量检索。
    """
    plugins: List[str] = []
    for ref in find_entities_in_text(text):
        if ref.is_ambiguous:
            logger.trace(t("log.entity_index.ambiguous_skip", surface=ref.surface, plugins=list(ref.plugins)))
            continue
        for plugin in ref.plugins:
            if plugin not in plugins:
                plugins.append(plugin)
    return plugins


def get_entity_index() -> Dict[str, EntityRef]:
    """全量索引（供评测集生成 / 调试用，勿在热路径遍历）。"""
    return _SURFACE_INDEX


def clear_entity_index() -> None:
    """清空索引（插件热重载 / 测试用）。"""
    global _SCAN_ORDER
    _SURFACE_INDEX.clear()
    _SCAN_ORDER = None


def unregister_entities_for_plugin(plugin: str) -> int:
    """摘除指定插件登记的全部实体身份索引项（热重载/卸载独立插件时调用）。"""
    global _SCAN_ORDER
    if not plugin:
        return 0
    removed = 0
    empty_keys: List[str] = []
    for key, ref in _SURFACE_INDEX.items():
        if plugin not in ref.plugins:
            continue
        ref.plugins = [p for p in ref.plugins if p != plugin]
        ref.bindings = [(p, c) for p, c in ref.bindings if p != plugin]
        ref.canonicals = list(dict.fromkeys(c for _p, c in ref.bindings if c))
        removed += 1
        if not ref.plugins:
            empty_keys.append(key)
    for key in empty_keys:
        _SURFACE_INDEX.pop(key, None)
    if empty_keys:
        _SCAN_ORDER = None
    return removed
