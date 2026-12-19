# AI-connector 多 Agent 架构与安全基线

本文说明 Agent 的配置、权限与委派规则。协议字段见[跨语言协议](../protocol/README.md)，运行示例见[多 Agent 运行时](multi-agent-runtime.md)和[DeepSeek Harness 接入说明](dsh-agent-adapter.md)。

旧配置默认关闭委派。启用前需声明 Agent、工作区和操作者白名单。

---

## 1. 为什么先用单个飞书机器人

1. **一个机器人 = 一套凭据与一条出站连接**：飞书 `App ID` / `App Secret` 只需通过环境变量注入一次，Core Gateway 独占通道与凭据；多个 Agent 不各自持有飞书凭据，减少 Token 扩散与轮换成本，也避免每个 Agent 都要维护 WebSocket 长连接。
2. **避免“机器人互 @”导致的失控环路**：Agent 间任务流转走 Core Gateway 的本地 IPC / MCP API，由网关生成 `task_id`、维护父子关系与深度、做白名单与超时校验；不让 Agent 在群聊里互 @ 或把聊天消息当成调度指令，避免递归委派、重复执行和审计缺失。
3. **统一审批与审计入口**：所有 `L3` 审批仍由同一个 Core Gateway 审批引擎发出卡片，同一机器人接收人类按钮/回复；`operator_id`、`task_id`、`root_task_id` 贯穿整棵委派树，汇总到一个事件与审批流水。
4. **卡片可区分来源**：同一群聊内使用 `[Claude Code]`、`[Antigravity]`、`[DeepSeek Harness]`、`[Agent 委派]` 等来源标签与任务字段区分任务，不需要多个机器人账号。

凭据边界：飞书凭据、LLM API Key 等只能通过环境变量注入；`config.toml` 的新增 `[[agents]]` / `[delegation]` 节明确拒绝 `token`、`secret`、`password`、`api_key` 等密钥字段与明文私钥。

---

## 2. Agent 注册中心

### 2.1 配置声明

Agent 通过 `~/.ai-connector/config.toml` 的 `[[agents]]` 数组表声明，字段与 `protocol/schemas/agent_descriptor.schema.json` 的 `AgentDescriptor` 一一对应：

| 配置字段 | Schema 字段 | 说明 |
| :--- | :--- | :--- |
| `id` | `agent_id` | 唯一标识，仅允许字母数字及 `. _ : -`，最长 64 字符，首字符必须为字母或数字 |
| `display_name` | `display_name` | 展示名，缺省沿用 `id` |
| `enabled` | `enabled` | 是否启用；默认 `true`，禁用后网关必须拒绝派发任务 |
| `capabilities` | `capabilities` | 能力标签（小写命名空间风格，如 `code.edit`、`shell.exec`） |
| `workspace_roots` | `workspace_roots` | 允许操作的本地绝对路径白名单；禁止 `..` 与文件系统根目录 |
| `allowed_delegators` | `allowed_delegators` | 允许向该 Agent 委派任务的来源 Agent 白名单；为空表示禁止任何 Agent 间委派 |
| `description` | `description` | 可选说明 |
| `[agents.remote_launch]` | `remote_launch` | 可选 per-agent 远程启动声明（`enabled` / `launcher` / `binary` / `args` / `default_mode` / `task_timeout_seconds` / `max_concurrent_tasks`），禁止任何密钥字段 |

校验规则（由 `config.py` 在加载时执行，违反即抛出 `ConfigValidationError` 并给出具体路径）：

- Agent `id` 必须唯一；`allowed_delegators` 只能引用已声明的 Agent；
- `workspace_roots` 必须是展开后的本地绝对路径，拒绝相对路径、`..` 穿越和文件系统根目录；
- `capabilities` 必须为合法小写标签且不重复；
- 新配置节不允许未知键，更不允许任何疑似密钥/Token 字段（`token`、`secret`、`password`、`api_key`、`private_key` 等）或 `-----BEGIN ... PRIVATE KEY-----` 明文；
- 缺省不预置任何 Agent；未声明 `[[agents]]` / `[delegation]` 的旧配置文件继续加载，默认值为空 Agent 列表、`delegation.enabled=false`。

### 2.2 运行时职责

- 网关启动时加载配置生成不可变注册表，并校验配置中声明的 `allowed_delegators`、`allowed_pairs` 与 `default_agent`；
- 网关是唯一权威：未知/禁用 Agent、未声明能力、工作区越界、未授权的委派方向一律拒绝（Fail-Closed）；
- 不引入 `importlib` 动态加载用户 Python 插件；扩展只通过声明式配置、外部子进程或 MCP Server 完成；
- `GET /v1/agents` 返回 Agent 描述符、心跳和委派策略，描述符不包含密钥。

