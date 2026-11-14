"""⑥ 决策层:决定"这次怎么回应"。

职责:综合 输入层意图 + 角色 + 状态 + 记忆 + 任务,产出:
1. Decision:本轮回应模式(chat/task/memory_recall/safety)与开关位
2. system_blocks:要注入到 LLM messages 的额外上下文文本块

设计原则:
- 决策可见、可单测:这一层不调 LLM,纯规则
- 不直接拼最终 messages(那是表达层的事),只产出"回应模式 + 上下文素材"
- 安全场景特殊处理:不做 RAG 增强,但会在 notes 中标记,提示表达层走稳重风格
"""

from __future__ import annotations

from core import Decision, IntentResult, StateSnapshot
from memory_layer import MemoryLayer
from safety_policy import decision_note
from state_layer import StateLayer
from task_layer import TaskLayer


class DecisionLayer:
    def __init__(self, memory: MemoryLayer, state: StateLayer, tasks: TaskLayer,
                 facts_top_n: int = 3):
        self.memory = memory
        self.state = state
        self.tasks = tasks
        self.facts_top_n = facts_top_n

    def decide(self, intent: IntentResult, user_id: str, character: str
               ) -> tuple[Decision, list[str]]:
        """返回 (Decision, system_blocks 待注入文本块列表)。"""

        snap = self.state.read(user_id, character)
        blocks: list[str] = []
        notes_parts: list[str] = []

        # ---- 1. 回应模式 ----
        # 安全场景优先级最高
        if intent.intent == "safety":
            mode = "safety"
            # 注意:notes 只用于 /debug;真正进 prompt 的安全规则由 animon.py 按 safety_policy 注入
            notes_parts.append(decision_note(intent.cues.get("safety_level", "")))
        elif intent.intent == "memory_recall":
            mode = "memory_recall"
        elif intent.intent == "task":
            mode = "task"
        elif intent.intent == "state_query":
            mode = "chat"   # 仍走聊天主回路,只是要带上心情上下文
        else:
            mode = "chat"

        # ---- 2. RAG / 上下文开关 ----
        use_facts = (intent.cues.get("memory_cue", False)
                     or intent.intent == "memory_recall")
        use_self_mood = intent.cues.get("self_mood_cue", False) or intent.intent == "state_query"
        use_task_block = (intent.intent == "task")
        use_state_block = True  # 状态描述很短,默认带上

        # ---- 3. 拉取数据并组装 system_blocks ----
        if use_facts:
            facts = self.memory.search_facts(user_id, character, intent.text, self.facts_top_n)
            if facts:
                fact_lines = "\n".join(f"- {f.fact}" for f in facts)
                blocks.append(f"[用户的过往关键事实]\n{fact_lines}")
                notes_parts.append(f"注入 {len(facts)} 条历史事实")
            else:
                notes_parts.append("用户问及过往,但库内暂无相关事实")

        if use_self_mood:
            mood = self.memory.current_mood(user_id, character)
            blocks.append(f"[你今天的心情(自然表达,不要直接复读)]\n{mood}")
            notes_parts.append(f"注入心情:{mood}")

            # K:用户在问 Animon 自身状态 → 额外注入"可说出口的体感"
            expr_block = self.state.as_self_expression_block(snap, character)
            if expr_block:
                blocks.append(expr_block)
                notes_parts.append("注入状态体感(K)")

        if use_state_block:
            sblock = self.state.as_prompt_block(snap)
            if sblock:
                blocks.append(sblock)

        suggested_tasks: list = []
        if use_task_block:
            suggested_tasks = self.tasks.suggest(
                intent.text, character, n=2, user_id=user_id,
            )
            tblock = self.tasks.as_prompt_block(suggested_tasks)
            if tblock:
                blocks.append(tblock)
                notes_parts.append(
                    f"注入任务候选:{', '.join(t.name for t in suggested_tasks)}"
                )

        if intent.cues.get("negative_emotion"):
            notes_parts.append("检测到负面情绪 → 提醒角色严格遵守 E2 句式公式(已在角色 prompt 内)")

        decision = Decision(
            response_mode=mode,
            use_facts=use_facts,
            use_self_mood=use_self_mood,
            use_state_block=use_state_block and bool(self.state.as_prompt_block(snap)),
            use_task_block=use_task_block,
            notes=" | ".join(notes_parts) or "默认聊天",
            suggested_tasks=suggested_tasks,
        )
        return decision, blocks
