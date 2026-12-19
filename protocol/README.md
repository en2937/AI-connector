# AI-connector 跨语言协议契约说明 (`v1.0`)

本目录是 **AI-connector** 跨进程与跨硬件通信的唯一权威契约源（Single Source of Truth）。任何组件（Python / Go / Rust / TypeScript / 嵌入式 C）在编解码消息前必须严格遵守本目录下的 JSON Schema 与黄金测试向量。

## 1. 目录结构与版本规则

- `schemas/`：使用 JSON Schema Draft 2020-12 编写的语言无关帧定义，`$id` 统一前缀为 `https://ai-connector.dev/protocol/v1/`。
  - `common.schema.json`：基础标识符、时间戳、风险等级（`L1`/`L2`/`L3`）、1–40 字短文本摘要 `voice_brief`、`PlanHash` 格式、来源标识（含 `claude_code_hook`、`antigravity_hook`、`deepseek_harness_hook`、`mcp_server`、`cli_probe` 等）及决策原因码。
  - `state_machine.schema.json`：4 种统一状态机编码（`Running` / `Done` / `NeedApproval` / `Error`）、整数状态码映射及状态流转帧。
  - `ipc_approval_request.schema.json`：本地 IPC 审批请求帧（强制 `fail_closed = true`）。
  - `ipc_approval_decision.schema.json`：本地 IPC 审批决策响应帧（含 `Fail-Closed` 安全不变量约束）。
  - `ipc_event_notification.schema.json`：本地 IPC 事件通知帧。
  - `ipc_frame.schema.json`：本地 IPC 联合消息帧（`oneOf` 覆盖上述三类帧）。
  - `ble_gatt_commands.schema.json`：预留给 Phase 2 随身微硬件（nRF52840 / ESP32-S3）的 BLE GATT 4 指令集。
  - `agent_descriptor.schema.json`：多 Agent 注册中心的 Agent 声明式描述符（`AgentDescriptor`）。
  - `delegation_request.schema.json`：Agent 间委派请求 / 任务信封（`DelegationRequest / TaskEnvelope`）。
  - `agent_task_record.schema.json`：任务总线上单个委派任务的持久化记录（`AgentTaskRecord`）。
  - `agent_task_event.schema.json`：任务生命周期事件（`AgentTaskEvent`）。
- `golden_vectors/`：跨语言 RFC 8785 (JCS) + SHA-256 `PlanHash` 黄金测试向量。

**版本号规则**：`protocol_version` 当前冻结为 `"1.0"`。任何破坏性字段增删必须升级主版本号并同步更新 Schema 与黄金测试向量。

### 软件语音入口退役与 v1.0 兼容

- `voice_brief` 是飞书卡片首行等位置使用的短文本摘要。事件帧必填，审批帧和任务记录沿用各自的可选性。字段名称、1–40 字约束、`max_voice_brief_chars` 配置和 SQLite 存储结构保持原有契约，旧客户端与历史数据可继续使用。
- `GET /ui/voice`、`GET /ui/voice/api/state`、`POST /ui/voice/api/approvals/{id}/decision`、`POST /v1/voice-tokens` 已退役。使用网关主 Bearer 请求时返回未知路由 404。旧 `vt` 查询参数和 `X-Voice-Token` 请求头不再提供访问权限。
- 人工审批继续使用飞书按钮、文字回复或已有的 `POST /v1/approvals/{id}/decision`。审批只读详情 `GET /ui/approvals/{id}` 仍需网关主 Bearer，详情链接不携带凭据。
- `/v1/status` 兼容返回 `tts_enabled: false` 与字符串 `tts_language: "zh-CN"`。旧 `[mobile]` 的 `tts_enabled`、`tts_command`、`language` 键会被忽略。Phase 2 的 `AUDIO_STREAM` 仍是预留的设备上行指令。

## 2. 四种统一状态机与默认灯语/震动指纹

