"""sync_layer.py — 跨设备同步接口(账号绑用户路径2 的基础设施)

Demo 阶段:
  - 定义 SyncBackend Protocol(record / hydrate / flush 三个方法)
  - NoOpSyncBackend:默认,不同步(纯本地)
  - JSONLSyncBackend:本地 jsonl 文件,模拟云端 outbox,用于开发测试

商用阶段:实现 SyncBackend 的具体后端即可,主代码无需改:
  - HTTPSyncBackend:POST 到自家 API(REST + WebSocket)
  - S3SyncBackend:S3 增量上传 + 拉取
  - FirestoreSyncBackend:实时数据库
  - 任意自定义后端(只要实现 3 个方法)

事件模型(ChangeEvent):
  table:  turns | facts | moods | states | users | traits | task_progress | trait_progress
          | _wipe(整体清空哨兵,来自 /reset)
  op:     'append' | 'upsert' | 'delete' | 'prune'
  user_id, character, row(具体行)
  ts:     变更时间戳

写入语义:
  - Store 每次 commit 后,emit 一个 ChangeEvent 给 SyncBackend
  - NoOp 静默丢弃;JSONL 写本地;商用版 push 到云端 outbox 队列
  - 即使 SyncBackend 出错,主对话回路不受影响(catch + log)

删除/保留类事件(隐私最小化 —— 商用后端【必须】落实,否则云端留全量、违反保留策略):
  - op='prune' (table='turns'):本地按保留窗口清除了久远原始 turns。
      row = {deleted, keep_rows, older_than_days, min_kept_id}
      云端等价复制:DELETE FROM turns WHERE user_id=? AND character=? AND id < min_kept_id
      (append 事件带本地 id,云端 id 与本地对齐;id 与 created_at 同单调,故边界删除精确)
  - table='_wipe' (op='delete'):用户 /reset,清空该 (user×character) 的全部关系数据。
      云端据 row['deleted_counts'] 的表清单整体删除。
  这两类事件若被云端忽略,本地已删而云端仍留 = 隐私目标只做一半;实现时不可 drop。

读取语义(新设备恢复关系):
  - SyncBackend.hydrate(user_id, character) → dict[table -> list[rows]]
  - 主程序据此把数据写回本地 SQLite
  - Demo JSONLBackend 不实现拉取,商用版从云端拉
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional, Protocol


@dataclass
class ChangeEvent:
    """一次本地状态变更。"""
    ts: str
    table: str
    op: str
    user_id: str
    character: str          # users 表条目时,character 留空字符串
    row: dict


class SyncBackend(Protocol):
    """同步后端协议 — 商用换实现只需实现这 3 个方法。"""
    def record(self, event: ChangeEvent) -> None:
        """把一次本地变更登记到 outbox(可异步上传)。"""
        ...

    def hydrate(self, user_id: str, character: str) -> Optional[dict]:
        """新设备启动时,从云端拉取该 (user × character) 的全量数据。

        返回:
            {"turns": [...], "facts": [...], "moods": [...], ...} 或
            None(表示云端无该用户记录,从空开始)
        """
        ...

    def flush(self) -> None:
        """强制把 buffered 的事件推到远端(进程退出时调用)。"""
        ...


# ============================================================
# NoOp — 默认,纯本地,不做任何同步
# ============================================================

class NoOpSyncBackend:
    def record(self, event: ChangeEvent) -> None:
        pass

    def hydrate(self, user_id: str, character: str) -> Optional[dict]:
        return None

    def flush(self) -> None:
        pass


# ============================================================
# JSONL — 本地文件,模拟云端 outbox(demo 阶段)
# ============================================================

class JSONLSyncBackend:
    """每次变更 append 一行 JSON 到本地 outbox 文件。

    商用化路径:把 _write() 换成 HTTP POST / S3 put / Firestore add 即可。
    """

    def __init__(self, outbox_path: Path):
        self.outbox_path = Path(outbox_path)
        self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
        # 用 append 模式,不会清空已有记录
        self._fh = self.outbox_path.open("a", encoding="utf-8", buffering=1)
        self.event_count = 0

    def record(self, event: ChangeEvent) -> None:
        try:
            self._fh.write(json.dumps(asdict(event), ensure_ascii=False))
            self._fh.write("\n")
            self.event_count += 1
        except Exception as e:
            print(f"[sync/JSONL] write failed: {e}", file=sys.stderr)

    def hydrate(self, user_id: str, character: str) -> Optional[dict]:
        """Demo 版不支持从 jsonl 重建(因为 jsonl 是 append-only,没有"当前状态"快照)。

        商用版应该是:从云端按 user_id × character 拉取**当前状态**,
        而不是从历史事件流回放。
        """
        return None

    def flush(self) -> None:
        try:
            self._fh.flush()
        except Exception:
            pass

    def close(self) -> None:
        self.flush()
        try:
            self._fh.close()
        except Exception:
            pass


# ============================================================
# HTTP — 商用版骨架(供以后实现)
# ============================================================

class HTTPSyncBackendStub:
    """商用 HTTP 实现示例骨架 — Demo 阶段不可用。

    真实实现要做:
      - 用户/设备认证(JWT / OAuth)
      - 异步 outbox 队列(本地缓存 + 后台上传线程)
      - 失败重试 + 指数退避
      - hydrate 时拉取快照 + 增量
      - 冲突解决策略(per-table 不同)
      - 【隐私必做】落实 op='prune' 与 table='_wipe' 删除事件:本地清除的 raw turns /
        整段关系,云端也要删(prune 用 min_kept_id 做边界删除)。忽略 = 云端违反保留策略。
      - 【隐私必做】防回灌:hydrate/增量拉取不得把已被 prune/_wipe 删除的数据再同步回本地
        (按最新 min_kept_id / wipe 水位过滤),否则清了又被拉回来(sync-clobber)。

    """

    def __init__(self, base_url: str, auth_token: str):
        self.base_url = base_url
        self.auth_token = auth_token
        raise NotImplementedError(
            "HTTPSyncBackend 尚未实现。商用阶段在此填 requests/httpx 调用即可。"
        )

    def record(self, event: ChangeEvent) -> None:
        # POST f"{self.base_url}/v1/events" with auth header
        raise NotImplementedError

    def hydrate(self, user_id: str, character: str) -> Optional[dict]:
        # GET f"{self.base_url}/v1/snapshot/{user_id}/{character}"
        raise NotImplementedError

    def flush(self) -> None:
        raise NotImplementedError


# ============================================================
# 工厂
# ============================================================

def build_sync_backend(mode: str, **kwargs) -> SyncBackend:
    """根据 mode 返回 SyncBackend 实例。

    mode:
      "noop"  → NoOpSyncBackend(默认)
      "jsonl" → JSONLSyncBackend(需 outbox_path kwarg)
      "http"  → HTTPSyncBackendStub(需 base_url + auth_token,商用未实现)
    """
    if mode == "noop":
        return NoOpSyncBackend()
    if mode == "jsonl":
        return JSONLSyncBackend(kwargs["outbox_path"])
    if mode == "http":
        return HTTPSyncBackendStub(kwargs["base_url"], kwargs["auth_token"])
    raise ValueError(f"未知 sync mode: {mode}")