---

## 3. 任务总线（Task Bus）契约

任务总线的跨语言契约位于 `protocol/schemas/`：

| Schema | 用途 | 关键字段 |
| :--- | :--- | :--- |
| `agent_descriptor.schema.json` | Agent 注册描述符 | `agent_id`、`display_name`、`enabled`、`capabilities`、`workspace_roots`、`allowed_delegators`、`remote_launch` |
| `delegation_request.schema.json` | Agent 间委派请求 / 任务信封（DelegationRequest / TaskEnvelope） | `task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`workspace_path`、`depth`、`instruction`、`timeout_seconds`、`created_at` |
| `agent_task_record.schema.json` | 任务持久化记录（AgentTaskRecord） | 上述字段 + `status`、`state`、`started_at`、`finished_at`、`error`、`approval_request_id`、`result_summary`、`voice_brief` |
| `agent_task_event.schema.json` | 生命周期事件（AgentTaskEvent） | `event_id`、`event_type`、`task_id`、`status`、`state`、`timestamp`、`source`、`severity`、`voice_brief`、`error`、`approval_request_id` |

### 3.1 任务身份与深度

- `task_id` 由 Core Gateway 统一生成，Agent 不得自行伪造或复用；
- 根任务：`depth = 0`，`parent_task_id = null`，`root_task_id = task_id`；
- 子任务：`depth = parent.depth + 1`，`root_task_id` 继承父任务，`parent_task_id` 指向父任务；
- `operator_id` 从根任务沿委派链原样继承，严禁匿名任务或由 Agent 自行替换；
- `depth` 不得超过 `[delegation].max_depth`（默认 `1`，硬上限 `8`）；超过即拒绝并可记录 `task_failed` / `task_timeout` 等 Fail-Closed 事件。

### 3.2 状态与既有 Event / Approval / 卡片兼容

`AgentTaskRecord.status` 与统一 4 态状态机 `state` 固定映射，复用既有四色卡片与 `Fail-Closed` 状态机：

| 任务 `status` | 统一 `state` | 说明 |
| :--- | :--- | :--- |
| `queued` / `running` | `Running` | 排队或后台执行 |
| `waiting_approval` | `NeedApproval` | 挂起等待人类审批，必须提供 `approval_request_id` |
| `completed` | `Done` | 完成，必须有 `finished_at` |
| `failed` / `cancelled` / `timeout` | `Error` | 终态异常，必须有 `finished_at`；`failed` / `timeout` 还必须提供 `error` |

兼容扩展（均为可选字段，旧帧仍合法）：

- `ipc_event_notification.schema.json` 增加 `task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`workspace_path`、`depth`、`task_status`；`source_kind` 追加 `agent_delegation`；
- `ipc_approval_request.schema.json` 的 `context` 增加同名任务关联字段；审批请求仍带 `fail_closed = true` 与不可变 `PlanHash`；
- 飞书卡片继续由统一 `state` 与 `<=40` 字短文本摘要 `voice_brief` 驱动；`AgentTaskEvent` 复用 `state` / `severity` / `voice_brief`，可直接投影成既有事件卡片。

### 3.3 持久化、超时与并发

- 网关在 SQLite `state.db` 中维护 `agents`、`agent_tasks` 与 `agent_task_events` 表。启动时自动检查并补齐表结构。
- 单任务超时取 `[delegation].task_timeout_seconds`（默认 `1800` 秒，范围 `30..86400`），超时后转 `timeout` / `Error` 并携带 `error`，严禁自动重试后仍视为成功；
- 并发限制取 `[delegation].max_concurrent_tasks`（默认 `2`，范围 `1..10`）；达到上限时新任务留在 `queued` 或按 Fail-Closed 拒绝，不得越权抢占；
- 所有超时扫描、断连、审批拒绝与异常路径必须落结构化 `error`（`code` / `message`，可选 `fail_closed`）并保持 `state = Error`。

---

## 4. 委派流程（端到端）

