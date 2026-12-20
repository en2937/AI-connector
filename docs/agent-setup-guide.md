# AI-connector 外部 Agent 自动安装与配置剧本

本指南专为 **Coding Agent（如 Claude Code、Google Antigravity、Codex CLI、Cursor、Windsurf、OpenCode）** 编写。当用户将本仓库交给 Agent，要求“帮我自动扫描并配置好指定 Agent 或科研环境”时，请严格按本剧本执行。

## 先选合适的入口

普通 Windows 用户优先双击根目录 `setup.cmd`，按 [Step 1–4](setup-gui.md) 选择 Codex、Antigravity、DeepSeek Harness 中的任意组合。向导仅为所选目标写入，先预览再确认；不启动现用网关、不安装计划任务，也不安装 Antigravity 全局 Sidecar。需要独立常驻托管时另见 [Windows 共享网关](windows-shared-gateway.md)，避免与 Sidecar/Cordis 重复启动。下面的 CLI 剧本适合无图形的环境或高级定向安装，也包含 Claude Code 与通用 MCP。

权限和能力须分开核对：Codex MCP 不是桌面 Hook，也不是 App Server；Antigravity 的项目 Hook 并不自动完成桌面 Bridge；DSH 需要实际加载 Cordis 插件并看到 Adapter 注册。公开文档和排障输出使用占位符，勿复制个人安装路径、聊天 ID、凭据或运行日志。

---

## 一、不可逾越的安全与隔离铁律

1. **严禁明文写入密钥**：绝不能将 `AI_CONNECTOR_FEISHU_APP_SECRET`、`AI_CONNECTOR_LLM_API_KEY`、`AI_CONNECTOR_IPC_TOKEN` 或任何 Token/密码写入 `config.toml`、`settings.json`、`mcp.json` 或仓库文件。凭据必须由用户自己注入本机环境变量。
2. **严禁无备份覆盖现有配置**：修改 `~/.ai-connector/config.toml`、Claude `settings.json`、Cursor/Codex/Windsurf/Antigravity 配置前，必须先创建时间戳备份，且只合并 `ai-connector` 相关键，严禁破坏用户的其他 MCP Server、Hook 或主题配置。
3. **严守 `Fail-Closed` 与本机回环底线**：不得修改 `fail_closed = true`、`tcp_host = "127.0.0.1"` 或引入 `ws://` 明文远程中继。
4. **如实告知能力边界**。Claude Code、Google Antigravity 与 DeepSeek Harness 支持确定性 Hook 拦截。Codex CLI、Cursor、Windsurf 和 OpenCode 的安装配置提供 Stdio MCP 主动工具调用（`notify_progress`、`send_artifact`、`request_remote_decision`）。Windows Codex 的远程执行与线程续聊另由 [Codex 执行适配器](codex-agent-adapter.md) 提供，桌面原生审批由 Codex 处理。

---

## 二、标准 5 步自动安装流程

### 第 1 步：只读扫描本机环境

在写入任何文件前，先在仓库根目录执行只读扫描（若已经同步项目环境但未全局安装，使用 `uv run --no-sync`）：

```bash
uv run --no-sync ai-conn scan --json
```

向用户简要汇报扫描结果：
- 已检测到的 AI Harness、当前接入状态（已接入 / 未接入）与能力级别（原生 Hook vs 仅 MCP）；
- 本机 GPU（NVIDIA/AMD）、SLURM 调度器与工具链（`uv` / `conda` / `torchrun` / `wandb`）；
- 当前工作区中识别到的候选实验脚本。

若用户明确指定了目标 Agent，以用户指定为准；若用户要求“全部可用都配好”，参考 `recommended_setup_targets` 预览，再按明确范围逐个挂载。若扫描没有推荐目标，旧 CLI 的自动模式可能回退到 Claude Code，不应直接用 `--write`。

### 第 2 步：独立虚拟环境安装

优先使用 `uv tool install` 或 `pipx install` 隔离安装，避免污染实验室 Conda / PyTorch 环境：

