# DeepSeek Harness 原生 Agent adapter

Windows 用户可从仓库根目录双击 `setup.cmd`，只勾选 DeepSeek Harness。安装后重开客户端，并按本文检查插件与 Adapter 状态；Mock 不验证飞书实发。使用 [Windows 共享网关](windows-shared-gateway.md) 时，只让独立监管器负责启动网关，保留 DSH 的 Cordis 执行适配器。

DeepSeek Harness（DSH）通过 Cordis 原生服务注册到 Core Gateway，负责拉取任务、创建或恢复会话、回传结果和处理取消。权限审批、远程问答、完成卡片续聊和结果附件都使用原生接口。外部 Hooks 桥接包只在显式启用时挂载。

## 1. Cordis 接口与版本

以下接口在 DSH 桌面版 `0.3.0-rc.2` 验证过。

- 会话管理
  - `ctx.agents.create(options)` / `ctx.agents.resume(options)`：底层 Agent 工厂入口；`sessionController.create` / `resolveAgent` / `prompt` 内部会调用它们并负责 preset 组合与 Session 持久化。`ctx.agents.get(sessionId)` 取当前活动 Agent，`agent.session` / `agent.status` / `agent.model.select()` / `agent.cancel()` 可用。
  - `ctx.sessionController.create({ sessionId?, workspaceId?, cwd?, agentPreset? })`：创建普通会话并返回 `{ sessionId, agentPreset? }`；**不设置 `origin`**（即普通会话，不落入 subagent 路由）。注意：显式 `sessionId` 只在同名会话仍为空白且目录/preset 可复用时复用，已开始过回合的同名会话会新建其他 ID，因此 adapter 必须持久化返回的真实 `sessionId` 并通过 `prompt` 恢复旧会话。
  - `ctx.sessionController.prompt({ requestId, sessionId, mode, content, clientTimeZone? }, signal)`：会先解析/恢复会话再接纳 prompt；返回 `{accepted:true}` 只表示入队接纳，**不代表执行完成**；同一 `requestId` 重试幂等。
  - `ctx.sessionController.cancel({ sessionId })`：仅对当前已附加的活动 Agent 生效（冷会话返回 `session/not-found`），取消当前回合并保留 pending inbox。
  - `ctx.sessionController.resolveAgent(sessionId)`：恢复/解析普通会话，返回 `{agent}` 或结构化 `{error}`（如 `session/not-found`、`session/writer-held`）。
- 会话事件监听：Host 侧使用 `ctx.on('session/event', (session, event) => ...)`、`ctx.on('agent/status', ({agent,status}) => ...)`、`ctx.on('agent/error', ({agent,error}) => ...)`；`sessionController.observeEvent({address:{kind:'session',sessionId}}, signal)` 与 `wait` 也可用，但本 adapter 采用 Host 事件监听以零额外订阅资源。
- 权限审批与问答（0.3.0-rc.2 核实）：
  - `approval/request`（waterfall）：监听签名 `(req: ApprovalRequestEvent, next) => Promise<ApprovalOutcome>`，`ApprovalOutcome = 'allowed-once' | 'rejected' | 'cancelled' | 'unavailable'`；`ApprovalRequestEvent` 含 `agent/toolName/callId?/reason?/displayReason?/signal?`。DSH `ApprovalService` 在分发 waterfall **之前**已经按会话 `approval/policy` 处理 `never`（直接 `rejected`），监听层无法绕过。
  - `user-questions/request`（waterfall）：监听签名 `(request: AskUserQuestionRequestEvent, next) => Promise<AskUserQuestionAnswer>`；`request.questions[]` 含 `id/question/detail?/header?/options?/multiSelect?/intent?`，`wait?: { callId, timed? }`；答案结构 `{ answers: [{ id, selected: string[], custom?: string }] }`。
  - 服务能力：`ctx.approval.setPolicy(agent, 'ask' | 'never')` 写入会话级策略；`ctx.userQuestions.answer(agent, callId, answer)` 可向 timed 工具调用结束后转为 `continued` 的问题补发迟到答案。
