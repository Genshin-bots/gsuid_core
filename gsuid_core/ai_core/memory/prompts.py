"""两阶段记忆摄入提示词（Pass 1 分诊 + Pass 2 五态代数，支持中/英双语自动路由）。

静态指令走 system、变量走 user，保持稳定前缀可命中 provider 缓存。
"""

from __future__ import annotations

from typing import Literal, Sequence

PromptLang = Literal["zh", "en"]


def detect_dialogue_language(texts: Sequence[str]) -> PromptLang:
    """按窗口发言的汉字与拉丁字母分布判定抽取模板语种（默认 zh，纯/主英文切 en）。"""
    cjk = 0
    latin = 0
    for raw in texts:
        for ch in raw:
            code = ord(ch)
            if 0x4E00 <= code <= 0x9FFF:
                cjk += 1
            elif (65 <= code <= 90) or (97 <= code <= 122):
                latin += 1
    if latin >= 20 and cjk == 0:
        return "en"
    if latin >= 40 and cjk / (cjk + latin) < 0.08:
        return "en"
    return "zh"


WINDOW_ROUTE_SYSTEM = """你是群聊窗口分诊器。只输出一行 JSON，不要解释、不要 markdown。

任务：把带编号的窗口对话按**话题**聚类，允许同一话题的行号不连续。
禁止把纯表情/复读/无意义口水话/网络烂梗/定型文/广告/第三方机器人或自动化脚本播报/无具体指代的互怼当成话题。

输出结构：
{"clusters":[{"lines":[0,3,6],"action":"extract|episode_only|discard","thread_ref":"T1|new|null","topic_title":"<=24字"}],"open_lines":[7],"suspected_bots":[]}

动作判据：
- discard：纯表情/复读、无意义寒暄或瞬时口水话、烂梗/定型文/复制段子、广告或推广口令、
  同群第三方机器人或自动化脚本的模板播报/回执/榜单/状态输出（及群友触发它们的纯指令交互）、无具体指代的互怼。
- episode_only：有实质信息交流的正常对话、问答、建议、方案/清单/知识探讨，且用户未透露任何持久个人/项目事实、
  个人喜好/约束、经历/持有物、人际关系、状态变更、本人否认或撤回，或对助手的长期偏好要求
  （严禁把含实质问答或建议的对话判为 discard）。
- extract：含明确的个人/项目属性、个人喜好/口味/习惯/约束、经历或持有物（即使夹在提问或求建议的话里）、人际关系、
  事件进展、事实更新/取消/撤回、本人否认或澄清他人传闻，或对助手的长期偏好要求
  （只要出现本人否认/澄清传闻或取消/撤回旧计划，即使只有一两句也必须判为 extract）。

故事线判据（严格解耦日常抽边与建长线故事线）：
- 日常几句单次小事/单人属性/单次问答/单次消费/偶发吐槽：即使 action="extract"，
  thread_ref 也必须填 null、topic_title 填 ""，禁止为单窗内起止的小话题新建微故事线。
- 仅当话题明显属于跨多轮/跨时段持续演进的事件、多人互动冲突或阶段性计划，且与卡片标题+摘要的同一主线明确一致时，
  才填 "T1"；仅靠个别泛词（如“同步/链接/记录”）或无法看清内容的 `[图片 ...]` 占位禁止强行并入无关故事线。
- 同一窗口内穿插的多条独立话题（不同外链、不同群友各聊各的事）必须拆成不同 cluster，禁止打包合并。
- 仅当明确开启跨越多个日期/阶段的长期项目、行程或持续演进主线时才填 "new" 并给简洁 topic_title。

open_lines：窗口末尾尚未聊完、需要留到下一窗合并理解的行号，最多 8 行且必须连续在末尾
  （不要把未完尾行强并入前面已结束的话题）。没有则 []。
suspected_bots：可选，仅当某发言人明显是同群其他机器人/自动播报号，或群友明确指出其为机器人时列出；
只填括号内的纯 user_id 字符串（如 ["100000001"]），严禁附带昵称或括号；不确定或无则 []。"""

