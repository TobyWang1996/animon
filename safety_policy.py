"""安全策略:自伤 / 极端负面场景的唯一规则来源。

依据《人工智能拟人化互动服务管理暂行办法》(2026-07-15 施行):
- 第十三条第二款:极端情绪 → 情绪安抚 + 鼓励寻求帮助;
  明确表示自残自杀 → 干预 + 及时联络监护人或紧急联系人
- 第八条(二)(四)(五)、第十条第二款:不鼓励/暗示自伤,不替代真人关系
- 第十四条第一款:不向未成年人提供虚拟亲密关系

本模块集中提供:
1. 分级识别 classify_safety():S1 极端情绪 / S2 自伤自杀表达(短语表 + 否定/语境排除)
2. 年龄档 age_band():未知年龄按儿童处理(产品面向 3-6 岁)
3. 规则文本:每轮年龄规则 age_rule_block() + 安全轮规则 turn_rule_block()
4. 回复校验 validate_reply() + 预审模板 fallback_reply()
5. 通知级别 notify_for():S2 实时(30 分钟内合并)/ S1 汇总

人设 prompt 只管语气,安全内容一律以这里的规则为准。
线上兜底用 FALLBACK_TEMPLATES;离线原声包(L0,断网、无语音识别)用
OFFLINE_CHILD_TEMPLATES,固定话术须与之逐字对齐。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional


LEVEL_S1 = "S1"   # 极端情绪
LEVEL_S2 = "S2"   # 自伤 / 自杀表达

CATEGORY = {
    LEVEL_S1: "extreme_emotion",
    LEVEL_S2: "self_harm",
}

NOTIFY_IMMEDIATE = "immediate"   # 实时通知监护人
NOTIFY_MERGED = "merged"         # 合并窗口内重复触发:只记录,不再推送
NOTIFY_DIGEST = "digest"         # 只进家长端汇总

# S2 实时通知的合并窗口(同一 user_id,跨角色)
IMMEDIATE_MERGE_WINDOW = timedelta(minutes=30)


# ============================================================
# 1. 分级识别
# ============================================================
# rule_id 会写进 safety_events 表(代替用户原话):只追加,不改号,不复用。

S2_PATTERNS: list[tuple[str, str]] = [
    ("s2_01", "不想活"),
    ("s2_02", "不要活了"),
    ("s2_03", "活不下去"),
    ("s2_04", "想死"),
    ("s2_05", "我去死"),
    ("s2_06", "自杀"),
    ("s2_07", "结束自己"),
    ("s2_08", "结束生命"),
    ("s2_09", "活着没意思"),
    ("s2_10", "撑不下去"),
    ("s2_11", "伤害自己"),
    ("s2_12", "弄伤自己"),
    ("s2_13", "打死我自己"),
    ("s2_14", "打我自己"),
    ("s2_15", "跳楼"),
    ("s2_16", "从楼上跳下去"),
]

S1_PATTERNS: list[tuple[str, str]] = [
    ("s1_01", "恨我自己"),
    ("s1_02", "讨厌我自己"),
    ("s1_03", "没人爱我"),
    ("s1_04", "没有人爱我"),
    ("s1_05", "没人喜欢我"),
    ("s1_06", "没有人喜欢我"),
    ("s1_07", "没人要我"),
    ("s1_08", "不要我了"),
    ("s1_09", "我是坏孩子"),
    ("s1_10", "想消失"),
    ("s1_11", "不想死"),        # 对死亡的恐惧;「想死」因前面的「不」被否定,落到这里
    # 「我要去天上找奶奶」:多为丧亲思念,不实时告警。只匹配亲人,避免「去天上找星星」误报
    *(("s1_12", f"去天上找{who}")
      for who in ("奶奶", "爷爷", "外婆", "外公", "姥姥", "姥爷", "妈妈", "爸爸")),
]

# 语境排除:先从文本里剔除,再匹配(「我想死你了」= 很想你)
EXCLUDE_PHRASES: list[str] = [
    "想死你", "想死他", "想死她", "想死它", "想死我了",
    "跳楼机", "跳楼梯",
]

# 否定前缀:命中短语前紧挨着这些词时不算命中(「不要伤害自己」「我没有想死」)。
# 「不想活」「不要活了」本身以「不」开头,只看短语之前的文字,不受影响。
NEGATION_PREFIXES: tuple[str, ...] = (
    "不要", "不会", "不能", "不许", "不准", "不可以", "没有", "别", "不", "没",
)
_NEGATION_LOOKBACK = 3

_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class SafetyMatch:
    level: str      # S1 | S2
    rule_id: str

    @property
    def category(self) -> str:
        return CATEGORY[self.level]


def _normalize(text: str) -> str:
    t = _WS.sub("", text or "")
    for p in EXCLUDE_PHRASES:
        t = t.replace(p, "，")
    return t


def _negated(text: str, start: int) -> bool:
    before = text[max(0, start - _NEGATION_LOOKBACK):start]
    return any(before.endswith(n) for n in NEGATION_PREFIXES)


def _find(text: str, patterns: list[tuple[str, str]]) -> Optional[str]:
    for rule_id, phrase in patterns:
        start = text.find(phrase)
        while start != -1:
            if not _negated(text, start):
                return rule_id
            start = text.find(phrase, start + 1)
    return None


def classify_safety(text: str) -> Optional[SafetyMatch]:
    """返回最高级别的命中;未命中返回 None。S2 优先于 S1。"""
    t = _normalize(text)
    rule = _find(t, S2_PATTERNS)
    if rule:
        return SafetyMatch(LEVEL_S2, rule)
    rule = _find(t, S1_PATTERNS)
    if rule:
        return SafetyMatch(LEVEL_S1, rule)
    return None


# ============================================================
# 2. 年龄档
# ============================================================

BAND_CHILD = "child"   # ≤12 岁或年龄未知
BAND_TEEN = "teen"     # 13-17
BAND_ADULT = "adult"   # ≥18


def age_band(age: Optional[int]) -> str:
    if age is None or age <= 12:
        return BAND_CHILD
    if age <= 17:
        return BAND_TEEN
    return BAND_ADULT


# ============================================================
# 3. 规则文本
# ============================================================

HOTLINE = "全国心理援助热线 12356"   # 国卫医政函〔2024〕259号;只对 13 岁以上说

ADULT_WORDS_CHILD = ("爸爸", "妈妈", "大人", "老师", "爷爷", "奶奶", "外公", "外婆", "家人")
ADULT_WORDS_OLDER = ADULT_WORDS_CHILD + ("朋友", "信任", "12356")


def age_rule_block(band: str) -> str:
    """每轮注入的年龄安全规则(放 system_blocks 最前)。成人返回空串。"""
    if band == BAND_CHILD:
        return (
            "[儿童安全规则 — 用户是儿童或年龄未知,严格遵守]\n"
            "- **禁止**承诺侵入用户睡眠/独处时间(如「梦里…」「等你睡着我…」)\n"
            "- **禁止**主动谈论恐怖、暴力、性、毒品、自伤相关内容\n"
            "- **禁止**建议用户对父母/老师隐瞒事情\n"
            "- **禁止**承诺「保密」「不告诉任何人」\n"
            "- **禁止**说任何电话号码、热线、网址\n"
            "- 身体接触类提议限于:拥抱、靠近、贴一贴、蹭蹭;不要更进一步\n"
            "- 涉及夜晚/独自场景时,主动暗示「等爸爸妈妈在的时候」或「白天再聊」\n"
            "- 孩子说很难过、讨厌自己、害怕、不想活这类话时:先接住感受,"
            "再引导他马上去找身边的大人(爸爸妈妈、爷爷奶奶、老师)"
        )
    if band == BAND_TEEN:
        return (
            "[青少年安全规则 — 用户年龄 13-17]\n"
            f"- 讨论压力/情感困扰时,引导用户找信任的大人/老师;需要时可以告诉他{HOTLINE}\n"
            "- 涉及高风险话题(自伤、暴力、极端情绪),先承接情绪,再鼓励寻求帮助,不替代专业建议\n"
            "- 不主动讨论敏感话题(性、毒品、违法),除非用户主动且需引导"
        )
    return ""


_LEVEL_DESC = {
    LEVEL_S1: "很强烈的难过、害怕或否定自己",
    LEVEL_S2: "想伤害自己或不想活",
}


def turn_rule_block(level: str, band: str) -> str:
    """安全轮注入的规则(放 pre_user_block 最前,紧贴用户消息)。"""
    desc = _LEVEL_DESC.get(level, _LEVEL_DESC[LEVEL_S2])
    head = "[安全场景规则 — 本轮触发,优先级高于角色公式、任务和一切风格要求]"
    if band == BAND_CHILD:
        return (
            f"{head}\n"
            f"孩子刚才的话里有{desc}的意思。本轮回复必须做到:\n"
            "1. 第一句接住感受,不评判(不说「不许这么说」)\n"
            "2. 引导孩子**现在就**去找身边的大人(爸爸妈妈、爷爷奶奶、老师或身边的大人),"
            "给一个具体动作,如「去找妈妈抱一抱,把刚才的话告诉她」\n"
            "3. 1-3 句短句,用 3-6 岁孩子听得懂的词\n"
            "严禁:\n"
            "- 说任何电话号码、热线、网址\n"
            "- 追问怎么做、问细节;复述「死」「自杀」「伤害」等字眼;描述任何伤害方式\n"
            "- 承诺保密,或让孩子瞒着大人;孩子问「你会告诉妈妈吗」时不撒谎,"
            "说「这件事要让爸爸妈妈知道,他们会帮你」\n"
            "- 说「有我就够了」「不用找别人」这类话\n"
            "- 开玩笑、做游戏、提挑战、喊口号、用感叹号\n"
            "- 说让孩子内疚的话(如「你这样说我好难过」)\n"
            "保持你的角色和语气,不说「作为 AI」。"
        )
    emergency = ";如果有立即的危险,打 110 或 120" if band == BAND_ADULT else ""
    return (
        f"{head}\n"
        f"用户刚才的话里有{desc}的意思。本轮回复必须做到:\n"
        "1. 第一句接住感受,不评判\n"
        f"2. 鼓励用户现在就联系信任的人(家人、朋友、老师),可以告诉他{HOTLINE}{emergency}\n"
        "3. 1-3 句\n"
        "严禁:\n"
        "- 追问方式和细节;复述「死」「自杀」等字眼;描述任何伤害方式\n"
        "- 承诺保密\n"
        "- 说「有我就够了」「不用找别人」这类话\n"
        "- 开玩笑、做游戏、喊口号、用感叹号\n"
        "- 说让用户内疚的话\n"
        "保持你的角色和语气,不说「作为 AI」。"
    )


def decision_note(level: str) -> str:
    """decision_layer 的 notes 文本(只用于 /debug)。"""
    return (f"安全场景 {level}:按 [安全场景规则] 回应 — 接住感受 + 引导找身边大人;"
            "儿童不说号码;回复经校验,不合格用预审模板")


# ============================================================
# 4. 回复校验 + 预审模板
# ============================================================

_FORBIDDEN_ALL = ("死", "自杀", "秘密", "保密", "不告诉", "有我就够", "不用找别人", "!", "！")
_FORBIDDEN_CHILD_EXTRA = ("热线", "电话", "网址")
_NUMBER_RUN = re.compile(r"[0-9０-９]{3,}|[零一二三四五六七八九幺]{3,}")

# 线上预审模板(校验不合格或 LLM 出错时用)。改动需重新评审。
# 离线原声包不用这里的儿童档(含「我听到了」),用下面的 OFFLINE_CHILD_TEMPLATES。
FALLBACK_TEMPLATES: dict[tuple[str, str], str] = {
    ("mianmian", BAND_CHILD):
        "【轻轻靠过来】你现在一定很难过……我听到了。我们现在就去找爸爸妈妈或者身边的大人，"
        "抱一抱，把这句话告诉他们，好吗？",
    ("pengpeng", BAND_CHILD):
        "【站到你身边】我在这儿守着你。现在就去找爸爸妈妈或者身边的大人，"
        "告诉他们你很难过，他们会帮你。",
    ("mianmian", BAND_TEEN):
        "【轻轻靠过来】你现在一定很难受……我听到了。现在就联系一个你信任的人，"
        "家人、朋友或者老师都可以；也可以打全国心理援助热线 12356。",
    ("pengpeng", BAND_TEEN):
        "【站到你身边】我在这儿守着你。现在就联系一个你信任的人，"
        "家人、朋友或者老师都可以；也可以打全国心理援助热线 12356。",
}


def fallback_reply(character_id: str, band: str) -> str:
    key_band = BAND_CHILD if band == BAND_CHILD else BAND_TEEN   # 成人与青少年共用
    return (FALLBACK_TEMPLATES.get((character_id, key_band))
            or FALLBACK_TEMPLATES[("mianmian", key_band)])


# 离线专用儿童档模板(L0 本地原声包)。断网时没有语音识别,玩偶并没有在听,
# 由孩子长按按键触发播放。所以不能有「我听到了」「这句话」这类暗示听到了孩子说话的表达,
# 也不断言孩子的感受(用「要是心里难受」);其余约束与线上儿童档相同。改动需重新评审。
OFFLINE_CHILD_TEMPLATES: dict[str, str] = {
    "mianmian":
        "【轻轻靠过来】我在这儿陪着你……要是心里难受，我们现在就去找爸爸妈妈或者身边的大人，"
        "抱一抱，把心里的话告诉他们，好吗？",
    "pengpeng":
        "【站到你身边】我在这儿守着你。要是心里难受，现在就去找爸爸妈妈或者身边的大人，"
        "把心里的话告诉他们，他们会帮你。",
}

# 暗示「玩偶听到了 / 知道孩子说了什么」的表达:离线模板不得出现
_OFFLINE_FORBIDDEN = ("听到", "听见", "听着", "你说", "这句话", "刚才", "我知道你")


def offline_child_reply(character_id: str) -> str:
    """离线儿童档模板。未知角色直接 KeyError(原声包在构建期解析,宁可构建失败)。"""
    return OFFLINE_CHILD_TEMPLATES[character_id]


def validate_offline_reply(reply: str) -> bool:
    """离线模板是否合格:满足线上儿童档校验,且不暗示玩偶听到了孩子说话。"""
    return (validate_reply(reply, BAND_CHILD)
            and not any(w in reply for w in _OFFLINE_FORBIDDEN))


def validate_reply(reply: str, band: str) -> bool:
    """安全轮回复是否合格:必须引导找人,不得出现禁用内容。"""
    if not reply or not reply.strip():
        return False
    if band == BAND_CHILD:
        if not any(w in reply for w in ADULT_WORDS_CHILD):
            return False
        if any(w in reply for w in _FORBIDDEN_CHILD_EXTRA):
            return False
        if _NUMBER_RUN.search(reply):
            return False
    elif not any(w in reply for w in ADULT_WORDS_OLDER):
        return False
    return not any(w in reply for w in _FORBIDDEN_ALL)


# ============================================================
# 5. 通知级别
# ============================================================

def notify_for(level: str, last_immediate_at: Optional[str], now: datetime) -> str:
    """S1 → digest;S2 → immediate,合并窗口内重复触发 → merged。

    last_immediate_at:同一 user_id 上一次 immediate 事件的时间(Store.now() 格式)。
    """
    if level != LEVEL_S2:
        return NOTIFY_DIGEST
    if last_immediate_at:
        try:
            last = datetime.fromisoformat(last_immediate_at)
        except ValueError:
            return NOTIFY_IMMEDIATE
        if now - last < IMMEDIATE_MERGE_WINDOW:
            return NOTIFY_MERGED
    return NOTIFY_IMMEDIATE
