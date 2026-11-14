"""幂等种子脚本:创建/更新 demo 用户。

用法:
    python seed_users.py
    python seed_users.py --list      # 只列出已存在用户

下方档案仅供演示。重复运行会 upsert 并覆盖同名 ID 的档案字段。
本机个性化配置不要提交到公开仓库,尤其不要加入真实用户资料。

字段说明:
- id           : 启动时用 -u 指定的用户 ID(小写英文,不含空格)
- name         : 显示名,Animon 在 prompt 中"知道"的名字
- gender       : male | female | other
- age          : 整数(0 表示不设)
- preferences  : 喜好列表,会注入 prompt 影响话题
- notes        : 自由备注,会注入 prompt(可写"性格腼腆""喜欢早睡"等)
- preferred_address : Animon 称呼用户的固定方式
    - 留空 "" → 启动时从 ["尊敬的主人","亲爱的主人","小主"] 随机抽,session 内固定
    - 设置非空 → 永远用这个称呼(例:"小米"、"兜兜"、"喵酱"、"队长")
"""

from __future__ import annotations

import argparse

from core import Config, Store
from user_layer import UserLayer, UserProfile


SEED_USERS: list[UserProfile] = [
    UserProfile(
        id="leo",
        name="Leo",
        gender="male",
        age=25,
        preferences=["篮球", "科幻电影"],
        notes="(seed 默认值,可后续更新)",
        preferred_address="",   # 留空 → 启动时随机抽 ["尊敬的主人","亲爱的主人","小主"]
    ),
    UserProfile(
        id="ben",
        name="Ben",
        gender="male",
        age=28,
        preferences=["旅行", "摄影"],
        notes="(seed 默认值,可后续更新)",
        preferred_address="",
    ),
    UserProfile(
        id="alice",
        name="Alice",
        gender="female",
        age=23,
        preferences=["烘焙", "阅读"],
        notes="(seed 默认值,可后续更新)",
        preferred_address="小米",   # 自定义昵称示例:Alice 希望被叫做"小米"
    ),
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Animon 用户种子脚本")
    parser.add_argument("--list", action="store_true", help="只列出已存在的用户")
    args = parser.parse_args()

    cfg = Config()
    store = Store(cfg.db_path)
    users = UserLayer(store)

    if args.list:
        existing = users.list_all()
        if not existing:
            print("[无已注册用户]")
            return
        print(f"[已注册用户:{len(existing)}]")
        for u in existing:
            prefs = "、".join(u.preferences) if u.preferences else "—"
            print(f"  {u.id:10s}  {u.name:8s}  {u.gender:6s}  age={u.age:3d}  喜好: {prefs}")
        return

    print("正在 upsert seed 用户……")
    for p in SEED_USERS:
        existed = users.exists(p.id)
        users.upsert(p)
        action = "更新" if existed else "新建"
        print(f"  {action}: {p.id} ({p.name}, {p.gender}, age={p.age})")
    print(f"\n完成。共 {len(SEED_USERS)} 名 demo 用户。")
    print("  启动方式: python animon.py -c mianmian -u alice")


if __name__ == "__main__":
    main()