| 状态 (`state`) | 状态码 (`state_code`) | 默认 RGB (`color_rgb`) | 灯语模式 (`breath_mode`) | 持续时长 (`duration_ms`) | 震动指纹 (`haptic_pattern`) | 触发场景 |
| :--- | :---: | :--- | :--- | :---: | :--- | :--- |
| `Running` | `0` | `[0, 122, 255]` (蓝) | `slow_breath` | `0` (持续) | `none` | 实验/Agent 后台正常执行 |
| `Done` | `1` | `[34, 197, 94]` (绿) | `solid` | `3000` (3 秒) | `double_short` | 训练完成或任务单轮结束 |
| `NeedApproval` | `2` | `[245, 158, 11]` (琥珀) | `fast_blink` | `0` (持续) | `rhythmic_long` | L3 高危动作挂起等待 HITL 审批 |
| `Error` | `3` | `[239, 68, 68]` (红) | `double_flash` | `0` (持续) | `triple_urgent` | GPU OOM、Loss NaN 或 Fail-Closed 中止 |

## 3. `PlanHash` 封签输入对象规范

L3 审批请求计算 `plan_hash` 时，**仅对不可变执行意图载荷**按 RFC 8785 (JCS) 进行规范化编码并计算 SHA-256（格式 `sha256:<64位小写hex>`）：

```json
{
  "version": "1.0",
  "session_id": "<会话 ID>",
  "tool_name": "<工具名>",
  "tool_input": { ... },
  "cwd": "<可选工作目录>",
  "options": ["<可选修复预案列表>"]
}
```

> **安全注意**：`timestamp`、`request_id`、`voice_brief`、`timeout_seconds` 等易变上下文**不参与** `PlanHash` 计算；决策回写时必须使用常量时间比对验证 `decision.plan_hash == request.plan_hash`，不一致则强制触发 `Fail-Closed` 拒绝。

## 4. 多 Agent 任务总线与委派契约（阶段一：契约与安全基线）

阶段一冻结了跨语言契约、配置模型与安全规则；阶段二已在 Core Gateway 落地 Agent 注册中心、任务队列、SQLite 幂等迁移（`agents` / `agent_tasks` / `agent_task_events` 表）、本地回环 Worker 协议、Mock adapter 与基础 MCP 工具（`list_agents` / `delegate_task` / `get_task_status` / `wait_task` / `cancel_task`）；阶段三已落地 DeepSeek Harness 原生 Agent adapter（Cordis 原生服务，不依赖外部 `dsh-hooks-claude-code`）。阶段五进一步落地人工 `/task` 执行 Agent 选择、`/to <agent> <指令>` 快捷入口、Antigravity/DSH MCP 进程 `AI_CONNECTOR_AGENT_ID` 注入、委派约定注入（DSH `systemPrompt` section / Antigravity 工作区规则）以及 Antigravity→DSH 跨 Agent 委派与父任务结果回传；协议 Schema 仍保持 `protocol_version = "1.0"` 且无新增必填字段。所有 Agent 间委派必须经由 Core Gateway 的本地 IPC / MCP API，不得通过飞书机器人互相 @，也不得绕过网关直接调用。契约与配置说明见 [docs/multi-agent-plan.md](../docs/multi-agent-plan.md)，运行时接口与演示方法见 [docs/multi-agent-runtime.md](../docs/multi-agent-runtime.md)，DSH adapter 见 [docs/dsh-agent-adapter.md](../docs/dsh-agent-adapter.md)。

> 阶段三的兼容扩展同样不改变 Schema 必填字段：adapter 回传任务事件时可携带可选 `metadata.suppress_card_projection=true`，网关仍完整落盘任务事件与推进状态，但跳过任务总线重复卡片投影；`/v1/events` 事件通知可携带可选 `metadata.suppress_card=true`，网关仍落盘事件审计（用于 adapter 的 `session_started` / `progress_update` 中间态），并跳过卡片推送。终态完成/错误事件默认不携带该标记，仍按既有规则推送唯一卡片。

> 阶段二对既有 Schema 的扩展均为**可选、追加式**，`protocol_version` 保持 `"1.0"`：`AgentTaskRecord` 增加 `session_id` / `card_message_id` / `timeout_seconds` / `client_request_id`；`AgentTaskEvent` 增加 `agent_id` / `session_id`；`ipc_event_notification` 增加 `agent_id` 与 `task_*` 事件类型；`ipc_approval_request.context` 增加 `agent_id`；`DelegationRequest` 增加 `session_id` / `client_request_id`。旧帧仍完全合法。

### 4.1 `common.schema.json` 新增公共类型

`common.schema.json` 以**追加式**扩展保持 `protocol_version = "1.0"` 向后兼容：

