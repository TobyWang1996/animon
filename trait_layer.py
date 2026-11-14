"""TraitLayer — 长期性格漂移子系统(超越基础人格的"形变")。

与已有三层的区别:
  facts(记忆)    — 用户的事实/经历,被引用
  state(数值)    — 当前心情/活力,每日回 baseline
  traits(本层)   — 角色因这位用户长期互动而形成的反应模式倾向
                   衰减极慢(每天 -1 confidence),不回 baseline

工作流程:
  1. 每 N 轮(默认 10) 或 /observe 触发 → LLM 抽取近期对话
  2. 抽出"反应模式形变"(节奏/克制/共情风格/...)
  3. 已有 trait_key 重复出现 → 强化(confidence +10)
  4. 新 trait → 插入(初始 confidence 20-40)
  5. 启动时按距上次互动天数,confidence 缓慢衰减(-1/天)
  6. confidence ≥ 50 的 traits 注入到 prompt,影响角色反应

Trait ≠ Memory:
  - Memory: "小米昨天烤了曲奇"           ← 事件
  - Trait:  "你已经习惯把节奏放慢"        ← 反应模式形变
"""

from __future__ import annotations

import json
import re

from core import LLM, Store


# ============================================================
# 抽取 prompt
# ============================================================

TRAIT_EXTRACT_PROMPT = """你是 Animon 系统的「性格漂移观察者」。

你的工作:分析最近的对话,识别角色「{name}」因为这位特定用户的互动方式,
慢慢形成的、**超越其基础人格设定的反应倾向**。

【角色基础风格】
{style_brief}

【已知的反应倾向(给你做对照,避免重复)】
{existing}

【最近对话(由旧到新)】
{recent_turns}

【你要找的是什么】
反应模式上的**长期形变** — 不是单次反应,是"在和这位用户相处时,角色已经形成的潜在习惯"。
例如:
  - pacing_match            : 你说话节奏比基础设定更慢,这位用户喜欢慢
  - restraint_on_curiosity  : 你会克制连问超过 2 个问题
  - comfort_with_silence    : 你愿意和她一起不说话
  - topic_drift_to_baking   : 聊天经常带回烘焙这个共同话题
  - emotional_caretaker_role: 她难过时你不再硬给行动建议

【**不要**抽什么】
- 用户的事实/喜好/经历(facts 的工作)
- 单轮的临时反应(state 的工作)
- 太宽泛的形容("更温柔"、"更熟悉")
- 已经在已知列表里的 trait(改用 reinforce 而非 new)
- 与角色基础风格完全一致、没有"漂移"的内容

【判断 confidence】
- 仅 1 轮里出现 → 不应抽出
- 2-3 轮一致      → init_confidence 15-25
- 4+ 轮一致或带强证据 → init_confidence 30-40

【输出格式】严格 JSON,**只输出 JSON**:
{{
  "new": [
    {{"trait_key": "snake_case_id", "description": "你...(15-25字)", "init_confidence": 20-40}}
  ],
  "reinforce": [
    {{"trait_key": "matching existing key"}}
  ]
}}

完全没有新发现也没有强化时,输出 {{"new": [], "reinforce": []}}。"""


STYLE_BRIEFS = {
    "mianmian": "NF 理想家,温柔陪伴型。慢节奏、共情先行、负面情绪场景先承认情绪再引出软行动。",
    "pengpeng": "SP 实干家,热血行动派。快节奏、行动先于情绪、负面情绪场景先给行动再兜底情绪。",
}

CHAR_NAME = {"mianmian": "绵绵", "pengpeng": "砰砰"}


# ============================================================
# 整合(consolidate)prompt — 合并语义重叠的 trait
# ============================================================

CONSOLIDATE_PROMPT = """你是 Animon 系统的 traits **整合者**。

下面是角色「{name}」对这位用户已经积累的所有 traits(按 trait_key 字母排序,
让相似命名的聚在一起方便你识别)。

长期运行后,LLM 抽取器会重复抽出"几乎一样"的 trait — 不同措辞、相同概念。
你的任务:**积极合并这些冗余**,让 traits 表清爽下来。

【全部 traits】
{trait_listing}

【合并标准】
**积极合并**: 只要两个 trait 描述的是同一个"反应模式",就合并 — 即使表述细节不完全一样。
例子(都应合并的真实情况):
  - `shared_art_witnessing` / `shared_art_creation_ritual` / `shared_art_naming_ritual` /
    `art_as_shared_playground_embedding` 都是"陪用户画画"的不同切片 → **应合并为一组**
  - `gentle_reframe_of_disappointment` / `_embarrassment` / `_accidental_damage` /
    `_academic_failure` 都是"温柔重构负面情绪" → **应合并**
  - `imaginative_embedding_into_art` / `invitation_into_user_artwork` /
    `invitation_to_be_drawn_into_art` / `art_character_extension_to_self` →
    都是"自己钻进用户的画作" → **应合并**
  - `shared_secret_planning_with_user` / `shared_covert_mission_with_user` /
    `shared_covert_mission_with_signal` → 都是"共谋秘密行动" → **应合并**

**不要合并语义截然不同的**(例:'physical_warmth' vs 'imaginative_extension' 是两件事)。

【合并策略】
- 每个合并组挑 confidence 最高的 trait_key 作为 canonical(被保留)
- 其它 keys 列在 merge_keys(将被删除,confidence/reinforce_count 累加到 canonical)
- new_description 用最精炼的一句覆盖该组所有原描述的核心(15-30 字)

【输出格式】严格 JSON,**只输出 JSON**:
{{
  "merges": [
    {{
      "canonical_key": "...",
      "merge_keys": ["...", "..."],
      "new_description": "..."
    }}
  ]
}}

如果没有可合并的,输出 {{"merges": []}}。
**主动找冗余**: 在长 traits 列表里,典型 20-50% 的 trait 可以被合并到更少的 canonical 中。
"""


