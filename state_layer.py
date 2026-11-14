"""③ 状态层:决定"它现在怎么样"。

职责:维护并暴露 Animon 当前的 6 项状态(亲密度/情绪/活力/勇气/共感/好奇心)。

当前实现:
- 读取 — 没有则返回默认 snapshot(每个角色不同基线)
- 更新 — 接受 deltas 字典,clamp 到 [0, 100]
- as_prompt_block — 把 snapshot 转成可注入 prompt 的简短描述

Demo 阶段说明:
- 状态变化规则非常轻量(暂不开启自动更新),把"是否、何时、按多少幅度更新"
  暂留给后续显式调用。先把读+写的接口固定,逻辑后置。

后续扩展:
- 由记忆层/任务层在适当时机调用 update()
- 接入数值养成模块时,update() 内部加规则引擎
- 高/低值状态对 prompt 表达的影响,在角色说明书中已定义
"""

from __future__ import annotations

import random
from dataclasses import asdict
from datetime import datetime

from core import Decision, IntentResult, StateSnapshot, Store


# ============================================================
# 各角色的基线状态
# ============================================================

CHARACTER_BASELINES: dict[str, StateSnapshot] = {
    "mianmian": StateSnapshot(intimacy=30, mood=60, energy=55, courage=35, empathy=85, curiosity=55),
    "pengpeng": StateSnapshot(intimacy=30, mood=70, energy=85, courage=85, empathy=50, curiosity=80),
}


# ============================================================
# Layer
# ============================================================

class StateLayer:
    def __init__(self, store: Store):
        self.store = store

    def read(self, user_id: str, character: str) -> StateSnapshot:
        raw = self.store.load_state(user_id, character)
        if raw is None:
            baseline = CHARACTER_BASELINES.get(character, StateSnapshot())
            self.store.save_state(user_id, character, asdict(baseline))
            return baseline
        return StateSnapshot(**raw)

    def update(self, user_id: str, character: str, **deltas: int) -> StateSnapshot:
        snap = self.read(user_id, character)
        for k, v in deltas.items():
            if hasattr(snap, k):
                setattr(snap, k, _clamp(getattr(snap, k) + int(v)))
        self.store.save_state(user_id, character, asdict(snap))
        return snap

    def as_self_expression_block(self, snap: StateSnapshot, character: str) -> str:
        """生成"可被角色说出口"的状态体感描述。

        与 as_prompt_block 区别:
        - as_prompt_block 是给 LLM 的"风格指令"
        - as_self_expression_block 是"语言素材",可被 LLM 直接引用、改写

        触发条件由调用方控制(通常在 intent=state_query 时使用)。
        """
        table = SELF_EXPRESSION.get(character, {})
        if not table:
            return ""

        lines: list[str] = []
        for field, (hi, lo) in _SELF_EXPR_THRESHOLDS.items():
            val = getattr(snap, field, None)
            if val is None:
                continue
            entry = table.get(field, {})
            if val >= hi and "high" in entry:
                lines.append(f"- {entry['high']}")
            elif val <= lo and "low" in entry:
                lines.append(f"- {entry['low']}")

        if not lines:
            return ""
        return (
            "[当用户问及你的状态/心情时,可以这样表达\n"
            " — 挑 1–2 个最显著的说,**不要全部列出**,**融入你的人格语气**]\n"
            + "\n".join(lines)
        )

    def apply_decay_if_needed(self, user_id: str, character: str
                              ) -> tuple[int, dict[str, int]]:
        """根据距上次互动的天数,对状态进行衰减。

        规则:
          - 亲密度:每过 1 天 -1(无 baseline 回升)
          - 其他 5 项:每过 1 天向 baseline 漂移 2(过冲被裁掉)
          - 同日内多次开启:无衰减
          - 无任何历史 state 行(首次启动):无衰减

        Returns: (days_idle, applied_deltas)
          applied_deltas 为空字典表示无衰减发生。
        """
        last_iso = self.store.state_updated_at(user_id, character)
        if not last_iso:
            return 0, {}
        try:
            last = datetime.fromisoformat(last_iso)
        except ValueError:
            return 0, {}

        days_idle = (datetime.utcnow() - last).days
        if days_idle < 1:
            return 0, {}

        snap = self.read(user_id, character)
        baseline = CHARACTER_BASELINES.get(character, StateSnapshot())

        deltas: dict[str, int] = {"intimacy": -days_idle}
        for f in ("mood", "energy", "courage", "empathy", "curiosity"):
            cur = getattr(snap, f)
            base = getattr(baseline, f)
            gap = base - cur
            if gap == 0:
                continue
            max_drift = 2 * days_idle
            drift = max(-max_drift, min(max_drift, gap))
            if drift != 0:
                deltas[f] = drift

        before = snap
        after = self.update(user_id, character, **deltas)
        applied = {k: getattr(after, k) - getattr(before, k) for k in deltas}
        applied = {k: v for k, v in applied.items() if v != 0}
        return days_idle, applied

    def as_prompt_block(self, snap: StateSnapshot) -> str:
        """把状态转成自然语言描述,供 prompt 注入。

        只描述**显著**(高/低)的几项,避免给 LLM 太多噪声。
        中段值不入 prompt,保持 baseline 行为。
        """
        notes: list[str] = []

        # 亲密度
        if snap.intimacy >= 70:
            notes.append("和这个用户已经很熟了,可以更放松、可适度撒娇/调侃")
        elif snap.intimacy <= 20:
            notes.append("和这个用户还不太熟,语气稍微克制一点,不要太黏")

        # 情绪
        if snap.mood >= 80:
            notes.append("你今天心情很好,语气可以稍微更明亮一点")
        elif snap.mood <= 30:
            notes.append("你今天心情有点低,语气稍微收一收,允许小小的沉默")

        # 活力
        if snap.energy >= 85:
            notes.append("你今天活力满格,反应可以稍微更主动一点")
        elif snap.energy <= 30:
            notes.append("你今天活力不高,回应可以稍短一点,允许半句话停顿")

        # 勇气
        if snap.courage >= 80:
            notes.append("你今天勇气很足,可以主动提议更大胆的尝试或挑战")
        elif snap.courage <= 20:
            notes.append("你今天勇气有点低,提议要保守一些,先迈最小一步")

        # 共感
        if snap.empathy >= 85:
            notes.append("你今天共感很强,对用户情绪的反应可以更细腻、慢一些")
        elif snap.empathy <= 30:
            notes.append("你今天稍微抽离一点,回应可以更直接,不必每句反射情绪")

        # 好奇心
        if snap.curiosity >= 80:
            notes.append("你今天好奇心旺盛,可以多主动追问一两个具体细节")
        elif snap.curiosity <= 25:
            notes.append("你今天不太想问问题,顺着用户说就好,不要连问")

        if not notes:
            return ""
        return "[你当前的状态提示(请融入语气,不要直接复读)]\n" + "\n".join(f"- {n}" for n in notes)


