"""核心共享设施 — 被多个 layer 共用。

包含:
- Config:全局配置
- 数据类型:Turn / Fact / IntentResult / StateSnapshot / Decision / Task
- Store:SQLite 封装(turns / facts / moods / states 四张表)
- LLM:DeepSeek 客户端(OpenAI 兼容 SDK)

设计:这一层不依赖任何 layer,所有 layer 都依赖它。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

try:
    from openai import OpenAI
except ImportError:
    print("缺少依赖: pip install openai", file=sys.stderr)
    sys.exit(1)


# ============================================================
# 加载项目根目录下的 .env(若存在 + 已装 python-dotenv)
# ----------------------------------------------------------
# 目的:让 DEEPSEEK_API_KEY 等可以写在项目内的 .env 文件,
#       复制文件夹到新电脑时更省心(无需手动 set 环境变量)。
# 行为:
#   - 未装 python-dotenv → 静默跳过,仍走真实环境变量(不报错)
#   - .env 不存在 → 静默跳过
#   - 已有的真实环境变量优先,不被 .env 覆盖(override=False)
# ============================================================
try:
    from dotenv import load_dotenv
    _env_path = Path(__file__).parent / ".env"
    if _env_path.exists():
        load_dotenv(_env_path, override=False)
except ImportError:
    pass  # 没装 python-dotenv 也能跑,只是不读 .env


# ============================================================
# 配置
# ============================================================

@dataclass
class Config:
    api_key: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_API_KEY", ""), repr=False)
    base_url: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com"))
    # 默认模型可通过环境变量覆盖,可用名称以服务商文档为准。
    model: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"))
    # deepseek-flash 默认开思考模式(先想再说,首字慢,且 temperature 失效)。
    # disabled(默认)= 每次请求都带 thinking:{type:disabled};enabled = 显式打开;
    # omit = 不带这个参数(交给服务端默认)。
    thinking: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_THINKING", "disabled"))
    # 严格模式工具调用(Beta)要走 /beta 地址;空 = 由 base_url 推出。
    beta_base_url: str = field(default_factory=lambda: os.environ.get("DEEPSEEK_BETA_BASE_URL", ""))
    temperature: float = 0.8
    db_path: Path = Path(__file__).parent / "data" / "animon.db"
    recent_turns_k: int = 6
    memory_facts_top_n: int = 3
    extract_memory: bool = True
    # 隐私最小化:原始 turns 保留策略(默认关闭,opt-in)。
    # 开启后每轮后台抽取完成后清除超窗的久远 turns;派生表(facts/traits/moods/states)不受影响。
    prune_raw_turns: bool = False          # 总开关
    raw_turn_retention_rows: int = 50      # 保留最近 N 条 turn 行(地板,须 ≥ trait 抽取窗口 EXTRACT_WINDOW=30)
    raw_turn_retention_days: int = 0       # >0:仅清除超过 N 天且超出行数地板的;0=只按行数


# ============================================================
# 共享数据类型
# ============================================================

@dataclass
class Turn:
    id: int
    role: str
    content: str
    created_at: str


@dataclass
class Fact:
    id: int
    fact: str
    importance: int
    created_at: str


@dataclass
class IntentResult:
    """输入层产出。"""
    text: str
    intent: str               # chat | task | state_query | memory_recall | safety
    is_safe: bool
    cues: dict                # {memory_cue, self_mood_cue, negative_emotion, ...}


@dataclass
class StateSnapshot:
    """状态层快照。0–100 整数。"""
    intimacy: int = 30
    mood: int = 60
    energy: int = 70
    courage: int = 50
    empathy: int = 60
    curiosity: int = 60


@dataclass
class Decision:
    """决策层产出。"""
    response_mode: str        # chat | task | memory_recall | safety
    use_facts: bool
    use_self_mood: bool
    use_state_block: bool
    use_task_block: bool
    notes: str
    suggested_tasks: list = field(default_factory=list)   # List[Task]


@dataclass
class Task:
    id: str
    name: str
    category: str             # daily | companion | adventure | universal
    hint: str
    cooldown_hours: int = 1   # 完成后多久才再次被 suggest;0 = 无冷却


# ============================================================
# 存储
# ============================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,
    character   TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_user_char ON turns(user_id, character, id);

CREATE TABLE IF NOT EXISTS facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,
    character   TEXT NOT NULL,
    fact        TEXT NOT NULL,
    importance  INTEGER DEFAULT 1,
    source_turn INTEGER,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facts_user_char ON facts(user_id, character, id);

CREATE TABLE IF NOT EXISTS moods (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,
    character   TEXT NOT NULL,
    mood        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
-- historical_moods() 每轮都查 (user_id, character) ORDER BY id DESC LIMIT;
-- 无此索引会全表扫描,随 moods 增长变慢。IF NOT EXISTS 对既有库也会补建。
CREATE INDEX IF NOT EXISTS idx_moods_user_char ON moods(user_id, character, id);

CREATE TABLE IF NOT EXISTS states (
    user_id     TEXT NOT NULL,
    character   TEXT NOT NULL,
    snapshot    TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (user_id, character)
);

CREATE TABLE IF NOT EXISTS users (
    id                TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    gender            TEXT NOT NULL,
    age               INTEGER DEFAULT 0,
    preferences       TEXT,
    notes             TEXT,
    preferred_address TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_progress (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL,
    character    TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    task_name    TEXT NOT NULL,
    category     TEXT NOT NULL,
    status       TEXT NOT NULL,            -- 'started' | 'completed'
    started_at   TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_progress_user_char ON task_progress(user_id, character, id);

CREATE TABLE IF NOT EXISTS traits (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL,
    character       TEXT NOT NULL,
    trait_key       TEXT NOT NULL,           -- snake_case 短词,作为强化去重的 key
    description     TEXT NOT NULL,           -- 第二人称描述,直接注入 prompt
    confidence      INTEGER DEFAULT 30,
    reinforce_count INTEGER DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (user_id, character, trait_key)
);
CREATE INDEX IF NOT EXISTS idx_traits_user_char_conf
    ON traits(user_id, character, confidence DESC);

CREATE TABLE IF NOT EXISTS relationship_reflections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL,
    character       TEXT NOT NULL,
    milestone       INTEGER NOT NULL,         -- 触发的 turn 数(里程碑),0 = 不存即时反思
    reflection_text TEXT NOT NULL,
    state_json      TEXT,
    trait_count     INTEGER DEFAULT 0,        -- 当时 conf≥50 的 trait 数
    facts_count     INTEGER DEFAULT 0,
    turns_at_capture INTEGER DEFAULT 0,        -- 当时累计的 user turn 数
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reflections_user_char
    ON relationship_reflections(user_id, character, id);

CREATE TABLE IF NOT EXISTS turn_counters (
    user_id             TEXT NOT NULL,
    character           TEXT NOT NULL,
    lifetime_user_turns INTEGER NOT NULL DEFAULT 0,  -- 只增不减;里程碑判定读它而非 COUNT(turns)
    PRIMARY KEY (user_id, character)
);

-- 自动 trait 抽取/整合进度;last_extracted_turn 是累计用户轮数,不是 turns.id。
CREATE TABLE IF NOT EXISTS trait_progress (
    user_id             TEXT NOT NULL,
    character           TEXT NOT NULL,
    last_extracted_turn INTEGER NOT NULL DEFAULT 0,
    extractions_since_consolidate INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, character)
);

-- 安全事件(自伤/极端情绪识别与处置记录,见 safety_policy.py)。
-- 数据最小化:不存用户原话,只存 rule_id + turn_id 引用;原话跟随 turns 的保留策略。
-- 审计记录:/reset 不清除,也不进 sync。
CREATE TABLE IF NOT EXISTS safety_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT NOT NULL UNIQUE,
    user_id      TEXT NOT NULL,
    character    TEXT NOT NULL,
    level        TEXT NOT NULL,            -- S1 | S2
    category     TEXT NOT NULL,            -- extreme_emotion | self_harm
    rule_id      TEXT NOT NULL,
    notify       TEXT NOT NULL,            -- immediate | merged | digest
    turn_id      INTEGER,                  -- turns.id(用户那一条)
    reply_source TEXT NOT NULL,            -- llm | template
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_safety_events_user ON safety_events(user_id, id);
"""

