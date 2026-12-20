# 飞书应用配置与真机联调操作清单

本清单用于在 **Local-First（无公网 IP、无需第三方 OAuth 账号绑定）** 前提下，5 分钟内跑通 `AI-connector` 与手机飞书双向交互卡片联调。

---

## 一、飞书开放平台应用与权限配置

1. **创建企业自建应用**
   - 登录 [飞书开放平台](https://open.feishu.cn/app) -> **强烈建议单独注册仅自己使用的“个人独立测试团队”**（避免挂靠学校或公司企业组织，消除第三方组织审计顾虑）-> 创建**企业自建应用** -> 开启**机器人**能力。
   - 在**凭证与基础信息**页获取 `App ID` 与 `App Secret`。
2. **开通所需权限（Permissions）**
   - `im:message`（获取与发送单聊、群组消息）
   - `im:message:send_as_bot`（以应用身份发消息）
   - `im:message.p2p_msg:readonly` / `im:message.group_at_msg:readonly`（接收用户直接回复卡片的文本消息）
   - `im:resource`（获取与上传图片或文件资源，用于向手机推送图表、截图和文本文档等结果）
3. **配置事件与回调（必须选“长连接”）**
   - 进入**事件与回调 -> 事件配置**：订阅方式选择 **使用长连接接收事件**（WebSocket，无需公网域名或内网穿透）。
   - 添加事件：`im.message.receive_v1`（接收消息）。
   - 进入**事件与回调 -> 回调配置**：订阅方式同样选择 **使用长连接接收回调**，添加回调：`card.action.trigger`（卡片回传交互）。
4. **发布应用并获取目标 `receive_id`**
   - 在**版本管理与发布**中创建版本并申请发布（个人/实验室测试群可即时审批通过）。
   - 将机器人拉入你的实验室通知群（获取 `chat_id`，如 `oc_xxx`），或直接使用你自己的 `open_id`（如 `ou_xxx`）。

---

## 二、本地环境变量与配置文件准备

> **安全铁律**：严禁将 `App Secret` 明文写入 `config.toml`，仅在当前终端会话通过环境变量注入。

### 1. 初始化本地配置与 SQLite 数据库
```powershell
uv run ai-conn init
```

### 2. 编辑 `~/.ai-connector/config.toml` 的 `[mobile]` 段
```toml
[mobile]
provider = "feishu"
feishu_app_id_env = "AI_CONNECTOR_FEISHU_APP_ID"
feishu_app_secret_env = "AI_CONNECTOR_FEISHU_APP_SECRET"
feishu_receive_id = "oc_你的群chat_id或ou_你的open_id"
feishu_receive_id_type = "chat_id" # 若填 ou_ 开头请改为 "open_id"
feishu_domain = "https://open.feishu.cn"
# 隐私分级（默认 strict 本地强脱敏，严禁外发代码正文与密钥明文）
# 可选 "blind"（盲推：飞书仅收审批编号、风险等级与 PlanHash）或 "debug"（调试-仍脱敏密钥）
privacy_mode = "strict"
# 可选：搭配 Tailscale / 本机回环查看完整明文详情页（使用带网关主 Bearer 的 HTTP 客户端访问）
detail_web_base_url = "" # 例如 "http://127.0.0.1:19780" 或 "https://my-node.tailnet.ts.net"
```

> **隐私分级建议**：
> - 日常非涉密开发：保持默认 `privacy_mode = "strict"`，所有 API Key/Token/私钥/用户家目录路径会自动抹除，代码编辑类工具仅发送文件名与字符规模，绝不发送源码与 Diff。
> - 未发表顶会论文 / 实验室涉密项目：切换 `privacy_mode = "blind"`，并配合 Tailscale 配置 `detail_web_base_url`，让飞书云端仅充当“暗号按钮”，完整参数与 Diff 仅在私人隧道内查看。

### 3. 在当前终端注入凭据环境变量
```powershell
$env:AI_CONNECTOR_FEISHU_APP_ID = "cli_你的AppID"
$env:AI_CONNECTOR_FEISHU_APP_SECRET = "你的AppSecret"
```

---

## 三、三步快速自检与真机双向联调

- [ ] **Step 1：离线干跑校验（不发网络请求）**
  ```powershell
  uv run ai-conn test-feishu --dry-run
  ```
  确认输出 `"ok": true`、不超过 40 字的短文本摘要 `voice_brief`、`plan_hash` 与 Card JSON 2.0 预览。预览应包含审批按钮和文字摘要，且无语音链接或凭据。

- [ ] **Step 2：单向卡片连通性测试**
  ```powershell
  uv run ai-conn test-feishu
  ```
  确认手机飞书收到蓝色顶栏 `Running` 测试卡片并打印 `message_id`。

- [ ] **Step 3：启动常驻网关前运行双向交互与 Fail-Closed 真机联调**
  ```powershell
  uv run ai-conn test-feishu --wait --timeout 60
  ```
  依次验证以下 3 个场景：
  1. 手机飞书点击 **✅ 批准执行**：3 秒内弹出绿色 Toast，卡片原地变为绿色 `Done`，终端输出 `"behavior": "allow"`；
  2. 再次执行 `--wait`，**直接回复该卡片消息**（如 `先保留 checkpoints 目录`）：终端立即输出 `"behavior": "deny"` 且 `"instruction"` 包含回复文本，卡片原地刷新为红色；
  3. 再次执行 `--wait` 并**不做任何操作等待超时**：终端严格执行 `Fail-Closed` 输出 `"behavior": "deny"` 与 `"reason_code": "timeout_fail_closed"`。

从带语音功能的版本升级后，历史卡片的语音链接已失效，旧 `[mobile]` 语音设置会被忽略。请用批准、拒绝按钮或文字回复完成交互。配置 `detail_web_base_url` 时，可使用带网关主 Bearer 的 HTTP 客户端查看只读审批详情。

---

## 四、接入 Google Antigravity 端到端实测

1. **一键初始化与 Sidecar 自动托管（推荐）**：
   ```powershell
   uv run ai-conn setup --target antigravity --channel feishu --write --non-interactive
   uv run ai-conn setup --target mcp --mcp-config ~/.gemini/config/mcp_config.json --write --non-interactive
   ```
   - 该命令**默认**会合并全局 `~/.gemini/config/hooks.json`（含 `--permission-prompt-mode` 权限审查、`ask_question` 转发、非阻塞 `Stop` 及 `--skip-if-workspace-hook` 工作区避让）、全局 `~/.gemini/config/mcp_config.json` 与全局规则，并在 `~/.gemini/config/sidecars/` 下生成 **`AI-connector Core Gateway`** 与 **`AI-connector Desktop Bridge`** 两个 Sidecar；若仅需挂载当前工作区，可追加 `--antigravity-hooks ./.agents/hooks.json`；
   - 若使用 Sidecar 自动托管，请将 `AI_CONNECTOR_FEISHU_APP_ID` 与 `AI_CONNECTOR_FEISHU_APP_SECRET` 设为**系统/用户级持久化环境变量**，重启 Antigravity 并在 Automations 面板启用上述两个 Sidecar，即可随桌面端自动拉起保活，无需每次手动开终端；
   - 若暂不启用 Sidecar，可在配置好环境变量的终端手动运行 `uv run ai-conn gateway --channel feishu`，并用 `uv run ai-conn status` 确认 `channel_connected` 与 `desktop_bridge` 状态（临时测试桌面桥接也可在对话内执行 `ai-conn desktop-bridge --register-once`）。
2. **默认 Hook 能力与可选权限弹窗转发**：
   - 默认 [.agents/hooks.json](../.agents/hooks.json) 挂载 `ask_question` 远程交互转发（含单题快捷选项）与非阻塞 `Stop`（自动跳过后台子代理与未完结 `tool_calls`，提取 `📋 **任务摘要**` 与最多 3 个结果附件，并登记 `feishu_card_sessions` 支持后续回复结果卡片无超时续聊）；
   - 如需将预计触发 Antigravity 本地弹窗的未授权 `call_mcp_tool`、工作区外文件读写及非自动放行/高危 `run_command` 也转发到飞书审批（批准回传 `permissionOverrides`），可在 `.agents/hooks.json` 中扩展 `PreToolUse` `matcher` 并在命令末尾加上 `--permission-prompt-mode`。
3. **挂载全局 MCP Server**：参考 [.agents/mcp_config.json](../.agents/mcp_config.json)（或通过上述 `setup --target mcp` 命令）将 `ai-conn-mcp` 合并到全局 `~/.gemini/config/mcp_config.json`，即可让 Agent 自主调用 `notify_progress`、`request_remote_decision` 与 `send_artifact`。
4. **任务完成精简摘要规则**：
   - 工作区规则 [.agents/rules/feishu-summary.md](../.agents/rules/feishu-summary.md)（已同步写入 [AGENTS.md](../AGENTS.md)）要求 Agent 在每次任务完成回复最末尾附带 `📋 **任务摘要**` 块（推荐 **80–200 字**、硬上限 **250 字**，确保稳妥低于飞书 `strict` 模式 400 字和 IPC 500 字上限）。
   - `Stop` Hook 会自动提取该摘要块直发飞书卡片的 **任务完成情况** 板块（卡片副标题带 `[Antigravity]` 来源标识），并优先提炼为 ≤ 40 字的短文本摘要 `voice_brief`；若当轮回复未包含摘要块，则自动降级回退为截取正文，不影响正常推送。
   - 如需在所有工作区全局启用该摘要格式，可将 `.agents/rules/feishu-summary.md` 复制到 `~/.gemini/config/rules/` 目录。
5. **网关离线回退与安全边界**：
   - `ask_question` 与 `--permission-prompt-mode` 在网关未启动或超时时会自动平滑回退到 Antigravity 本地弹窗（仅 `plan_hash_mismatch_fail_closed` 仍严格 `deny`）；
   - 若将 `PreToolUse` 配置为常规高危工具直接拦截模式，网关未启动时会严格遵循 `Fail-Closed` 返回 `deny`，此时若暂不启动网关，可将 `.agents/hooks.json` 中的 `"enabled"` 设为 `false`。

---

## 五、从手机飞书主动发起远程任务与新建工作区

**Codex 桌面结束卡联调**可按 [桌面终态 Hook 与卡片回复](codex-agent-adapter.md#回复桌面结束卡) 配置。在已启用 Hook 的工作区直接从桌面完成一轮，在飞书回复结束卡，核对新消息只进入原对话一次。等任务结束并重启空闲网关，再回复同一张卡验证持久化。另测无权限成员回复和重复回调，确认不会启动额外任务。

**Codex 同轮选择卡联调**按[同轮等待](codex-agent-adapter.md#在当前轮次接收飞书回答)配置。让 Codex 通过选择卡询问 12 与 8 的运算方式，并立即等待答案。仅在飞书点选相乘。确认等待工具在原轮次返回，结果为 96，原线程没有新增排队项，结束后也没有第二条回答。再测桌面先答和两项目同时提问，确认旧卡失效且答案不串线。

当需要在手机飞书上主动选择工作区、续聊历史对话、开启新对话或新建工作区并直接下发任务时，可按以下方式启用 `[remote_launch]`（默认关闭，严格遵循 `Fail-Closed` 白名单校验）：

### 1. 配置 `~/.ai-connector/config.toml` 的 `[remote_launch]` 段

```toml
[remote_launch]
enabled = true
# 必须显式填写允许发起任务的飞书 open_id（可在任意卡片回调日志或飞书开放平台中查看）
allowed_operator_ids = ["ou_你的open_id"]
workspace_base_dir = "~/projects"  # 可按本机习惯修改为实际工作区父目录
# 远程执行器："auto"（桌面端 Bridge 在线优先原生开窗，离线回退 agy CLI）、"antigravity_desktop" 或 "agy"
launcher = "auto"
# 桌面端原生对话默认模型（空字符串沿用 Antigravity 默认模型；支持 "flash"、"pro" 等）
desktop_model = ""
default_mode = "default" # 可选："default"、"plan"、"accept-edits"、"auto"
task_timeout_seconds = 1800
max_concurrent_tasks = 2
```

### 2. 手机飞书操作流程

1. **唤起任务启动器**：在单聊中向机器人发送 `/task`、`/new`、`/start`、`新建任务`、`开始任务` 或 `启动任务`（群聊中 `@机器人 /task`，支持后接预填指令），秒收 **「🚀 发起远程任务」** 交互卡片。
   - 启用 `[delegation].enabled = true` 并声明 `[[agents]]` 后，卡片顶部新增 **“执行 Agent”** 下拉框，选项来自 AgentRegistry，标签展示 `display_name (id) · 启用/已禁用 · 能力列表`，默认选中 `[delegation].default_agent`；所选 Agent 会写入任务记录与卡片会话，禁用/未授权目标会被网关拒绝。切换 Agent 时工作区候选会随之刷新（DSH 展示其原生工作区，其余 Agent 保留各自来源）。
   - 也可发送快捷指令 **`/to <agent> <指令>`**（例如 `/to dsh 运行消融实验`）跳过面板，直接按 Agent 默认工作区创建根任务；DSH 优先复用其原生工作区，无上报时使用 `workspace_roots`，无 Agents 声明、目标禁用或工作区不可用时返回明确拒绝提示。
2. **级联选择**：
   - 在 **工作区下拉框** 选择目标项目后，下方 **历史对话下拉框** 自动刷新为该工作区最近的对话列表（首项固定为 `✨ 开启新对话`）。选择 DSH 时，工作区下拉框列出 DSH adapter 心跳上报的原生工作区（标注 `DSH 工作区`），尚未在 DSH 登记的 Antigravity 项目会标注 `将创建 DSH 工作区`，首次下发时由 adapter 自动创建同名工作区；DSH 新对话会直接归入对应工作区，不再显示为“未分组”；
   - 点击 **➕ 新建工作区** 可在 `workspace_base_dir` 下安全创建独立项目目录并自动登记，支持填好名称与可选初始指令后直接启动执行。
3. **下发指令、原生开窗与任意时长续聊**：
   - 在输入框填写指令并点击 **🚀 开始执行**（或直接回复该卡片消息发送文字指令）；若选择的是 DSH/Mock 等任务总线 Agent，网关会创建根任务并由对应 adapter 拉取执行，完成后推送带路由标签的任务卡；若选择 Antigravity，则继续走原有桌面端/CLI 执行器，并向其任务上下文注入父任务 id 供 MCP 委派。
   - 当 `launcher = "auto"` 且 **AI-connector Desktop Bridge** 在线时，网关通过 `ConversationService` 在 Antigravity 桌面端直接开启原生对话（并在 `agentapi` Sidecar 通道就绪时以 `--as-user` 续聊已有对话），桌面端离线时自动回退后台 `agy` CLI（并自动注入 `AI_CONNECTOR_REMOTE_LAUNCHED=1` 与 `Stop` Hook 防重复推卡协同）；
   - 任务结束后网关自动提取 `📋 **任务摘要**` 并推送绿色 **「远程任务已完成」** 卡片；此后无论间隔多久，**直接回复该结果卡片**（包括正常桌面端对话由 `Stop` Hook 推送的结果卡片）即可在同一对话中继续下发后续任务（不受 300 秒超时窗口限制）；运行 `ai-conn status` 可随时确认 `desktop_bridge.connected` 与 `supports_send_as_user` 状态。
4. **安全提醒**：
   - 若未配置 `allowed_operator_ids` 或操作者不在白名单中，网关严格拒绝任何远程启动与新建目录请求；
   - 新建工作区名称禁止包含 `..`、斜杠与非法字符，目录严格锁定在 `workspace_base_dir` 内部。

---

## 六、图片与文件结果推送与安全拦截说明

1. **双路径触达手机飞书**：
   - **MCP 主动推送**：Agent 可调用 `send_artifact`（或带 `attachments` 参数的 `notify_progress`）主动向飞书发送本地图片（上限 10 MiB）与文件（上限 30 MiB）；
   - **`Stop` 自动附带**：当本轮最终回复中包含工作区或 Artifact 目录下的图片/结果文档引用时，`Stop` Hook 会自动提取最多 3 个产物，图片直接内嵌到完成卡片预览，文件紧随卡片发送到飞书。
2. **Local-First 安全拦截机制**：
   - 网关内置敏感文件审计器：强制拦截 `.env`、`.env.*`、私钥（`.pem` / `.key` / `id_rsa` 等）、`config.toml`、`gateway.token`、`state.db` 以及 `.ssh` / `.aws` / `.ai-connector` 等目录与越界路径；
   - `privacy_mode = "blind"` 模式下会拒绝向第三方云端上传任何本地图片与文件，确保涉密实验成果零外泄。

---

## 七、DeepSeek Harness 原生 Agent adapter 与交互桥接联调（阶段三/四）

1. 在 `~/.ai-connector/config.toml` 中声明 `[[agents]]`（`id` 与安装时 `--dsh-agent-id` 一致，默认 `dsh`，历史 `deepseek-harness` 可由注册表别名兼容；填写 `workspace_roots`），并开启 `[delegation].enabled = true`、设置 `max_children_per_parent`（默认 8）；修改前先创建时间戳备份，且禁止写入明文密钥；
2. 执行 `uv run ai-conn install-dsh-plugin --dsh-agent-id dsh`，脚本会生成 `agent-adapter.mjs` 并带时间戳备份安全合并 `cordis.patch.yml`，同时为 Cordis MCP 注入 `env.AI_CONNECTOR_AGENT_ID=dsh`、通过 `systemPrompt` 注册 `ai-connector:agent-delegation` 委派约定；保持单个飞书机器人配置不变；
3. 重启 DeepSeek Harness 后确认 `~/.ai-connector/dsh/adapter-status.json` 中 `registered=true`，并通过 `ai-conn status` / `/v1/agents` 确认 Agent 心跳在线；
4. 通过 MCP `delegate_task`（`operator_id` 位于 `[remote_launch].allowed_operator_ids`，`workspace_path` 位于目标 Agent 的 `workspace_roots`）提交任务，确认飞书仅收到该终态的一张完成/错误卡片（`source` 为 `deepseek_harness_hook`），且任务事件流水与 `task-sessions.json` 映射正确；
5. 任务运行中重启 DeepSeek Harness（或 Core Gateway），确认映射中的运行任务能恢复并最终 `completed`；任务取消/超时不会继续运行 DSH 会话或补推完成卡。更多细节与手动验证步骤见 [dsh-agent-adapter.md](dsh-agent-adapter.md)。
6. 权限审批：在 DSH 会话触发需要审批的操作，确认飞书出现 `[DeepSeek Harness]` 审批卡；点击批准后 DSH 继续执行、点击拒绝或等待超时/断连则 Fail-Closed 返回 `rejected`；`delegatedApprovalPolicy="ask"` 时委派任务也能触发审批，`inherit` 时尊重 DSH 自身的 `never` 策略；
7. 远程问答：在 DSH 触发 `ask_user_question`，确认问题、选项与自定义文本出现在飞书卡片并可按 `AskUserQuestionAnswer` 结构回传；关闭网关或等待超时后应自动回退本地 DSH 交互；timed 问题在窗口结束后晚到的回复可经 `userQuestions.answer` 回填；
8. 完成卡片续聊：完成卡片应标记为 `task_result` 并显示回复提示；直接回复该卡片会在 `feishu_card_sessions` 中按 `harness=dsh`、`agent_id=dsh` 与对应 DSH session 续跑同一会话（需 `[delegation].enabled=true` 与已声明 DSH Agent）；
9. 附件：DSH 最终回复中引用工作区/`artifacts` 目录内最多 3 个图片/文档应自动推送；`.env`、私钥、`config.toml`、越界路径与 `privacy_mode="blind"` 下的附件必须被网关拦截并记录审计说明。

---

## 八、阶段五：人工 Agent 选择与 Antigravity→DSH 跨 Agent 委派联调

1. **准备（先备份）**：按 [README.md](../README.md) 第 5 节在 `~/.ai-connector/config.toml` 声明 `antigravity` 与 `dsh`（`dsh.allowed_delegators = ["antigravity"]`）、`[delegation].default_agent`、`max_depth`、`max_children_per_parent` 与 `[[delegation.allowed_pairs]] antigravity -> dsh`；保持单个飞书机器人、单个 WebSocket、单个网关。修改前创建 `config.toml.bak.<timestamp>`；
2. **安装器注入身份与规则**：执行 `uv run ai-conn setup --target antigravity --channel feishu --write --non-interactive` 与 `uv run ai-conn setup --target deepseek-harness --channel feishu --write --non-interactive`；确认 Antigravity 工作区 `.agents/mcp_config.json` 的 `env.AI_CONNECTOR_AGENT_ID == "antigravity"`、`.agents/rules/agent-delegation.md` 已生成、DSH `cordis.patch.yml` 托管区块的 MCP `env.AI_CONNECTOR_AGENT_ID == "dsh"`；修改旧 JSON/规则前应存在 `.bak.<timestamp>` 备份；旧配置缺少该变量时仍可启动（工具保持兼容）；
3. **人工 /task→DSH**：飞书发送 `/task`，确认卡片出现“执行 Agent”下拉框（展示启用状态/能力），切到 `dsh` 后提交指令；确认任务进入任务总线、飞书收到运行/完成卡片，卡片详情含 `Agent 路由: [operator → dsh]`，完成后回复结果卡片可续投同一 Agent；再试 `/to dsh <指令>` 应跳过面板直接执行；
4. **Antigravity→DSH 委派**：通过 `/task` 选择 `antigravity`（或先选 Antigravity）并提交父任务；确认 Antigravity 的 prompt 开头含 `[AI-connector 任务上下文] task_id=...`，其规则文件指示调用 MCP `delegate_task(to_agent="dsh", parent_task_id=<task_id>, ...)`；网关创建 depth=1 子任务并向群内投影 `[Antigravity → DSH]` 路由卡片/状态更新；
5. **父任务获取结果**：Antigravity 调用 `wait_task(child_task_id, wait_seconds=25)` 轮询子任务终态，读取 `result_summary`/`events`；确认子任务完成后父任务 `result_summary` 与事件流水出现 `metadata.child_task_id`，`get_task_status(parent_task_id)` 返回 `children` 列表；本阶段采用 wait_task 轮询而非回调，避免额外回调端点和重启丢通知；
6. **安全阻断与无限重试**：验证超过 `max_depth`、A→B→A 环路、未授权目标/方向、越界工作区、操作者不在白名单、以及同一父任务超过 `max_children_per_parent` 的新子任务均被 Fail-Closed 拒绝；相同 `client_request_id` 重放只返回既有任务；L3 审批卡只能由人类在飞书/本机决定，Agent 无法写入 `decided_by`；
7. **卡片线程与重启恢复**：网关重启后，直接回复重启前的 `/task` 启动器面板（选择已持久化）或历史任务结果卡片，应继续路由到原 Agent 并生成新任务；确认 `feishu_card_sessions.agent_id` / `harness` 与 SQLite 恢复正确；
