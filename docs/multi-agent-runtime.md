# AI-connector 多 Agent 运行时

Core Gateway 管理任务队列、委派权限和审批。操作者可通过飞书 `/task` 选择 Agent，或用 `/to <agent> <指令>` 直接派发。Antigravity 通过 MCP 委派给 DeepSeek Harness，再用 `wait_task` 获取结果。

## 1. 组件与边界

- **AgentRegistry**（`gateway/agent_registry.py`）：把 `config.toml` 的 `[[agents]]` 投影为 `AgentDescriptor`，负责 Agent 启用状态、能力、工作区边界与委派方向校验；配置是唯一权威，未知/禁用 Agent 一律 Fail-Closed。
- **TaskRouter / AgentTaskManager**（`gateway/agent_task_manager.py`）：任务创建、父子继承、深度/环路检测、操作者白名单、并发与超时、长轮询、事件幂等、取消与卡片投影。
- **拉取式 Worker** 使用 `register → pull → ack → events` 流程。DeepSeek Harness 在 Cordis 中执行真实任务，`MockAgentWorker` 用于离线演示和自动化测试。
- **适配器抽象**（`gateway/agent_adapters.py`）：`AgentTaskAdapter`、`MockPollingAdapter`、`AntigravityPushAdapter`（包装既有推送桥，不改变现有卡片/完成推送）与 `AgentAdapterRegistry`（第三个 Agent 的声明式扩展点）。
- **本地回环与鉴权**：所有新端点复用现有 IPC 监听（`127.0.0.1` / Unix Socket）与 Bearer Token；不开放公网，不新增飞书机器人凭据。

## 2. 协议与 SQLite 变化

协议扩展均为可选追加字段，`protocol_version` 保持 `"1.0"`；旧 Event / Approval / Agent 帧仍合法。

- `AgentTaskRecord` 可选新增：`session_id`、`card_message_id`、`timeout_seconds`、`client_request_id`；
- `AgentTaskEvent` 可选新增：`agent_id`（上报者审计）、`session_id`；
- `ipc_event_notification` 可选新增 `agent_id`，并追加 `task_created` / `task_started` / `task_progress` / `task_waiting_approval` / `task_failed` / `task_cancelled` / `task_timeout` 事件类型；
- `ipc_approval_request.context` 可选新增 `agent_id`；`DelegationRequest` 可选新增 `session_id`、`client_request_id`。

SQLite 迁移全部幂等（旧库自动补齐，不丢历史数据）：

- `agents`：Agent 声明、能力/工作区/委派白名单、运行状态、`last_heartbeat_at`；
- `agent_tasks`：`task_id`、`parent_task_id`、`root_task_id`、`from_agent`、`to_agent`、`operator_id`、`workspace_path`、`status`、`state`、`depth`、`timeout_seconds`、`session_id`、`card_message_id`、`approval_request_id`、`error_json`、`result_summary`、`voice_brief`、`metadata_json`、`client_request_id`、`acknowledged_at`、`deadline_at` 等；主键 `task_id`、唯一约束 `(from_agent, client_request_id)`，队列/父子/根任务/超时/会话索引；
- `agent_task_events`：`event_id` 主键保证事件幂等，`agent_id` 记录上报者审计，按任务与 Agent 建索引；
- `feishu_card_sessions`：幂等补齐 `agent_id`、`channel_account`，旧记录默认保留 `antigravity` harness 与原字段；`agent_id` 记录 `/task` 选择的执行 Agent，支撑重启后的面板/结果卡片续聊。`channel_account` 仅为未来多通道账号预留，当前保持单飞书账号行为。

## 3. 配置

在 `[[agents]]` 中声明能力、工作区和允许的委派来源，在 `[delegation]` 中指定默认 Agent、授权方向、深度、超时和并发限制。`max_children_per_parent` 默认是 8，允许范围为 1 到 64。默认关闭委派。启用前备份配置并设置 `[remote_launch].allowed_operator_ids`，详见[配置示例](multi-agent-plan.md)。

默认/推荐 Agent id 为 `antigravity`（Antigravity 推送桥）与 `dsh`（DeepSeek Harness 原生 adapter）；历史配置的 `deepseek-harness` 与 `dsh` 在注册表中互为兼容别名（精确声明优先）。`/task` 启动卡片只展示 `[[agents]]` 中声明的 Agent 及启用状态/能力，默认选中 `[delegation].default_agent`。

## 4. 本地 IPC API

