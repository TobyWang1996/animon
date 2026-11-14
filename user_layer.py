"""用户档案层(横切层 — 不在主 8 层架构里)。

职责:管理用户的基础档案(姓名、性别、年龄、喜好、备注),
并把档案转成可注入 prompt 的简短系统块,让角色"知道在和谁说话"。

设计:
- 这是横切关注点(cross-cutting),与某一层耦合不强。所以单独成层。
- 档案信息基本不变,每轮注入开销很小。
- 当前不参与决策路由(决策层不读 profile);只影响表达层(角色"称呼"用户的方式)。

后续扩展:
- 加更多字段:沟通风格偏好、敏感话题清单、关心的话题
- 与状态层耦合:用户性别/年龄影响初始亲密度
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Optional

from core import Store


GENDER_DISPLAY = {
    "male": "男",
    "female": "女",
    "other": "其他",
}

# 用户未指定 preferred_address 时,从此池随机抽取一个,session 内固定
DEFAULT_ADDRESSES: list[str] = [
    "尊敬的主人",
    "亲爱的主人",
    "小主",
]


def resolve_address(preferred: str) -> str:
    """返回本次 session 角色称呼用户的方式。

    - 已配置:原样返回
    - 未配置(空字符串):从 DEFAULT_ADDRESSES 随机抽取
    """
    if preferred and preferred.strip():
        return preferred.strip()
    return random.choice(DEFAULT_ADDRESSES)


@dataclass
class UserProfile:
    id: str
    name: str
    gender: str                                  # male | female | other
    age: int = 0
    preferences: list[str] = field(default_factory=list)
    notes: str = ""
    preferred_address: str = ""                  # 空 → fallback 到 DEFAULT_ADDRESSES

    @classmethod
    def from_row(cls, row: dict) -> "UserProfile":
        return cls(
            id=row["id"],
            name=row["name"],
            gender=row["gender"],
            age=row.get("age", 0) or 0,
            preferences=row.get("preferences", []) or [],
            notes=row.get("notes", "") or "",
            preferred_address=row.get("preferred_address", "") or "",
        )


class UserLayer:
    def __init__(self, store: Store):
        self.store = store

    def get(self, user_id: str) -> Optional[UserProfile]:
        row = self.store.load_user(user_id)
        if not row:
            return None
        return UserProfile.from_row(row)

    def upsert(self, profile: UserProfile) -> None:
        self.store.upsert_user(
            profile.id, profile.name, profile.gender, profile.age,
            profile.preferences, profile.notes, profile.preferred_address,
        )

    def list_all(self) -> list[UserProfile]:
        return [UserProfile.from_row(r) for r in self.store.list_users()]

    def exists(self, user_id: str) -> bool:
        return self.store.load_user(user_id) is not None

    def as_prompt_block(self, profile: UserProfile, effective_address: str) -> str:
        """生成简短的用户档案块,注入到角色 prompt 上下文。

        故意保持简短:角色只需要知道"我在和谁说话",不需要长 dossier。

        effective_address 由调用方提前 resolve(已处理 fallback),角色 session 内固定。
        """
        gender_zh = GENDER_DISPLAY.get(profile.gender, profile.gender)
        lines = [f"- 名字:{profile.name}", f"- 性别:{gender_zh}"]
        if profile.age > 0:
            lines.append(f"- 年龄:{profile.age}")
        if profile.preferences:
            lines.append(f"- 已知喜好:{'、'.join(profile.preferences)}")
        if profile.notes:
            lines.append(f"- 备注:{profile.notes}")
        lines.append(f"- 你称呼用户的方式:**{effective_address}**(本次会话固定)")
        lines.append("")
        lines.append(
            f"称呼规则(必须遵守):\n"
            f"1. **本次会话的第一句回复必须自然地出现一次「{effective_address}」**\n"
            f"2. 之后按情境节制使用(再用 0–2 次即可),不要每句都喊\n"
            f"3. 称呼应融入你的人格风格,可以做轻微变形(例:绵绵可低声、砰砰可带玩笑感)\n"
            f"4. 如果是用户名昵称(如「小米」「兜兜」),按一个亲昵的名字直接喊;\n"
            f"   如果是「主人」类敬称,可与用户名穿插使用,不要重复僵硬\n"
            f"根据用户喜好让对话更贴近主题。"
        )
        return "[当前与你对话的用户]\n" + "\n".join(lines)