- `agent_id`：Agent 唯一标识，正则 `^[A-Za-z0-9][A-Za-z0-9._:-]*$`，最长 64 字符；
- `task_id` / `workspace_path` / `agent_capability`：任务唯一标识、工作区路径与能力标签；
- `agent_task_status`：`queued` / `running` / `waiting_approval` / `completed` / `failed` / `cancelled` / `timeout`；
- `task_error`：`code`、`message` 必填，可选 `fail_closed`、`retryable`；
- `source_kind` 追加 `agent_delegation`（任务总线来源）。

### 4.2 `AgentDescriptor`（`agent_descriptor.schema.json`）

必填字段：`protocol_version`、`agent_id`、`display_name`、`enabled`、`capabilities`、`workspace_roots`、`allowed_delegators`；可选 `description`、`remote_launch`、`created_at`、`updated_at`、`metadata`。`remote_launch` 仅允许声明启动方式与参数，`additionalProperties = false`，不得出现密钥/Token 字段。该描述符由 `config.toml` 的 `[[agents]]` 配置投影而来。

### 4.3 `DelegationRequest / TaskEnvelope`（`delegation_request.schema.json`）

必填字段：`protocol_version`、`task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`workspace_path`、`depth`、`instruction`、`timeout_seconds`、`created_at`；可选 `required_capabilities`、`context`、`metadata`。

Schema 级不变量：`depth = 0` 时 `parent_task_id` 必须为 `null`；`depth >= 1` 时 `parent_task_id` 必须为合法 `task_id`（根任务 `root_task_id = task_id`、禁止自委派、运行时 `depth <= delegation.max_depth` 等需由网关在接收时强制校验，详见多 Agent 方案文档）。

### 4.4 `AgentTaskRecord`（`agent_task_record.schema.json`）

必填字段：`protocol_version`、`task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`workspace_path`、`status`、`state`、`depth`、`created_at`、`updated_at`；可选 `instruction`、`started_at`、`finished_at`、`error`、`approval_request_id`、`result_summary`、`voice_brief`、`metadata`。

`status` 与统一 4 态状态机 `state` 的固定映射：

| 任务 `status` | 统一 `state` | 说明 |
| :--- | :--- | :--- |
| `queued` / `running` | `Running` | 排队或后台执行 |
| `waiting_approval` | `NeedApproval` | 挂起等待人类审批，必须提供 `approval_request_id` |
| `completed` | `Done` | 完成，必须有 `finished_at` |
| `failed` / `cancelled` / `timeout` | `Error` | 终态异常，必须有 `finished_at`；`failed` / `timeout` 还必须提供 `error` |

### 4.5 `AgentTaskEvent`（`agent_task_event.schema.json`）

