"""Animon — CLI 主入口 / 编排层

按 8 层架构图组装所有 layer,跑主对话回路:

  用户输入 → ① InputLayer → ⑥ DecisionLayer
            (借助 ② Character / ③ State / ④ Memory / ⑤ Task)
         → ⑦ ExpressionLayer(LLM 生成)
         → ⑧ OutputLayer(打印 / 未来 TTS)
         → ④ MemoryLayer 后台抽取关键事实

设计目标:
- 本文件只做编排 + CLI 命令处理,不写业务逻辑
- 任何一层的实现替换(如换语音 IO、换 LLM、换记忆向量化)都不必改这里
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import datetime
from typing import Optional

from core import Config, LLM, Store, IntentResult, Decision
from safety_policy import (
    CATEGORY, LEVEL_S2, age_band, age_rule_block, fallback_reply,
    notify_for, turn_rule_block, validate_reply,
)
from input_layer import CLIInput, InputLayer, InputSource
from character_layer import CharacterLayer
from state_layer import StateLayer, update_state
from memory_layer import MemoryLayer
from task_layer import TaskLayer
from decision_layer import DecisionLayer
from expression_layer import ExpressionLayer
from output_layer import CLIOutput, OutputLayer, StreamActionStripper
from user_layer import UserLayer, UserProfile, resolve_address
from trait_layer import TraitLayer
from relationship_layer import RelationshipLayer


# 状态字段中文标签,用于 delta 显示
_STATE_LABEL_ZH = {
    "intimacy": "亲密度",
    "mood": "情绪",
    "energy": "活力",
    "courage": "勇气",
    "empathy": "共感",
    "curiosity": "好奇心",
}


# ============================================================
# 应用编排
# ============================================================

class Animon:
    def __init__(self, character_id: str, user_id: str,
                 inp_src: InputSource, config: Config,
                 show_state_delta: bool = True,
                 output_sink=None,
                 sync_backend=None):
        self.user_id = user_id
        self.character_id = character_id
        self.cfg = config
        self.show_state_delta = show_state_delta
        self._custom_output_sink = output_sink
        self._sync_backend = sync_backend

        # 基础设施
        self.store = Store(config.db_path, sync_backend=sync_backend)
        self.llm = LLM(config)

        # 8 层 + 用户档案层(横切)
        self.input_layer = InputLayer()
        self.character_layer = CharacterLayer()
        self.state_layer = StateLayer(self.store)
        self.memory_layer = MemoryLayer(self.store, self.llm)
        self.task_layer = TaskLayer(self.store)
        self.user_layer = UserLayer(self.store)
        self.trait_layer = TraitLayer(self.store, self.llm)
        self.relationship_layer = RelationshipLayer(self.store, self.llm)
        self.decision_layer = DecisionLayer(
            self.memory_layer, self.state_layer, self.task_layer,
            facts_top_n=config.memory_facts_top_n,
        )
        self.expression_layer = ExpressionLayer(self.llm)
        sink = self._custom_output_sink if self._custom_output_sink is not None \
               else CLIOutput(self.character_layer)
        self.output_layer = OutputLayer(sink)

        # 验证角色合法性
        self.character_layer.load(character_id)

        # 加载用户档案(未注册时仅警告,不阻塞)
        self.profile: UserProfile | None = self.user_layer.get(user_id)
        # 解析本次 session 的称呼方式(配置过 → 用配置;未配置 → 随机抽默认)
        self.effective_address: str = ""
        if self.profile is None:
            available = [u.id for u in self.user_layer.list_all()]
            print(f"[警告] 用户 '{user_id}' 未注册,本次会话不会注入用户档案。")
            if available:
                print(f"       已注册用户: {', '.join(available)}")
            else:
                print(f"       先运行: python seed_users.py")
            print()
        else:
            self.effective_address = resolve_address(self.profile.preferred_address)

        self._apply_idle_decay()

        self.inp_src = inp_src
        self.last_intent: Optional[IntentResult] = None
        self.last_decision: Optional[Decision] = None
        self.last_state_deltas: dict = {}
        # 本轮安全事件(无则 None);服务端据此在响应里带出 safety 字段
        self.last_safety_event: Optional[dict] = None
        self._last_reply_source = "llm"     # 安全轮:llm | template

        # session 内累计轮数(用于"只在首轮注入 pending"等行为)
        self._turns_this_session = 0

        # trait 自动抽取计数器:每 N 个用户 turn 触发一次
        self.TRAIT_EXTRACT_EVERY_N = 10
        self._user_turns_since_extract = 0

        # trait 整合(合并语义重叠):每 N 次抽取后触发一次 = 每 N×10 用户 turn
        self.TRAIT_CONSOLIDATE_EVERY_N_EXTRACTIONS = 10
        self._extractions_since_consolidate = 0

    def _apply_idle_decay(self) -> None:
        """在启动或恢复对话时同步结算 state 与 traits 的闲置衰减。"""
        days_idle, decay_deltas = self.state_layer.apply_decay_if_needed(
            self.user_id, self.character_id,
        )
        if decay_deltas:
            parts = [f"{_STATE_LABEL_ZH.get(k, k)}{'+' if v > 0 else ''}{v}"
                     for k, v in decay_deltas.items()]
            print(f"[距上次互动 {days_idle} 天 · 状态衰减: {' '.join(parts)}]")
        if days_idle > 0:
            removed = self.trait_layer.decay(self.user_id, self.character_id, days_idle)
            if removed > 0:
                print(f"[trait 衰减后清理 {removed} 条 confidence < 10 的倾向]")
        if days_idle > 0:
            print()

    # ---- 单轮主回路 ----
    def run_turn(self, raw_text: str, persist: bool = True, on_defer=None) -> str:
        """主对话回路。

        persist=False 时,跳过所有"写"操作:
          - 不保存 turns 到 DB
          - 不更新 state(下次 read 时仍是当前值)
          - 不抽 facts / 不触发 trait 抽取计数
          - 不登记任务进度

        这是 probe sandbox 的关键 — 让我们可以"读取角色行为"而不"改变它"。
        注:decision_layer 内 current_mood() 仍会落一条 mood 记录(可接受的副作用)。
        """
        if persist:
            self._apply_idle_decay()
        intent, character, decision, system_blocks, history, pre_user_block = \
            self._prepare_turn(raw_text)

        # ⑦ 表达层(非流式:一次性返回整段,含【动作】原文)
        if intent.intent == "safety":
            if persist:
                self._open_safety_event(intent)
            reply = self._safety_reply(character, system_blocks, history, intent.text,
                                       pre_user_block)
        else:
            reply = self.expression_layer.respond(
                character, system_blocks, history, intent.text,
                pre_user_block=pre_user_block,
            )

        # === 以下为写操作,persist=False 时全部跳过 ===
        if not persist:
            return reply
        self._finalize_turn(intent, decision, reply, on_defer)
        return reply

    def _prepare_turn(self, raw_text: str):
        """① 输入 → ② 角色 → ⑥ 决策 → 组装 system_blocks / history / pre_user_block。
        无写操作;run_turn 与 run_turn_stream 共用。
        注:decision_layer 内 current_mood() 仍会落一条 mood 记录(可接受的副作用)。"""
        # ① 输入层
        intent = self.input_layer.process(raw_text)
        self.last_intent = intent
        self.last_safety_event = None

        # ② 角色层
        character = self.character_layer.load(self.character_id)

        # ⑥ 决策层(内部读取 ③④⑤)
        decision, system_blocks = self.decision_layer.decide(
            intent, self.user_id, self.character_id,
        )
        self.last_decision = decision

        # 注入用户档案(若已注册)— 放在所有上下文块最前面
        if self.profile is not None:
            system_blocks.insert(
                0, self.user_layer.as_prompt_block(self.profile, self.effective_address)
            )

        # 注入长期性格漂移 trait block(在 profile 之后,decision 块之前)
        trait_block = self.trait_layer.as_prompt_block(self.user_id, self.character_id)
        if trait_block:
            insert_at = 1 if self.profile is not None else 0
            system_blocks.insert(insert_at, trait_block)

        # P0-2:按用户年龄注入安全规则(最高优先级,插到最前;未知年龄按儿童)
        age_safety = self._build_age_safety_rule()
        if age_safety:
            system_blocks.insert(0, age_safety)

        # P0-1:事实引用规则(防 LLM 编造具体名词)— 放 system_blocks 末尾
        system_blocks.append(self._build_facts_reference_rule())

        # P1-5:未完成任务轻提醒 — 只在 session 首轮注入,避免重复催
        if self._turns_this_session == 0:
            pending_block = self.task_layer.pending_prompt_block(
                self.user_id, self.character_id,
            )
            if pending_block:
                system_blocks.append(pending_block)

        # 取最近对话窗口(注意:还没存当前轮)
        history = self.memory_layer.recent_turns(
            self.user_id, self.character_id, self.cfg.recent_turns_k,
        )

        # P0-3:本轮硬规则 — 紧贴 user 之前,LLM attention 最强位置
        pre_user_block = self._build_pre_user_hard_rules()
        # 安全轮:安全场景规则放在硬规则最前(优先于角色公式与风格锚点)
        if intent.intent == "safety":
            level = intent.cues.get("safety_level") or LEVEL_S2
            pre_user_block = (turn_rule_block(level, self._age_band())
                              + "\n\n" + pre_user_block)
        return intent, character, decision, system_blocks, history, pre_user_block

    def _safety_reply(self, character, system_blocks: list[str], history,
                      user_text: str, pre_user_block: str) -> str:
        """安全轮:非流式生成 → 校验 → 不合格(或 LLM 出错)改用预审模板。
        流式接口也走这里,把校验后的整句作为一个片段发出。"""
        band = self._age_band()
        try:
            reply = self.expression_layer.respond(
                character, system_blocks, history, user_text,
                pre_user_block=pre_user_block,
            )
        except Exception:
            reply = ""
        if validate_reply(reply, band):
            self._last_reply_source = "llm"
            return reply
        self._last_reply_source = "template"
        return fallback_reply(self.character_id, band)

    def _open_safety_event(self, intent: IntentResult, on_safety=None,  # noqa: ANN001
                           reply_source: str = "pending") -> None:
        """安全分级一出来就记录安全事件(不含用户原话),不等回复生成,也不依赖这一轮能否跑完。
        原因:安全回复要先生成再校验,约 1-2 秒;孩子在这期间再开口,服务端会取消这一轮,
        等到落库阶段才记录的话,这条事件就丢了。turn_id 与 reply_source 在落库阶段补全;
        被取消的轮保持 turn_id 为空、reply_source 为 pending。写库失败不影响本轮。"""
        level = intent.cues.get("safety_level") or LEVEL_S2
        now = self.store.now()
        try:
            last_immediate = self.store.last_immediate_safety_event_at(self.user_id)
        except Exception:
            last_immediate = None     # 查不到就按首次处理:宁可多通知一次
        event = {
            "event_id": uuid.uuid4().hex,
            "user_id": self.user_id,
            "character": self.character_id,
            "level": level,
            "category": CATEGORY[level],
            "rule_id": intent.cues.get("safety_rule", ""),
            "notify": notify_for(level, last_immediate, datetime.fromisoformat(now)),
            "turn_id": None,
            "reply_source": reply_source,
            "created_at": now,
        }
        try:
            self.store.save_safety_event(event)
        except Exception as e:
            print(f"[safety-event] The brain cannot save event {event['event_id']} "
                  f"to the database: {e}", file=sys.stderr)
        self.last_safety_event = event
        if on_safety is not None:
            try:
                on_safety(event)
            except Exception as e:  # noqa: BLE001
                print(f"[safety-event] The on_safety callback failed for event "
                      f"{event['event_id']}: {e}", file=sys.stderr)

    def _complete_safety_event(self, intent: IntentResult, user_turn_id: int) -> None:
        """落库阶段补全安全事件;如果还没有先行记录(例如 persist 之前的旧调用路径),这里补记。"""
        if self.last_safety_event is None:
            self._open_safety_event(intent)
        event = self.last_safety_event
        event["turn_id"] = user_turn_id
        event["reply_source"] = self._last_reply_source
        try:
            self.store.complete_safety_event(event["event_id"], user_turn_id, self._last_reply_source)
        except Exception as e:
            print(f"[safety-event] The brain cannot update event {event['event_id']} "
                  f"in the database: {e}", file=sys.stderr)

    def record_safety_for_abandoned_input(self, raw_text: str, on_safety=None):  # noqa: ANN001
        """这一轮在开始生成之前就被放弃(客户端已断开)时调用:只做安全分级,命中就记录事件。
        不保存 turn,不改状态。返回事件 dict 或 None。调用方须持有每用户锁。"""
        intent = self.input_layer.process(raw_text)
        self.last_safety_event = None
        if intent.intent != "safety":
            return None
        self._open_safety_event(intent, on_safety, reply_source="none")
        return self.last_safety_event

    def _age_band(self) -> str:
        """年龄档:未注册或未填年龄 → 儿童(产品面向 3-6 岁,按最严处理)。"""
        age = self.profile.age if self.profile is not None and self.profile.age > 0 else None
        return age_band(age)

    def _finalize_turn(self, intent, decision, reply: str, on_defer=None) -> None:
        """回复生成之后的写操作:同步持久化(便宜,下一轮立刻需要)+ 后台重活
        (记忆/性格/里程碑抽取,都要调 LLM,不影响本轮回复)。run_turn / run_turn_stream 共用。"""
        # —— 同步 ——
        user_turn_id = self.store.save_turn(self.user_id, self.character_id, "user", intent.text)
        self.store.save_turn(self.user_id, self.character_id, "assistant", reply)

        # 安全轮:记录安全事件(同步,响应里要带出去)
        if intent.intent == "safety":
            self._complete_safety_event(intent, user_turn_id)

        # ③ 状态层 — 按规则更新
        before, after, applied_deltas = update_state(
            self.state_layer, self.user_id, self.character_id, intent, decision,
        )
        self.last_state_deltas = applied_deltas

        # G:任务被建议时,登记"已开始"(取第一条建议)
        if decision.suggested_tasks:
            self.task_layer.start(
                self.user_id, self.character_id, decision.suggested_tasks[0],
            )

        # session 内轮数 +1
        self._turns_this_session += 1

        # 性格漂移计数:触发判断同步算,真正抽取放后台
        self._user_turns_since_extract += 1
        do_trait_extract = self._user_turns_since_extract >= self.TRAIT_EXTRACT_EVERY_N
        if do_trait_extract:
            self._user_turns_since_extract = 0

        # —— 重活(后台):记忆抽取 / 性格抽取 / 里程碑反思 ——
        # 安全轮不抽长期事实:原始 turn 照常保存(近几轮上下文可见),
        # 但不沉淀成日后会被引用的 fact(数据最小化,也避免玩偶日后提起)
        do_memory_extract = self.cfg.extract_memory and intent.intent != "safety"

        def _deferred_writes() -> None:
            if do_memory_extract:
                try:
                    self.memory_layer.extract_and_save(
                        self.user_id, self.character_id, intent.text, reply, user_turn_id,
                    )
                except Exception:
                    pass
            if do_trait_extract:
                self._auto_extract_traits()
            try:
                milestone_cap = self.relationship_layer.check_milestone_and_capture(self)
            except Exception:
                milestone_cap = None
            if milestone_cap:
                print(f"  [关系档案] 记录了 T{milestone_cap['milestone']} 的关系反思"
                      f" — 输入 /我们 查看")
            # 隐私最小化:清除超窗的久远原始 turns。
            # 位置在抽取之后 + 整段 _deferred_writes 在 per-(user,character) 锁内(server._schedule_deferred),
            # 三条不变式(抽取先于清除 / 保留地板≥30 / 锁内)自动满足。派生表不受影响。
            if getattr(self.cfg, "prune_raw_turns", False):
                try:
                    self.store.prune_turns(
                        self.user_id, self.character_id,
                        keep_rows=self.cfg.raw_turn_retention_rows,
                        older_than_days=self.cfg.raw_turn_retention_days,
                    )
                except Exception:
                    pass

        if on_defer is not None:
            on_defer(_deferred_writes)   # 服务端:放后台,/chat 立刻返回回复
        else:
            _deferred_writes()           # CLI / 无后台:沿用同步行为

    def run_turn_stream(self, raw_text: str, on_defer=None, on_safety=None):
        """流式主回路:逐 token yield 可朗读语音片段(已剔除【动作】);生成完毕后做与
        run_turn 相同的持久化 + 后台抽取。本轮 actions / 原始回复存到
        self._last_stream_actions / self._last_stream_raw 供调用方在流结束后读取。"""
        self._apply_idle_decay()
        intent, character, decision, system_blocks, history, pre_user_block = \
            self._prepare_turn(raw_text)

        if intent.intent == "safety":
            # 先记录并通知安全事件,再生成回复(on_safety 在第一个片段之前被调用)
            self._open_safety_event(intent, on_safety)
            # 安全轮不边生成边播:先校验整句(不合格用模板),再作为一个片段发出
            deltas = [self._safety_reply(character, system_blocks, history, intent.text,
                                         pre_user_block)]
        else:
            deltas = self.expression_layer.respond_stream(
                character, system_blocks, history, intent.text,
                pre_user_block=pre_user_block,
            )

        stripper = StreamActionStripper()
        raw_parts: list[str] = []
        for delta in deltas:
            raw_parts.append(delta)
            speech = stripper.feed(delta)
            if speech:
                yield speech
        tail = stripper.flush()
        if tail:
            yield tail

        raw_reply = "".join(raw_parts)
        self._last_stream_actions = list(stripper.actions)
        self._last_stream_raw = raw_reply
        # assistant turn 落库存原始回复(含【动作】),与非流式一致
        self._finalize_turn(intent, decision, raw_reply, on_defer)

    def _handle_reset(self) -> None:
        """/reset 命令处理:强确认 + 清空当前 (user × character) 全部关系数据。"""
        stats = self.store.relationship_stats(self.user_id, self.character_id)
        user_name = self.profile.name if self.profile else self.user_id
        char_name = self.character_layer.display_name(self.character_id)

        print()
        print("=" * 60)
        print(f"⚠  即将重置 {user_name}  ↔  {char_name}  的全部关系数据")
        print("=" * 60)
        print(f"  将删除:")
        print(f"    · 对话历史(turns)        {stats['turns']:>4} 条")
        print(f"    · 关键事实(facts)        {stats['facts']:>4} 条")
        print(f"    · 历史心情(moods)        {stats['moods']:>4} 条")
        print(f"    · 任务进度(task_progress) {stats['task_progress']:>4} 条")
        print(f"    · 性格倾向(traits)        {stats['traits']:>4} 条")
        print(f"    · 关系反思(reflections)   {stats['reflections']:>4} 条")
        print(f"    · 当前状态(state)         {'存在' if stats['has_state'] else '无'}"
              f"  → 下次启动重置为 baseline")
        print(f"\n  保留:")
        print(f"    · 用户档案({user_name} 的名字 / 喜好 / 称呼)")
        print("    · 安全事件审计记录(事件字段不含原话)")
        print(f"    · 其它角色与 {user_name} 的关系")
        print(f"    · 其它用户与 {char_name} 的关系")
        print("    · 已写出的同步日志、音频、备份及服务商记录不会由此命令删除")
        print()
        print("  此操作**不可恢复**。请精确输入 'yes' 确认,其它任意输入取消。")
        try:
            confirm = input("  确认重置吗? ").strip()
        except (EOFError, KeyboardInterrupt):
            print("  [已取消]\n")
            return
        if confirm != "yes":
            print(f"  [已取消] 输入是 {confirm!r},非 'yes'。\n")
            return

        deleted = self.store.wipe_relationship(self.user_id, self.character_id)

        # 重置内存中的计数器
        self._turns_this_session = 0
        self._user_turns_since_extract = 0
        self._extractions_since_consolidate = 0
        self.last_intent = None
        self.last_decision = None
        self.last_state_deltas = {}
        self.last_safety_event = None

        # 重新抽次随机称呼(如未配置)— 类似重新认识
        if self.profile is not None:
            from user_layer import resolve_address
            self.effective_address = resolve_address(self.profile.preferred_address)

        print(f"\n  ✓ 已重置 {user_name} ↔ {char_name}")
        for table, n in deleted.items():
            if n > 0:
                print(f"    · {table:18s} 删除 {n} 条")
        print(f"  下次对话开始时,{char_name} 将从基线状态认识 {user_name}。\n")

    def _auto_extract_traits(self) -> None:
        """每 N 轮自动调一次,失败/无内容静默。"""
        try:
            result = self.trait_layer.extract_and_update(self.user_id, self.character_id)
        except Exception:
            return
        if result is None:
            return
        new_n, reinf_n = result
        if new_n or reinf_n:
            print(f"  [trait drift] 新增 {new_n} 条,强化 {reinf_n} 条 "
                  f"— 输入 /traits 查看")
        # 每 N 次抽取后,触发一次整合
        self._extractions_since_consolidate += 1
        if self._extractions_since_consolidate >= self.TRAIT_CONSOLIDATE_EVERY_N_EXTRACTIONS:
            self._extractions_since_consolidate = 0
            self._auto_consolidate_traits()

    def _auto_consolidate_traits(self) -> None:
        """每隔一段时间自动整合语义重叠的 traits。"""
        try:
            merge_n, del_n = self.trait_layer.consolidate(
                self.user_id, self.character_id,
            )
        except Exception:
            return
        if merge_n:
            print(f"  [trait consolidate] 合并 {merge_n} 组,删除 {del_n} 条冗余")

    # ==========================================================
    # P0 fixes (2026-05-19):防 LLM 编造 + 儿童安全 + 硬规则贴近用户
    # ==========================================================

    def _build_facts_reference_rule(self) -> str:
        """P0-1:防止 LLM 引用未在 facts 库的具体细节(编造)。"""
        return (
            "[事实引用规则 — 必须遵守]\n"
            "回复中引用任何**关于用户的具体名词**(具体物品名、人名、地名、数字、日期、事件细节),\n"
            "必须能在 [用户的过往关键事实] 块中找到来源。\n"
            "找不到来源时,**禁止**编造具体名词,改用**模糊语言**:\n"
            "  ✓ 「你之前提到的事」「上次我们聊过的」「你喜欢的东西」\n"
            "  ✗ 「你上周用彩铅画了六只奥特曼」(若 facts 里没明确提)\n"
            "  ✗ 「你最爱的草莓布丁」(若 facts 里没明确提)\n"
            "**情感性、风格性、印象性描述不受此限**(如「你说话的时候我在听」)。"
        )

    def _build_age_safety_rule(self) -> str:
        """P0-2:按用户年龄注入安全规则。规则文本统一在 safety_policy.py;
        未注册或未填年龄的用户按儿童处理(生产里的 user_id 通常没有大脑侧档案)。"""
        return age_rule_block(self._age_band())

    def _build_pre_user_hard_rules(self) -> str:
        """P0-3 + P0-4:每轮必须遵守的硬规则,紧贴 user 消息之前注入(最强位置)。

        包含两部分:
          1. 格式/称呼硬规则(P0-3,所有角色通用)
          2. 角色底色锚点 + 禁用词清单(P0-4,角色特定 — 防 trait drift 拉走人设)
        """
        format_rules = [
            f"称呼用户:**{self.effective_address}**"
            "(本会话最近 5 轮若没出现过此称呼,本轮必须自然带入一次;否则按情境)",
            "动作描写必须用 **【】**;严禁使用 ()、(  )、* *、< > 等其它符号",
            "中段句:1-3 句,总长 20-60 字,每句不超过 30 字",
            "**不要**编造具体名词(见上方事实引用规则),**不要**元对话",
        ]

        sections = [
            "[本轮硬规则 — 格式 / 称呼,必须遵守]",
            *(f"- {r}" for r in format_rules),
        ]

        # P0-4:角色底色锚点 — 防 trait drift 把角色拉到人设外
        character = self.character_layer.load(self.character_id)
        if character.style_anchors:
            sections.append("")
            sections.append("[角色底色锚点 — 任何 trait drift 都不能突破]")
            for a in character.style_anchors:
                sections.append(f"- {a}")
        if character.forbidden_words:
            sections.append(
                f"- **禁用词(无论用户怎么用,你都不说,即使用户先用了你也不复读)**: "
                + " / ".join(f"「{w}」" for w in character.forbidden_words)
            )
            # 显式反例 — 教 LLM 怎么"不复读但仍接住用户"
            if character.id == "mianmian":
                sections.append(
                    "- **不复读用户禁用词的示范**(用绵绵的语言重新描述同一情境):\n"
                    "    用户「我盯屎山到崩溃」→ 错:「陪你盯屎山」 / 对:「陪你对着那一团乱乱的东西,一行一行清」\n"
                    "    用户「代码跑不动」→ 错:「代码跑不动慢慢查」 / 对:「卡住的地方先别急,一点点理」\n"
                    "    用户「兄弟」→ 错:「兄弟,你...」 / 对:用她真实称呼或「主人」"
                )
            elif character.id == "pengpeng":
                sections.append(
                    "- **不复读用户禁用词的示范**(用砰砰的语言重新描述同一情境):\n"
                    "    用户「我又开始矫情了」→ 错:「别矫情了」 / 对:「想多了就别在这儿绕,起来动动」\n"
                    "    用户「算了吧」→ 错:「算了就算了」 / 对:「这事儿先放放,咱换个角度搞」"
                )

        return "\n".join(sections)

    # ---- 交互循环 ----
    def loop(self) -> None:
        name = self.character_layer.display_name(self.character_id)
        user_str = self.profile.name if self.profile else f"{self.user_id} (未注册)"
        print(f"\n=== Animon · {name} 已上线  |  用户:{user_str} ===")
        # 启动时显示未完成任务(供用户参考)
        pending = self.task_layer.get_pending(self.user_id, self.character_id)
        if pending:
            names = [p["task_name"] for p in pending[:3]]
            extra = f" 等 {len(pending)} 个" if len(pending) > 3 else ""
            print(f"[未完成任务] {' / '.join(names)}{extra} — 用 /done 完成 或 /abandon 全部放弃\n")
        print("命令: /quit · /switch · /facts · /turns · /state · /profile · /users · "
              "/tasks · /done · /abandon · /debug · /auto 连续听说\n"
              "      /traits · /observe 抽取 · /consolidate 合并冗余 · /reset 清空关系\n"
              "      /我们 关系档案(养成可见化)\n")

        while not self.inp_src.closed():
            # auto 模式:每轮回合前查一下键盘 buffer,有键按下就退出 auto
            if getattr(self.inp_src, "auto_mode", False):
                if self._drain_break_key():
                    self.inp_src.auto_mode = False
                    print("\n[已退出 auto 模式,回到手动]\n")
                    continue

            line = self.inp_src.read("你: ").strip()
            if not line:
                if self.inp_src.closed():
                    break
                continue
            if line.startswith("/"):
                if not self._handle_cmd(line):
                    break
                continue
            try:
                reply = self.run_turn(line)
            except KeyboardInterrupt:
                break
            except Exception as e:
                print(f"[出错] {e}", file=sys.stderr)
                continue
            self.output_layer.emit(reply, self.character_id)
            if self.show_state_delta and self.last_state_deltas:
                parts = [f"{_STATE_LABEL_ZH.get(k, k)}{'+' if v > 0 else ''}{v}"
                         for k, v in self.last_state_deltas.items()]
                print(f"  Δ {' '.join(parts)}\n")

    # ---- 键盘检测(用于 auto 模式中断)----
    @staticmethod
    def _drain_break_key() -> bool:
        """非阻塞地查并清空键盘 buffer。任意按键 → 返回 True。
        仅 Windows;其它平台返回 False(auto 模式无中断方式)。
        """
        try:
            import msvcrt
        except ImportError:
            return False
        pressed = False
        while msvcrt.kbhit():
            msvcrt.getch()
            pressed = True
        return pressed

    # ---- CLI 命令 ----
    def _handle_cmd(self, line: str) -> bool:
        # 防御性:line 可能含多空格、tab、全角空格、混合大小写
        parts = line.strip().split()
        if not parts:
            return True
        cmd = parts[0].lower()                 # 大小写不敏感
        args = parts[1:]

        if cmd in ("/quit", "/exit", "/q"):
            print("再见。")
            return False

        if cmd == "/auto":
            if not hasattr(self.inp_src, "auto_mode"):
                print("[/auto 只在语音模式下可用 "
                      "(--voice / --voice-stream / --voice-stream-edge)]\n")
                return True
            self.inp_src.auto_mode = not getattr(self.inp_src, "auto_mode", False)
            if self.inp_src.auto_mode:
                print("[✓ auto 模式开启 · 持续聆听 · 按任意键退出]\n")
            else:
                print("[auto 模式关闭]\n")
            return True

        if cmd == "/switch" and args:
            new_id = args[0].lower()
            if new_id not in self.character_layer.available():
                print(f"[未知角色] {new_id}\n")
                return True
            self.character_id = new_id
            print(f"[已切换到 {self.character_layer.display_name(new_id)}]\n")
            return True

        if cmd == "/facts":
            facts = self.memory_layer.all_recent_facts(self.user_id, self.character_id, 20)
            if not facts:
                print("[暂无记忆]\n")
            else:
                print("[最近记忆]")
                for f in facts:
                    print(f"  ({f.importance}) {f.fact}    [{f.created_at}]")
                print()
            return True

        if cmd == "/turns":
            ts = self.memory_layer.recent_turns(self.user_id, self.character_id, 10)
            print("[最近对话]")
            for t in ts:
                role = "你" if t.role == "user" else self.character_layer.display_name(self.character_id)
                print(f"  {role}: {t.content}")
            print()
            return True

        if cmd == "/profile":
            if self.profile is None:
                print(f"[当前用户 {self.user_id} 未注册]\n")
            else:
                p = self.profile
                prefs = "、".join(p.preferences) if p.preferences else "—"
                addr_src = "(用户配置)" if p.preferred_address else "(本次会话随机)"
                print("[当前用户]")
                print(f"  id={p.id} | {p.name} | {p.gender} | age={p.age}")
                print(f"  喜好: {prefs}")
                print(f"  本次称呼: {self.effective_address} {addr_src}")
                if p.notes:
                    print(f"  备注: {p.notes}")
                print()
            return True

        if cmd == "/users":
            users = self.user_layer.list_all()
            if not users:
                print("[尚无注册用户。运行: python seed_users.py]\n")
            else:
                print(f"[已注册用户:{len(users)}]")
                for u in users:
                    prefs = "、".join(u.preferences) if u.preferences else "—"
                    flag = " ← 当前" if u.id == self.user_id else ""
                    print(f"  {u.id:10s}  {u.name:8s}  {u.gender:6s}  age={u.age:3d}  喜好: {prefs}{flag}")
                print()
            return True

        if cmd == "/state":
            snap = self.state_layer.read(self.user_id, self.character_id)
            print("[当前状态]")
            print(f"  亲密度={snap.intimacy} 情绪={snap.mood} 活力={snap.energy} "
                  f"勇气={snap.courage} 共感={snap.empathy} 好奇心={snap.curiosity}\n")
            return True

        if cmd == "/tasks":
            rows = self.task_layer.list_progress(self.user_id, self.character_id, 15)
            if not rows:
                print("[暂无任务记录]\n")
            else:
                print("[任务进度]")
                for r in rows:
                    status = "✓ 完成" if r["status"] == "completed" else "▷ 进行中"
                    when = r["completed_at"] or r["started_at"]
                    print(f"  {status:8s}  [{r['category']:9s}] {r['task_name']:12s}  ({when})")
                print()
            return True

        if cmd == "/done":
            result = self.task_layer.complete_recent(self.user_id, self.character_id)
            if result is None:
                print("[没有正在进行的任务可标记完成]\n")
                return True
            task_info, rewards = result
            after = self.state_layer.update(
                self.user_id, self.character_id, **rewards,
            )
            self.last_state_deltas = rewards
            parts = [f"{_STATE_LABEL_ZH.get(k, k)}{'+' if v > 0 else ''}{v}"
                     for k, v in rewards.items()]
            comp_n = task_info.get("completion_count", 1)
            gradient_note = ""
            if comp_n > self.task_layer.REWARD_GRADIENT_THRESHOLD:
                gradient_note = f"  (第 {comp_n} 次完成 · 衰减后)"
            print(f"[完成: {task_info['task_name']}] 奖励: "
                  f"{' '.join(parts) if parts else '—'}{gradient_note}\n")
            return True

        if cmd == "/abandon":
            n = self.task_layer.abandon_all_pending(self.user_id, self.character_id)
            if n == 0:
                print("[没有正在进行的任务可放弃]\n")
            else:
                print(f"[已放弃 {n} 个未完成任务]\n")
            return True

        if cmd == "/traits":
            traits = self.trait_layer.list_active(
                self.user_id, self.character_id, min_conf=0, limit=20,
            )
            if not traits:
                print("[暂无已形成的性格倾向。继续聊吧,每 10 轮自动抽一次]\n")
            else:
                print(f"[{self.character_layer.display_name(self.character_id)} ← "
                      f"{self.profile.name if self.profile else self.user_id} 长期形成的倾向]")
                for t in traits:
                    mark = "★" if t["confidence"] >= 70 else " "
                    print(f"  {mark} {t['confidence']:>3}  "
                          f"{t['trait_key']:30s}  {t['description']}  "
                          f"(强化 ×{t['reinforce_count']})")
                print()
            return True

        if cmd == "/reset":
            self._handle_reset()
            return True

        if cmd in ("/我们", "/relationship"):
            print("[正在让 Animon 即时反思关系...请稍候 (~3s)]")
            try:
                current = self.relationship_layer.get_ephemeral(self)
            except Exception as e:
                print(f"  反思失败: {e}\n")
                return True
            archive = self.relationship_layer.format_archive(self, current_ephemeral=current)
            print(archive)
            return True

        if cmd == "/observe":
            print("[运行性格漂移抽取...请稍候 (~3-5s)]")
            try:
                result = self.trait_layer.extract_and_update(
                    self.user_id, self.character_id,
                )
            except Exception as e:
                print(f"  抽取失败: {e}\n")
                return True
            if result is None:
                print("  对话轮数太少(<6),或 LLM 解析失败\n")
            else:
                new_n, reinf_n = result
                print(f"  ✓ 新增 {new_n} 条,强化 {reinf_n} 条 — /traits 查看\n")
            return True

        if cmd == "/consolidate":
            print("[运行 trait 整合...请稍候 (~5-10s)]")
            try:
                merge_n, del_n = self.trait_layer.consolidate(
                    self.user_id, self.character_id,
                )
            except Exception as e:
                print(f"  整合失败: {e}\n")
                return True
            if merge_n == 0:
                print("  没找到可合并的 trait(或总数<12 不值得合并)\n")
            else:
                print(f"  ✓ 合并 {merge_n} 组,删除 {del_n} 条冗余 — /traits 查看\n")
            return True

        if cmd == "/debug":
            if not self.last_intent or not self.last_decision:
                print("[尚无上一轮记录]\n")
                return True
            i, d = self.last_intent, self.last_decision
            print("[上一轮决策]")
            print(f"  意图 = {i.intent}    安全 = {i.is_safe}")
            print(f"  线索 = {i.cues}")
            print(f"  回应模式 = {d.response_mode}")
            print(f"  开关 = facts={d.use_facts} self_mood={d.use_self_mood} "
                  f"state={d.use_state_block} task={d.use_task_block}")
            print(f"  备注 = {d.notes}\n")
            return True

        print(f"[未知命令] 原始输入={line!r}  解析后 cmd={cmd!r}  args={args}")
        print(f"          可用: /quit /switch /facts /turns /state /profile "
              f"/users /tasks /done /debug /auto\n")
        return True


# ============================================================
# 入口
# ============================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="Animon Demo M1 — CLI(8 层架构)")
    parser.add_argument("--character", "-c", choices=["mianmian", "pengpeng"], default="mianmian")
    parser.add_argument("--user", "-u", default="default", help="用户 ID(用于多用户隔离)")
    parser.add_argument("--no-memory", action="store_true",
                        help="关闭记忆抽取(降低延迟/成本)")
    parser.add_argument("--no-state-delta", action="store_true",
                        help="不在每轮回复后打印状态变化")
    parser.add_argument("--voice", action="store_true",
                        help="离线 FunASR + CosyVoice")
    parser.add_argument("--voice-stream", action="store_true",
                        help="流式 FunASR + CosyVoice(延迟取决于硬件和服务负载)")
    parser.add_argument("--voice-edge", action="store_true",
                        help="离线 FunASR + edge-tts 童声(仅限演示,禁止商用)")
    parser.add_argument("--voice-stream-edge", action="store_true",
                        help="流式 FunASR + edge-tts 童声(仅限演示,禁止商用;推荐 demo 路径)")
    parser.add_argument("--voice-stub", action="store_true",
                        help="不加载模型,跑通协议(快速测试)")
    parser.add_argument("--sync-log", default=None, metavar="PATH",
                        help="启用 JSONL sync backend,把变更事件写到该路径(demo 用,商用替换为 HTTP backend)")
    args = parser.parse_args()

    cfg = Config()
    if args.no_memory:
        cfg.extract_memory = False

    # 选择 IO 实现
    inp_src = None
    output_sink = None
    voice_flags = (args.voice, args.voice_stream, args.voice_edge,
                   args.voice_stream_edge, args.voice_stub)
    if any(voice_flags):
        try:
            from voice_layer import build_voice_io
            if args.voice_stub:
                mode = "stub"
            elif args.voice_stream_edge:
                mode = "edge_streaming"
            elif args.voice_edge:
                mode = "edge"
            elif args.voice_stream:
                mode = "real_streaming"
            else:
                mode = "real"
            inp_src, output_sink = build_voice_io(mode)
        except ImportError:
            sys.exit(1)
    if inp_src is None:
        inp_src = CLIInput()

    # 同步后端(可选)— 默认不同步;--sync-log 开启 JSONL 写本地文件
    sync_backend = None
    if args.sync_log:
        from sync_layer import build_sync_backend
        from pathlib import Path
        sync_backend = build_sync_backend("jsonl", outbox_path=Path(args.sync_log))
        print(f"[sync] JSONL 后端已启用 → {args.sync_log}")

    app = Animon(args.character, args.user, inp_src, cfg,
                 show_state_delta=not args.no_state_delta,
                 output_sink=output_sink,
                 sync_backend=sync_backend)
    try:
        app.loop()
    finally:
        # 进程退出前 flush sync 队列
        if sync_backend is not None:
            sync_backend.flush()
            print(f"[sync] flushed,共 {getattr(sync_backend, 'event_count', '?')} 个事件")


if __name__ == "__main__":
    main()
