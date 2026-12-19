# AI-connector

**中文** | [English](README.en.md)

AI-connector 是本地优先的 AI Agent 网关。用一个本机网关把 Codex、Google Antigravity 和 DeepSeek Harness 接入飞书：按 Agent 启动任务、接收完成反馈，或在支持的链路上审批和回答问题。另有 Claude Code Hooks、通用 Stdio MCP 和科研实验探针。

当前为 **0.1.0 Alpha**。推荐从下载的完整源码开始，并先用 **Mock** 本地验证。启动客户端或安装 MCP 并不等于完成远程任务接入。

## 快速开始

### Windows：双击安装向导

1. 解压完整源码。没有可用项目环境时需先装 [uv](https://docs.astral.sh/uv/getting-started/installation/)；向导需要支持 Tkinter 的 Python 3.11+。
2. 双击根目录 `setup.cmd`。缺少可用环境时，脚本会先询问是否执行 `uv sync --locked --no-dev`。
3. **Step 1** 勾选要接入的 Agent（任选一个或多个）；**Step 2** 选工作区与通道（第一次推荐 Mock）；**Step 3** 预览、确认后才写入并合并配置；**Step 4** 按所选目标查看人工操作和验收指引。
4. 按向导使用同一份配置做本机自检，确认没有其他进程占用同一端口，再在仓库 PowerShell 中运行：

   ```powershell
   uv run --no-sync ai-conn doctor
   uv run --no-sync ai-conn gateway --channel mock
   ```

   在另一个终端执行 `uv run --no-sync ai-conn status` 检查网关。若向导使用了自定义配置，用 `AI_CONNECTOR_CONFIG` 让两端指向同一个文件。Mock 不登录飞书，也不验证桌面 Agent 的远程执行链路。

向导不安装桌面客户端、不采集飞书密钥、不启动网关、不注册计划任务，也不安装 Antigravity 全局 Sidecar。详见[图形安装向导](docs/setup-gui.md)。如需「任一桌面客户端启动即启动网关」，另按 [Windows 共享网关](docs/windows-shared-gateway.md)配置，并确保只有一个托管者。

### 命令行：从源码隔离安装

```bash
uv tool install .
ai-conn scan --json
ai-conn setup
ai-conn doctor
ai-conn gateway --channel mock
```

可改用 `pipx install .`。交互安装前请选定明确目标；批量模式先预览，不要把检测到客户端当成已经授权配置。Codex 的 MCP 和原生远程执行是两条独立链路。详见 [Agent 安装指南](docs/agent-setup-guide.md)。

### 接入范围

| Agent | Windows 向导可写入 | 仍需按需接入或实际验证 |
| --- | --- | --- |
| Codex | Stdio MCP；同名现有配置保留 | 桌面 Hook 安装及信任、App Server、绑定线程和工作区权限。客户端原生审批不由 MCP 接管。[指南](docs/codex-agent-adapter.md) |
| Google Antigravity | 项目 Hook、MCP 和委派规则 | 客户端信任；桌面原生启动或续聊需按指南接好 Bridge。共享网关模式不要再装第二个 Gateway Sidecar。[指南](docs/agent-setup-guide.md) |
| DeepSeek Harness（`dsh`） | Cordis 插件及 MCP 配置 | 重开客户端加载插件、检查 Adapter 注册；远程任务按需启用委派与授权工作区。[指南](docs/dsh-agent-adapter.md) |

### 切换到飞书

按[飞书联调清单](docs/feishu-live-testing-checklist.md)配置并发布自建应用：机器人、消息事件 `im.message.receive_v1`、卡片回调 `card.action.trigger` 均需按长连接方式设置。在本机注入 `AI_CONNECTOR_FEISHU_APP_ID` / `AI_CONNECTOR_FEISHU_APP_SECRET` 环境变量，配置 `[mobile].feishu_receive_id`（群聊 `oc_…` 或个人 `ou_…`）。远程任务还须设置实际操作者白名单和工作区根目录。计划任务或 Sidecar 需要能读取对应启动环境里的变量；不要将飞书密钥写入项目文件。

`ai-conn doctor` 用于自检；`ai-conn test-feishu --wait` 会**实际发送**测试卡，仅在确认收件人并停用测试端口的其他网关后手动执行。随后以 `ai-conn gateway --channel feishu` 启动，确认 WebSocket 实际建连，再在目标会话试用 `/task`。仅看到 `channel_connected=true` 不等同于消息和卡片回调已走通。

## 安全与隐私

- 网关默认走本地 IPC，通常不需要公开入站端口。启用飞书时，按配置发送脱敏的摘要与允许的附件；可选外部 LLM 也会按配置接收脱敏摘要输入。不要把 Local-First 理解为「没有任何出站数据」。
- 默认 `strict`；`blind` 禁用外部 LLM 摘要与本机附件上传。凭据、日志、SQLite、安装备份和用户专属配置不要提交。
- L3 工具审批用 RFC 8785 `PlanHash` 封签；审批超时、断连或哈希不符时 **Fail-Closed**。点「批准执行预案」会批准原操作；拒绝请选择独立的拒绝按钮。问答选项不是审批决定。

### 从带语音功能的版本升级

本机播报、H5 语音审批页、浏览器语音识别和专用令牌已退役，历史卡片中的语音链接已失效。旧 `[mobile]` 配置里的 `tts_enabled`、`tts_command` 和 `language` 会被忽略，现有 TOML 可直接沿用。

可通过飞书按钮批准或拒绝，或回复文字补充纠偏指令。设置 `[mobile].detail_web_base_url` 后，审批卡会提供 `/ui/approvals/{id}` 只读详情链接。请在本机或私人隧道中使用支持 `Authorization: Bearer` 请求头的 HTTP 客户端访问。IPC 字段 `voice_brief` 继续承载短文本摘要，兼容现有客户端与 SQLite 数据。

---

## 完整能力矩阵

| 模块层 | 核心能力 | 入口 / 协议 / 关键特性 |
| :--- | :--- | :--- |
| **Core Gateway 中枢** | 异步审批状态机 + 风险分级引擎 + 本地 SQLite WAL 持久化 | `ai-conn gateway`，L1（只读自动放行）/ L2（可逆静默记录）/ L3（强制 HITL `Fail-Closed`），支持延迟防打扰转发（`remote_forward_delay_seconds`） |
| **Codex** | App Server 远程启动/续聊、支持范围内的桌面问答与完成反馈 | MCP、桌面 Hook 与原生执行分别配置，见 [Codex 适配器](docs/codex-agent-adapter.md) |
| **Claude Code Hooks** | 确定性拦截工具执行并上报通知/完成摘要 | `ai-conn-claude-hook`（`PermissionRequest`、`Notification`、`Stop`），毫秒级冷启动，异常一律 `deny` |
| **Google Antigravity 联动** | `PreToolUse` 三模式拦截/转发、智能非阻塞 `Stop`、双 Sidecar 自动托管与桌面端原生远程续跑 | `ai-conn-hook`：`PreToolUse` 支持 `ask_question` 远程回答（含快捷选项与离线回退）、可选 `--permission-prompt-mode` 权限弹窗转发（批准回传 `permissionOverrides`）及常规高危工具 `Fail-Closed` 拦截；`Stop` 自动跳过子代理与未完结 `tool_calls`、提取 `📋 **任务摘要**` 与最多 3 个结果附件并登记持久化会话支持任意时长回复续聊；`ai-conn setup --target antigravity --write` 一键配置 Hooks、工作区 `.agents/mcp_config.json`（自动注入 `AI_CONNECTOR_AGENT_ID=antigravity`）与委派规则 `.agents/rules/agent-delegation.md`，以及 **Core Gateway**（自动保活）+ **Desktop Bridge**（`ConversationService` 原生开窗 & `agentapi` 续聊）双 Sidecar；飞书群聊卡片带 `[Antigravity]` 来源标签 |
| **DeepSeek Harness 联动** | Cordis 自启插件（可选自动托管；共享网关模式只保留执行适配器）+ 原生回合结束/异常自动推卡与摘要约定注入 + 委派约定 systemPrompt section + 原生 Agent adapter（注册网关、心跳拉取任务、创建/恢复普通会话、执行与事件回传、`approval/request` 权限审批、`user-questions/request` 远程问答与 continued 回答、完成卡片回复续聊、最多 3 个结果附件自动推送）+ Stdio MCP（注入 `AI_CONNECTOR_AGENT_ID=dsh`） | `ai-conn setup --target deepseek-harness --write` / `ai-conn install-dsh-plugin` 安全生成 `~/.ai-connector/dsh/` 与合并 `cordis.patch.yml`（内置原生监听与 Agent adapter，默认不依赖外部 `dsh-hooks-claude-code`，需时用 `--with-hooks-bridge` 显式开启；插件加载后生成零隐私 `runtime-status.json` / `adapter-status.json` 供确认运行态；提供 `--no-approval-bridge` / `--no-question-bridge` / `--no-attachments` 等交互开关；默认 Agent id 为 `dsh`，历史 `deepseek-harness` 别名兼容），飞书卡片带 `[DeepSeek Harness]` 来源区分标签 |
| **通用 Stdio MCP Server** | 标准 MCP 工具接入任意兼容 Agent（Cursor / OpenClaw 等） | `ai-conn-mcp` / `ai-conn mcp`，暴露 `notify_progress`、`send_artifact`、`request_remote_decision`，以及多 Agent 任务工具 `list_agents`、`delegate_task`、`get_task_status`、`wait_task`、`cancel_task`（读取 `AI_CONNECTOR_AGENT_ID` 标识调用者） |
| **科研实验探针** | 实时捕获 `CUDA out of memory`、`Loss NaN`、SLURM 作业与最优指标 | `ai-conn run -- python train.py`，支持 `--auto-diagnose` 自动生成修复预案并发起 L3 审批 |
| **2 行 PyTorch SDK** | 零第三方依赖内嵌实验代码上报指标与异常堆栈 | `import ai_connector as ac` + `ac.connect(...)` / `with ac.watch(...) as p:` |
| **飞书 WebSocket 双向卡片** | 免公网 IP 出站长连接 + 4 色状态卡片 + 原地状态刷新 | 通道聚焦 **飞书 `feishu`**（生产）与 **`mock`**（离线测试），支持按钮选择与文本指令回传 |
| **本机审批详情** | 查看完整工具参数、上下文和决策回执 | 可选配置 `detail_web_base_url`，`/ui/approvals/{id}` 需网关主 Bearer 鉴权 |
| **LLM 语义压缩器** | 生成不超过 40 字的短文本摘要 `voice_brief` | 支持 `rule_based`、`ollama`、`openai_compatible`，脱敏前置，`blind` 禁止外部 LLM，超时回退规则压缩 |
| **协议与硬件预留** | 语言无关 JSON Schema + 4 色灯语/马达指纹状态机 | `protocol/schemas/` 与 `protocol/golden_vectors/` 冻结规范，预留 Phase 2 BLE GATT 4 指令协议 |

---

## 系统四层解耦架构

```text
[电脑 / 实验室 Linux GPU 服务器]
  ├── Agent 适配层: Codex App Server / Hooks | Claude Code Hooks | Antigravity Hooks & Bridge | DeepSeek Harness (Cordis/Hooks/MCP) | Stdio MCP
  └── 科研探针层:   `ai-conn run` CLI 包装器 | 2 行零依赖 PyTorch SDK (CUDA OOM / NaN / SLURM)
          │  (本地 Unix Domain Socket / 127.0.0.1 回环 HTTP + Bearer Token 隔离边界)
          ▼
[Core Gateway 异步中枢 (Local-First)]
  ├── 风险分级引擎: L1 自动放行 | L2 静默记录 | L3 强制挂起 HITL 审批
  ├── 远程任务启动器: `/task` 白名单工作区/历史对话选择 + 桌面端原生开窗 / CLI 执行 + 无超时续聊
  ├── 本地脱敏与压缩: strict/blind/debug 三档脱敏 + LLM/规则 <=40 字短文本摘要 + RFC 8785 PlanHash
  └── 统一状态机:   Running(蓝) / Done(绿) / NeedApproval(琥珀) / Error(红) · 超时 Fail-Closed
          │  (纯出站加密 WebSocket 长连接 / Tailscale，无需公网 IP)
          ▼
[移动端交互] ──▶ 飞书交互卡片 (feishu / mock) + 文字回复 + 可选只读审批详情
          │  (Phase 2 标准化 BLE GATT 4 指令协议)
          ▼
[Phase 2 随身微硬件] (按键 + 多色呼吸灯 + 线性马达，语音为候选能力)
```

---

## 典型场景配置示例

### 1. 启用本地 Ollama / OpenAI 兼容语义压缩器

编辑 `~/.ai-connector/config.toml` 的 `[semantic]` 节（API Key 仅通过 `api_key_env` 指定的环境变量读取，超时或失败会自动无缝回退到 `rule_based`，绝不阻塞审批）：

```toml
[semantic]
max_voice_brief_chars = 40
provider = "ollama"                  # 可选 "rule_based" | "ollama" | "openai_compatible"
endpoint = "http://127.0.0.1:11434/v1"
model = "qwen2.5:3b"
api_key_env = "AI_CONNECTOR_LLM_API_KEY"
timeout_seconds = 4.0
```

### 2. 在 PyTorch 训练脚本中 2 行接入探针

```python
import ai_connector as ac

with ac.watch("resnet50-ablation") as probe:
    for epoch in range(1, 100):
        loss, val_acc = train_one_epoch()
        probe.report(epoch=epoch, loss=loss, val_acc=val_acc)
```

### 3. 用 `ai-conn run` 包装命令并开启崩溃自动诊断

```bash
ai-conn run --auto-diagnose -- python train.py --epochs 50
```

### 4. 启用 Google Antigravity 桌面端原生远程任务与可选权限弹窗转发

在 `~/.ai-connector/config.toml` 配置 `[remote_launch]`（桌面端 **Desktop Bridge Sidecar** 在线时自动原生开窗并用 `agentapi` 续聊，离线自动回退后台 `agy` CLI），并在飞书发送 `/task`、`/new` 或 `新建任务`：

```toml
[remote_launch]
enabled = true
allowed_operator_ids = ["ou_你的open_id"]
workspace_base_dir = "~/projects"
launcher = "auto"                    # 可选 "agy" | "antigravity_desktop" | "auto"
desktop_model = ""                   # 留空沿用默认模型，也可填 "flash" / "pro" 等
```

- 如需把触发 Antigravity 本地弹窗的未授权 MCP 调用、工作区外文件读写及非自动放行终端命令也转发飞书审批，可在 `.agents/hooks.json` 为 `PreToolUse` 开启 `--permission-prompt-mode`（详见 [docs/agent-setup-guide.md](docs/agent-setup-guide.md) 与 [docs/feishu-live-testing-checklist.md](docs/feishu-live-testing-checklist.md)）。

### 5. 启用多 Agent 任务总线：单飞书机器人 + 跨 Agent 委派

仍然只使用 **一个飞书应用、一个 WebSocket 长连接、一个 Core Gateway**：Agent 之间不持有机器人凭据、不互相 @，所有委派经网关本地回环 API / MCP 任务总线完成。在 `config.toml` 的 `[[agents]]` 与 `[delegation]` 中声明 Agent 与允许方向（修改既有配置前先创建时间戳备份，禁止写入明文密钥）：

```toml
[[agents]]
id = "antigravity"
display_name = "Google Antigravity"
enabled = true
capabilities = ["code.edit", "shell.exec"]
workspace_roots = ["D:/projects"]
allowed_delegators = []

[[agents]]
id = "dsh"                              # DSH 新默认 Agent id；旧配置 deepseek-harness 仍兼容
display_name = "DeepSeek Harness"
enabled = true
capabilities = ["code.edit", "shell.exec"]
workspace_roots = ["D:/projects"]
allowed_delegators = ["antigravity"]

[delegation]
enabled = true
default_agent = "antigravity"           # /task 启动卡片默认选中的执行 Agent
max_depth = 1
max_children_per_parent = 8             # 阻断无限重试/扇出
task_timeout_seconds = 1800
max_concurrent_tasks = 2

[[delegation.allowed_pairs]]
from_agent = "antigravity"
to_agent = "dsh"
```

- **人工入口**：飞书发送 `/task` 后在卡片下拉框选择“执行 Agent”（选项来自 AgentRegistry，展示启用状态与能力），或直接发送 `/to dsh 运行消融实验` 快捷下发；选择会写入任务记录与卡片会话并路由到对应 adapter。
- **委派约定注入**：`ai-conn setup --target deepseek-harness --write` 会为 DSH MCP 进程注入 `AI_CONNECTOR_AGENT_ID=dsh` 并通过 Cordis `systemPrompt` section 注入委派规则；Antigravity 通过工作区 `.agents/mcp_config.json`（`AI_CONNECTOR_AGENT_ID=antigravity`）与 `.agents/rules/agent-delegation.md` 获得同一规则。旧配置缺少该变量时保持兼容。
- **结果返回**：父任务（如 Antigravity 根任务）通过任务上下文中的 `task_id` 调用 MCP `delegate_task(parent_task_id=...)` 创建子任务；子任务终态会写入父任务事件流水与 `result_summary`，同时调用方采用 **`wait_task` 轮询**（单次最长 30 秒、受父任务超时预算约束）获取结果——不依赖回调通道，避免推送丢失与无限等待。
- **安全阻断**：网关同时校验 `allowed_pairs` 与目标 `allowed_delegators`、工作区白名单、操作者白名单、自委派/环路/最大深度/每父任务子任务上限；终态任务禁止重放新事件，同一 `client_request_id` 幂等返回既有任务，L3 审批永远只能由人类决定。配置、IPC 端点与演示命令见 [docs/multi-agent-runtime.md](docs/multi-agent-runtime.md)、[docs/dsh-agent-adapter.md](docs/dsh-agent-adapter.md) 与 [docs/feishu-live-testing-checklist.md](docs/feishu-live-testing-checklist.md)。

---

## 常用 CLI 命令速查

| 命令 | 说明 |
| :--- | :--- |
| `ai-conn scan [--json]` | 只读扫描本机可用 AI Harness、GPU/SLURM 环境与工作区候选实验脚本 |
| `ai-conn setup` | 交互式或 `--non-interactive` 一键初始化配置、SQLite 与安全合并 Hook/MCP/Sidecar（支持 `--target` 多选、`--auto-targets` 与 `--mcp-agent-id`；Antigravity 目标自动注入 `AI_CONNECTOR_AGENT_ID=antigravity` 并写入委派规则） |
| `ai-conn init [--force]` | 生成默认 `~/.ai-connector/config.toml` 并初始化 SQLite 状态库 |
| `ai-conn doctor [--json]` | 7 项离线+在线全链路体检（支持 `--json` 脱敏输出） |
| `ai-conn gateway [--channel auto\|feishu\|mock\|none]` | 启动 Local-First Core Gateway 常驻守护进程 |
| `ai-conn status` | 查询运行中的 Core Gateway 状态、通道连通性与 `desktop_bridge` 状态 |
| `ai-conn test-feishu [--dry-run \| --wait]` | 校验飞书凭据并发送真机联调测试卡片 |
| `ai-conn run [--auto-diagnose] -- <cmd...>` | 包装运行训练/科研命令并监测 OOM / NaN / SLURM / 指标 |
| `ai-conn mcp` | 以 Stdio 模式启动通用 MCP Server |
| `ai-conn agent-worker` | 启动 Mock Agent Worker（本地回环长轮询拉取并完成网关任务；支持 `--once` / `--max-tasks`） |
| `ai-conn desktop-bridge [--register-once]` | 启动 Antigravity 桌面端桥接 Sidecar 或单次注册本机 LS 端点 |
| `ai-conn install-desktop-bridge` | 在 `~/.gemini/config/sidecars` 生成 `AI-connector Desktop Bridge` 的 `sidecar.json` |
| `ai-conn install-gateway-sidecar [--channel ...]` | 生成随 Google Antigravity 自动启动保活的 `AI-connector Core Gateway` `sidecar.json` |
| `ai-conn install-dsh-plugin` | 生成 DeepSeek Harness 自启 Cordis 插件（含摘要与委派约定 `systemPrompt` section）、原生 Agent adapter、专用 `hooks.json` 并安全合并 `cordis.patch.yml`（默认挂载自启网关、adapter 与 Stdio MCP 并注入 `AI_CONNECTOR_AGENT_ID=dsh`；支持 `--dsh-agent-id`、`--no-agent-adapter`、`--with-hooks-bridge`、`--uninstall`） |
| `ai-conn config validate` / `show` | 校验配置文件安全基线 / 脱敏展示当前配置 |
| `ai-conn plan-hash <json>` | 计算 RFC 8785 (JCS) 规范化字符串与 SHA-256 `PlanHash` |

---

## 文档索引

- [AGENTS.md](AGENTS.md)：仓库内开发与 Agent 协作架构铁律、跨进程边界与飞书任务摘要规范
- [图形安装向导](docs/setup-gui.md)与 [Windows 共享网关](docs/windows-shared-gateway.md)：安装与常驻托管是两步。
- [Agent 源码目录](docs/agent-code-layout.md)与 [Codex 适配器](docs/codex-agent-adapter.md)：专属模块、兼容入口与原生接入。
- [docs/agent-setup-guide.md](docs/agent-setup-guide.md)：面向外部 Coding Agent 的自动扫描与客户端挂载剧本
- [docs/feishu-live-testing-checklist.md](docs/feishu-live-testing-checklist.md)：飞书开放平台长连接配置、Antigravity 端到端联调与远程任务清单
- [docs/claude-code-hooks.md](docs/claude-code-hooks.md)：Claude Code Hooks 标准挂载与超时参数说明
- [protocol/README.md](protocol/README.md)：跨语言 JSON Schema、4 色状态机、BLE GATT 协议与 RFC 8785 黄金向量
- [docs/multi-agent-plan.md](docs/multi-agent-plan.md)：多 Agent 契约、单飞书机器人、任务总线、委派流程与回滚方案
- [docs/multi-agent-runtime.md](docs/multi-agent-runtime.md)：多 Agent 运行时、任务总线 IPC 与 Mock Worker 演示
- [docs/dsh-agent-adapter.md](docs/dsh-agent-adapter.md)：DeepSeek Harness 原生 Agent adapter（Cordis 接口、任务协议、卡片去重与真实客户端测试）
- [docs/mvp-execution-roadmap.md](docs/mvp-execution-roadmap.md)：学术圈切入战略与 MVP 四层软硬件执行路线图

---

## 开发与测试

```bash
uv sync --python 3.12 --dev
uv run pytest -q
```

---

**验证范围**：Windows 上 `uv run pytest -q` 实测 394 通过、2 跳过（默认未启用真实 DSH 冒烟）。Windows 上的图形向导已在干净源码副本中通过 `setup.cmd --check-ui`。本地测试、真实 DSH 运行时的 Mock 冒烟与飞书真机联调须分开判定；这些结果不代表每种桌面版本都已完成端到端验证。

## 发布前核对

不要把现用 checkout 直接整目录上传。包括 `.codex/hooks.json` 在内的本机生成配置可能含绝对路径；发布拟提交清单中应排除这类文件，或只保留使用占位符的示例。先检查暂存内容（包括已有暂存项），排除密钥、接收方 ID、实验日志、SQLite、备份和私有路径，并保留仓库根目录的许可证。仓库内的路线图不算当前已上线功能。

## 许可证

项目采用 [MIT 许可证](LICENSE)。公开发布前请核对首提交范围。详细架构演进规划参见 [docs/mvp-execution-roadmap.md](docs/mvp-execution-roadmap.md) 与 [AGENTS.md](AGENTS.md)。

Codex 可显式勾选用户级完成通知，仍须在客户端审查 Hook。Antigravity 可在向导勾选用户级 MCP，新工作区无需逐个注册 MCP；完成通知所需的 Antigravity 项目 Hook 仍需项目级配置。飞书远程项目根可在向导单独选择，不会自动开启远程执行或添加操作者。详见 [跨工作区设置](docs/setup-gui.md#跨工作区设置)。