必填字段：`protocol_version`、`event_id`、`event_type`、`task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`workspace_path`、`status`、`state`、`depth`、`timestamp`、`source`；可选 `severity`、`voice_brief`、`summary`、`error`、`approval_request_id`、`metadata`。

`event_type` 枚举：`task_created`、`task_started`、`task_progress`、`task_waiting_approval`、`task_completed`、`task_failed`、`task_cancelled`、`task_timeout`。终态事件与 `status` / `state` 强制一致；`task_waiting_approval` 必须携带 `approval_request_id`，`task_failed` / `task_timeout` 必须携带 `error`。

### 4.6 与既有 Event / Approval / 卡片的兼容约定

- `ipc_event_notification.schema.json` 追加**可选**任务关联字段：`task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`workspace_path`、`depth`、`task_status`；旧事件不带这些字段仍然合法；
- `ipc_approval_request.schema.json` 的 `context` 追加可选任务关联字段：`task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`depth`；审批仍由现有 Approval 引擎与 `Fail-Closed` 状态机裁定；
- 飞书四色卡片继续由统一 `state` 与 `voice_brief` 驱动；`AgentTaskEvent` 复用相同的 `state` / `severity` / `voice_brief` 字段，可直接投影到既有 Event 帧与卡片；
- **安全底线**：`L3` 高危动作只能由人类审批（`decided_by` 为 `human_mobile` / `human_hardware` / `human_cli`），Agent 不得写入审批决策；审批超时、断连、`PlanHash` 不一致一律 `Fail-Closed`。
- 阶段四 DeepSeek Harness 交互桥接**不新增必填协议字段**：权限审批复用 `ipc_approval_request`（`source=deepseek_harness_hook`、`context.agent_id=dsh`，超时/断连返回 `rejected`）；远程问答复用同一审批帧（`tool_name=ask_user_question`、`context.interaction_kind=ask_question`）并在 adapter 侧转换为 DSH `AskUserQuestionAnswer`；完成事件通过 `ipc_event_notification` 携带可选 `attachments` 与 `metadata.allowed_roots`（附件仍需网关 `attachment_guard` 审计）；`metadata.source` 与 `source_kind` 保持既有枚举，卡片来源标签统一显示为 `[DeepSeek Harness]`。

### 4.7 配置模型（`config.toml` 追加节）

- `[[agents]]`：`id`、`display_name`、`enabled`、`capabilities`、`workspace_roots`、`allowed_delegators`、`description`，可选 `[agents.remote_launch]`；缺省不声明任何 Agent；
- `[delegation]`：`enabled`（默认 `false`）、`default_agent`、`max_depth`（默认 `1`，范围 `0..8`）、`allowed_pairs`（`[[delegation.allowed_pairs]]` 的 `from_agent` / `to_agent`）、`task_timeout_seconds`（默认 `1800`）、`max_concurrent_tasks`（默认 `2`）、`max_children_per_parent`（阶段五新增，默认 `8`，范围 `1..64`，超出即 Fail-Closed 拒绝，用于阻断无限重试/扇出；旧配置缺省自动取默认值）；
- 未声明 `[agents]` / `[delegation]` 的旧配置完全兼容；新增节中禁止出现 `token`、`secret`、`password`、`api_key` 等密钥字段或明文私钥，凭据只能通过环境变量注入。

### 4.8 Codex App Server 执行适配器

- `AgentDescriptor.remote_launch.launcher` 追加 `codex_app_server`。Windows 首版使用 `id = "codex"`，复用现有回环 IPC、任务事件和四态映射。
- `POST /v1/codex/threads/register` 接收 [`codex_thread_registration.schema.json`](schemas/codex_thread_registration.schema.json) 定义的请求。需要本网关 Bearer 与操作者白名单。登记任务核对 App Server 返回的真实线程工作区并读取最近一次已完成的轮次，回复为既有 `{task, created}`，登记结果由任务事件投影到结果卡。相同操作者、工作区与线程的登记幂等。
- Codex 任务对已验证的原生线程使用 `AgentTaskRecord.session_id` 和 `AgentTaskEvent.session_id`，旧任务与未绑定任务保持原行为。结果卡的持久化 `conversation_id` 保存同一原生 `thread_id`。普通委派不能用自填 `session_id` 或 `metadata` 绑定 Codex 线程。
- Gateway 对同一任务只发起一次轮次投递。App Server 使用稳定的 `clientUserMessageId`，由队列 `clientUserMessageId`、历史 `userMessage.clientId` 或已确认的轮次 ID 核对。回执缺失时禁止用空队列推断未投递。取消只处理该任务匹配的排队项或轮次。

### 4.9 Codex 终态与原生交互

- `POST /v1/codex/turns/hint` 需要网关主 Bearer，接收 [Codex 轮次终态提示](schemas/codex_turn_hint.schema.json)，接受后返回 HTTP 202 和 `{"accepted":true}`。提示只触发后台核对。网关从 App Server 验证工作区、线程来源及轮次终态，从最终回复提取摘要与附件。`source_kind` 追加 `codex_hook` 和 `codex_app_server`。Codex 自动终态投影的 `session_id` 为线程 UUID、`metadata.codex_turn_id` 为轮次 UUID，同一对 UUID 只尝试自动推送一次。显式登记属于操作者主动请求。
- 经核实且操作者归属唯一的桌面终态卡，发卡成功后以飞书消息 ID 保存 `task_result` 映射。`harness=codex` 的 `conversation_id` 是原线程 UUID，桌面 Hook 卡的 `task_id` 指向对应的 `evt_codex_turn_…` 事件，任务总线卡仍指向原任务。回复使用飞书回复消息 ID 去重，不受审批超时限制。复用现有字段，无新增 IPC 输入。
- 独立 App Server 连接的 `item/commandExecution/requestApproval` 复用现有 L3 决策引擎。`session_id` 为线程 UUID。不可变 `tool_input` 保存命令及原生请求绑定信息，包括 `threadId`、`turnId`、`itemId`、连接生成的 `connection_id`、JSON-RPC `rpc_id`，以及经原生帧提供的权限上下文。只向发出请求的连接发送一次 `accept`、`decline` 或 `cancel`。
- `item/tool/requestUserInput` 使用同一 L3 通道，`tool_name=ask_user_question`、`context.interaction_kind=ask_question`。每张卡绑定一个原生问题 ID。网关收齐本请求的人工答案后，按原问题 ID 回填 `answers`。过期、断连、拒绝或封签不一致都取消整次回填。

- 可选能力 `codex_desktop_questions` 使用 Codex 自带的结构化 `agentMessage`（`delivery=async`、`questions`），没有挂起的 JSON-RPC 请求。复用既有 `ask_user_question` 请求帧，按线程、轮次、消息和题号生成幂等键，题目、选项与操作者均参与封签。只返回人工回答，不映射成命令或权限批准。使用带轮次前置条件的 `turn/steer` 或同线程普通续聊，不改变公开 IPC 字段。
- 在上述能力基础上显式追加 `codex_workspace_questions`，允许单一白名单操作者接收授权工作区中未登记的 Codex 桌面主会话问题。网关在读取题目及回填前复核原生来源、线程和工作区，已有投递记录的会话仍按原归属处理。沿用当前能力标签及审批帧，不增加 IPC 字段或放宽远程启动权限。

### 4.10 Codex 桌面同轮等待

`POST /v1/codex/questions/wait` 仅供持本网关主 Bearer 的本地 Codex 客户端使用。[等待请求](schemas/codex_question_wait.schema.json) 指定当前线程、工作区和整组第一题的完整标题。只能等待已启用桌面问答的未结束轮次。网关最多等 10 秒发现问题，随后绑定原生线程、轮次、消息和问题组，沿用该组原有截止时间。每组只接受一个等待者。此请求不会创建问题、代答或批准工具。

收齐并核验人工选择或文字后，HTTP 200 返回[按题目顺序排列的答案](schemas/codex_question_answer.schema.json)。同轮返回、`turn/steer` 和排队续聊互斥，交付后即使回执丢失也不重投。未发现问题、重复等待、已有本地输入、过期、断连、归属或封签失效均不返回答案。失败沿用 IPC 错误响应，客户端不得按默认选项继续。网关不提供历史答案查询。

## 5. 预留 BLE GATT Service & Characteristic UUID 表

为 Phase 2 随身微硬件（Seeed XIAO nRF52840 Sense / ESP32-S3）预留统一自定义 GATT UUID（基址 `a1c0xxxx-7f2e-4d1a-9b8c-2026a1c00000`）：

| 服务 / 特征名称 | UUID | 方向 | 对应指令 |
| :--- | :--- | :--- | :--- |
| AI-connector Control Service | `a1c00001-7f2e-4d1a-9b8c-2026a1c00000` | Service | — |
| Status & Feedback Char (`Write / WriteNR`) | `a1c00002-7f2e-4d1a-9b8c-2026a1c00000` | Downlink | `SET_STATUS` |
| Key Event Char (`Notify`) | `a1c00003-7f2e-4d1a-9b8c-2026a1c00000` | Uplink | `KEY_EVENT` |
| Audio Stream Char (`Notify`) | `a1c00004-7f2e-4d1a-9b8c-2026a1c00000` | Uplink | `AUDIO_STREAM` |
| Battery & Keepalive Char (`Read / Notify`) | `a1c00005-7f2e-4d1a-9b8c-2026a1c00000` | Uplink | `BATTERY_INFO` |

## 6. 跨语言黄金向量验证方法

任何语言的新实现（Python / Go / Rust）必须加载 `golden_vectors/jcs_plan_hash_v1.json` 并验证：
1. 对 `vectors` 中每一条 `input_json`，序列化输出与 `canonical_json` 逐字节一致，且 `sha256_hex`、`plan_hash` 完全匹配；
2. 对 `equivalence_pairs` 中键顺序和空白不同的成对输入，输出完全一致的 `canonical_json` 与 `plan_hash`；
3. 对 `invalid_cases` 中的 `NaN`、`Infinity`、超出 IEEE 754 安全整数范围、孤立 UTF-16 代理字符等非法输入均明确报错拒绝。