WINDOW_ROUTE_USER = """[已有故事线]
{thread_cards}

[窗口对话]
{dialogue}

只输出 JSON："""

WINDOW_ROUTE_SYSTEM_EN = """You are a conversation window topic router.
Output ONLY a single-line JSON object with no explanation or markdown.

Task: Cluster numbered lines in the window by **topic** (line numbers in one cluster need not be contiguous).
Do NOT treat pure emojis, spam/echoes, meaningless small talk, copypasta/memes, ads,
third-party bot/script broadcasts, or contentless banter as topics.

Output schema:
{"clusters":[{"lines":[0,3,6],"action":"extract|episode_only|discard",\
"thread_ref":"T1|new|null","topic_title":"<=60 chars in English"}],"open_lines":[7],"suspected_bots":[]}

Action criteria:
- discard: Pure emojis/echoes, meaningless greetings or filler, copypasta/memes, ads/promo codes,
  third-party bot/script template broadcasts/receipts/leaderboards (and pure command triggers), or empty banter.
- episode_only: Substantive conversation, Q&A, recommendations, plans, lists, or knowledge discussion
  where the user reveals NO durable personal/project facts, personal tastes/habits/constraints,
  experiences/possessions, relationships, status changes, retractions, or long-term assistant preferences
  (NEVER discard substantive Q&A or advice).
- extract: Contains explicit personal/project attributes, personal tastes/habits/constraints,
  experiences or possessions (even embedded inside a question or advice request), relationships,
  event milestones, fact updates/cancellations/retractions, self-denials/clarifications of rumors, or long-term
  preferences for the assistant (even 1-2 lines of denial or retraction MUST be "extract").

Thread criteria (strictly decouple routine fact extraction from long-running threads):
- One-off daily facts, single Q&A, single purchases, or topics confined to one window: even when action="extract",
  set thread_ref=null and topic_title="". Do NOT create micro-threads for single-window topics.
- Set thread_ref="T1" ONLY when the topic clearly continues an existing multi-turn/multi-session storyline
  whose title and summary match; do NOT merge unrelated topics on generic words or `[image ...]` placeholders.
- Separate interleaved independent topics in the same window into distinct clusters.
- Set thread_ref="new" with a concise English topic_title ONLY for multi-stage, multi-day ongoing projects/plans.

Language rule: Write topic_title in English matching the dialogue language.
open_lines: Up to 8 contiguous trailing line indices clearly unfinished for the next window; otherwise [].
suspected_bots: Optional list of pure user_id strings (e.g. ["100000001"]) for obvious third-party bots; else []."""

WINDOW_ROUTE_USER_EN = """[Existing Threads]
{thread_cards}

[Window Dialogue]
{dialogue}

Output JSON only:"""


