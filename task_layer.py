"""⑤ 任务层:决定"今天玩什么"。

职责:维护任务模板池;根据意图/角色提供候选任务给决策层。

Demo 阶段说明:
- 不实现"完成任务/积分/奖励"等复杂状态,只提供"任务定义 + 提示语"
- 当输入层判定 intent=task 时,决策层调用本层 suggest(),把候选任务作为 prompt block 注入
- 角色按"方案 A 全承接"原则去做任务,没有路由

后续扩展:
- 任务进度跟踪:加 task_progress 表,记录开始/完成时间
- 任务库扩充:目前是硬编码,可改成 JSON/YAML 配置
- 与状态层耦合:勇气低时不推大冒险任务,亲密度高时解锁新任务
"""

from __future__ import annotations

import random
from typing import Optional

from core import Store, Task


# ============================================================
# 任务完成奖励(每类一组 state deltas)
# ============================================================

TASK_COMPLETE_REWARDS: dict[str, dict[str, int]] = {
    "daily":     {"curiosity": 1, "mood": 1, "intimacy": 1},
    "companion": {"empathy": 2, "intimacy": 1},
    "adventure": {"courage": 3, "energy": -2, "intimacy": 1},
    "universal": {"intimacy": 2},
}


# ============================================================
# 任务库(demo 用最简形式硬编码)
# ============================================================

TASK_LIBRARY: list[Task] = [
    # 每日任务(daily) — 真的"每日",冷却 24h
    Task("daily_mood_checkin", "今日心情打卡", "daily",
         "邀请用户用一种天气/分数/颜色表达今天的心情",
         cooldown_hours=20),                  # 留一点弹性,不到 24h 也可
    Task("daily_quick_qa", "小问答", "daily",
         "出一道轻量小问答题(三题以内),贴合角色风格",
         cooldown_hours=20),

    # 陪伴任务(companion,绵绵偏好但都能做)
    Task("companion_bedtime_story", "睡前故事", "companion",
         "讲一个 3-5 句的短故事,主角可以是用户或一个温柔意象(如小云、小月光)",
         cooldown_hours=8),                   # 一天可以多次但有间隔
    Task("companion_recall_yesterday", "回忆昨天", "companion",
         "邀请用户分享昨天的一件小事,角色给出温柔/热血式的回应",
         cooldown_hours=12),
    Task("companion_quiet_company", "安静陪伴", "companion",
         "不主动追问,陪伴片刻,允许用户什么都不说",
         cooldown_hours=0),                   # 永远可用

    # 冒险任务(adventure,砰砰偏好但都能做)
    Task("adventure_mini_challenge", "小冒险挑战", "adventure",
         "提议一个三十秒/三步以内能完成的轻量挑战(如说出一件想做但没做的事)",
         cooldown_hours=4),
    Task("adventure_route_choice", "二选一路线", "adventure",
         "给用户一个 A/B 选择题,情境化、有趣味,无对错",
         cooldown_hours=2),
    Task("adventure_courage_step", "勇气一小步", "adventure",
         "拆解用户想做但不敢做的事,只迈最小的一步",
         cooldown_hours=6),

    # 通用(universal)
    Task("universal_tacit_test", "默契测试", "universal",
         "出一道你和用户之间的「默契问题」,答案可以共建",
         cooldown_hours=2),
]


# ============================================================
# Layer
# ============================================================