```bash
# 首选（隔离环境 + 全局命令入口）
uv tool install .

# 若无 uv 但有 pipx
pipx install .

# 兜底方案（仅建议在专用虚拟环境内使用）
pip install .
```

安装完成后确认 `ai-conn --version`、`ai-conn-mcp` 等全局入口可用。

### 第 3 步：初始化网关配置并按目标 Agent 安全挂载

先确定交互通道模式：
- 若用户要做真机飞书联调，使用 `--channel feishu`（若已知群聊/用户 ID 可加 `--feishu-receive-id <oc_xxx|ou_xxx>`）；
- 若用户暂未注册飞书应用或仅需本地离线体验，使用 `--channel mock`。

#### 3.1 通用初始化与一键原生接入（支持自动备份合并）

```bash
# 方式 A：根据 scan 自动识别并接入 Claude Code / Antigravity / DeepSeek Harness / .agents MCP
ai-conn setup --auto-targets --channel mock --write --non-interactive

# 方式 B：显式指定接入目标（如 claude-code、antigravity、deepseek-harness、mcp 或 all）
ai-conn setup --target claude-code --channel feishu --write --non-interactive
```

#### 3.2 各客户端精准挂载对照表

| 目标 Agent | 能力级别 | 目标配置文件路径 | 执行方式（务必先备份再合并） |
| :--- | :--- | :--- | :--- |
| **Claude Code** | 原生 Hook 拦截（`PermissionRequest` / `Notification` / `Stop`） | `~/.claude/settings.json` | `ai-conn setup --target claude-code --channel <feishu\|mock> --write --non-interactive` |
| **Google Antigravity** | 原生**全局** Hook（默认 `~/.gemini/config/hooks.json`：`PreToolUse` `--permission-prompt-mode` 权限审查 + `ask_question` + 非阻塞 `Stop` 自动摘要与附件，内置 `--skip-if-workspace-hook` 自动避让自带 `ai-connector` Hook 的工作区）+ 双 Sidecar（Gateway 自动拉起 + Desktop Bridge `ConversationService`/`agentapi` 续聊）+ 全局 MCP（自动注入 `AI_CONNECTOR_AGENT_ID=antigravity`）+ 全局委派与摘要规则 | 全局 `~/.gemini/config/hooks.json`、`~/.gemini/config/mcp_config.json`、`~/.gemini/config/rules/{agent-delegation.md,feishu-summary.md}`、`~/.gemini/config/sidecars/{ai-connector-gateway,ai-connector-bridge}/sidecar.json`（可选显式传入 `--antigravity-hooks ./.agents/hooks.json` 仅挂载工作区；**严禁修改 `~/.gemini/config/config.json`**） | 1) `ai-conn setup --target antigravity --channel <feishu\|mock> --write --non-interactive`（默认自动合并全局 `hooks.json`、`mcp_config.json`、全局规则并生成两个 Sidecar；修改既有 JSON/规则前自动备份；在 `.venv` 中运行时自动写入绝对路径，避免脱离虚拟环境后命令失效）<br>2) 仅挂载当前工作区时加 `--antigravity-hooks ./.agents/hooks.json`<br>（如需单独重装 Sidecar：`ai-conn install-gateway-sidecar` / `ai-conn install-desktop-bridge`） |
| **DeepSeek Harness** | 原生自启 + 回合完成/异常自动推卡与摘要约定注入（Cordis `gateway-autostart.mjs`）+ 委派约定 `systemPrompt` section + 原生 Agent adapter（`agent-adapter.mjs`，Cordis 原生服务注册网关、心跳拉取任务、创建/恢复普通会话并回传事件；`approval/request` 权限审批、`user-questions/request` 远程问答、完成卡片回复续聊、结果附件自动推送）+ Stdio MCP（注入 `AI_CONNECTOR_AGENT_ID=dsh`）+ 可选 Hook 桥接（默认不依赖外部 `dsh-hooks-claude-code`） | `~/.ai-connector/dsh/{gateway-autostart.mjs,agent-adapter.mjs,task-sessions.json,adapter-status.json,hooks.json,runtime-status.json}`、`$DSH_HOME/profiles/desktop/cordis.patch.yml`（默认 `~/.dsh/profiles/desktop/cordis.patch.yml`） | `ai-conn setup --target deepseek-harness --channel <feishu\|mock> --write --non-interactive`<br>（单独更新/重装/卸载：`ai-conn install-dsh-plugin [--dsh-agent-id <id> \| --no-agent-adapter \| --no-approval-bridge \| --no-question-bridge \| --no-attachments \| --delegated-approval-policy ask \| --keep-alive-on-exit \| --with-hooks-bridge \| --uninstall]`；默认 `dsh`，历史 `deepseek-harness` 仍兼容；使用 adapter 与卡片续聊前需在 `config.toml` 的 `[[agents]]` 中声明同 id Agent 并开启 `[delegation].enabled=true`，详见 [dsh-agent-adapter.md](dsh-agent-adapter.md)） |
| **Cursor** | 仅 Stdio MCP 主动工具 | `~/.cursor/mcp.json`（或工作区 `.cursor/mcp.json`） | `ai-conn setup --target mcp --mcp-config ~/.cursor/mcp.json --write --non-interactive` |
| **Windsurf** | 仅 Stdio MCP 主动工具 | `~/.codeium/windsurf/mcp_config.json` | `ai-conn setup --target mcp --mcp-config ~/.codeium/windsurf/mcp_config.json --write --non-interactive` |
| **Windows Codex 桌面端** | 飞书选择卡与同线程回复 | `~/.ai-connector/config.toml` | 按 [授权项目选择卡](codex-agent-adapter.md#接收所有授权项目的选择卡) 配置单人白名单与 Codex 能力，重启空闲网关。需要[在当前轮次接收飞书回答](codex-agent-adapter.md#在当前轮次接收飞书回答)时配置专用等待工具。无需逐项目安装 Hook。 |
| **Codex CLI** | 仅 Stdio MCP 主动工具 | `~/.codex/config.toml` | 先创建时间戳备份 `~/.codex/config.toml.bak.<timestamp>`，再检查不存在 `[mcp_servers.ai-connector]` 后追加下方 TOML 片段 |
| **OpenCode** | 仅 Stdio MCP 主动工具 | `~/.config/opencode/opencode.json`（或工作区 `opencode.json`） | 先备份 JSON，再按下方 OpenCode JSON 片段合并 `mcp.ai-connector` |

**Codex CLI (`~/.codex/config.toml`) 追加片段模板**（前提：`ai-conn-mcp` 已在 PATH；若仅开发态运行请用 `command = "uv"` 与 `args = ["run", "--no-sync", "--quiet", "--directory", "<REPO_ABS_PATH>", "ai-conn-mcp"]`）：

```toml
[mcp_servers.ai-connector]
command = "ai-conn-mcp"
args = []

[mcp_servers.ai-connector.env]
PYTHONUTF8 = "1"
```

**OpenCode (`opencode.json`) 合并片段模板**：

```json
{
  "mcp": {
    "ai-connector": {
      "type": "local",
      "command": ["ai-conn-mcp"],
      "enabled": true,
      "environment": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

> **调用者身份注入（阶段五）**：Antigravity 工作区/全局 MCP 配置会写入 `env.AI_CONNECTOR_AGENT_ID=antigravity`，DSH Cordis MCP 配置会写入 `env.AI_CONNECTOR_AGENT_ID=dsh`（或 `--dsh-agent-id` 指定值）；这是网关识别 Agent 委派调用者的依据。通用 MCP 客户端可使用 `ai-conn setup --target mcp --mcp-agent-id <已声明 Agent id>` 显式注入；保持旧配置不写该变量时所有既有工具行为仍然兼容。

#### 3.3 Google Antigravity 按需进阶配置（可选）

`ai-conn setup --target antigravity --write` **默认挂载全局 `~/.gemini/config/hooks.json`**，覆盖本机全部 Antigravity 会话（包含 `ask_question` 远程交互转发、`--permission-prompt-mode` 权限弹窗转发、非阻塞 `Stop` 自动摘要与最多 3 个结果附件、持久化卡片会话支持无超时回复续聊），并自带 `--skip-if-workspace-hook`（当进入自带已启用 `ai-connector` Hook 的工作区时自动避让重复事件、仅保留未覆盖工具的权限审查），同时生成全局 `mcp_config.json`、`rules/agent-delegation.md`、缺失时自动补充 `rules/feishu-summary.md`（`trigger: always_on`）以及双 Sidecar 自动托管。若需调整为工作区级别，可按以下说明配置：

1. **改为仅挂载单工作区**：显式运行 `ai-conn setup --target antigravity --antigravity-hooks ./.agents/hooks.json --channel <feishu|mock> --write --non-interactive`（工作区默认仅转发 `ask_question` 与 `Stop`，不含 `--permission-prompt-mode`）；仓库自身 `.agents/hooks.json` 模板保持 `"enabled": true` 以照顾未安装全局 Hook 的克隆用户。
2. **自定义工作区权限弹窗转发（`--permission-prompt-mode`）**：如在单工作区模式下也需转发未授权 `call_mcp_tool`、工作区外文件读写及非自动放行/高危 `run_command`（批准回传 `permissionOverrides`，超时或断连平滑回退 `{"decision": "ask"}` 交回本地弹窗），可在备份后将 `.agents/hooks.json` 的 `PreToolUse` `matcher` 改为 `ask_question|call_mcp_tool|run_command|read_file|write_file|edit_file|view_file|replace_file_content|multi_replace_file_content`，并在 `command` 末尾追加 `--permission-prompt-mode`（Windows 开发态 `uv run` 务必保留 `--no-sync --quiet`）。
3. **开启飞书远程任务启动器（`[remote_launch]`）**：在 `~/.ai-connector/config.toml` 设置 `enabled = true`、`allowed_operator_ids = ["ou_xxx"]`、`launcher = "auto"`（桌面端 Bridge Sidecar 在线时通过 `ConversationService` 原生开窗并用 `agentapi send-message --as-user` 续聊，离线自动回退 `agy` CLI）或 `"antigravity_desktop"`，按需设置 `desktop_model`（如 `"flash"`、`"pro"`）。
4. **启用单飞书机器人下的多 Agent 委派（Antigravity→DSH）**：先备份 `~/.ai-connector/config.toml`，按 [README.md](../README.md) 第 5 节示例声明 `[[agents]]`（推荐 id 为 `antigravity` 与 `dsh`、填写 `workspace_roots`、`dsh` 的 `allowed_delegators = ["antigravity"]`）与 `[delegation]`（`enabled = true`、`default_agent`、`max_depth`、`max_children_per_parent` 及 `[[delegation.allowed_pairs]]` 的 `antigravity -> dsh`）；重启网关后，手机飞书 `/task` 卡片会出现“执行 Agent”下拉框（展示启用状态/能力，默认选中 `default_agent`），也可用 `/to <agent> <指令>` 直接派发。选择会写入任务记录与卡片会话并路由到对应 adapter。`ai-conn setup --target antigravity --write` 会写入委派规则 `.agents/rules/agent-delegation.md` 并备份旧规则；DSH 侧由插件注入 `systemPrompt` 委派 section。Antigravity 子任务结果通过 MCP `wait_task` 轮询获取并同时写入父任务事件/`result_summary`，L3 审批仍只能由人类在飞书/本机决定。

#### 3.4 科研实验探针说明

- 对扫描到的训练/评测脚本（如 `train.py`），提示用户用以下方式启动监控（支持 GPU OOM / Loss NaN / SLURM / 最优指标捕获）：
  ```bash
  ai-conn run -- python train.py
  # 如需崩溃自动生成诊断修复预案并发起 L3 审批：
  ai-conn run --auto-diagnose -- python train.py
  ```
- 若用户希望代码内上报训练指标，指导在训练脚本加入 2 行零依赖 SDK：
  ```python
  import ai_connector as ac
  with ac.watch("exp-name") as probe:
      probe.report(epoch=1, loss=0.12)
  ```

### 第 4 步：人工接力环节（仅 `feishu` 模式需要）

Agent **不能**代用户在飞书开放平台创建应用，也不应接收或代写明文密钥。若通道设为 `feishu`，请明确列出以下待用户本机执行的步骤：

1. 按 [docs/feishu-live-testing-checklist.md](feishu-live-testing-checklist.md) 创建飞书自建应用并开启 WebSocket 长连接；
2. 用户自行在终端或系统环境变量中设置飞书凭据：
   - **若使用 Google Antigravity Sidecar 或 DeepSeek Harness Cordis 插件自动托管网关（推荐）**：请通过系统/用户级持久化环境变量写入，随后重启对应桌面端即可自动拉起网关（切勿写入 `sidecar.json`、`cordis.patch.yml`、`config.toml` 或读取 `.credentials.yaml`）：
     - Windows PowerShell（用户级持久化）：`[Environment]::SetEnvironmentVariable("AI_CONNECTOR_FEISHU_APP_ID", "cli_xxx", "User"); [Environment]::SetEnvironmentVariable("AI_CONNECTOR_FEISHU_APP_SECRET", "xxx", "User")`
     - Linux / macOS：写入 `~/.zshrc` 或 `~/.bashrc` 后重开应用
   - **若在当前终端手动运行 `ai-conn gateway`**：
     - PowerShell：`$env:AI_CONNECTOR_FEISHU_APP_ID="cli_xxx"; $env:AI_CONNECTOR_FEISHU_APP_SECRET="xxx"`
     - Bash：`export AI_CONNECTOR_FEISHU_APP_ID="cli_xxx" AI_CONNECTOR_FEISHU_APP_SECRET="xxx"`
3. 若尚未配置接收 ID，提示用户在 `~/.ai-connector/config.toml` 的 `[mobile]` 节填入 `feishu_receive_id = "oc_xxx"`（或 `"ou_xxx"`），并按需确认 `[remote_launch].workspace_base_dir`。

### 第 5 步：自动化验收与收尾提示

配置写入后，运行全链路诊断与复扫验证（注意使用 `--json` 核验结果，且绝不输出密钥）：

```bash
ai-conn doctor --json
ai-conn scan --json --no-runtime-probes
```

向用户报告：
1. 已安装版本及备份文件位置；
2. 已配置完成的目标 Agent 列表与对应配置文件路径；
3. `ai-conn doctor` 各检查项结果；
4. **核验运行态与重启对应客户端**：
   - 运行 `ai-conn status` 核验本地网关在线状态；接入 Google Antigravity 时可一并确认 `desktop_bridge.connected` 与 `supports_send_as_user` 状态（若仅在单次桌面端对话临时挂载，可在该对话内执行 `ai-conn desktop-bridge --register-once`）；
   - 明确提醒用户：**重启对应的 IDE / CLI（Claude Code、Cursor、Antigravity、DeepSeek Harness 等）使新 Hook / MCP 生效**：
     - **Google Antigravity 自动托管模式**：在 Automations 面板启用 **`AI-connector Core Gateway`** 与 **`AI-connector Desktop Bridge`**（`[Open Automations Dashboard](sidecar://dashboard)`）后，每次打开 Antigravity 会自动拉起并保活核心网关，无需每次手动开终端；
     - **DeepSeek Harness 自动托管模式**：重启 DeepSeek Harness 桌面端后，`ai-connector-gateway` Cordis 插件会在启动时探活本地 IPC（若网关未在线则自动拉起并在关闭桌面端时默认自动退出，若外部已启动则自动复用且绝不误杀），同时原生监听回合结束/异常事件自动推送完成卡片并通过 `systemPrompt` 注入精简任务摘要约定（默认不挂载外部 `dsh-hooks-claude-code` 包，飞书同一群聊内卡片会自动展示 `[DeepSeek Harness]` 与 `[Antigravity]` 来源标签）；插件真正加载后会在 `~/.ai-connector/dsh/runtime-status.json` 写入仅含加载时间、模式、摘要提示词注册状态与最近一次事件上报结果的零隐私运行态，可用于确认插件是否已在桌面端生效；
     - **其他客户端或手动模式**：给出常驻网关启动命令：
       ```bash
       ai-conn gateway --channel mock    # 或 --channel feishu
       ```