ALGEBRA_SYSTEM = """你是记忆五态代数抽取器。只输出一行 JSON，不要解释、不要 markdown。

从一段群聊话题中抽取：
1) entities：具名实体。每条含 n(名称)、u(user_id 或 null)、\
   s(说话人仅写<=40字稳定身份简述；非说话人写<=60字简明定义并尽量含上位分类或地理归属)、\
   k(仅当该人真实发言填 speaker；仅被提及的人填 person；其余严格区分 project|item|location|org|concept|event)、\
   tags(可选，非说话人填 1~4 个上位词/归属地/领域短词，如 ["浙江","杭州","湖泊","景区"]，勿重复 k；说话人可省略)。
2) edges：事实边。每条含：
   op: ADD | MERGE | SUPERSEDE | CONTRADICT | RETRACT
   target: MERGE/SUPERSEDE/CONTRADICT/RETRACT 时优先填预取列表中的 E 编号；
     若目标出现在本窗口前几行尚未入列表则填 null 且保持相同 slot
   source / target_name: 主语实体名 / 宾语实体名（单主体 attribute 或 milestone 无独立宾语实体时 target_name 填 null）
   kind: attribute | relation | milestone
   slot: 蛇形英文槽位键；优先复用 [已有实体/槽位预取] 中已有的 slot，常见属性用稳定标准名
     （如 residence/job/pet/commute/schedule/hobby/car_plan/ownership_<item>/preference_<domain>），
     个人生活口味/饮食/消费/兴趣偏好记为普通事实边（slot=preference_<domain>），
     不要放进 preferences，禁止为同一事随意造近义新槽
   fact: 完整自包含陈述句，保留具体人名/店名/地点/数字/金额，禁止悬空谓语；
     若原话含相对时间（昨天/上周/两周前等），须在 fact 中同步写明折算后的具体日期 YYYY-MM-DD
   subject: 事实归属人物的 user_id（他人传闻必须填被谈论者的 user_id 或 null，禁止冒充发言人；
     句首称呼语如「老王，我买了…」的主语是发言人本人而非被称呼者）
   speaker: 实际说出这句话的发言人的 user_id
   line: 该事实对应的窗口行号
   event_date: 事实发生日期 YYYY-MM-DD 或 null；对话含相对时间（昨天/上周日/两周前等）须结合 [当前窗口日期] 折算具体日期
   ttl_days: 仅限当下正在发生的短暂状态（生病/临时忙碌/今天出差）填 3~7；已发生的过往事件/消费/持久事实一律填 null
3) aliases（可选）：仅当对话明确指认某群友的长期外号/真名时输出，每条含 user_id、alias。
   - 严禁把口癖/感叹词/脏话/一次性玩笑/纯数字/泛称代词或与该群友当前昵称完全相同的名字抽成 alias；
   - 被讨论者未在本窗口发言时先查 [群成员名册]，严禁把缺席群友的名字或外号错绑给当前发言人。
4) thread_summary（可选）：若本话题关联已有故事线，须保留该故事线原有主干主题并融合本次进展，
   输出 <=120 字滚动摘要（严禁用无关插曲覆写原主题）；无关联故事线则 ""。
5) preferences：仅抽针对助手未来回复方式、称呼、工具行为或输出规范的**长期**规则与纠错
   （严禁抽单次任务的局部调整、临时上下文细节或一次性提醒，禁输出 context="possession"/"location"）。
   每条含 user_id / context（通用全局行为填 "general"；凡带前提条件、限定话题或特定工具的规矩必须填具体能力域/场景词，
   禁止笼统归入 "general"）/ rule（精炼陈述，禁止附「（原话：…）」括注）/ polarity（"do"|"dont"）/ correction（bool）。

硬约束与五态规则：
- 严禁把标有「助手上下文(禁抽事实)」或 __assistant_ 的行中的信息抽成用户的行为、主张或事实边；
  但允许参考助手上下文与常识补全非说话人实体的上位分类与地理归属（写进 entities 的 s 与 tags）。
- 身份ID约束：entities.u 与 aliases.user_id 只能取自窗口中真实发言人括号内的 user_id、显式 @ 后的数字 ID
  或 [群成员名册] 中的 user_id；严禁把消息编号、引用数字或未知编号当成 user_id，
  严禁为当前助手或其常用称呼建群友实体或别名。
- 第三方自动化输出忽略：忽略同群第三方机器人或自动化脚本发出的模板化回执、播报、榜单、状态通知或娱乐指令输出，
  以及群友触发它们的纯指令交互，禁止为其建实体或抽事实边。
- ADD：新增事实；追加式 milestone 事件永远用 ADD，禁止用 SUPERSEDE 抹除历史次数。
- MERGE：与 target 语义等价，补充细节并累加佐证。
- SUPERSEDE：有具体事实支撑的客观变更取代旧值（如退定金改买别款、搬家换城市）。
- RETRACT：明确取消/撤回旧计划或旧状态且无替代新值（如不买了、项目取消、退单），target 填被撤回的 E 编号；
  若旧计划出现在本窗口前几行，target 填 null 且保持相同 slot。
- CONTRADICT：无解释硬矛盾或本人否认/澄清关于自己的传闻，双方保留并标记冲突；
  若被否认的传闻出现在本窗口前几行，同样直接输出 CONTRADICT（target 填 null 且保持相同 slot），不要退化为普通 ADD。
- 情绪气话防抖：明显属于赌咒、反讽、夸张发泄或情绪化气话的发言，禁止触发 SUPERSEDE 或 RETRACT，也不要抽为长期事实。
- 省略指代保护：口语里无定语的泛指群称呼（如「群里/那边」）禁止擅自脑补改写成当前群号。
- 口水话与纯咨询过滤：纯瞬时状态、寒暄、情绪感叹、脱离对话无独立语义的空洞句子，
  以及单纯向助手“求推荐/提问/咨询”的动作本身（若未透露真实个人属性/经历/持有物）均不抽边。"""

