# AGENTS.md — AI-connector 项目工程与架构规范

本文件定义了 **AI-connector** 项目的长期开发约束与工程实践标准。任何在本仓库中工作的开发者或智能体，在设计架构、编写代码、修改协议或撰写文档前，必须严格遵守以下要求。

---

## 1. 项目定位与权威参考文档

- **当前版本**：0.1.0 Alpha，本地优先的 AI Agent 网关。Codex、Google Antigravity、DeepSeek Harness（DSH）走同一个网关与飞书通道；Claude Code Hook、通用 Stdio MCP、科研探针是独立接入能力。不要把安装检测、Mock 通过或 MCP 挂载描述为原生桌面远程功能已启用；蓝牙和硬件仅为协议预留。
- **权威参考文档**：任何需求拆解或功能实现前，请先阅读以下对应文档：
  - 战略与四层架构路线图：[docs/mvp-execution-roadmap.md](docs/mvp-execution-roadmap.md)
  - 跨语言协议契约（唯一权威源）：[protocol/README.md](protocol/README.md)
  - 外部 Agent 自动扫描与安全挂载剧本：[docs/agent-setup-guide.md](docs/agent-setup-guide.md)
  - 飞书配置与 Antigravity 端到端联调清单：[docs/feishu-live-testing-checklist.md](docs/feishu-live-testing-checklist.md)
  - Windows 安装与运行归属：[图形向导](docs/setup-gui.md)、[共享网关](docs/windows-shared-gateway.md)
  - 三 Agent 代码边界：[代码目录](docs/agent-code-layout.md)、[Codex](docs/codex-agent-adapter.md)、[DeepSeek Harness](docs/dsh-agent-adapter.md)、[多 Agent 总线](docs/multi-agent-runtime.md)
  - Claude Code Hooks 挂载规范：[docs/claude-code-hooks.md](docs/claude-code-hooks.md)

---

## 2. 语言选型与渐进演进策略

本项目采用 **“Python MVP 极速验证 + 协议边界锁死 + 后续按组件平滑迁移至 Go / Rust”** 的渐进路线：

1. **Phase 1（MVP 验证期）**：全链路核心网关、CLI 与接入层优先使用 **Python** 实现，最大化开发迭代速度与科研社区协作（PR/审计）友好度。
2. **Phase 2+（性能优化与工程加固期）**：当核心留存与高频痛点被真实用户验证后，按如下优先级逐步替换底层组件：
   - **第一优先替换**：`ai-conn` CLI 包装器与 Claude Code Hook 入口（用 Go 或 Rust 编译为零依赖静态单文件，彻底消除冷启动延迟与实验室服务器环境依赖问题）；
   - **第二优先替换**：Core Gateway 常驻守护进程（1:1 迁移至 Go 或 Rust 单二进制，降低常驻内存并提升并发稳定性）；
   - **分发平滑兼容**：可通过 PyPI 原生二进制包（参考 `ruff` / `uv` 模式）继续支持 `pip install --upgrade ai-conn`，让老用户无感升级。
3. **长期保留为 Python 的部分**：面向用户训练脚本的 **2 行 PyTorch 科研探针 SDK** 永远保持为 Python，以便直接嵌入科研实验代码。

---

## 3. 跨语言可迁移架构铁律（严禁违反）

为了保证后续从 Python 平滑替换为 Go / Rust 时无需推倒重写、且各组件可分阶段独立替换，**从第一行代码起必须严守以下四条铁律**：

### 3.1 协议契约先行（Single Source of Truth）
- 所有跨进程通信消息帧、4 种统一状态机编码（`Running` / `Done` / `NeedApproval` / `Error`）、L1/L2/L3 审批请求与决策响应、WebSocket 中继帧以及 Phase 2 BLE GATT 4 指令集，必须在仓库根目录 `protocol/` 下以**语言无关的 JSON Schema** 冻结定义。
- 任何代码改动不得绕过 `protocol/` 契约私自增删关键字段；协议变更必须先更新 Schema 与文档，再同步实现。