- 限制与约束：
  - `sessionController` 只在 web/desktop 等组合中挂载，headless 模板默认不挂载；adapter 通过 `ctx.inject(["agents", "sessionController"], ...)` 在服务就绪后启动，服务缺失时不会崩溃。
  - `prompt` 的 `content` 使用 `{type:'text', text}` 块；prompt 接纳后仍需监听 `agent/status`/`session/event` 判断回合结束与错误。
  - 运行中会话在 DSH 进程意外退出后恢复时，旧回合可能记录为 `interrupted`；adapter 会将其视为可续跑状态并重新投递原任务指令。
- 已核实版本差异风险：`0.2.x` 与 `0.3.x` 的 `sessionController` 方法签名与 Session 事件形状存在演进；升级 DSH 后请先运行离线生成器测试与真实 DSH 冒烟（见第 6 节）。

## 2. Adapter 资产与 Cordis 挂载

通过项目安装器生成（禁止手动修改用户 `cordis.patch.yml`，修改前自动创建时间戳备份）：

```powershell
uv run ai-conn --help
uv run ai-conn install-dsh-plugin --dsh-agent-id dsh
# 如需暂不启用 adapter（保持旧版仅网关/MCP 托管区块）：
uv run ai-conn install-dsh-plugin --no-agent-adapter
```

生成资产位于 `~/.ai-connector/dsh/`：

| 文件 | 说明 |
| :--- | :--- |
| `gateway-autostart.mjs` | 自启网关，监听普通会话完成事件并跳过 adapter 接管的会话（`isAdapterOwnedSession`） |
| `agent-adapter.mjs` | 原生 Agent adapter Cordis 插件（零第三方 npm 依赖，复用 `gateway-autostart.mjs` 的摘要/IPC 工具） |
| `task-sessions.json` | 运行期持久化的 `task_id ↔ DSH session_id` 映射（零密钥、无 prompt/摘要正文） |
| `adapter-status.json` | 零隐私运行态探针（注册状态、活跃任务数、已处理数、最近错误分类） |
| `runtime-status.json` | 网关自启插件运行状态 |
| `hooks.json` / `package.json` | 可选 Hooks 桥接配置与 ESM 包元数据 |

默认安装会在 `cordis.patch.yml` 托管区块中加入以下条目。

```yaml
- id: ai-connector-agent-adapter
  name: "<assets>/agent-adapter.mjs"
  config:
    agentId: "dsh"
    pollWaitSeconds: 5.0
    heartbeatSeconds: 10.0
    enabled: true
    configPath: "<config.toml>"
```

- 重复安装时，内容未变的文件保持原样。修改前会自动创建 `*.bak.<timestamp>` 备份，并保留 Cordis 的用户条目和 `!!js` 表达式。
- `--uninstall` 只移除指定 profile 的托管区块，保留可能由其他 profile 共用的插件文件和会话映射。
- 不写入飞书/LLM/Token 密钥，不读取不改写 `.credentials.yaml`，不修改 DSH 安装目录。
- 旧版仅挂载网关与 MCP 的配置在 `inspect_dsh_integration` 中仍判定为 `ok`（仅提示可重装启用 adapter）。

## 3. Agent 声明与配置

adapter 使用配置中的 `[[agents]]` 声明注册；未声明/禁用的 Agent 会被网关 Fail-Closed 拒绝，adapter 会持续重试心跳但不会崩溃。最小示例（修改 `~/.ai-connector/config.toml` 前先做时间戳备份，且禁止写入明文密钥）：

```toml
[[agents]]
id = "dsh"                              # 默认 dsh；旧配置 deepseek-harness 由注册表别名兼容
display_name = "DeepSeek Harness"
enabled = true
capabilities = ["code.edit"]
workspace_roots = ["D:/projects"]
allowed_delegators = []

[delegation]
enabled = true
default_agent = "dsh"
max_depth = 1
max_children_per_parent = 8
task_timeout_seconds = 1800
max_concurrent_tasks = 2

[remote_launch]
enabled = true
allowed_operator_ids = ["ou_你的open_id"]
```