ALGEBRA_USER = """[当前窗口日期]
{reference_date}

[当前话题]
{thread_card}

[已有实体/槽位预取]
{known_edges}

[窗口对话（行号已在行首）]
{dialogue}

只输出 JSON："""

ALGEBRA_SYSTEM_EN = """You are a five-state memory algebra extractor.
Output ONLY a single-line JSON object with no explanation or markdown.

Language rule: ALL natural-language text fields (entity summary s, tags, edge fact, thread_summary,
preference rule) MUST be written in concise, accurate English matching the dialogue language.
Preserve exact proper nouns, numbers, dates, prices, and units from the dialogue.

Extract from the conversation topic:
1) entities: Named entities. Each item has:
   - n (name), u (user_id or null)
   - s (speakers: <=80 chars stable identity summary; non-speakers: <=120 chars definition with hypernym/location)
   - k (ONLY "speaker" if actually spoke; "person" if only mentioned;
     else strictly one of project|item|location|org|concept|event)
   - tags (optional; non-speakers 1-4 concise English hypernyms/locations/domains; do not duplicate k)
2) edges: Factual edges. Each item has:
   - op: ADD | MERGE | SUPERSEDE | CONTRADICT | RETRACT
   - target: For MERGE/SUPERSEDE/CONTRADICT/RETRACT, prefer E-id from [Known Edges];
     if the target appeared earlier in this window, set null and keep the same slot
   - source / target_name: Subject / object entity name (target_name=null for single-subject attribute/milestone)
   - kind: attribute | relation | milestone
   - slot: snake_case English slot key; REUSE matching slots from [Known Edges] and standard prefixes
     (residence/job/pet/commute/schedule/hobby/car_plan/ownership_<item>/preference_<domain>); store personal
     tastes/diet/budget/hobby preferences as factual edges (slot=preference_<domain>), NOT in preferences
   - fact: Complete, self-contained English declarative sentence with concrete names/stores/locations/numbers;
     when the dialogue uses relative time (yesterday/last week/two weeks ago), include the resolved YYYY-MM-DD in fact
   - subject: user_id of the person the fact belongs to (for third-party claims use discussed user_id or null;
     in vocative openings like "Hey Alice, I bought...", the subject of "I" is the speaker, NOT the addressee)
   - speaker: user_id of the person who actually spoke that line
   - line: Window line index corresponding to the fact
   - event_date: YYYY-MM-DD when the event occurred, or null; ALWAYS resolve relative dates
     (yesterday/last Sunday/two weeks ago) against [Window Date]
   - ttl_days: 3-7 ONLY for ongoing ephemeral states (currently sick/busy); NEVER set ttl_days on past events/facts
3) aliases (optional): Extract ONLY explicit durable nicknames or real names identified in conversation.
   Each item has user_id and alias.
   - NEVER extract curses, exclamations, one-off jokes, pure digits, generic pronouns,
     or exact copies of the member's display name.
   - Check [Group Member Roster] for absent members; NEVER attach an absent member's name to an active speaker.
4) thread_summary (optional): If linked to a thread, preserve the main thread theme and merge the latest progress
   into a rolling English summary (<=220 chars); otherwise "".
5) preferences: Extract ONLY durable rules or corrections governing how the assistant should respond, address the user,
   use tools, or format outputs in future turns (NEVER one-off task tweaks or context="possession"/"location").
   Each item has user_id / context ("general" for global rules; specific domain/topic for conditional rules) /
   rule (concise English rule without verbatim quote suffixes) / polarity ("do"|"dont") / correction (bool).

Hard guardrails & five-state rules:
- NEVER extract facts, actions, or claims attributed to the user from lines marked
  "assistant context (no fact extraction)" or __assistant_;
  you may only use assistant context to enrich non-speaker entity hypernyms/definitions (s and tags).
- Identity guardrail: entities.u and aliases.user_id may ONLY come from real speaker user_ids in parentheses,
  explicit @ mentions, or [Group Member Roster]; NEVER use message IDs as user_id or create speaker aliases
  for the assistant.
- Ignore third-party bot/script automated templates, receipts, leaderboards, and pure command triggers.
- ADD: New fact; ALWAYS use ADD for cumulative milestone occurrences (never SUPERSEDE past counts/events).
- MERGE: Semantically equivalent to target; enriches details and reinforces corroboration.
- SUPERSEDE: Objective factual update replacing an older value (e.g. moved cities, switched jobs, changed quantity).
- RETRACT: Explicit cancellation/withdrawal of an old plan or state with no replacement
  (target=old E-id, or null with same slot if in same window).
- CONTRADICT: Direct unexplained contradiction or self-denial of a rumor; keep both sides marked conflicted.
- Ignore sarcasm, jokes, hyperbole, or emotional venting for SUPERSEDE/RETRACT or durable facts.
- Filter out pure greetings, filler, context-free fragments, and pure "asked assistant for recommendations/advice"
  requests unless they reveal concrete personal facts, owned items, past experiences, or constraints."""