### 3.2 进程边界严格隔离
- 所有接入层与周边工具组件**必须**通过标准进程间通信边界（**本地 Unix Domain Socket**；Windows 环境下使用本地回环 `127.0.0.1` HTTP + Bearer Token，仅允许 `127.0.0.1` / `localhost` / `::1`）与 Core Gateway 守护进程交互，受边界隔离的组件包括：
  - `ai-conn-hook`（`src/ai_connector/antigravity/antigravity_hook.py`）：Google Antigravity 生命周期 Hook，**100% 仅使用 Python 3.11+ 标准库**，严禁导入任何第三方库或 `ai_connector.*` 模块；
  - `ai-conn-claude-hook` / `ai-conn-dsh-hook`（分别见 `hooks/claude_code_hook.py` 与 `deepseek_harness/hook.py`）：Claude Code 与 DeepSeek Harness Hook 转发器（仅标准库）；
  - `ai-conn desktop-bridge`（`src/ai_connector/antigravity/desktop_bridge_sidecar.py`）：Google Antigravity 桌面端桥接 Sidecar，仅使用 Python 标准库与 `ai_connector.config.resolve_config_path`，通过 `/v1/desktop-bridge/register` 心跳上报本机 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` 与随机 32 字节回环 `bridge_token`（供 `agentapi send-message --as-user` 续聊）；`csrf_token` 与 `bridge_token` **仅常驻网关内存，严禁落盘 SQLite 或暴露给 `/v1/status`**；
  - `ai-conn-mcp`（`src/ai_connector/mcp/server.py`）：通用 Stdio MCP Server（通过 `LocalIPCClient` 通信）；
  - `ai-conn scan`（`src/ai_connector/scanner.py`）、`ai-conn setup` / `doctor`（`src/ai_connector/setup_doctor.py`）、`ai-conn install-dsh-plugin`（`src/ai_connector/deepseek_harness/dsh_plugin.py`）：只读环境扫描、安全引导、全链路自检与 DeepSeek Harness 插件资产生成器；
  - `ai-conn run`（`src/ai_connector/probe.py`）与 2 行 PyTorch SDK（`src/ai_connector/sdk.py`）。
- **严禁**上述任何接入层或外围模块跨层 `import` `ai_connector.gateway`、`ai_connector.channels` 或 `lark_oapi`，也不得共享网关内部内存状态对象（如禁止 `from gateway... import state_machine`）。

### 3.3 标准序列化与可复现安全校验
- **严禁使用 Python 私有序列化格式**（如 `pickle`、`marshal`）或依赖 Python `json.dumps` 默认格式化结果进行持久化、网络传输或密码学签名。
- **`PlanHash` 规范化封签**：对 L3 待审批工具参数或执行计划计算 `PlanHash` 时，必须严格遵守 **RFC 8785（JSON Canonicalization Scheme, JCS）**，并在仓库中沉淀跨语言共享的固定输入/输出**黄金测试向量（Golden Test Vectors）**，确保未来 Go / Rust 实现产出完全一致的哈希值。
- **`Fail-Closed` 安全底线**：任何网络中断、中继失联、签名不一致或审批超时事件，必须严格执行 **`Fail-Closed`**（默认拒绝执行并安全中止），严禁默认放行。

### 3.4 禁止进程内动态插件 & 保持对外契约稳定
- **严禁**设计依赖 `importlib` 动态加载用户 `.py` 文件到 Core Gateway 进程内的插件机制。所有扩展机制统一采用**声明式配置文件（TOML / YAML）+ 外部子进程 / Webhook / MCP Server**，确保未来切换网关语言时现有生态扩展无需重写。
- 将以下界面视为长期对外稳定契约，不得随意破坏性变更（且修改任意既有配置文件前必须先创建时间戳备份，仅合并 `ai-connector` 相关键）：
  - CLI 命令名与子命令参数结构（如 `ai-conn run -- ...`、`ai-conn setup`、`ai-conn scan`、`ai-conn doctor`）；
  - 配置文件路径与格式（统一采用 `~/.ai-connector/config.toml`，支持 `AI_CONNECTOR_CONFIG` 环境变量覆盖）；
  - Claude Code Hook 在 `~/.claude/settings.json` 或 `.claude/settings.json` 中的挂载方式；
  - Google Antigravity 接入契约：工作区 `.agents/hooks.json`、全局 `~/.gemini/config/mcp_config.json`、全局 Sidecar `~/.gemini/config/sidecars/{ai-connector-gateway,ai-connector-bridge}/sidecar.json`（**严禁触碰宿主 `~/.gemini/config/config.json`**）；
  - DeepSeek Harness 接入契约：`~/.ai-connector/dsh/` 与 `$DSH_HOME/profiles/<profile>/cordis.patch.yml` 受控托管区块（**严禁修改客户端安装目录或读写 `.credentials.yaml`**）；
  - 本地流水与状态持久化存储结构（如标准 SQLite `state.db` 表结构，含 `feishu_card_sessions` 的 `harness` 路由列与幂等迁移，支撑跨网关重启的任意时长回复续聊）。

---

## 4. Python MVP 阶段实操规范与避坑技巧

在 Python 阶段编写代码与安装指引时，必须主动规避科研服务器上的两大核心短板：

1. **彻底规避实验室 Conda / Python 环境地狱**
   - 完整源码的 Windows 桌面用户优先双击 `setup.cmd`；其他 CLI 安装方式主推 **`uv tool install`** 或 **`pipx`** 进行独立虚拟环境隔离安装，同时保留 `pip install` 作为兜底方式。
   - **PyTorch 2 行科研探针 SDK 必须保持极薄且零第三方依赖**：探针代码只能使用 Python 标准库（如 `urllib`、`socket`、`json`、`os`）向本地网关发送事件，严禁引入 `pydantic`、`httpx` 等重型第三方包，防止与用户五花八门的 PyTorch / CUDA / Conda 环境发生版本冲突。
2. **压低 Hook 冷启动延迟、严守 Antigravity 契约与防误报底线**
   - Claude Code（`ai-conn-claude-hook`）与 Google Antigravity（`ai-conn-hook`）每次触发 Hook 都会拉起新进程。**严禁**在 Hook 入口进程中直接导入重型框架（如 `lark_oapi`、LLM SDK、Web 框架），否则会产生数百毫秒卡顿。
   - 两个 Hook 转发器均必须保持极轻（仅使用 Python 标准库），强制以 **UTF-8 字节流**读写 `stdin`/`stdout`（严禁向 `stdout` 打印调试信息）。Windows 开发态使用 `uv run --no-sync --quiet` 调用，跳过 `.venv` 重建并避免与常驻网关产生文件锁冲突。
   - **Google Antigravity `ai-conn-hook` 协议与三模式边界**（严格遵守 protojson camelCase 契约）：
     - **普通工具拦截（默认 `PreToolUse`）**：网关未启动、401 鉴权失败、非法 JSON 或审批超时一律以 `exit 0` 输出 `{"decision": "deny", "reason": "..."}` 守住 `Fail-Closed`；
     - **`ask_question` 远程交互转发**：将问题与单题快捷选项推送到飞书卡片；收到用户回答后以 `decision: "deny"` 附带采纳指令 `reason` 回传（防止重复弹窗）；若飞书超时、断连或通道不可用，平滑回退 `{"decision": "allow"}` 交由 Antigravity 本地弹窗兜底；
     - **`--permission-prompt-mode`（可选权限弹窗转发）**：只读解析 `~/.gemini/config/config.json` 与匹配工作区的 `projects/*.json`，仅对预计触发本地弹窗的未授权 `call_mcp_tool`、工作区外文件读写（`read_file` / `view_file` / `write_file` / `edit_file` / `replace_file_content` / `multi_replace_file_content`）及非自动放行/命中高危模式的 `run_command` 转发飞书审批；批准时自动附加 `permissionOverrides`（`mcp(...)` / `read_file(...)` / `write_file(...)` / `command(...)`），超时或通道异常回退 `{"decision": "ask"}` 交回本地弹窗（仅 `plan_hash_mismatch_fail_closed` 仍严格 `deny`）。
   - **Google Antigravity `Stop` Hook 防误报、防重与附件推送规范**：
     - 必须跳过 `AI_CONNECTOR_REMOTE_LAUNCHED=1`（由网关远程拉起的 `agy` 子进程防重推卡）、`fullyIdle=false`、`terminationReason == "USER_CANCELED"`、后台子代理（通过 `parentConversationId`、LS `GetConversation` 元数据或 `transcript.jsonl` 特征识别）以及 `transcript.jsonl` 末条仍含未完结 `tool_calls` 的中间态；
     - 自动从最新 `PLANNER_RESPONSE` 提取 `📋 **任务摘要**` 与最多 3 个工作区/Artifact 目录内的图片/文档引用；
     - 默认采用非阻塞 `/v1/events` 推送（同步顺手注册本机桌面端 LS 端点但不降级已在线 Sidecar 续聊通道），网关自动登记 `feishu_card_sessions` 持久化映射以支持无超时回复续聊（另保留可选 `--wait-followup` 阻塞模式）。
3. **严守 Local-First 隐私、附件审计与凭证安全底线**
   - 绝对禁止要求用户绑定第三方 OAuth 账号才能使用本地配对或审批功能。
   - 代码 Diff、实验日志与本地密钥明文永不落盘第三方中继服务器；支持 `privacy_mode` 三档分级（`strict` 默认强脱敏 / `blind` 仅推编号与哈希且禁用外部 LLM 与本地附件上传 / `debug` 仍脱敏密钥）。
   - `attachment_guard.py` 强制拦截 `.env`、`.env.*`、私钥（`.pem` / `.key` / `id_rsa` 等）、`config.toml`、`gateway.token`、`state.db` 及 `.ssh` / `.aws` / `.ai-connector` 等目录与越界路径；`[remote_launch]` 远程任务发起与新建工作区严格锁定在 `allowed_operator_ids` 白名单与 `workspace_base_dir` 目录内。
   - Sidecar 与 Cordis 自动托管模式下，飞书凭据必须通过系统/用户级持久化环境变量注入，严禁明文写入 `sidecar.json`、`cordis.patch.yml` 或 `config.toml`。
   - 语义压缩器以 v1.0 字段 `voice_brief` 提供 **不超过 40 字的短文本摘要**，用于飞书卡片首行等位置。禁止将大段代码 Diff 或长报错堆栈直接放入摘要。

---

## 5. 代码目录与核心模块边界地图

- **`protocol/`**：跨语言唯一权威协议契约（JSON Schema Draft 2020-12）与 RFC 8785 `PlanHash` 黄金向量（`protocol/golden_vectors/jcs_plan_hash_v1.json`）。
- **`src/ai_connector/gateway/`**：Core Gateway 异步中枢（`daemon.py`、`server.py`、`approval_engine.py`、`risk_engine.py`、`info_generator.py`、`sanitizer.py`、`attachment_guard.py`、`diagnoser.py`、`desktop_bridge.py`、`workspace_registry.py`、`task_launcher.py`）。
- **`src/ai_connector/channels/`**：移动端交互通道抽象与适配器（`base.py`、`feishu.py`、`mock_channel.py`）。
- **三个 Agent 专属代码**：`src/ai_connector/codex/`（App Server、原生问答、结果与 Hook）、`antigravity/`（启动、工作区发现、Bridge、Hook）、`deepseek_harness/`（Cordis 资产和专用 Hook）。旧导入路径、脚本和 CLI 是兼容入口，不应复制业务逻辑。独立 Hook 脚本和共享网关适配器同处一包，不代表 Hook 可以直接调用网关内部对象。
- **安装与托管**：`setup.cmd` / `setup_gui.py` 提供可选部分 Agent 的四步向导，且只在确认后写入。Windows 常驻生命周期由可选 `windows_gateway_supervisor.py` 管理，只可停止自己启动的网关，不可替换用户正在运行的网关。Hook 信任、敏感凭据与真实飞书测试留给用户确认。
- **严格隔离的接入与工具层**（严禁导入 `gateway` / `channels` / `lark_oapi`）：
  - `cli.py`（`ai-conn` 主命令入口）
  - `hooks/antigravity_hook.py`（`ai-conn-hook`）、`hooks/claude_code_hook.py`（`ai-conn-claude-hook` / `ai-conn-dsh-hook`）
  - `mcp/server.py`（`ai-conn-mcp`）
  - `desktop_bridge_sidecar.py`（`ai-conn desktop-bridge` 与 Sidecar 配置生成）
  - `dsh_plugin.py`（DeepSeek Harness Cordis 插件与专用 Hooks 生成器）
  - `delegation_contract.py`（跨 Agent 委派约定、任务上下文块与 Antigravity 规则文本的共享纯文本模块，零依赖）
  - `scanner.py`（`ai-conn scan`）、`setup_doctor.py`（`ai-conn setup` / `doctor`）
  - `probe.py`（`ai-conn run`）、`sdk.py`（2 行 PyTorch SDK）
- **5 个对外脚本入口**（`pyproject.toml` `[project.scripts]`）：`ai-conn`、`ai-conn-hook`、`ai-conn-claude-hook`、`ai-conn-dsh-hook`、`ai-conn-mcp`。

### 5.1 多 Agent 委派与人工启动约定（必须遵守）

- **单飞书边界**：全系统只保留一个飞书自建应用、一个 WebSocket 长连接、一个 Core Gateway；Agent 之间不持有机器人凭据、不互相 @，委派一律经网关本地回环 API / MCP 任务总线完成。`feishu_card_sessions.channel_account` 仅为后续多通道账号预留，不改变当前单账号行为。
- **调用者身份**：Antigravity 与 DSH 的 MCP 进程必须由安装器注入 `AI_CONNECTOR_AGENT_ID`（默认分别为 `antigravity` / `dsh`）；未设置该变量的旧配置必须保持兼容，DSH 历史 id `deepseek-harness` 与 `dsh` 通过注册表别名兼容。
- **人工入口**：飞书 `/task` 启动卡片从 AgentRegistry 展示启用状态与能力并选择执行 Agent（默认取 `[delegation].default_agent`）；`/to <agent> <指令>` 为直接路由快捷入口。选择必须写入任务/卡片会话并路由到对应 adapter。
- **委派约定**：DSH 通过 Cordis `systemPrompt` section、Antigravity 通过工作区 `.agents/rules/agent-delegation.md` 注入委派规则；规则要求先用 `list_agents` 确认启用目标与深度上限，用 `parent_task_id` 关联父任务，采用 `wait_task` 拉取结果（不依赖回调），L3/高危/越界操作必须请求人类审批。
- **安全不变量**：网关严格阻断自委派、环路、超深、未授权方向/目标、越界工作区、操作者不在白名单以及超过 `max_children_per_parent` 的无限重试/扇出；L3 审批决策永远只能由人类写入，超时/断连/PlanHash 不一致一律 Fail-Closed。

---

## 6. 代码质量与验证要求

- **中文注释规范**：新增模块、函数 Docstring 与核心行内注释使用规范、简洁的简体中文，清晰说明边界条件与设计意图；编程语言关键字、官方产品名及国际标准技术缩写（如 `API`, `MCP`, `CLI`, `JSON`, `HTTP`, `URL`, `BLE`, `GATT`）保持英文原样。
- **测试与变更验证**：
  - 审批 `options` 是执行预案，不是决策。边界拒绝纯拒绝/取消标签；合法替代方案仍可选。审批结果仅来自明确行为，问答及任务追问选项不受影响。
  - 发布前审查拟提交清单与其实际内容，排除凭据、机器私有配置、运行数据、备份和测试产物；没有明确授权不要提交、推送、重启现用网关或发送真实飞书测试。
  - 涉及 `protocol/` 契约、风险分级引擎（L1/L2/L3）、`PlanHash`（RFC 8785）或 `Fail-Closed` 超时状态机的任何修改，必须配套编写自动化单元测试并包含边界异常与黄金向量用例。
  - 变更完成后运行 `uv run pytest -q`，汇报通过、失败及条件跳过，区分 Mock、独立原生运行时测试与飞书真机联调。纯文档改动另外验证相对链接、命令参数与公开范围。

---

## 7. 后续优化阶段参考开源项目与借鉴点

Phase 1 已支持防打扰延迟转发 `remote_forward_delay_seconds`。后续软件优化聚焦 Race Mode，语音交互留待 **Phase 2 硬件原型**按需评估。

- **审批体验优化（延迟转发 + Race Mode）**：参考 `Manta-Network/cc-remote-approval` —— 在已支持的 `remote_forward_delay_seconds` 基础上进一步完善终端与手机端 Race Mode（先操作者生效，本地确认后远程卡片自动失效，避免人在电脑前时手机高频打扰）。
- **硬件语音候选项**：若原型验证需要耳机播报或语音输入，按 [语音移除计划](docs/voice-removal-plan.md) 评估。BLE `AUDIO_STREAM` 是预留的设备上行指令。
- **Phase 2 硬件原型固件参考**：
  - **桌面呼吸灯座（方案 B）**：参考 `laofahai/vibe-lamp`（ESP32 + `WS2812B` 4 色状态灯与 Agent Hook / HTTP 事件联动）；
  - **随身 BLE 微扣/戒托（方案 A）**：参考 `BasedHardware/omi`（Seeed Studio XIAO nRF52840 Sense + Zephyr RTOS 低功耗 BLE 音频流传输与 MCP 接入）。

---

## 8. 任务完成反馈与飞书摘要规范

为便于在手机飞书的“任务完成情况”卡片上阅读，Agent 在每次完成任务并输出最终答复时，必须遵守 [.agents/rules/feishu-summary.md](.agents/rules/feishu-summary.md) 的约定：

1. **格式与位置**：在正常详细反馈的最末尾空一行并加分隔线 `---` 后，附带如下固定标记块（仅提问澄清而未完成任务时可豁免）：
   ```markdown
   ---

   📋 **任务摘要**
   <80–200 字，严格不超过 250 字的纯文本精简摘要>
   ```
2. **字数限制与依据**：推荐 **80–200 字**、硬上限 **不超过 250 字**，稳妥低于飞书 `strict` 模式 **400 字**及 IPC 协议 **500 字**的裁剪阈值，为脱敏占位符和异常信息预留余量。
3. **内容与格式约束**：
   - 首句浓缩核心结论（供 `Stop` Hook 提炼 ≤ 40 字的飞书卡片短摘要 `voice_brief`），随后简述关键变更/验证结果及建议下一步（如有）；
   - 仅使用紧凑纯文本，禁止在摘要块内使用代码块（```` ``` ````）、Markdown 链接、图片或复杂表格，严禁包含密钥或敏感路径；
   - `Stop` Hook 会优先提取该摘要直发飞书“任务完成情况”板块；若未附带摘要块，则自动降级回退为截取正文。

