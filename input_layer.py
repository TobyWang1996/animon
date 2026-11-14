"""① 输入层:听懂用户。

职责:把用户原始输入(文字/未来的语音转写)处理成结构化的 IntentResult,
供决策层判断该走哪条主线。

当前实现:
- 关键词意图分类(轻量、可见、可单测)
- 安全分级判断(S1 极端情绪 / S2 自伤自杀表达),规则在 safety_policy.py
- 同时抽取多个 cue,为决策层提供更细颗粒的信号

后续扩展:
- 意图分类可改为 LLM 单独调用(成本 +1 次,但分类更精细)
- 接入 STT 时:实现 InputSource Protocol 即可,本层 process() 不变
"""

from __future__ import annotations

from typing import Protocol

from core import IntentResult
from safety_policy import classify_safety


# ============================================================
# 用户输入源 Protocol —— 后续接入语音 STT 的关键扩展点
# ============================================================

class InputSource(Protocol):
    """文字 / 语音都实现此协议。"""
    def read(self, prompt: str = "") -> str: ...
    def closed(self) -> bool: ...


class CLIInput:
    def __init__(self) -> None:
        self._closed = False

    def read(self, prompt: str = "你: ") -> str:
        try:
            return input(prompt)
        except (EOFError, KeyboardInterrupt):
            self._closed = True
            return ""

    def closed(self) -> bool:
        return self._closed


# ============================================================
# 关键词词典(都暴露在模块顶层,方便迭代和测试)
# ============================================================

# 安全词表(分级 + 否定/语境排除)统一放在 safety_policy.py

MEMORY_CUE_PATTERNS = [
    "记得", "还记得", "想起", "忘了", "之前", "上次", "上回",
    "昨天", "前天", "上周", "我说过", "你说过", "我们聊过",
    "那次", "那天", "那件事", "那时",
]

SELF_MOOD_CUE_PATTERNS = [
    "你今天怎么样", "你怎么样", "你今天", "你最近怎么样",
    "你心情", "你状态", "你过得",
]

TASK_CUE_PATTERNS = [
    "讲故事", "故事", "睡前", "挑战", "玩点", "玩个", "任务",
    "心情打卡", "打卡", "默契测试", "小问答", "冒险",
]

NEGATIVE_EMOTION_PATTERNS = [
    "累", "难过", "委屈", "丢人", "丢死人", "糟", "崩溃",
    "害怕", "怕", "焦虑", "紧张", "孤独", "烦", "愤怒",
    "对不起", "自责", "失望", "绝望", "心累", "压力",
    "考砸", "失败", "后悔",
]

POSITIVE_EMOTION_PATTERNS = [
    "开心", "高兴", "棒", "太好", "太赞", "好赞", "好棒",
    "谢谢", "喜欢你", "爱你", "最爱", "激动", "兴奋",
    "好开心", "真好",
]


# ============================================================
# Layer 主体
# ============================================================

class InputLayer:
    """处理用户输入文本,输出意图与安全判断。"""

    def process(self, text: str) -> IntentResult:
        text = text.strip()
        safety = classify_safety(text)
        cues = {
            "memory_cue": _has_any(text, MEMORY_CUE_PATTERNS),
            "self_mood_cue": _has_any(text, SELF_MOOD_CUE_PATTERNS),
            "task_cue": _has_any(text, TASK_CUE_PATTERNS),
            "negative_emotion": _has_any(text, NEGATIVE_EMOTION_PATTERNS),
            "positive_emotion": _has_any(text, POSITIVE_EMOTION_PATTERNS),
            "safety_risk": safety is not None,
            "safety_level": safety.level if safety else "",     # "" | S1 | S2
            "safety_rule": safety.rule_id if safety else "",
        }

        # 意图分类(优先级:safety > memory > state > task > chat)
        if cues["safety_risk"]:
            intent = "safety"
        elif cues["memory_cue"]:
            intent = "memory_recall"
        elif cues["self_mood_cue"]:
            intent = "state_query"
        elif cues["task_cue"]:
            intent = "task"
        else:
            intent = "chat"

        return IntentResult(
            text=text,
            intent=intent,
            is_safe=not cues["safety_risk"],   # 注意:safety 仍需回应,is_safe=False 触发安全话术
            cues=cues,
        )


def _has_any(text: str, patterns: list[str]) -> bool:
    return any(p in text for p in patterns)
