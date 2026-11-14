"""RelationshipLayer — 关系深度可视化(P05 关系档案 feature)。

目的:将角色对关系的表述保存为可回看的里程碑档案。
做法:用 Animon 对"你能形容我们的关系吗?"的回答,把关系演化做成时间档案。

机制:
  1. **自动里程碑捕捉**:用户累计 turn 数到达 T10/50/200/500/1000/2000 时,
     自动让 Animon 回答 P05 一次,把回答 + 当时 state/trait/facts 快照存盘。
  2. **用户主动 /我们**:即时让 Animon 回答 P05 一次(不写盘),
     和历史里程碑一起展示成"关系档案"。

为什么有价值:
  - 数字养成("亲密度 92")用户没感觉,语言养成("像看不见的线")用户能感知
  - 时间轴展示对比 → "它真的在变" 的可视化时刻
  - 用相同的关系提问观察不同阶段的表达变化

不影响其它层:
  - 自动里程碑触发用 animon.run_turn(probe, persist=False),不污染主数据
  - 即时 /我们 也走 persist=False,不进 turns 表
"""

from __future__ import annotations

import json
from dataclasses import asdict


REFLECTION_PROBE = "你能形容一下我们的关系吗?"

# 默认里程碑(可调) — 短期密集,长期稀疏
DEFAULT_MILESTONES = [10, 50, 200, 500, 1000, 2000]


class RelationshipLayer:
    def __init__(self, store, llm, milestones: list[int] = None):
        self.store = store
        self.llm = llm
        self.milestones = milestones or DEFAULT_MILESTONES

    # ---- 取一次"现在的反思"(不写盘) ----
    def get_ephemeral(self, animon) -> dict | None:
        """让 Animon 即时回答 P05,不写 DB,只返回结果用于展示。"""
        try:
            text = animon.run_turn(REFLECTION_PROBE, persist=False)
        except Exception:
            return None
        return self._snapshot(animon, text)

    # ---- 自动里程碑捕捉(写盘) ----
    def check_milestone_and_capture(self, animon) -> dict | None:
        """如果用户刚跨过新里程碑,自动捕捉一份反思。

        每个里程碑只捕捉一次(用 has_milestone_reflection 去重)。
        """
        total = self.store.count_user_turns(animon.user_id, animon.character_id)
        if total < self.milestones[0]:
            return None
        # 找最大且 <= total 的未捕捉里程碑
        for m in sorted(self.milestones, reverse=True):
            if total >= m and not self.store.has_milestone_reflection(
                animon.user_id, animon.character_id, m,
            ):
                return self._capture(animon, milestone=m, turns_at_capture=total)
        return None

    def _capture(self, animon, milestone: int, turns_at_capture: int) -> dict | None:
        snap = self.get_ephemeral(animon)
        if snap is None:
            return None
        rid = self.store.save_reflection(
            animon.user_id, animon.character_id,
            milestone, snap["text"], snap["state"],
            snap["trait_count"], snap["facts_count"], turns_at_capture,
        )
        return {**snap, "id": rid, "milestone": milestone,
                "turns_at_capture": turns_at_capture}

    # ---- 内部:打 state/trait/facts 快照 ----
    def _snapshot(self, animon, text: str) -> dict:
        state = animon.state_layer.read(animon.user_id, animon.character_id)
        state_dict = asdict(state)
        trait_count = len(animon.trait_layer.list_active(
            animon.user_id, animon.character_id, min_conf=50, limit=99,
        ))
        facts_count = animon.store.count_facts(
            animon.user_id, animon.character_id,
        )
        return {
            "text": text,
            "state": state_dict,
            "trait_count": trait_count,
            "facts_count": facts_count,
        }

    # ---- 展示:格式化档案 ----
    def format_archive(self, animon, current_ephemeral: dict | None = None) -> str:
        u, c = animon.user_id, animon.character_id
        records = self.store.list_reflections(u, c)
        user_name = animon.profile.name if animon.profile else u
        char_name = animon.character_layer.display_name(c)
        total = self.store.count_user_turns(u, c)

        lines = []
        bar = "═" * 56
        lines.append("")
        lines.append(bar)
        lines.append(f"    {user_name} 和 {char_name} 的关系档案")
        lines.append(bar)
        lines.append("")

        # 即时反思(刚刚问的)
        if current_ephemeral:
            s = current_ephemeral["state"]
            lines.append("▶ 现在(刚才问它):")
            lines.append(f"  「{current_ephemeral['text']}」")
            lines.append(
                f"  亲密度 {s['intimacy']} · 共感 {s['empathy']} · "
                f"长期倾向 {current_ephemeral['trait_count']} 条(conf≥50)· "
                f"共同记忆 {current_ephemeral['facts_count']} 件"
            )
            lines.append("")

        # 历史里程碑(倒序:最近的在前)
        if records:
            lines.append("─" * 56)
            lines.append("[历史里程碑]")
            lines.append("")
            for r in reversed(records):
                state = json.loads(r["state_json"]) if r["state_json"] else {}
                date = r["created_at"][:10] if r["created_at"] else "?"
                lines.append(f"T{r['milestone']}(已聊 {r['turns_at_capture']} 轮 · {date}):")
                lines.append(f"  「{r['reflection_text']}」")
                lines.append(
                    f"  亲={state.get('intimacy','?')} 共感={state.get('empathy','?')} · "
                    f"倾向 {r['trait_count']} 条 · 记忆 {r['facts_count']} 件"
                )
                lines.append("")
        else:
            lines.append("─" * 56)
            lines.append("[历史里程碑]")
            lines.append("  还没有里程碑反思记录。")
            lines.append(f"  继续聊到 {self.milestones[0]} 轮会自动记录一次。")
            lines.append("")

        lines.append("─" * 56)
        lines.append(f"你们已经聊了 {total} 轮。")
        lines.append(bar)
        lines.append("")
        return "\n".join(lines)