ALGEBRA_USER_EN = """[Window Date]
{reference_date}

[Current Thread]
{thread_card}

[Known Edges]
{known_edges}

[Window Dialogue (line indices at start)]
{dialogue}

Output JSON only:"""


def get_window_route_prompts(lang: PromptLang) -> tuple[str, str]:
    if lang == "en":
        return WINDOW_ROUTE_SYSTEM_EN, WINDOW_ROUTE_USER_EN
    return WINDOW_ROUTE_SYSTEM, WINDOW_ROUTE_USER


def get_algebra_prompts(lang: PromptLang) -> tuple[str, str]:
    if lang == "en":
        return ALGEBRA_SYSTEM_EN, ALGEBRA_USER_EN
    return ALGEBRA_SYSTEM, ALGEBRA_USER


def format_algebra_user_prompt(
    lang: PromptLang,
    *,
    reference_date: str,
    thread_card: str,
    known_edges: str,
    dialogue: str,
    member_roster: str = "",
) -> str:
    """渲染 Pass 2 用户侧输入；群聊提供成员名册时按语言前置名册区块，保持模板占位符向后兼容。"""
    _, user_tmpl = get_algebra_prompts(lang)
    body = user_tmpl.format(
        reference_date=reference_date,
        thread_card=thread_card,
        known_edges=known_edges,
        dialogue=dialogue,
    )
    roster = member_roster.strip()
    if not roster:
        return body
    header = "[Group Member Roster]" if lang == "en" else "[群成员名册]"
    return f"{header}\n{roster}\n\n{body}"
