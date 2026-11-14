"""⑦ 表达层:把决策结果变成角色语言。

职责:组装最终 messages,调用 LLM 生成角色化回复。

输入:
- character.system_prompt(角色人格)
- system_blocks(决策层准备的上下文文本块)
- history(最近 K 轮对话)
- user_msg(本轮用户输入)

输出:
- 角色化的中段句回复字符串

设计:
- 这一层是 LLM 调用的唯一入口(记忆抽取除外,那是后台任务)
- system_blocks 顺序:角色 prompt → 上下文块 → history → 当前 user_msg
- 不在这里做"安全回退"(由角色 prompt 本身处理),保持单职责
"""

from __future__ import annotations

from core import LLM, Turn
from character_layer import Character


class ExpressionLayer:
    def __init__(self, llm: LLM):
        self.llm = llm

    def _build_messages(self, character: Character, system_blocks: list[str],
                        history: list[Turn], user_msg: str,
                        pre_user_block: str = "") -> list[dict]:
        """组装最终 messages。

        pre_user_block:**紧贴当前 user 消息之前**的 system 块,放在 history 之后。
        这是 LLM attention 最强的位置 — 适合放每轮必须遵守的硬规则
        (称呼、动作格式、长度等),避免被长 history 稀释。
        """
        messages: list[dict] = [
            {"role": "system", "content": character.system_prompt}
        ]
        if system_blocks:
            messages.append({"role": "system", "content": "\n\n".join(system_blocks)})
        for t in history:
            messages.append({"role": t.role, "content": t.content})
        # P0-3:最强位置 — history 之后,user message 之前
        if pre_user_block:
            messages.append({"role": "system", "content": pre_user_block})
        messages.append({"role": "user", "content": user_msg})
        return messages

    def respond(self, character: Character, system_blocks: list[str],
                history: list[Turn], user_msg: str,
                pre_user_block: str = "") -> str:
        """非流式:一次性返回完整回复。"""
        return self.llm.chat(
            self._build_messages(character, system_blocks, history, user_msg, pre_user_block)
        )

    def respond_stream(self, character: Character, system_blocks: list[str],
                       history: list[Turn], user_msg: str,
                       pre_user_block: str = ""):
        """流式:逐 token yield delta 文本(含【动作】原文,由调用方增量剥离)。"""
        yield from self.llm.chat_stream(
            self._build_messages(character, system_blocks, history, user_msg, pre_user_block)
        )