# ============================================================
# Layer
# ============================================================

class TraitLayer:
    # 注入 prompt 的最低 confidence(P1-4 2026-05-19: 30 → 50)
    # 理由:30 阈值会让"刚冒出来的低质量倾向"也污染表达。
    # 50 要求 trait 必须被强化过 2-3 次,LLM 才认为它是"真倾向"。
    # 不影响 traits 表里其它信息,只影响 as_prompt_block 注入。
    INJECT_MIN_CONFIDENCE = 50
    INJECT_TOP_K = 5

    # 抽取最少需要多少 turn 才有意义
    MIN_TURNS_FOR_EXTRACT = 6
    # 一次抽取看多少 turn
    EXTRACT_WINDOW = 30

    def __init__(self, store: Store, llm: LLM):
        self.store = store
        self.llm = llm

    # ---- 读 ----
    def list_active(self, user_id: str, character: str,
                    min_conf: int = 0, limit: int = 20) -> list[dict]:
        return self.store.list_traits(user_id, character, min_conf, limit)

    # ---- 抽取 & 更新 ----
    def extract_and_update(self, user_id: str, character: str
                           ) -> tuple[int, int] | None:
        """触发一次性格漂移抽取。

        Returns: (new_count, reinforced_count) 或 None(turn 太少 / LLM 失败)
        """
        turns = self.store.recent_turns(user_id, character, self.EXTRACT_WINDOW)
        if len(turns) < self.MIN_TURNS_FOR_EXTRACT:
            return None

        existing = self.list_active(user_id, character, min_conf=10, limit=20)
        existing_str = "\n".join(
            f"- {t['trait_key']}: {t['description']}  (conf {t['confidence']})"
            for t in existing
        ) or "(无)"

        name = CHAR_NAME.get(character, character)
        turn_lines = []
        for t in turns:
            role = "用户" if t.role == "user" else name
            turn_lines.append(f"{role}: {t.content}")
        turns_str = "\n".join(turn_lines)

        prompt = TRAIT_EXTRACT_PROMPT.format(
            name=name,
            style_brief=STYLE_BRIEFS.get(character, ""),
            existing=existing_str,
            recent_turns=turns_str,
        )

        try:
            raw = self.llm.chat(
                [{"role": "user", "content": prompt}],
                temperature=0.4,
            )
            m = re.search(r"\{[\s\S]*\}", raw)
            if not m:
                return (0, 0)
            data = json.loads(m.group(0))
        except Exception:
            return None

        new_n = 0
        reinf_n = 0

        for item in data.get("new", []) or []:
            key = (item.get("trait_key") or "").strip()
            desc = (item.get("description") or "").strip()[:120]
            try:
                conf = int(item.get("init_confidence", 30))
            except (ValueError, TypeError):
                conf = 30
            conf = max(10, min(50, conf))
            if not key or not desc:
                continue
            is_new, _ = self.store.upsert_trait(user_id, character, key, desc, conf)
            if is_new:
                new_n += 1
            else:
                # LLM 错把已有的当新的 → 至少算一次强化
                reinf_n += 1

        for item in data.get("reinforce", []) or []:
            key = (item.get("trait_key") or "").strip()
            if not key:
                continue
            is_new, _ = self.store.upsert_trait(user_id, character, key)
            if not is_new:
                reinf_n += 1

        return (new_n, reinf_n)

    # ---- prompt 注入 ----
    def as_prompt_block(self, user_id: str, character: str) -> str:
        traits = self.list_active(
            user_id, character,
            min_conf=self.INJECT_MIN_CONFIDENCE,
            limit=self.INJECT_TOP_K,
        )
        if not traits:
            return ""
        lines = [f"- {t['description']} (conf {t['confidence']})" for t in traits]
        return (
            "[与这位用户长期互动中,你逐渐形成的反应倾向 — "
            "请自然带入回应,不要照念,不要解释]\n" + "\n".join(lines)
        )

    # ---- 衰减(由 state_layer 同步计算的 days_idle 触发) ----
    def decay(self, user_id: str, character: str, days_idle: int) -> int:
        return self.store.decay_traits(user_id, character, days_idle)

    # ---- 整合(merge 语义重叠的 traits) ----
    MIN_TRAITS_TO_CONSOLIDATE = 12          # 不到这个数不值得 consolidate
    MAX_TRAITS_FED_TO_LLM = 80              # 单次喂给 LLM 上限(防止输出截断,DeepSeek 8k tokens)
    MAX_CONSOLIDATE_PASSES = 5              # 迭代上限 — 多轮收敛

    def consolidate(self, user_id: str, character: str
                    ) -> tuple[int, int]:
        """LLM-based 合并语义重叠的 trait。迭代调用直至收敛。

        Returns: (merge_group_count_total, deleted_trait_count_total)
        """
        total_merges = 0
        total_deleted = 0
        for _ in range(self.MAX_CONSOLIDATE_PASSES):
            m, d = self._consolidate_single_pass(user_id, character)
            if m == 0:
                break
            total_merges += m
            total_deleted += d
        return (total_merges, total_deleted)

    def _consolidate_single_pass(self, user_id: str, character: str
                                  ) -> tuple[int, int]:
        """单次 LLM 调用 — 看一个 trait 子集,产出合并组。"""
        traits = self.list_active(user_id, character, min_conf=10, limit=999)
        if len(traits) < self.MIN_TRAITS_TO_CONSOLIDATE:
            return (0, 0)

        # 按 trait_key 字母序 — 相似前缀聚在一起,LLM 容易识别同类
        # 取前 N 条 — 多次 pass 会让 trait 集合自然轮换
        traits_sorted = sorted(traits, key=lambda t: t["trait_key"])
        candidates = traits_sorted[:self.MAX_TRAITS_FED_TO_LLM]

        listing = "\n".join(
            f"- {t['trait_key']}: {t['description']}  (conf {t['confidence']}, ×{t['reinforce_count']})"
            for t in candidates
        )
        prompt = CONSOLIDATE_PROMPT.format(
            name=CHAR_NAME.get(character, character),
            trait_listing=listing,
        )

        try:
            raw = self.llm.chat(
                [{"role": "user", "content": prompt}],
                temperature=0.2,
            )
            m = re.search(r"\{[\s\S]*\}", raw)
            if not m:
                return (0, 0)
            data = json.loads(m.group(0))
        except Exception:
            return (0, 0)

        merges = data.get("merges", []) or []
        if not merges:
            return (0, 0)

        # 索引:trait_key → dict(合并过程中就地更新,避免同一 pass 内跨组读到陈旧值)
        cmap = {t["trait_key"]: t for t in candidates}
        consumed = set()   # 本 pass 内已被合并删除的 key,不能再被消费
        protected = set()  # 本 pass 内已作为 canonical 的 key,禁止再被别组当合并方
        merge_count = 0
        deleted_count = 0

        for merge in merges:
            canonical = (merge.get("canonical_key") or "").strip()
            merge_keys_raw = merge.get("merge_keys") or []
            merge_keys = [k.strip() for k in merge_keys_raw if k and k.strip()]
            new_desc = (merge.get("new_description") or "").strip()[:120]

            if not canonical or canonical not in cmap or canonical in consumed:
                continue
            valid_merges = [
                k for k in merge_keys
                if k in cmap and k != canonical
                and k not in consumed and k not in protected
            ]
            if not valid_merges:
                continue

            # 合并 confidence:canonical + 每条合并方的一半(避免直接累加导致虚高)
            canon = cmap[canonical]
            new_conf = canon["confidence"]
            new_rc = canon["reinforce_count"]
            for k in valid_merges:
                other = cmap[k]
                new_conf += other["confidence"] // 2
                new_rc += other["reinforce_count"]
            new_conf = min(100, new_conf)
            new_desc = new_desc or canon["description"]

            # 应用
            self.store.update_trait_full(
                user_id, character, canonical, new_desc, new_conf, new_rc,
            )
            # 就地更新快照 + 标记,保证后续组读到合并后的值,且已消费的 key 不被重复计入
            cmap[canonical] = {
                **canon, "confidence": new_conf,
                "reinforce_count": new_rc, "description": new_desc,
            }
            protected.add(canonical)
            for k in valid_merges:
                if self.store.delete_trait(user_id, character, k):
                    deleted_count += 1
                consumed.add(k)
                cmap.pop(k, None)
            merge_count += 1

        return (merge_count, deleted_count)