- 单个飞书机器人配置保持不变；Agent 间委派仍只走网关 API/MCP，不通过飞书互 @。
- 安装器会为 Cordis 托管的 Stdio MCP 进程注入 `env.AI_CONNECTOR_AGENT_ID=<dsh_agent_id>`（默认 `dsh`），使 `delegate_task` 等工具自动携带调用者身份；旧配置未注入该变量时 MCP 工具保持兼容。网关注入的 prompt 开头会带 `[AI-connector 任务上下文]` 块（`task_id` / `parent_task_id` / `root_task_id` / `agent_id` / `depth`），DSH 可在委派子任务时把 `task_id` 作为 `parent_task_id`。
- DSH 自启插件通过 Cordis `systemPrompt` 注册 `ai-connector:agent-delegation` section（与 Antigravity 规则文件共享同一委派约定文本），说明 `list_agents` / `delegate_task` / `wait_task` 用法、可用目标与 `max_depth`/`max_children_per_parent`、L3 人类审批边界以及子任务结果回传方式。
- 单任务可通过任务 `metadata` 覆盖 preset/模型：`{"dsh": {"preset": "...", "provider": "...", "model": "...", "reasoning_effort": "..."}}`（也兼容 `dsh_preset` / `dsh_provider` / `dsh_model` / `dsh_reasoning_effort` 平铺字段）。
- 会话归属由 DSH 原生工作区决定：adapter 先用 `ctx.workspaceRegistry` 按任务 `workspace_path` 复用/创建 DSH 工作区（任务 `metadata.workspace_name` / `metadata.project_name` 或 `metadata.dsh.workspace_title` 作为新建标题），再以 `workspaceId` 调用 `sessionController.create`，因此新对话会直接归入该工作区，不再落在“未分组”。若任务 `metadata` 携带 `dsh.workspace_id` / `dsh_workspace_id` / `workspace_id`（例如 `/task` 选中了既有 DSH 工作区），adapter 会校验路径一致后直接复用该工作区；`workspaceRegistry` 缺失时回退旧版 `cwd` 建会话。preset 通过 `sessionController.create(..., agentPreset)` 设置，模型通过 `agent.model.select()` 写入会话级选择（不修改全局默认模型）。
- adapter 每次心跳在 `metadata.workspaces` 上报 DSH 原生工作区快照（最多 30 个，仅 `id` / `title` / `path`），网关据此在飞书 `/task` 卡片中按所选 Agent 展示工作区；选中 Antigravity 项目但尚未在 DSH 登记时，卡片会标注“将创建 DSH 工作区”，首次下发由 adapter 自动创建同名工作区。
- 交互桥接开关由 `ai-conn install-dsh-plugin` 写入 Cordis adapter 配置（缺省值向后兼容旧安装；未出现的键按默认值处理）：

```yaml
    - id: ai-connector-agent-adapter
      config:
        # 权限审批桥接（approval/request → 网关 L3 审批卡片）
        approvalBridge: true
        approvalTimeoutSeconds: 300.0
        approvalScope: "all"                 # all=所有 DSH 会话；delegated=仅 adapter 委派任务会话
        delegatedApprovalPolicy: "inherit"   # inherit=尊重 DSH 会话策略；ask=委派任务显式设置为 ask
        # 远程问答桥接（user-questions/request → 飞书问题卡片）
        questionBridge: true
        questionTimeoutSeconds: 60.0         # 超时/离线自动回退本地 DSH 交互
        continuedQuestions: true             # 支持 timed/continued 问题的迟到回答
        continuedQuestionTimeoutSeconds: 1800.0
        # 结果附件自动推送
        attachments: true
        maxAttachments: 3
```

对应 CLI 开关（不修改已有 `config.toml`，仅重新生成资产并带时间戳备份 `cordis.patch.yml`）：