所有端点位于现有本地回环服务，除 `/healthz` 外均要求 `Authorization: Bearer <gateway token>`。请求体中的 `agent_id` 与可选 Header `X-AI-Connector-Agent-Id` 必须一致。

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/v1/agents` | 列出描述符、心跳与策略摘要 |
| POST | `/v1/agents/register` | `{agent_id, metadata?}` 注册/刷新在线状态 |
| POST | `/v1/agents/heartbeat` | 刷新心跳 |
| POST | `/v1/tasks/delegate` | 创建根任务/子任务；支持 `client_request_id` 幂等 |
| POST | `/v1/tasks/pull` | `{agent_id, wait_seconds?, max_tasks?}` 长轮询领取任务 |
| POST | `/v1/tasks/{task_id}/ack` | `{agent_id}` 确认接收 |
| POST | `/v1/tasks/{task_id}/events` | 幂等回传生命周期事件（需 `event_id`、`event_type`、`agent_id`） |
| POST | `/v1/tasks/{task_id}/cancel` | `{agent_id? , operator_id?, reason?}` 取消 |
| POST | `/v1/tasks/{task_id}/wait` | `{wait_seconds?, agent_id?}` 等待终态 |
| GET | `/v1/tasks/{task_id}` | 查询任务与事件流水 |

响应中的任务/事件 `task`、`event` 字段可直接通过 `protocol/schemas/agent_task_*.schema.json` 校验。

## 5. MCP 工具

MCP Server 读取环境变量 `AI_CONNECTOR_AGENT_ID`；设置后会把调用者身份写入相关请求（`notify_progress` 的 `agent_id`/metadata、`send_artifact` 的 `agent_id`、`request_remote_decision` 的 `context.agent_id`、任务工具请求）。安装器会为 Antigravity 工作区/全局 MCP 注入 `antigravity`，为 DSH Cordis MCP 注入 `dsh`（或 `--dsh-agent-id` 指定值）；未设置时既有工具行为保持兼容。新增工具：

- `list_agents`；
- `delegate_task`（`instruction` 必填；可指定 `to_agent`、`parent_task_id`、`workspace_path`、`operator_id`、`timeout_seconds`、`required_capabilities`、`client_request_id` 等）；
- `get_task_status`；
- `wait_task`；
- `cancel_task`。

## 6. 安全不变量

- L3 只能由人类审批：Agent 身份（请求体或 Header `agent_id`）提交 `/v1/approvals/{id}/decision`会被 403 拒绝；Agent 来源审批还拒绝非 `human_*` 的 `decided_by`。Agent 只能触发审批请求，不能写入审批决策。
- 委派必须同时命中 `[delegation].allowed_pairs` 与目标 Agent 的 `allowed_delegators`；父任务执行者才能继续委派。
- `depth = parent.depth + 1` 不得超过 `max_depth`；目标 Agent 若已在祖先链中出现则判定环路并拒绝；工作区必须位于目标 Agent 的 `workspace_roots` 内。
- 根任务必须由 `[remote_launch].allowed_operator_ids` 白名单内操作者发起；子任务原样继承 `root_task_id`、`operator_id`、`session_id`。
- 任务超时转为 `timeout / Error` 且携带 `error`（`task_timeout_fail_closed`）；重复事件按 `event_id` 幂等；终态任务禁止追加新事件。
- 每个父任务的直接子任务数量受 `max_children_per_parent` 限制（含终态子任务）；拒绝后返回 `delegation_limit_exceeded`，同一 `(from_agent, client_request_id)` 重放优先返回既有任务，避免无限重试/重试风暴；DSH 与 Antigravity 的 MCP 调用者身份由 `AI_CONNECTOR_AGENT_ID` 注入，未知/禁用/未授权目标一律 Fail-Closed。
- 子任务终态结果会写入父任务事件流水（`event_type=task_progress`，`metadata.child_task_id`）并更新父任务 `result_summary`；`GET /v1/tasks/{task_id}` 与 `wait_task` 响应附带直接 `children` 列表。调用方采用 **`wait_task` 轮询**（单次 0..30 秒）获取子任务终态，不引入回调通道：调用方无需暴露回调端点、不受网关重启影响，且结果同时可从父任务事件/`children` 读取。
- 推送型 Antigravity 根任务在任务记录 `metadata.execution_mode="push"` 中标记，不占用本地轮询 Worker 的并发名额，避免父子任务共用并发上限时相互阻塞；其任务事件通过 `suppress_card_projection` 交由既有 Antigravity 卡片链路展示，不重复推卡。
- 任务事件卡片通过 metadata 注入 `from_agent` / `to_agent` / `agent_id`，卡片详情展示 `Agent 路由: [from → to]` 与 `Agent: [agent_id]`；Antigravity 既有卡片与完成推送链路不变。

## 7. Mock Worker 演示方法

1. 准备一个**新**配置文件（不要直接覆盖现有配置；若改旧配置先备份），示例：

```toml
[[agents]]
id = "mock-agent"
display_name = "Mock Agent"
enabled = true
capabilities = ["code.edit"]
workspace_roots = ["D:/demo-workspace"]
allowed_delegators = []

[delegation]
enabled = true
default_agent = "mock-agent"
max_depth = 1
task_timeout_seconds = 60
max_concurrent_tasks = 2

