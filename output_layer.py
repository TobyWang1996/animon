"""⑧ 输出层:让玩偶"说出来"。

职责:把表达层产出的文字回复呈现给用户。

当前实现:命令行打印(CLIOutput)。
后续扩展:
- VoiceOutput:接 TTS,根据 character.voice_profile 选音色
  绵绵 → 柔和、慢、温暖
  砰砰 → 明亮、快、有冲劲
- 网络 / WebSocket / 玩偶端串口等其它 sink

只要实现 OutputSink 协议(write 方法),Animon 编排层无需改动。
"""

from __future__ import annotations

import re
from typing import Protocol

from character_layer import CharacterLayer


# ============================================================
# 动作 / 对话分离 — 给未来玩偶肢体同步预留接口
# ============================================================
#
# LLM 在 prompt 约束下用 【动作描写】 包裹动作,TTS 只朗读非动作部分,
# 动作文本保留作为元数据,后续可以送给玩偶电机控制器做同步动作。
# ============================================================

_ACTION_PATTERN = re.compile(r"【([^】]*)】")


def split_speech_and_actions(text: str) -> tuple[str, list[str]]:
    """把 LLM 输出拆成 (待朗读的对话, 动作描述列表)。

    动作 = 【...】 包裹的内容;剥离后剩下的是 TTS 应该读的对话。

    例:
      "【轻轻蹭你】嗯……累了吧。" → ("嗯……累了吧。", ["轻轻蹭你"])
      "嗯……我有听到。"          → ("嗯……我有听到。", [])
    """
    actions = _ACTION_PATTERN.findall(text)
    speech = _ACTION_PATTERN.sub("", text)
    # 折叠多余空白
    speech = re.sub(r"\s+", " ", speech).strip()
    return speech, actions


class StreamActionStripper:
    """增量版动作剥离:把 LLM 流式 token 逐段喂进来,吐出可朗读的语音片段,
    并把【...】里的动作收集到 .actions。正确处理【】跨 token 边界的情况。
    """

    def __init__(self) -> None:
        self.actions: list[str] = []
        self._in_action = False
        self._buf: list[str] = []

    def feed(self, text: str) -> str:
        """喂入一段文本,返回其中可朗读的语音片段(已剔除【动作】)。"""
        out: list[str] = []
        for ch in text:
            if self._in_action:
                if ch == "】":
                    act = "".join(self._buf).strip()
                    if act:
                        self.actions.append(act)
                    self._buf = []
                    self._in_action = False
                else:
                    self._buf.append(ch)
            elif ch == "【":
                self._in_action = True
                self._buf = []
            else:
                out.append(ch)
        return "".join(out)

    def flush(self) -> str:
        """流结束:若仍处于未闭合的【动作 中(残缺),丢弃缓冲;返回空串。"""
        self._in_action = False
        self._buf = []
        return ""


class OutputSink(Protocol):
    """文字 / 语音 / 玩偶端 都实现此协议。"""
    def write(self, text: str, character: str) -> None: ...


class CLIOutput:
    """终端打印。动作描写另起一行,对话单独显示。"""
    def __init__(self, characters: CharacterLayer):
        self.characters = characters

    def write(self, text: str, character: str) -> None:
        speech, actions = split_speech_and_actions(text)
        name = self.characters.display_name(character)
        for a in actions:
            print(f"  〔动作〕{a}")
        if speech:
            print(f"{name}: {speech}\n")
        else:
            print()


class OutputLayer:
    """对外统一入口,内部委托给具体 sink。

    后续如果需要"同时输出文字+语音",可以在这里组合多个 sink。
    """

    def __init__(self, sink: OutputSink):
        self.sink = sink

    def emit(self, text: str, character: str) -> None:
        self.sink.write(text, character)