```bash
uv run ai-conn install-dsh-plugin --dsh-agent-id dsh \
  --approval-timeout 300 --approval-scope all --delegated-approval-policy ask \
  --question-timeout 60 --continued-question-timeout 1800
# 关闭对应能力：
uv run ai-conn install-dsh-plugin --no-approval-bridge --no-question-bridge --no-attachments
```

## 4. 任务执行协议与生命周期

adapter 全部通过本地回环 IPC + Bearer Token 与 Core Gateway 通信（不新增飞书凭据、不开放公网）：

1. `POST /v1/agents/register` → `POST /v1/agents/heartbeat`（周期心跳；网关重启后自动重注册）；
2. `POST /v1/tasks/pull` 长轮询领取 queued 任务（受网关 `max_concurrent_tasks` 与 adapter 本地并发上限约束）；
3. `POST /v1/tasks/{task_id}/ack` 确认；
4. 解析/创建 DSH 原生工作区后，以确定性会话 ID `aiconn-task-<task_id>` 调用 `sessionController.create({sessionId, workspaceId})`（普通会话，不设置 `origin`，会话自动挂到该工作区）；若映射中已有会话则 `resolveAgent` 恢复并续跑；
5. 投递 `sessionController.prompt`（`requestId` 唯一，幂等）；
6. 监听 `agent/status` / `agent/error` / `session/event` 判断回合结束、错误或中断；
7. 回传任务总线事件 `task_started` / `task_progress` / `task_completed` / `task_failed` / `task_timeout`（带 `metadata.suppress_card_projection=true`，避免任务总线重复推卡）；
8. 同步回传既有事件通知（`source = "deepseek_harness_hook"`，`event_type` 为 `session_started` / `progress_update` / `task_completed` / `agent_error`）：
   - 中间态 `session_started` / `progress_update` 携带 `metadata.suppress_card=true`，仅落盘审计，跳过卡片推送；
   - 终态 `task_completed` / `agent_error` 正常推卡，摘要规则复用既有 `📋 **任务摘要**` 提取与 `<=40` 字短文本摘要 `voice_brief` 规则；
9. 取消/超时：adapter 周期查询任务状态并核对 `deadline`（`created_at + timeout_seconds`）；发现网关已取消/超时或本地超时，调用 `sessionController.cancel` 中止活动回合并停止跟踪，不对终态任务追加完成卡；任务超时按 Fail-Closed 上报 `task_timeout`；
10. 网关重启：心跳/拉取/事件回传自动重连重试，映射保持有效；DSH 重启：启动时读取 `task-sessions.json` 中 `status=active` 的任务，向网关核对后恢复会话并续跑（旧回合 `interrupted` 会重新投递原指令）。

### 4.1 映射文件

`task-sessions.json` 仅保存任务路由元数据（不含 prompt/结果正文/密钥）：

```json
{
  "version": 1,
  "tasks": {
    "task_xxx": {
      "task_id": "task_xxx",
      "session_id": "aiconn-task-task_xxx",
      "agent_id": "deepseek-harness",
      "workspace_path": "...",
      "status": "active|completed|failed|cancelled|timeout",
      "phase": "creating|prompting|running|terminal",
      "start_seq": 3,
      "prompt_request_id": "aiconn-..."
    }
  }
}
```

### 4.2 防止重复推卡（Ownership / Dedupe）

- **会话归属**：adapter 管理的任务会话统一使用 `aiconn-task-` 前缀并写入映射；`gateway-autostart.mjs` 的原生完成监听在 `agent/error` 与 `agent/status` 入口调用 `isAdapterOwnedSession(agent)`，命中前缀或映射中的 `session_id` 即跳过，因此人类普通 DSH 会话仍保持原有推送行为。
- **任务总线去重**：adapter 回传的任务事件带 `metadata.suppress_card_projection=true`，`AgentTaskManager` 仍落盘状态事件但不再额外投影卡片。
- **中间态通知去重**：`/v1/events` 中间态帧带 `metadata.suppress_card=true`，网关仅落盘审计，跳过卡片推送。
- **终态唯一卡**：完成/错误卡片只由 adapter 的 `deepseek_harness_hook` 终态通知推送一次；若网关已将任务判为取消/超时，adapter 不会补推完成卡。