# 已存在的旧 users 表迁移补丁(旧版无 preferred_address 列)
_MIGRATIONS = [
    ("users", "preferred_address", "TEXT"),
]


class Store:
    """SQLite 薄封装。所有 layer 共用同一个实例。

    可选传入 sync_backend(SyncBackend Protocol) — 每次 commit 后 emit ChangeEvent。
    默认 None,等价于不同步(纯本地)。
    """

    def __init__(self, db_path: Path, sync_backend=None):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._apply_migrations()
        self._backfill_turn_counters()
        self.conn.commit()
        # 同步后端(可选)— None 表示纯本地
        self.sync = sync_backend

    def _emit(self, table: str, op: str, user_id: str, character: str, row: dict) -> None:
        """commit 后触发一次 ChangeEvent — 推给 SyncBackend(若已配置)。

        任何异常都吞掉,不影响主回路。
        """
        if self.sync is None:
            return
        try:
            from sync_layer import ChangeEvent
            ev = ChangeEvent(
                ts=self.now(),
                table=table,
                op=op,
                user_id=user_id,
                character=character,
                row=row,
            )
            self.sync.record(ev)
        except Exception as e:
            print(f"[sync] record failed: {e}", file=sys.stderr)

    def _apply_migrations(self) -> None:
        """幂等列迁移:对旧 DB 添加新字段。"""
        for table, col, col_type in _MIGRATIONS:
            existing = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if col not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")

    def _backfill_turn_counters(self) -> None:
        """幂等回填 turn_counters:为已有 (user×character) 建立终身 user 轮数计数。
        必须在任何 prune_turns 之前完成,否则清除后 COUNT(turns) 会低估里程碑。"""
        self.conn.execute(
            "INSERT OR IGNORE INTO turn_counters(user_id, character, lifetime_user_turns) "
            "SELECT user_id, character, COUNT(*) FROM turns WHERE role='user' "
            "GROUP BY user_id, character"
        )

    @staticmethod
    def now() -> str:
        return datetime.utcnow().isoformat(timespec="seconds")

    # ---- turns ----
    def save_turn(self, user_id: str, character: str, role: str, content: str) -> int:
        now = self.now()
        cur = self.conn.execute(
            "INSERT INTO turns(user_id, character, role, content, created_at) VALUES (?,?,?,?,?)",
            (user_id, character, role, content, now),
        )
        if role == "user":
            # 终身 user 轮数只增不减:里程碑判定读它,清除旧 turns 不影响
            self.conn.execute(
                "INSERT INTO turn_counters(user_id, character, lifetime_user_turns) VALUES (?,?,1) "
                "ON CONFLICT(user_id, character) DO UPDATE "
                "SET lifetime_user_turns = lifetime_user_turns + 1",
                (user_id, character),
            )
        self.conn.commit()
        turn_id = cur.lastrowid
        self._emit("turns", "append", user_id, character, {
            "id": turn_id, "role": role, "content": content, "created_at": now,
        })
        return turn_id

    # ---- safety_events ----
    def save_safety_event(self, event: dict) -> None:
        """写一条安全事件。event 键与 safety_events 列同名(不含 id)。不 emit 到 sync。"""
        self.conn.execute(
            "INSERT INTO safety_events(event_id, user_id, character, level, category, rule_id, "
            "notify, turn_id, reply_source, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (event["event_id"], event["user_id"], event["character"], event["level"],
             event["category"], event["rule_id"], event["notify"], event["turn_id"],
             event["reply_source"], event["created_at"]),
        )
        self.conn.commit()

    def complete_safety_event(self, event_id: str, turn_id, reply_source: str) -> None:  # noqa: ANN001
        """补全一条已经先行写入的安全事件:触发它的用户 turn 与回复来源。"""
        self.conn.execute(
            "UPDATE safety_events SET turn_id=?, reply_source=? WHERE event_id=?",
            (turn_id, reply_source, event_id),
        )
        self.conn.commit()

    def last_immediate_safety_event_at(self, user_id: str) -> Optional[str]:
        """同一 user_id(跨角色)最近一次 notify=immediate 的时间;没有返回 None。"""
        row = self.conn.execute(
            "SELECT created_at FROM safety_events WHERE user_id=? AND notify='immediate' "
            "ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return row["created_at"] if row else None

    def list_safety_events(self, user_id: str, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM safety_events WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_turns(self, user_id: str, character: str, k: int) -> list[Turn]:
        rows = self.conn.execute(
            "SELECT id, role, content, created_at FROM turns "
            "WHERE user_id=? AND character=? ORDER BY id DESC LIMIT ?",
            (user_id, character, k),
        ).fetchall()
        return [Turn(r["id"], r["role"], r["content"], r["created_at"]) for r in reversed(rows)]

    def prune_turns(self, user_id: str, character: str, keep_rows: int,
                    older_than_days: int = 0) -> int:
        """隐私最小化:删除超出保留窗口的久远 turns。
        时间边界 + 保留地板“都满足才删”,按时间戳成对清除、不留半轮。
        必须在性格(trait)抽取之后、per-(user,character) 锁内调用(见 animon._deferred_writes)。
        派生表(facts/traits/moods/states)与 turn_counters 不受影响。"""
        params = [user_id, character]
        time_clause = ""
        if older_than_days and older_than_days > 0:
            cutoff = (datetime.utcnow() - timedelta(days=older_than_days)).isoformat(timespec="seconds")
            time_clause = "AND created_at < ? "
            params.append(cutoff)
        # 永远保留最近 keep_rows 条(地板,护住 trait 抽取窗口 EXTRACT_WINDOW)
        params += [user_id, character, keep_rows]
        cur = self.conn.execute(
            f"DELETE FROM turns WHERE user_id=? AND character=? {time_clause}"
            f"AND id NOT IN (SELECT id FROM turns WHERE user_id=? AND character=? "
            f"ORDER BY id DESC LIMIT ?)",
            params,
        )
        self.conn.commit()
        n = cur.rowcount
        if n:
            # 发 prune 事件:同步 backend 据此清云端(否则云端留全量,隐私目标只做一半)。
            # 云端可精确复制:append 事件带本地 id → 云端 id 与本地对齐;又因 id 与 created_at
            # 同单调,本次删除的恰是 id < min_kept_id 的连续段,云端 DELETE WHERE id < min_kept_id 即等价。
            row = self.conn.execute(
                "SELECT MIN(id) AS m FROM turns WHERE user_id=? AND character=?",
                (user_id, character),
            ).fetchone()
            min_kept_id = row["m"] if row else None
            self._emit("turns", "prune", user_id, character, {
                "deleted": n, "keep_rows": keep_rows, "older_than_days": older_than_days,
                "min_kept_id": min_kept_id,   # 云端:DELETE FROM turns WHERE id < min_kept_id
            })
        return n

    # ---- facts ----
    def save_fact(self, user_id: str, character: str, fact: str,
                  importance: int, source_turn: Optional[int]) -> None:
        now = self.now()
        self.conn.execute(
            "INSERT INTO facts(user_id, character, fact, importance, source_turn, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (user_id, character, fact, importance, source_turn, now),
        )
        self.conn.commit()
        self._emit("facts", "append", user_id, character, {
            "fact": fact, "importance": importance,
            "source_turn": source_turn, "created_at": now,
        })

    def count_facts(self, user_id: str, character: str) -> int:
        """精确返回 facts 表条数(不 fetch row)。"""
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM facts WHERE user_id=? AND character=?",
            (user_id, character),
        ).fetchone()
        return row["c"] if row else 0

    def search_facts(self, user_id: str, character: str, query: str, limit: int) -> list[Fact]:
        keywords = re.findall(r"[一-鿿]{2,}|[A-Za-z]{2,}", query)
        if not keywords:
            return self.recent_facts(user_id, character, limit)
        like_clauses = " OR ".join(["fact LIKE ?"] * len(keywords))
        params: list = [user_id, character] + [f"%{w}%" for w in keywords] + [limit]
        rows = self.conn.execute(
            f"SELECT id, fact, importance, created_at FROM facts "
            f"WHERE user_id=? AND character=? AND ({like_clauses}) "
            f"ORDER BY importance DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        if not rows:
            return self.recent_facts(user_id, character, limit)
        return [Fact(r["id"], r["fact"], r["importance"], r["created_at"]) for r in rows]

    def recent_facts(self, user_id: str, character: str, limit: int) -> list[Fact]:
        rows = self.conn.execute(
            "SELECT id, fact, importance, created_at FROM facts "
            "WHERE user_id=? AND character=? ORDER BY id DESC LIMIT ?",
            (user_id, character, limit),
        ).fetchall()
        return [Fact(r["id"], r["fact"], r["importance"], r["created_at"]) for r in rows]

    # ---- moods ----
    def save_mood(self, user_id: str, character: str, mood: str) -> None:
        now = self.now()
        self.conn.execute(
            "INSERT INTO moods(user_id, character, mood, created_at) VALUES (?,?,?,?)",
            (user_id, character, mood, now),
        )
        self.conn.commit()
        self._emit("moods", "append", user_id, character, {
            "mood": mood, "created_at": now,
        })

    def historical_moods(self, user_id: str, character: str, limit: int = 10) -> list[str]:
        rows = self.conn.execute(
            "SELECT mood FROM moods WHERE user_id=? AND character=? ORDER BY id DESC LIMIT ?",
            (user_id, character, limit),
        ).fetchall()
        return [r["mood"] for r in rows]

    # ---- states ----
    def load_state(self, user_id: str, character: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT snapshot FROM states WHERE user_id=? AND character=?",
            (user_id, character),
        ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["snapshot"])
        except json.JSONDecodeError:
            return None

    def save_state(self, user_id: str, character: str, snapshot: dict) -> None:
        now = self.now()
        self.conn.execute(
            "INSERT INTO states(user_id, character, snapshot, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(user_id, character) DO UPDATE SET snapshot=excluded.snapshot, updated_at=excluded.updated_at",
            (user_id, character, json.dumps(snapshot, ensure_ascii=False), now),
        )
        self.conn.commit()
        self._emit("states", "upsert", user_id, character, {
            "snapshot": snapshot, "updated_at": now,
        })

    def state_updated_at(self, user_id: str, character: str) -> Optional[str]:
        """读 state 行的 updated_at(不触发 baseline 创建)。"""
        row = self.conn.execute(
            "SELECT updated_at FROM states WHERE user_id=? AND character=?",
            (user_id, character),
        ).fetchone()
        return row["updated_at"] if row else None

    def force_state_updated_at(self, user_id: str, character: str, iso: str) -> None:
        """测试用:强行设置 updated_at(模拟用户久未互动)。"""
        self.conn.execute(
            "UPDATE states SET updated_at=? WHERE user_id=? AND character=?",
            (iso, user_id, character),
        )
        self.conn.commit()

    # ---- task_progress ----
    def record_task_start(self, user_id: str, character: str,
                          task_id: str, task_name: str, category: str) -> int:
        now = self.now()
        cur = self.conn.execute(
            "INSERT INTO task_progress(user_id, character, task_id, task_name, category, "
            "  status, started_at) VALUES (?,?,?,?,?,?,?)",
            (user_id, character, task_id, task_name, category, "started", now),
        )
        self.conn.commit()
        pid = cur.lastrowid
        self._emit("task_progress", "append", user_id, character, {
            "id": pid, "task_id": task_id, "task_name": task_name,
            "category": category, "status": "started", "started_at": now,
        })
        return pid

    def latest_started_task(self, user_id: str, character: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT id, task_id, task_name, category, started_at FROM task_progress "
            "WHERE user_id=? AND character=? AND status='started' "
            "ORDER BY id DESC LIMIT 1",
            (user_id, character),
        ).fetchone()
        return dict(row) if row else None

    def mark_task_completed(self, progress_id: int) -> None:
        now = self.now()
        # 先查出 user_id 和 character 以便 emit
        row = self.conn.execute(
            "SELECT user_id, character, task_id FROM task_progress WHERE id=?",
            (progress_id,),
        ).fetchone()
        self.conn.execute(
            "UPDATE task_progress SET status='completed', completed_at=? WHERE id=?",
            (now, progress_id),
        )
        self.conn.commit()
        if row:
            self._emit("task_progress", "upsert", row["user_id"], row["character"], {
                "id": progress_id, "task_id": row["task_id"],
                "status": "completed", "completed_at": now,
            })

    def list_task_progress(self, user_id: str, character: str, limit: int = 10) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, task_id, task_name, category, status, started_at, completed_at "
            "FROM task_progress WHERE user_id=? AND character=? ORDER BY id DESC LIMIT ?",
            (user_id, character, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def task_off_cooldown(self, user_id: str, character: str,
                          task_id: str, cooldown_hours: int) -> bool:
        """检查某个 task 是否已过冷却期(可以再次 suggest)。

        - 从未完成过 → True
        - 完成过但距上次 >= cooldown_hours → True
        - 完成过且距上次 < cooldown_hours → False
        """
        if cooldown_hours <= 0:
            return True
        row = self.conn.execute(
            "SELECT MAX(completed_at) AS last FROM task_progress "
            "WHERE user_id=? AND character=? AND task_id=? AND status='completed'",
            (user_id, character, task_id),
        ).fetchone()
        last = row["last"] if row else None
        if not last:
            return True
        try:
            last_dt = datetime.fromisoformat(last)
        except ValueError:
            return True
        delta_hrs = (datetime.utcnow() - last_dt).total_seconds() / 3600.0
        return delta_hrs >= cooldown_hours

    def count_completed_task(self, user_id: str, character: str, task_id: str) -> int:
        """这个 task_id 被用户完成过几次(算奖励衰减用)。"""
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM task_progress "
            "WHERE user_id=? AND character=? AND task_id=? AND status='completed'",
            (user_id, character, task_id),
        ).fetchone()
        return row["c"] if row else 0

    def pending_tasks_within(self, user_id: str, character: str,
                              hours: int = 24) -> list[dict]:
        """返回近 N 小时内开始但未完成的任务(用于 session 启动时唤起)。"""
        cutoff = (datetime.utcnow() - timedelta(hours=hours)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT id, task_id, task_name, category, started_at FROM task_progress "
            "WHERE user_id=? AND character=? AND status='started' AND started_at >= ? "
            "ORDER BY id DESC",
            (user_id, character, cutoff),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- relationship_reflections(关系档案) ----
    def save_reflection(self, user_id: str, character: str, milestone: int,
                        reflection_text: str, state_snapshot: dict,
                        trait_count: int, facts_count: int,
                        turns_at_capture: int) -> int:
        now = self.now()
        cur = self.conn.execute(
            "INSERT INTO relationship_reflections("
            "  user_id, character, milestone, reflection_text, state_json, "
            "  trait_count, facts_count, turns_at_capture, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (user_id, character, milestone, reflection_text,
             json.dumps(state_snapshot, ensure_ascii=False),
             trait_count, facts_count, turns_at_capture, now),
        )
        self.conn.commit()
        rid = cur.lastrowid
        self._emit("relationship_reflections", "append", user_id, character, {
            "id": rid, "milestone": milestone, "reflection_text": reflection_text,
            "trait_count": trait_count, "facts_count": facts_count,
            "turns_at_capture": turns_at_capture, "created_at": now,
        })
        return rid

    def list_reflections(self, user_id: str, character: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, milestone, reflection_text, state_json, trait_count, "
            "  facts_count, turns_at_capture, created_at "
            "FROM relationship_reflections "
            "WHERE user_id=? AND character=? ORDER BY id",
            (user_id, character),
        ).fetchall()
        return [dict(r) for r in rows]

    def has_milestone_reflection(self, user_id: str, character: str,
                                  milestone: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM relationship_reflections "
            "WHERE user_id=? AND character=? AND milestone=? LIMIT 1",
            (user_id, character, milestone),
        ).fetchone()
        return row is not None

    def abandon_started_tasks(self, user_id: str, character: str) -> int:
        """显式放弃所有 started 任务 — 直接删除。返回删除数。"""
        cur = self.conn.execute(
            "DELETE FROM task_progress "
            "WHERE user_id=? AND character=? AND status='started'",
            (user_id, character),
        )
        self.conn.commit()
        if cur.rowcount > 0:
            self._emit("task_progress", "delete", user_id, character, {
                "reason": "abandon_all_started", "count": cur.rowcount,
            })
        return cur.rowcount

    # ---- traits ----
    def upsert_trait(self, user_id: str, character: str, trait_key: str,
                     description: Optional[str] = None,
                     confidence_init: int = 30) -> tuple[bool, int]:
        """新增或强化 trait。

        若 trait_key 已存在 → 强化:confidence +10(cap 100),reinforce_count +1,
            description 用新值覆盖(若 None 则保留旧)
        若不存在且 description 非空 → 插入新 trait

        Returns: (is_new, new_confidence)
        """
        now = self.now()
        row = self.conn.execute(
            "SELECT id, confidence, reinforce_count, description FROM traits "
            "WHERE user_id=? AND character=? AND trait_key=?",
            (user_id, character, trait_key),
        ).fetchone()

        if row is None:
            if not description:
                return (False, 0)
            self.conn.execute(
                "INSERT INTO traits(user_id, character, trait_key, description, "
                "  confidence, reinforce_count, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (user_id, character, trait_key, description,
                 confidence_init, 1, now, now),
            )
            self.conn.commit()
            self._emit("traits", "upsert", user_id, character, {
                "trait_key": trait_key, "description": description,
                "confidence": confidence_init, "reinforce_count": 1,
                "created_at": now, "updated_at": now,
            })
            return (True, confidence_init)

        new_conf = min(100, row["confidence"] + 10)
        new_rc = row["reinforce_count"] + 1
        desc = description if description else row["description"]
        self.conn.execute(
            "UPDATE traits SET confidence=?, reinforce_count=?, description=?, updated_at=? "
            "WHERE id=?",
            (new_conf, new_rc, desc, now, row["id"]),
        )
        self.conn.commit()
        self._emit("traits", "upsert", user_id, character, {
            "trait_key": trait_key, "description": desc,
            "confidence": new_conf, "reinforce_count": new_rc,
            "updated_at": now,
        })
        return (False, new_conf)

    def list_traits(self, user_id: str, character: str,
                    min_confidence: int = 0, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, trait_key, description, confidence, reinforce_count, "
            "  created_at, updated_at FROM traits "
            "WHERE user_id=? AND character=? AND confidence >= ? "
            "ORDER BY confidence DESC, id DESC LIMIT ?",
            (user_id, character, min_confidence, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_trait_full(self, user_id: str, character: str, trait_key: str,
                          description: str, confidence: int,
                          reinforce_count: int) -> bool:
        """直接覆盖 trait 全字段(给 consolidate 合并用)。返回是否更新成功。"""
        now = self.now()
        conf = min(100, max(0, confidence))
        rc = max(1, reinforce_count)
        cur = self.conn.execute(
            "UPDATE traits SET description=?, confidence=?, reinforce_count=?, updated_at=? "
            "WHERE user_id=? AND character=? AND trait_key=?",
            (description, conf, rc, now, user_id, character, trait_key),
        )
        self.conn.commit()
        if cur.rowcount > 0:
            self._emit("traits", "upsert", user_id, character, {
                "trait_key": trait_key, "description": description,
                "confidence": conf, "reinforce_count": rc, "updated_at": now,
            })
        return cur.rowcount > 0

    def delete_trait(self, user_id: str, character: str, trait_key: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM traits WHERE user_id=? AND character=? AND trait_key=?",
            (user_id, character, trait_key),
        )
        self.conn.commit()
        if cur.rowcount > 0:
            self._emit("traits", "delete", user_id, character, {
                "trait_key": trait_key,
            })
        return cur.rowcount > 0

    # 单次空闲最多按这么多天衰减:保护高 confidence/高强化的"骨架"trait 不因
    # 一次长期离线被一把清空(100→70 用的正是 30 天窗口)。
    MAX_DECAY_DAYS = 30

    def decay_traits(self, user_id: str, character: str, days: int) -> int:
        """对所有 traits 减 confidence·min(days, MAX_DECAY_DAYS);<10 删除。返回删除数。"""
        if days <= 0:
            return 0
        days = min(days, self.MAX_DECAY_DAYS)
        self.conn.execute(
            "UPDATE traits SET confidence = MAX(confidence - ?, 0) "
            "WHERE user_id=? AND character=?",
            (days, user_id, character),
        )
        cur = self.conn.execute(
            "DELETE FROM traits WHERE user_id=? AND character=? AND confidence < 10",
            (user_id, character),
        )
        self.conn.commit()
        return cur.rowcount

    def load_trait_progress(self, user_id: str, character: str) -> tuple[int, int]:
        """返回自动抽取已处理的累计用户轮数、距上次整合的成功抽取次数。"""
        row = self.conn.execute(
            "SELECT last_extracted_turn, extractions_since_consolidate "
            "FROM trait_progress WHERE user_id=? AND character=?",
            (user_id, character),
        ).fetchone()
        return (row["last_extracted_turn"], row["extractions_since_consolidate"]) if row else (0, 0)

    def save_trait_progress(self, user_id: str, character: str,
                            last_extracted_turn: int,
                            extractions_since_consolidate: int) -> None:
        self.conn.execute(
            "INSERT INTO trait_progress(user_id, character, last_extracted_turn, "
            "extractions_since_consolidate) VALUES (?,?,?,?) "
            "ON CONFLICT(user_id, character) DO UPDATE SET "
            "last_extracted_turn=excluded.last_extracted_turn, "
            "extractions_since_consolidate=excluded.extractions_since_consolidate",
            (user_id, character, last_extracted_turn, extractions_since_consolidate),
        )
        self.conn.commit()
        self._emit("trait_progress", "upsert", user_id, character, {
            "last_extracted_turn": last_extracted_turn,
            "extractions_since_consolidate": extractions_since_consolidate,
        })

    def count_user_turns(self, user_id: str, character: str) -> int:
        """终身 user 轮数 — 读独立计数器(只增不减),而非 COUNT(turns)。
        这样定期清除久远 turns 不会让里程碑判定/'已聊 N 轮'回退。"""
        row = self.conn.execute(
            "SELECT lifetime_user_turns AS c FROM turn_counters WHERE user_id=? AND character=?",
            (user_id, character),
        ).fetchone()
        if row is not None:
            return row["c"]
        # 老数据 + 尚未回填:回退 COUNT 并懒回填(须在任何 prune 之前发生)
        c = self.conn.execute(
            "SELECT COUNT(*) AS c FROM turns WHERE user_id=? AND character=? AND role='user'",
            (user_id, character),
        ).fetchone()["c"]
        self.conn.execute(
            "INSERT OR IGNORE INTO turn_counters(user_id, character, lifetime_user_turns) VALUES (?,?,?)",
            (user_id, character, c),
        )
        self.conn.commit()
        return c

    # ---- 关系数据批量删除(为 /reset 服务) ----
    def relationship_stats(self, user_id: str, character: str) -> dict:
        """返回当前 (user × character) 各种数据的条数,用于 /reset 预览。"""
        def cnt(table, extra=""):
            row = self.conn.execute(
                f"SELECT COUNT(*) AS c FROM {table} "
                f"WHERE user_id=? AND character=? {extra}",
                (user_id, character),
            ).fetchone()
            return row["c"] if row else 0
        has_state = self.conn.execute(
            "SELECT 1 FROM states WHERE user_id=? AND character=?",
            (user_id, character),
        ).fetchone() is not None
        return {
            "turns": cnt("turns"),
            "facts": cnt("facts"),
            "moods": cnt("moods"),
            "task_progress": cnt("task_progress"),
            "traits": cnt("traits"),
            "reflections": cnt("relationship_reflections"),
            "has_state": has_state,
        }

    def wipe_relationship(self, user_id: str, character: str) -> dict:
        """删除当前 (user × character) 的关系数据,含历史反思。保留用户档案与安全事件。
        返回 {table: deleted_count}。

        emit 一个特殊事件 "_wipe":同步端据此把云端该 (user × character) 关系数据清空。
        """
        deleted = {}
        for table in ("turns", "facts", "moods", "task_progress", "traits", "states",
                      "turn_counters", "relationship_reflections", "trait_progress"):
            cur = self.conn.execute(
                f"DELETE FROM {table} WHERE user_id=? AND character=?",
                (user_id, character),
            )
            deleted[table] = cur.rowcount
        self.conn.commit()
        # 发一条整体 wipe 事件,让 sync backend 整体清空云端
        self._emit("_wipe", "delete", user_id, character, {
            "deleted_counts": deleted,
        })
        return deleted

    # ---- users ----
    _USER_COLS = ("id, name, gender, age, preferences, notes, preferred_address, "
                  "created_at, updated_at")

    @staticmethod
    def _row_to_user_dict(row) -> dict:
        d = dict(row)
        try:
            d["preferences"] = json.loads(d["preferences"]) if d["preferences"] else []
        except json.JSONDecodeError:
            d["preferences"] = []
        d["preferred_address"] = d.get("preferred_address") or ""
        return d

    def load_user(self, user_id: str) -> Optional[dict]:
        row = self.conn.execute(
            f"SELECT {self._USER_COLS} FROM users WHERE id=?", (user_id,)
        ).fetchone()
        return self._row_to_user_dict(row) if row else None

    def upsert_user(self, user_id: str, name: str, gender: str, age: int,
                    preferences: list, notes: str = "",
                    preferred_address: str = "") -> None:
        now = self.now()
        self.conn.execute(
            "INSERT INTO users(id, name, gender, age, preferences, notes, preferred_address, "
            "                  created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  name=excluded.name, gender=excluded.gender, age=excluded.age, "
            "  preferences=excluded.preferences, notes=excluded.notes, "
            "  preferred_address=excluded.preferred_address, updated_at=excluded.updated_at",
            (user_id, name, gender, age,
             json.dumps(preferences, ensure_ascii=False), notes,
             preferred_address, now, now),
        )
        self.conn.commit()
        # users 表是用户级别(无 character),character 字段留空
        self._emit("users", "upsert", user_id, "", {
            "name": name, "gender": gender, "age": age,
            "preferences": preferences, "notes": notes,
            "preferred_address": preferred_address, "updated_at": now,
        })

    def list_users(self) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {self._USER_COLS} FROM users ORDER BY created_at"
        ).fetchall()
        return [self._row_to_user_dict(r) for r in rows]


# ============================================================
# LLM 客户端(DeepSeek 兼容 OpenAI SDK)
# ============================================================

def thinking_extra_body(mode: str) -> Optional[dict]:
    """DEEPSEEK_THINKING → 请求里的 extra_body。omit / 空 → None(不带参数)。"""
    mode = (mode or "").strip().lower()
    if mode in ("", "omit"):
        return None
    if mode not in ("disabled", "enabled"):
        mode = "disabled"
    return {"thinking": {"type": mode}}


def beta_base_url(base_url: str, override: str = "") -> str:
    """严格模式工具调用用的 Beta 地址:显式配置优先,否则在 base_url 后加 /beta。"""
    if override:
        return override
    base = (base_url or "https://api.deepseek.com").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base if base.endswith("/beta") else base + "/beta"


class LLM:
    def __init__(self, config: Config):
        if not config.api_key:
            print("缺少 DEEPSEEK_API_KEY 环境变量。", file=sys.stderr)
            sys.exit(1)
        self.client = OpenAI(api_key=config.api_key, base_url=config.base_url)
        self.model = config.model
        self.temperature = config.temperature
        self.extra_body = thinking_extra_body(getattr(config, "thinking", "disabled"))
        self._beta_base_url = beta_base_url(config.base_url, getattr(config, "beta_base_url", ""))
        self._beta_client = None

    def _pick_client(self):
        """本次调用用哪个 client。服务端会替换这个方法(前台请求用带超时的副本)。"""
        return self.client

    def _create(self, client, messages: list[dict], temperature: Optional[float], **kw):
        args = dict(
            model=self.model,
            messages=messages,
            temperature=self.temperature if temperature is None else temperature,
            **kw,
        )
        if self.extra_body:
            args["extra_body"] = self.extra_body
        return client.chat.completions.create(**args)

    def chat(self, messages: list[dict], temperature: Optional[float] = None) -> str:
        resp = self._create(self._pick_client(), messages, temperature)
        return resp.choices[0].message.content.strip()

    def chat_stream(self, messages: list[dict], temperature: Optional[float] = None):
        """流式生成:逐 token yield delta 文本(供首句尽早 TTS)。异常由调用方兜底。
        client 在调用线程里选定(不是第一次迭代时),请求在第一次迭代时才发出。"""
        client = self._pick_client()

        def _iter():
            stream = self._create(client, messages, temperature, stream=True)
            for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta.content
                if delta:
                    yield delta
        return _iter()

    def chat_tool(self, messages: list[dict], tool: dict,
                  temperature: Optional[float] = None) -> dict:
        """严格模式工具调用(Beta):强制模型调用 tool,返回解析后的参数 dict。
        用于夜间批量生成(明日包),走 SDK 默认超时与重试,不走前台超时。
        tool 形如 {"type":"function","function":{"name":..., "strict": True, "parameters": {...}}}。
        失败(网络、没有调用工具、参数不是 JSON)抛异常,由调用方重试或兜底。"""
        if self._beta_client is None:
            self._beta_client = self.client.with_options(base_url=self._beta_base_url)
        name = tool["function"]["name"]
        resp = self._create(
            self._beta_client, messages, temperature,
            tools=[tool],
            tool_choice={"type": "function", "function": {"name": name}},
        )
        calls = resp.choices[0].message.tool_calls or []
        for call in calls:
            if call.function.name == name:
                return json.loads(call.function.arguments)
        raise ValueError(f"模型没有调用工具 {name}")

    def generate_mood(self, character_name: str, style_hint: str,
                      recent_moods: list[str]) -> Optional[str]:
        """让 LLM 在历史心情基础上扰动出新心情(供 C2 类 self-mood 用)。

        失败/超长/为空 → 返回 None,由调用方 fallback 到种子池。
        """
        recent = "\n".join(f"- {m}" for m in recent_moods[:5]) if recent_moods else "(暂无历史心情)"
        prompt = (
            f"你是「{character_name}」,一只 Animon AI 玩偶。\n\n"
            f"【你的人格风格】\n{style_hint}\n\n"
            f"【最近你的心情记录(只作参考,不要复读)】\n{recent}\n\n"
            f"请生成一个**新的、当下的**心情描述,贴近你的人格,**15 字以内**,"
            f"**只输出心情描述本身**,不要任何解释、引号或前缀。"
        )
        try:
            raw = self.chat([{"role": "user", "content": prompt}], temperature=0.9)
            out = raw.strip().strip('「」"\'  ').split("\n")[0].strip()
            if not out or len(out) > 30:
                return None
            return out
        except Exception:
            return None