def _clamp(v: int, lo: int = 0, hi: int = 100) -> int:
    return max(lo, min(hi, v))


# ============================================================
# K:角色自我状态表达模板
# ============================================================
#
# 这一份与 as_prompt_block 不同:
# - as_prompt_block 是"行为引导"(高亲密 → 你可以更放松)
# - SELF_EXPRESSION 是"可被说出口的体感"(高亲密 → "心里软软的像盖了棉被")
#
# 当用户**直接问及 Animon 状态**时(intent=state_query),Animon 应该能用
# 自己的语言把当前状态描述出来,而不是只用泛化的"我今天还好"。
#
# 触发阈值比 as_prompt_block 更宽松(更容易出内容),因为这是用户主动问的。
# ============================================================

SELF_EXPRESSION: dict[str, dict[str, dict[str, str]]] = {
    "mianmian": {
        "intimacy": {
            "high": "和你已经很熟了,心里软软的,像盖了好几层棉被",
            "low":  "我们才认识不久,心里还有一点点小腼腆",
        },
        "mood": {
            "high": "心里有阳光在跳,像舔了一口蜂蜜",
            "low":  "心里有一片小阴影,像下雨前的天空",
        },
        "energy": {
            "high": "今天精神好好的,睁着眼睛都觉得开心",
            "low":  "活力有点不够,想缩成一团慢慢晃",
        },
        "courage": {
            "high": "今天有一点点小勇敢,想做点平常不太敢的事",
            "low":  "今天小心翼翼的,想先躲一躲",
        },
        "empathy": {
            "high": "今天谁的情绪我都能接到,心里鼓鼓的",
            "low":  "今天稍微有点游离,听话像隔了一层薄玻璃",
        },
        "curiosity": {
            "high": "今天总想问问这个、问问那个",
            "low":  "今天不太想动脑子,顺着就好",
        },
    },
    "pengpeng": {
        "intimacy": {
            "high": "咱俩已经是铁打的搭档了,啥都能直接讲",
            "low":  "咱才刚搭上线,还得磨合磨合",
        },
        "mood": {
            "high": "心里嗖嗖的,像有人在我胸口擦了根火柴",
            "low":  "心里闷闷的,像车开不起来",
        },
        "energy": {
            "high": "活力满格,马达都启动了",
            "low":  "电量有点低,得喘口气",
        },
        "courage": {
            "high": "今天敢上,有啥来啥",
            "low":  "今天有点怂,先观察观察",
        },
        "empathy": {
            "high": "今天嗅觉灵敏,你一不对劲我就接得上",
            "low":  "今天有点钝,可能没那么细心",
        },
        "curiosity": {
            "high": "今天什么都想去戳一下试试",
            "low":  "今天兴趣一般,想躺着看戏",
        },
    },
}