1. 操作者在飞书使用 `/task` 或 `/to <agent> <指令>` 发起根任务。网关校验 `[remote_launch].allowed_operator_ids`，记录 `operator_id`、`workspace_path` 与 `root_task_id`。
2. **网关解析目标 Agent**：显式 `to_agent` 优先，否则使用 `[delegation].default_agent`；校验 Agent 存在且 `enabled = true`、能力满足 `required_capabilities`、`workspace_path` 位于目标 `workspace_roots` 内，创建 `queued` 记录与 `task_created` 事件。
3. 网关通过桌面桥或 `agy` 启动 Antigravity 任务。DeepSeek Harness 通过本地 IPC 拉取任务，两个 Agent 均不持有飞书凭据。
4. **Agent 执行与上报**：Agent 通过网关 API / MCP 上报 `task_started` / `task_progress` / `task_completed` 或 `task_failed`；事件必须携带 `task_id` 与当前 `status`。
5. 遇到 L3 高危动作时，网关发送审批请求，只有人类可以批准。超时、断连或 `PlanHash` 不匹配时拒绝执行。
6. **Agent 请求继续委派**：Agent 向网关提交 `DelegationRequest`（`from_agent` 为自身、`to_agent` 为目标、`depth = 当前任务 depth + 1`）；网关校验：`from_agent` 与 `to_agent` 均已启用、方向在 `[delegation].allowed_pairs` 中且 `from_agent` 在目标 `allowed_delegators` 中（两者同时满足才放行）、`depth <= max_depth`、工作区在目标 `workspace_roots` 内、并发与超时未超限。通过后创建子任务并继承 `root_task_id`、`operator_id`；不通过则拒绝并记录结构化的策略错误。
7. 子任务结束后，网关写入父任务事件与 `result_summary`。调用方通过 `wait_task` 获取子任务结果。

```text
人类操作者（飞书 / CLI）
        │ operator_id 白名单校验
        ▼
Core Gateway ── 校验 Agent 注册表 / 白名单 / 深度 / 工作区 / 并发 / 超时
        │ 创建任务记录 + AgentTaskEvent
        ├──────────────▶ Agent A 适配器（本地 IPC / MCP）
        │                     │ 请求委派 DelegationRequest
        │◀────────────────────┘
        │ 校验 allowed_pairs ∩ target.allowed_delegators + depth + workspace
        ├──────────────▶ Agent B 适配器
        │                     │ L3 审批请求（关联 approval_request_id）
        │◀────────────────────┘
        │ 统一审批引擎（仅人类可批准）→ 既有飞书卡片 / 事件
        ▼
任务记录（AgentTaskRecord）+ 事件流水（AgentTaskEvent）
```

---

## 5. 人类 / Agent / Gateway 权限边界

| 主体 | 可以做 | 绝对不可以做 |
| :--- | :--- | :--- |
| **人类（operator）** | 发起根任务（受白名单约束）、审批/拒绝 L3、取消任务、修改配置 | 绕过 `Fail-Closed` 强行放行已超时/已失配审批；在配置中写入明文密钥 |
| **Agent** | 执行已授权任务、上报进度/结果、请求 L3 审批、按白名单请求继续委派 | 批准 L3 或伪造审批决策；直接调用飞书 API 或另一个 Agent；越出 `workspace_roots` 操作；读写凭据或 `.credentials.yaml`；篡改 `PlanHash` 或任务父子关系 |
| **Core Gateway** | 生成 `task_id`、维护父子/深度、校验白名单与状态机、持久化记录、推送卡片、执行超时 Fail-Closed | 自动批准 L3；绕过审批引擎；把委派任务伪装成人类决定；在配置/日志中落盘明文密钥 |

- **L3 只能由人类审批**：`approval_decision.decided_by` 仍只允许 `human_mobile` / `human_hardware` / `human_cli` 作为 `allow` 来源；Agent 只能触发审批请求，不能提交 `behavior = "allow"`。
- **凭据隔离**：飞书与模型凭据只通过系统/用户级持久化环境变量注入；新增 `[[agents]]` / `[delegation]` 配置节拒绝密钥键与私钥明文。
- **本地回环**：所有 Agent / MCP / 适配器与网关的通信仍受既有 `127.0.0.1` / `::1` / `localhost` 与 Unix Domain Socket + Bearer Token 边界约束，不因多 Agent 开放公网监听。
- **单机器人边界**：飞书机器人只属于 Core Gateway；Agent 通过网关 API / MCP 间接影响任务与卡片，不各自持有机器人 Token，也不互 @。

---

## 6. 后续接入第三个 Agent 的步骤

以新增第三个 Agent（示例 `id = "new-agent"`）为例：

