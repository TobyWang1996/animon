"""④ 记忆层:决定"它记得什么"。

职责:
- 读:检索过往关键事实(facts)、最近对话(turns)、历史心情(moods)
- 写:每轮对话后用 LLM 抽取关键事实,持久化
- 生成:C2 类"今天 Animon 自己的心情"(历史复用 + 随机扰动)

设计:
- 检索:demo 用关键词 LIKE,后续可换向量。Store.search_facts 已封装,本层只调用
- 抽取:用独立的 MEMORY_EXTRACT_PROMPT,低 temperature,失败则静默放弃
- 心情:历史 mood + 种子池 → 随机抽取(后续可改为 LLM 扰动 / 状态耦合)
"""

from __future__ import annotations

import json
import random
import re

from core import Fact, LLM, Store, Turn


# ============================================================
# 记忆抽取 prompt
# ============================================================

MEMORY_EXTRACT_PROMPT = """你是 Animon 的记忆抽取器。
看以下用户与角色的对话,从中**只抽取关于用户的、值得长期记住的关键事实**。

【什么算关键事实】
- 用户的偏好/性格/习惯("用户喜欢慢节奏""用户怕黑")
- 用户提到的具体事件("用户昨天和小红吵架""用户考砸了数学")
- 用户做出的承诺/计划("用户决定每天早起")
- 用户当下的强烈情绪("用户今晚很难过")

【什么不抽】
- 闲聊客套
- 已显然过期的临时信息
- 角色自己说的话
- 模糊到无价值的内容

【输出格式】
严格输出 JSON 数组(可以为空),每条:
{"fact": "一句话事实(20字内)", "importance": 1-3}

importance:3=重大事件/承诺,2=偏好倾向,1=临时情绪/小事

如无可抽取事实,输出 []。**不要输出任何解释,只输出 JSON。**"""


# ============================================================
# 各角色心情种子池(冷启动用)
# ============================================================

MOOD_SEEDS: dict[str, list[str]] = {
    "mianmian": [
        "心里有点小阳光",
        "像被云轻轻盖住",
        "暖暖的有点想撒娇",
        "安安静静的",
        "有一点点想和你聊久一点",
    ],
    "pengpeng": [
        "精神满格,就等开干",
        "有点闷,想找点事冲一下",
        "状态在线,缺一个好对手",
        "今天能拉得动一座山",
        "想搞点新鲜的",
    ],
}


# H:LLM 扰动生成新心情的风格提示(每个角色一份)
MOOD_STYLE_HINTS: dict[str, str] = {
    "mianmian": (
        "温柔陪伴型(NF 理想家)。意象偏柔、慢、湿润——云、月光、暖灯、毛线团、"
        "小阳光、糖、棉花、潮汐。心情描述常带轻微停顿与柔软质感,"
        "可以是「软软地等谁来说话」「像一颗化了一半的糖」这种。"
    ),
    "pengpeng": (
        "热血行动派(SP 实干家)。意象偏动、亮、有冲劲——电流、马达、风、雷、"
        "火花、皮筋、弹簧。心情描述常带推进感与短促节奏,"
        "可以是「电流嘶嘶响」「拳头握紧又松开」「等一个发车信号」这种。"
    ),
}

# 角色 id → 显示名(给 LLM 用)
_CHAR_NAME = {"mianmian": "绵绵", "pengpeng": "砰砰"}

# 30% 概率走 LLM 生成,其余复用历史/种子
LLM_MOOD_PROB = 0.3


# ============================================================
# Layer
# ============================================================

class MemoryLayer:
    def __init__(self, store: Store, llm: LLM):
        self.store = store
        self.llm = llm

    # ---- 读 ----
    def recent_turns(self, user_id: str, character: str, k: int) -> list[Turn]:
        return self.store.recent_turns(user_id, character, k)

    def search_facts(self, user_id: str, character: str, query: str, top_n: int) -> list[Fact]:
        return self.store.search_facts(user_id, character, query, top_n)

    def all_recent_facts(self, user_id: str, character: str, limit: int = 20) -> list[Fact]:
        return self.store.recent_facts(user_id, character, limit)

    # ---- 写 ----
    def extract_and_save(self, user_id: str, character: str,
                         user_msg: str, reply: str, source_turn_id: int | None) -> int:
        """每轮对话后调用,抽取并保存关键事实。返回保存条数。"""
        facts = self._extract_facts(user_msg, reply)
        saved = 0
        for f in facts:
            text = str(f.get("fact", "")).strip()[:80]
            if not text:
                continue
            try:
                imp = max(1, min(3, int(f.get("importance", 1))))
            except (ValueError, TypeError):
                imp = 1
            self.store.save_fact(user_id, character, text, imp, source_turn_id)
            saved += 1
        return saved

    def _extract_facts(self, user_msg: str, reply: str) -> list[dict]:
        messages = [
            {"role": "system", "content": MEMORY_EXTRACT_PROMPT},
            {"role": "user", "content": f"用户:{user_msg}\n角色:{reply}"},
        ]
        try:
            raw = self.llm.chat(messages, temperature=0.2)
            m = re.search(r"\[.*\]", raw, re.S)
            if not m:
                return []
            arr = json.loads(m.group(0))
            return [x for x in arr if isinstance(x, dict) and "fact" in x]
        except Exception:
            return []

    # ---- 心情(C2 类) ----
    def current_mood(self, user_id: str, character: str) -> str:
        """生成"今天 Animon 自己的心情",供 C2 类问答用。

        策略(H 升级):
          - 30% 概率:让 LLM 在历史心情基础上扰动出**新**心情(贴角色风格)
          - 70% 概率:从 历史 + 种子池 随机抽取(沿用 G 之前逻辑)
          - LLM 失败/超长 → fallback 到随机抽取
          - 所有生成的心情都落库,逐渐丰富候选池
        """
        history = self.store.historical_moods(user_id, character, limit=8)

        # LLM 扰动路径
        if random.random() < LLM_MOOD_PROB:
            name = _CHAR_NAME.get(character, character)
            hint = MOOD_STYLE_HINTS.get(character, "")
            if hint:
                new_mood = self.llm.generate_mood(name, hint, history)
                if new_mood:
                    self.store.save_mood(user_id, character, new_mood)
                    return new_mood
            # 失败则继续 fallback

        # Fallback:历史 + 种子池 随机
        seeds = MOOD_SEEDS.get(character, [])
        candidates = list(history) + seeds
        if not candidates:
            return "状态平稳"
        mood = random.choice(candidates)
        self.store.save_mood(user_id, character, mood)
        return mood