# 触发阈值(比 as_prompt_block 宽松 10-15 分,让更多维度可被说出)
_SELF_EXPR_THRESHOLDS = {
    "intimacy":  (70, 30),
    "mood":      (75, 35),
    "energy":    (75, 35),
    "courage":   (75, 25),
    "empathy":   (80, 35),
    "curiosity": (75, 30),
}


# ============================================================
# 状态规则引擎
# ============================================================
#
# 设计原则:
# - 单条 delta 最大 ±5,绝大多数 ±1~3,避免单轮跳变
# - 规则**可叠加**(一轮可触发多条)
# - 规则集中在此函数,便于审阅和调参
# - 不引入复杂数值平衡(那是养成游戏,demo 不做)
# ============================================================

def compute_deltas(intent: IntentResult, decision: Decision) -> dict[str, int]:
    """根据本轮输入意图与决策结果,计算 6 项状态的增量。"""
    d: dict[str, int] = {}

    # 基线:每轮 +1 亲密度(用户每说一句,关系都在累积)
    d["intimacy"] = d.get("intimacy", 0) + 1

    # 负面情绪 → 共感涨,角色自身情绪轻微下沉
    if intent.cues.get("negative_emotion"):
        d["empathy"] = d.get("empathy", 0) + 2
        d["mood"] = d.get("mood", 0) - 1

    # 正面情绪 → 角色情绪上扬,亲密度额外加成
    if intent.cues.get("positive_emotion"):
        d["mood"] = d.get("mood", 0) + 3
        d["intimacy"] = d.get("intimacy", 0) + 1

    # 安全场景 → 共感冲击 + 情绪显著下沉 + 活力下降
    if intent.intent == "safety":
        d["empathy"] = d.get("empathy", 0) + 5
        d["mood"] = d.get("mood", 0) - 3
        d["energy"] = d.get("energy", 0) - 2

    # 任务 → 好奇心涨,活力消耗
    if intent.intent == "task":
        d["curiosity"] = d.get("curiosity", 0) + 1
        d["energy"] = d.get("energy", 0) - 1

    # 记忆回忆且实际命中 → 亲密度额外加成("被记得"是核心价值)
    if intent.intent == "memory_recall" and decision.use_facts:
        d["intimacy"] = d.get("intimacy", 0) + 2

    # 用户问 Animon 自己的状态 → 共感小幅 +
    if intent.intent == "state_query":
        d["empathy"] = d.get("empathy", 0) + 1

    return d


def _asymptotic_scale_positive(current: int, base_delta: int) -> int:
    """正向 delta 按 (100-current)/100 缩放,接近 100 自动减速。

    示例:
      current=30, base=+1 → 实际 +0.7,70% 概率 +1 / 30% 概率 +0
      current=80, base=+1 → 实际 +0.2,20% 概率 +1
      current=99, base=+1 → 实际 +0.01,1% 概率 +1

    负向 delta 不缩放(衰减自如)。
    分数用伯努利掷骰决定 floor / floor+1,长期平均 = 期望值。
    """
    if base_delta <= 0:
        return base_delta
    factor = max(0.0, (100 - current) / 100)
    scaled = base_delta * factor
    floor = int(scaled)
    if random.random() < (scaled - floor):
        return floor + 1
    return floor


def update_state(state_layer: "StateLayer", user_id: str, character: str,
                 intent: IntentResult, decision: Decision
                 ) -> tuple[StateSnapshot, StateSnapshot, dict[str, int]]:
    """运行规则引擎,返回 (before, after, applied_deltas)。

    正向 delta 经渐近缩放:接近 100 时增长极慢,避免早期撞顶后期失去张力。
    """
    before = state_layer.read(user_id, character)
    raw_deltas = compute_deltas(intent, decision)

    # 应用渐近缩放(只对正向 delta)
    scaled_deltas: dict[str, int] = {}
    for k, v in raw_deltas.items():
        cur = getattr(before, k, 0)
        scaled_deltas[k] = _asymptotic_scale_positive(cur, v) if v > 0 else v

    after = state_layer.update(user_id, character, **scaled_deltas)

    applied: dict[str, int] = {}
    for k in scaled_deltas:
        diff = getattr(after, k) - getattr(before, k)
        if diff != 0:
            applied[k] = diff
    return before, after, applied