[remote_launch]
enabled = true
allowed_operator_ids = ["ou_demo"]
```

2. 启动网关（终端 A，Mock 通道本地离线）：

```bash
uv run ai-conn gateway --config ./demo-config.toml --channel mock
```

3. 运行 Mock Worker（终端 B；`--once` 处理一个任务后退出，去掉 `--once` 持续运行；`--max-tasks 1 --wait-seconds 5` 可等待任务到来后退出）：

```bash
uv run ai-conn agent-worker --config ./demo-config.toml --agent-id mock-agent --once
# 或持续运行：
uv run ai-conn agent-worker --config ./demo-config.toml --agent-id mock-agent --heartbeat-seconds 5
```

4. 由白名单内的人类操作者使用未注入 Agent 身份的 MCP 客户端调用 `delegate_task`，指定 `to_agent="mock-agent"` 和 `operator_id="ou_demo"`。也可使用以下本地 IPC 示例。

```python
from ai_connector.config import load_config
from ai_connector.ipc_client import LocalIPCClient

client = LocalIPCClient.from_config(load_config("./demo-config.toml"))
created = client.delegate_task(
    {
        "instruction": "演示任务：输出 hello",
        "operator_id": "ou_demo",
        "workspace_path": "D:/demo-workspace",
    }
)
task_id = created["task"]["task_id"]
print(client.wait_task(task_id, wait_seconds=15))
```

Mock Worker 会回传 `task_started` 与 `task_completed`；指令包含 `FAIL` 时模拟 `task_failed`（Fail-Closed 错误码）。事件与任务可在网关事件卡片与 `state.db` 中查询。

## 8. 测试

自动化测试位于 `tests/test_agent_task_bus.py` 与 `tests/test_agent_launch_and_delegation.py`，覆盖 Mock Worker 端到端闭环、人工 `/task` 执行 Agent 选择与 `/to` 快捷入口、Antigravity 经 MCP 委派 DSH、父子结果回传与 `wait_task`、深度/环路/未授权目标/子任务上限阻断、幂等重放、卡片线程与网关重启恢复、鉴权/白名单、取消、并发上限、超时 Fail-Closed、MCP 新工具、SQLite 迁移、安装器身份与委派规则注入以及适配器扩展。全量验证命令：

```bash
uv run pytest -q
```

## 9. DeepSeek Harness 原生 Agent adapter

- `ai-conn install-dsh-plugin` 生成 `agent-adapter.mjs` 并合并 `cordis.patch.yml`。插件运行后创建 `task-sessions.json` 和 `adapter-status.json`。安装器仅在内容变更时备份并写入。
- adapter 以 `ctx.inject(["agents", "sessionController"])` 使用 DSH 原生服务：注册/心跳、长轮询拉取任务、以普通会话（不设置 `origin`）创建/恢复会话、按任务设置 cwd/preset/模型、投递 prompt、监听 `session/event` 与 `agent/status`/`agent/error` 并回传事件。
- 回传既有事件通知时 `source = "deepseek_harness_hook"`；`session_started` / `progress_update` 中间态带 `metadata.suppress_card=true` 仅落盘审计，终态 `task_completed` / `agent_error` 正常推卡并遵守既有任务摘要与 `<=40` 字短文本摘要 `voice_brief` 规则。
- Adapter 管理会话使用 `aiconn-task-` 前缀并持久化 `task_id ↔ DSH session_id` 映射；原生完成监听通过 `isAdapterOwnedSession` 跳过这些会话，任务事件通过 `metadata.suppress_card_projection=true` 避免任务总线重复投影卡片，保证每个终态只推一张卡且普通人类 DSH 会话行为不变。
- 支持 DSH 独立启动与网关被 Antigravity/DSH 托管：adapter 不 spawn/kill 网关，外部已存在网关由自启插件 attached 复用；DSH/网关重启后自动重注册、恢复运行中映射任务；任务取消/超时会在本地核对并调用 `sessionController.cancel`。
- 安全边界不变：本地回环 + Bearer Token、单飞书机器人、L3 只能由人类审批、配置零明文密钥、不读写 `.credentials.yaml`、不修改 DSH 安装目录；权限审批超时/断连 Fail-Closed，问答离线/超时回退本地，附件经网关 `attachment_guard` 审计（详见 [dsh-agent-adapter.md](dsh-agent-adapter.md)）。

## 10. Windows Codex 执行适配器

声明 `id="codex"` 与 `launcher="codex_app_server"` 后，`/task` 和 `/to codex` 可在白名单工作区启动 Codex。已有的桌面线程可用 `ai-conn codex-register` 登记并通过结果卡续聊。配置、取消边界和实机复测见 [Windows Codex 执行适配器](codex-agent-adapter.md)。

## 11. 下一阶段接口

1. **DSH 审批撤回与交互增强（阶段四已完成基础桥接）**：审批/问答/完成卡片续聊/附件桥接已落地；后续可增加审批请求被 DSH 中止时的发起方撤回 IPC（仍禁止 Agent 批准）与飞书原生表单控件。
2. **任务与审批/卡片深度联动**：将 `task_waiting_approval` 与 `approval_request.context.task_id` 自动关联，卡片按钮直接驱动任务状态；补齐取消按钮与等待审批恢复。
3. **更细粒度租约/心跳超时**：当前 `pull` 后任务保持 `running` 直至终态或超时，后续可加入可续租 lease 与 worker 失联重排策略。
4. **可观测性与运维**：任务列表/审计查询 CLI、doctor 检查项、配置备份合并与回滚演练。