class TaskLayer:
    # 同一 task 完成超过这个次数后,奖励减半(避免 grinding)
    REWARD_GRADIENT_THRESHOLD = 1
    # session 启动时,多近的"未完成任务"才值得唤起(超过这个时长视为陈旧)
    PENDING_SURFACE_WINDOW_HOURS = 24

    def __init__(self, store: Store):
        self.store = store

    # ---- 推荐 ----
    def suggest(self, intent_text: str, character: str, n: int = 2,
                user_id: Optional[str] = None) -> list[Task]:
        """根据用户消息文本和角色,推荐 n 个候选任务。

        简单规则匹配:文本含特定关键词 → 匹配类别;否则随机抽 n 个。
        """
        lowered = intent_text
        if any(k in lowered for k in ("故事", "睡前")):
            pool = [t for t in TASK_LIBRARY if t.id == "companion_bedtime_story"]
        elif any(k in lowered for k in ("挑战", "冒险", "勇气")):
            pool = [t for t in TASK_LIBRARY if t.category == "adventure"]
        elif any(k in lowered for k in ("打卡", "心情打卡")):
            pool = [t for t in TASK_LIBRARY if t.id == "daily_mood_checkin"]
        elif any(k in lowered for k in ("默契", "问答")):
            pool = [t for t in TASK_LIBRARY if t.category == "universal"]
        else:
            # 没有明显类别,按角色偏好微倾斜
            if character == "mianmian":
                pool = [t for t in TASK_LIBRARY if t.category in ("daily", "companion", "universal")]
            else:
                pool = [t for t in TASK_LIBRARY if t.category in ("daily", "adventure", "universal")]

        if not pool:
            pool = TASK_LIBRARY

        # 过滤掉还在冷却期的 task(需要 user_id)
        if user_id is not None:
            avail = [t for t in pool
                     if self.store.task_off_cooldown(user_id, character, t.id, t.cooldown_hours)]
            if avail:
                pool = avail
            # 全在冷却 → 不缩减(给一个 fallback,角色仍可建议;LLM 可以选择不强推)

        return random.sample(pool, min(n, len(pool)))

    def as_prompt_block(self, tasks: list[Task]) -> str:
        if not tasks:
            return ""
        lines = [f"- 「{t.name}」: {t.hint}" for t in tasks]
        return ("[可选任务建议(自由选择是否带入,按你的角色风格执行)]\n" + "\n".join(lines))

    # ---- 进度跟踪 ----
    def start(self, user_id: str, character: str, task: Task) -> int:
        """登记某个任务为"已开始"。返回 progress_id。"""
        return self.store.record_task_start(
            user_id, character, task.id, task.name, task.category,
        )

    def complete_recent(self, user_id: str, character: str
                        ) -> Optional[tuple[dict, dict[str, int]]]:
        """完成最近一条 started 任务。带**奖励衰减**:
        同一 task_id 完成超过 REWARD_GRADIENT_THRESHOLD 次后,奖励减半。

        Returns:
            (task_info_dict, reward_deltas) — None 表示没有正在进行的任务
        """
        row = self.store.latest_started_task(user_id, character)
        if not row:
            return None
        self.store.mark_task_completed(row["id"])

        # 算这是该 task_id 的第几次完成(已经包括刚才那次)
        completion_n = self.store.count_completed_task(user_id, character, row["task_id"])

        base_rewards = TASK_COMPLETE_REWARDS.get(row["category"], {})
        if completion_n > self.REWARD_GRADIENT_THRESHOLD:
            # 衰减:正向奖励减半(向下取整,最小 1),负向消耗不变
            rewards = {}
            for k, v in base_rewards.items():
                if v > 0:
                    rewards[k] = max(1, v // 2)
                else:
                    rewards[k] = v
        else:
            rewards = dict(base_rewards)
        # 把"第几次完成"也带回去给上层展示
        row = {**row, "completion_count": completion_n}
        return row, rewards

    def list_progress(self, user_id: str, character: str, limit: int = 10) -> list[dict]:
        return self.store.list_task_progress(user_id, character, limit)

    # ---- 未完成任务暴露(session 启动时唤起) ----
    def get_pending(self, user_id: str, character: str) -> list[dict]:
        """返回近 24h 内开始但未完成的任务(陈旧的不算)。"""
        return self.store.pending_tasks_within(
            user_id, character, hours=self.PENDING_SURFACE_WINDOW_HOURS,
        )

    def pending_prompt_block(self, user_id: str, character: str) -> str:
        """生成提醒角色"有未完成任务"的 prompt 块 — 只在 session 开头注入。

        语气克制:让角色"想起"而不是"催问",尊重用户可能已经不想做了。
        """
        pending = self.get_pending(user_id, character)
        if not pending:
            return ""
        p = pending[0]      # 最近一条
        return (
            "[未完成任务的轻提醒(可选)]\n"
            f"上次开始了「{p['task_name']}」({p['category']})但还没完成 "
            f"(于 {p['started_at']})。\n"
            "**如果用户主动提起**,可以接着做;\n"
            "**如果用户没提**,只在自然时机轻轻问一句"
            "(例:「上次的故事还想接着讲吗?」),不要催、不要重复问。\n"
            "如果用户明确不想做,**不要再提**。"
        )

    def abandon_all_pending(self, user_id: str, character: str) -> int:
        """放弃所有 started 任务。返回删除数。"""
        return self.store.abandon_started_tasks(user_id, character)