1. **先备份**：复制 `~/.ai-connector/config.toml` 为带时间戳的备份（如 `config.toml.bak.<timestamp>`），只合并 `ai-connector` 相关键；
2. **声明 Agent**：在 `[[agents]]` 中追加条目，填写 `id`、`display_name`、`capabilities`、`workspace_roots`；首次接入可先设 `enabled = false`；
3. **声明委派关系**：在目标 Agent 的 `allowed_delegators` 中加入来源 Agent；在 `[delegation]` 的 `allowed_pairs` 中追加对应方向（两处同时满足才生效）；设置合理的 `max_depth`、`task_timeout_seconds`、`max_concurrent_tasks`；
4. **可选远程启动**：如需网关拉起该 Agent，填写 `[agents.remote_launch]` 声明（`launcher` / `binary` / `args` 等，禁止密钥/Token）；
5. **静态校验**：运行 `ai-conn config validate` 与 `ai-conn config show`（`show` 只展示脱敏配置），确认无明文密钥、无未知键、无路径越界；
6. 重启网关使注册表生效，用 `ai-conn doctor` 和 `ai-conn status` 核对接入状态。启用委派时仅开放所需方向。
7. **灰度与观察**：启用 `enabled` 后先提交最小只读任务，检查 `AgentTaskRecord` 与 `AgentTaskEvent` 的 `task_id` / `root_task_id` / `operator_id` / `state` 是否正确、L3 审批是否仍只由人类决定；
8. **异常即回退**：一旦发现越权或路由异常，立即按下一节回滚。

---

## 7. 回滚方式

- **最快回退**：将 `[delegation].enabled` 置回 `false`（默认值），或将对应 Agent 的 `enabled` 置为 `false`；删除 `allowed_pairs` / `allowed_delegators` 中新增条目后重启网关。未启用委派时系统行为与旧版单 Agent 一致；
- **配置文件回滚**：用第 6 节创建的时间戳备份恢复 `config.toml`；恢复前后均可用 `ai-conn config validate` 校验；
- 禁用委派时保留 `state.db` 中的任务历史、审批流水和卡片会话，无需删除数据库或回退表结构。
- **协议兼容**：新增 Schema 与字段均为追加式扩展，`protocol_version` 保持 `"1.0"`；回滚配置不会破坏既有 Event / Approval / 卡片帧；
- **Fail-Closed 兜底**：回滚或禁用期间，未知/被禁用 Agent、未授权委派方向、深度超限、工作区越界一律拒绝，挂起审批由既有超时与断连逻辑安全中止。

---

## 8. 配置示例

```toml
# 将 workspace_roots 替换为允许访问的工作区
[[agents]]
id = "antigravity"
display_name = "Google Antigravity"
enabled = true
capabilities = ["code.edit", "shell.exec"]
workspace_roots = ["~/projects/ai"]
allowed_delegators = []

[[agents]]
id = "dsh"                              # DSH 默认 Agent id；历史 deepseek-harness 仍兼容
display_name = "DeepSeek Harness"
enabled = true
capabilities = ["code.edit", "shell.exec"]
workspace_roots = ["~/projects/ai"]
allowed_delegators = ["antigravity"]

[delegation]
# 安全基线：默认关闭；开启前务必确认 default_agent 与 allowed_pairs
enabled = true
default_agent = "antigravity"
max_depth = 2
max_children_per_parent = 8
task_timeout_seconds = 1800
max_concurrent_tasks = 2

[[delegation.allowed_pairs]]
from_agent = "antigravity"
to_agent = "dsh"
```

> 示例允许 `antigravity` 向 `dsh` 委派。需要同时满足 `allowed_pairs` 和目标 Agent 的 `allowed_delegators`。从飞书发起任务还需启用 `[remote_launch]` 并设置 `allowed_operator_ids`。

---

## 9. 测试与验收

- 配置测试覆盖：旧配置无 `[agents]` / `[delegation]` 可加载且默认值符合预期；新配置合法/非法用例；Agent id 重复、未知引用、路径穿越、超范围深度/超时/并发、密钥/Token 字段与私钥明文、未知键等拒绝用例；`config_to_safe_dict` 输出新节；
- Schema 测试覆盖：全部 Schema 通过 Draft 2020-12 元校验；`AgentDescriptor`、`DelegationRequest`、`AgentTaskRecord`、`AgentTaskEvent` 的正反用例；状态与统一 4 态映射不变量；`task_waiting_approval` 必须关联 `approval_request_id`；`task_failed` / `task_timeout` 必须携带 `error`；旧 Event / Approval 帧仍通过且可携带可选任务字段；
- 验收命令：

```bash
uv run pytest -q
```