### 4.3 权限审批桥接（`approval/request`）

- adapter 以 `prepend: true` 注册 `approval/request` waterfall，将请求转为网关 `POST /v1/approvals?wait=true` 的 L3 审批（`source=deepseek_harness_hook`，`context.agent_id="dsh"`、工具名/原因/工作目录/任务路由写入卡片）。
- 人工在飞书点击批准 → 网关返回 `allow` → adapter 返回 `'allowed-once'`；拒绝、超时、通道断连、网关不可达一律返回 `'rejected'`（Fail-Closed）。DSH `signal` 中止时返回 `'cancelled'`。
- **Agent 不能自行批准**：adapter 只提交审批请求，不调用决策接口；网关对带 Agent 身份或 `context.agent_id` 的审批只接受 `human_*` 决策来源，Agent 直接写决策会被 403 拒绝。
- **尊重 DSH 策略**：DSH 服务自身先处理 `approval/policy = never` 并返回 `rejected`，不会进入本监听。`delegatedApprovalPolicy = "ask"` 时，adapter 在创建/恢复委派任务会话后调用 `ctx.approval.setPolicy(agent, "ask")`；默认 `inherit` 不改动会话策略。
- `approvalScope = "delegated"` 时仅接管 adapter 管理的任务会话（`aiconn-task-*` 前缀或 `task-sessions.json` 中记录的 session），其余会话调用 `next()` 交回本地 DSH UI。
- 注意：默认 `all` + `prepend` 为“手机优先”，被接管的审批请求不会再弹出本地 DSH 审批 UI；若希望人在电脑前时保留本地弹窗，可设置 `approvalScope = "delegated"` 或 `--no-approval-bridge`（修改后需重新安装并重启 DSH）。

### 4.4 远程问答（`user-questions/request`）

- adapter 以 `prepend: true` 注册 `user-questions/request` waterfall，把 DSH 的问题、选项、`detail`、`multiSelect` 转成网关 `tool_name=ask_user_question`、`interaction_kind=ask_question` 的飞书问题卡片（`source=deepseek_harness_hook`）。
- 单题且非多选：卡片渲染最多 6 个快捷选项按钮；点击按钮回传 `selected_option`。直接回复卡片文本作为自定义答案。
- 多题/多选：卡片详情给出逐行作答或 JSON 说明；adapter 优先解析 `{"answers":[...]}`，否则按问题顺序逐行匹配选项标签（多选用逗号分隔）或作为 `custom` 文本，最终输出严格符合 `AskUserQuestionAnswer` 结构。
- **本地回退**：网关离线、审批超时、用户取消或答案无法解析时调用 `next()`，回退 DSH 本地问答交互，避免阻塞。网关超时由审批卡片的 Fail-Closed 超时触发。
- **continued question**：当 `request.wait.callId` 存在且 `continuedQuestions=true` 时，网关审批卡片使用更长的 `continuedQuestionTimeoutSeconds`。DSH 前台等待窗口结束后监听立即让出（`askTimed` 正常返回 `{pending:true, callId}`），后台继续等待卡片；用户在 DSH 超时后点击/回复的答案通过 `ctx.userQuestions.answer(agent, callId, answer)` 送回同一会话。

### 4.5 完成卡片续聊（`feishu_card_sessions`）

