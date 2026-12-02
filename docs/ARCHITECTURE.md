# 架构与扩展

## 对话流程

`animon.py` 的 `Animon` 初始化模块、处理命令并编排对话。普通与流式入口共用准备上下文与持久化阶段。

| 阶段 | 文件 | 职责 |
| --- | --- | --- |
| 输入 | `input_layer.py` | 输入协议、意图分类与安全线索 |
| 角色 | `character_layer.py` | 运行人设、显示名与基线 |
| 状态 | `state_layer.py` | 六轴状态、规则更新与衰减 |
| 记忆 | `memory_layer.py` | 事实抽取、关键词召回、心情上下文 |
| 任务 | `task_layer.py` | 候选、进度与冷却 |
| 决策 | `decision_layer.py` | 模式选择与上下文组织 |
| 表达 | `expression_layer.py` | 组装消息并调用模型 |
| 输出 | `output_layer.py` | 分离台词和动作，交给终端或语音 |

回复后保存对话、更新状态与任务，按条件抽取事实、倾向和里程碑反思。CLI 默认顺序完成，因此一轮可能有多次模型请求。

## 其他模块

| 文件 | 职责与边界 |
| --- | --- |
| `core.py` | 配置、数据类型、SQLite 与模型客户端 |
| `user_layer.py` | 档案、称呼及档案提示块 |
| `trait_layer.py` | 倾向抽取、强化、衰减、整合 |
| `relationship_layer.py` | 里程碑反思与档案展示 |
| `safety_policy.py` | 分级、年龄规则、校验与回退模板 |
| `voice_layer.py` | 语音输入 / 输出协议实现 |
| `sync_layer.py` | 默认无同步；可写本地 JSONL；HTTP 尚未实现 |
| `seed_users.py` | 演示档案初始化，同名 ID 会更新 |
| `personas/` | 设计说明，不是运行配置 |

## 存储与隐私边界

`users` 按用户 ID 存档案。`turns`、`facts`、`moods`、`states`、`task_progress`、`traits`、`relationship_reflections`、`turn_counters`、`trait_progress` 按用户与角色分组。

自动性格抽取依据累计用户轮数调度，每 10 轮尝试一次。`trait_progress` 保存上次已处理的累计轮数和距上次自动整合的成功抽取次数，重启或切换角色不清零。抽取返回 `None` 或抛异常时不推进进度，下一条真实对话重试；返回 `(0, 0)` 表示本次没有新增或强化，仍算已处理。整合抛异常时保留次数，在下一次成功抽取后再尝试。

旧数据库启动时自动补建进度表；无检查点的关系从下一条真实对话开始按已有累计轮数判断，最多处理一次当前窗口，不逐批回放全部历史。`/reset` 同时清除当前关系的进度。手动 `/observe`、`/consolidate` 保持原行为，不修改自动调度进度。

`safety_events` 保存类别、规则、关联 ID、处理来源及时间，不在事件字段复制原话；对应原始对话仍可存在 `turns`。`notify` 是级别标记，不代表发送通知。

程序没有账户登录、访问控制或数据库加密。分组用于上下文选择，不是多人服务的安全隔离。

## 扩展入口

- 修改角色：编辑 `character_layer.py`，并同步 CLI 选项、语音映射与安全模板；只改 `personas/` 不生效。
- 更换服务：覆盖环境变量，按需设 `DEEPSEEK_THINKING=omit`；严格工具调用另需服务兼容。
- 接入设备：实现 `InputSource` 与 `OutputSink`。
- 更换检索：保留用户与角色过滤条件，避免跨关系读取。
- 实现远程同步：`HTTPSyncBackendStub` 当前抛出 `NotImplementedError`；需补齐认证、授权、传输保护、删除传播及冲突处理。

源码保留了供其他调用方使用的回调与接口，但本包不包含 Web 服务、硬件固件或实验数据。

## 验证原则

普通测试使用临时数据库与模拟模型。关系删除需同时验证目标关系清除、其他用户 / 角色保留及审计策略。发布时检查实际暂存内容，避免工作区已改干净而暂存区仍有敏感版本。