- 网关 `info_generator` 将 `source ∈ {antigravity_hook, deepseek_harness_hook}` 的 `task_completed` / `agent_error` 事件统一渲染为 `interaction_kind = "task_result"`，并附带“直接回复本卡片消息即可继续下发后续任务”的回复提示；Antigravity 行为不变。
- `approval_engine` 对上述来源的终态事件回调 `task_launcher`；DeepSeek Harness 卡片写入 `feishu_card_sessions`：`harness="dsh"`、`agent_id="dsh"`、`conversation_id=<DSH session>`、`workspace_path` 取自 `metadata.cwd/allowed_roots`，`card_kind="task_result"`。
- 用户回复该卡片时，`RemoteTaskManager.handle_reply_text` 识别 `harness="dsh"`，通过 Core Gateway 任务总线创建根任务（`metadata.dsh.session_id=<DSH session>`，`session_id=<DSH session>`），由 adapter 拉取并 `resolveAgent` **续跑同一 DSH 会话**（不新建 `aiconn-task-*` 会话）。目标 Agent 解析顺序：卡片 `agent_id`（若非 `dsh`）→ `dsh` → `[delegation].default_agent` → 唯一启用的已声明 Agent；均不可用时返回明确告警而不崩溃。
- 续聊要求 `[remote_launch].enabled=true` 且回复操作者在 `allowed_operator_ids` 内，同时 `[delegation].enabled=true` 且声明了 DSH Agent（修改配置前先备份）。
- 同一 DSH 会话的映射在任务运行期间标记 `active`，原生完成监听跳过这些会话避免重复推卡；任务终结后映射转为终态，后续用户在桌面端直接继续该会话仍可收到原生完成卡片。

### 4.6 结果附件自动推送

- 原生完成监听与 adapter 终态通知都从最终助手回复中提取最多 **3** 个工作区/`artifacts`/`Artifact` 目录内真实存在的图片或文档引用（支持 Markdown 链接/图片、HTML、反引号、引号、绝对路径与相对路径）、去重并解析真实路径。
- 仅做路径存在性、扩展名与目录边界过滤；敏感文件名/私钥后缀/危险目录黑名单、体积上限、`privacy_mode=blind` 外发拦截仍统一由 Core Gateway 的 `attachment_guard` 审计执行，结果写入卡片附件说明。
- 允许根目录通过事件 `metadata.allowed_roots` 传给网关；adapter 额外支持任务 `metadata.artifact_roots` / `metadata.dsh.artifact_roots`，并自动纳入工作区下已存在的 `artifacts` / `Artifact` / `.artifacts` 子目录。

### 4.7 事件去重、来源标签、超时与断连

- 原生完成监听按 `agentId + 回复 seq + 错误标志` 去重，并串行化 HTTP 事件上报避免乱序；adapter 通知带稳定 `event_id` 重试，网关 409 视为已送达。
- 卡片来源标签统一为 `[DeepSeek Harness]`（`source=deepseek_harness_hook`）；`metadata.agent_id` 记录配置的 DSH Agent id（原生监听）或任务目标 Agent（adapter 任务），供审计与卡片展示。
- 审批卡片超时/断连 Fail-Closed；问题卡片超时/离线回退本地；问题卡片取消或无法解析同样回退本地。网关审批引擎的等待超时与本地 adapter 等待超时互为兜底。

## 5. 两种运行方式与托管边界

- **DSH 独立启动 / 外部网关已在线**：`gateway-autostart.mjs` 探活 `/healthz` 后进入 `attached` 模式，adapter 只通过 IPC 通信；两者都不会启动或终止外部已存在的网关进程（`dispose()` 只清理自身启动的子进程）。
- **网关被 Antigravity/DSH 托管**：`gateway-autostart.mjs` 在无外部网关时拉起 Core Gateway 子进程并保活；adapter 通过重试等待网关就绪，网关重启后自动重新注册与拉取。
- adapter 自身不 spawn/kill 网关，因此不存在误杀外部网关的路径。

## 6. 测试

- 生成器与安装器测试：`tests/test_dsh_plugin.py`、`tests/test_dsh_agent_adapter.py`（adapter 文件生成、时间戳备份、零密钥、Cordis 托管区块、`node --check`、向后兼容 inspect、可选禁用、附件提取边界与原生事件附带附件）。
- 网关任务闭环测试（MockChannel + 真实 Core Gateway IPC）：`tests/test_dsh_agent_adapter.py` 覆盖 Success / Error / Cancel / DSH 进程重启续跑 / 原生监听去重与 source 校验；`tests/test_agent_task_bus.py` 覆盖 `suppress_card` / `suppress_card_projection` 审计落盘与免重复推卡。
- 交互桥接测试
  - `tests/test_dsh_agent_adapter.py`（Node harness + 真实网关 + MockChannel）：审批允许/拒绝/超时/网关断连/通道断连、`delegatedApprovalPolicy=ask`、单题选项+自定义与多题多选结构化问答、问答离线/超时本地回退、continued 问答经 `userQuestions.answer` 回传、既有 DSH 会话续跑、附件提取与网关敏感/越界审计；
  - `tests/test_dsh_gateway_interactions.py`：DSH 完成事件 `task_result` 与回复提示、`feishu_card_sessions` 的 `harness=dsh/agent_id=dsh` 映射、卡片回复创建续聊根任务、Antigravity 回归、未声明 Agent 时的安全告警。
- 真实 DSH 冒烟测试默认跳过。运行前将 `DSH_NODE_EXECUTABLE` 设为可执行的 Node 或 DSH Electron 程序路径，将 `DSH_INSTALL_DIR` 设为包含 `lib/bin.js` 的 DSH 包目录。

```powershell
$env:AI_CONNECTOR_RUN_DSH_SMOKE = "1"
uv run pytest -q tests/test_dsh_agent_adapter_real_smoke.py -s
```

真实冒烟使用临时 `DSH_HOME/profiles/smoke`（web 模板）、临时工作区、本地 Mock Messages SSE 服务与临时 MockChannel 网关，验证：提交任务→真实 DSH 创建普通会话→执行→事件回传→Done；Mock LLM 500 → Error/Fail-Closed；运行中杀掉 DSH 并用同一 `DSH_HOME` 重启→adapter 映射续跑→Done；`test_real_dsh_interaction_bridge` 进一步用 Mock LLM 的 `tool_use` 驱动真实 DSH 的 `pwsh` 沙箱升级审批（`approval/request`）、`ask_user_question`（`user-questions/request`）、完成回复图片附件推送，以及飞书完成卡片回复经任务总线续跑同一 DSH 会话。测试不读写用户真实凭据文件，也不修改安装目录。

若本机无法运行真实 DSH，可按下述手动步骤验证：

1. 准备含已声明 `[[agents]]` 与 `[delegation].enabled=true` 的测试 `config.toml` 并启动 `uv run ai-conn gateway --config <cfg> --channel mock`；
2. 执行 `uv run ai-conn install-dsh-plugin --dsh-agent-id dsh` 后重启 DSH 桌面端（或使用隔离 `DSH_HOME` 的临时 web profile）；
3. 确认 `~/.ai-connector/dsh/adapter-status.json` 中 `registered=true`，`ai-conn status` 显示声明的 Agent 在线；
4. 通过 MCP `delegate_task`（`operator_id` 使用 `allowed_operator_ids` 内 ID、`workspace_path` 位于 `workspace_roots`）提交任务；
5. 观察 `ai-conn` 事件卡片/`state.db` 任务事件与 `task-sessions.json` 映射；任务运行中重启 DSH，确认映射 `status=active` 的任务在重启后继续并最终 `completed`，且只收到一张完成卡片。

完整回归命令：

```bash
uv run pytest -q
```

## 7. 下一阶段待办

1. 审批请求被 DSH 中止（`signal` abort）时，当前 adapter 返回 `cancelled`，但网关挂起审批单只能等到自身超时后刷新；后续可增加“仅发起方可撤回”的审批撤回 IPC（仍禁止 Agent 批准）。
2. 更细粒度租约/心跳失联重排与多 DSH 实例归属策略。
3. 远程问答卡片对超长多题/多选的结构化输入仍以文本/JSON 为主，后续可扩展飞书原生表单控件。
