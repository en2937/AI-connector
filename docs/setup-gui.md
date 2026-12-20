# Windows 图形安装向导

首次下载解压后，双击仓库根目录的 `setup.cmd`。如未安装 uv，先按 [uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/) 安装，再双击。向导只有在缺少可用项目环境时才询问是否执行 `uv sync --locked --no-dev`；选择否不会安装。需要带 Tkinter 的 Python；Windows 默认发行版通常已包含。

- **Step 1：检测并选择。** 只读扫描 Codex、Antigravity、DeepSeek Harness；只勾选要接入的 Agent。
- **Step 2：通道和工作区。** 首次推荐 Mock；使用飞书时可填群聊或用户接收 ID，不收集密钥。
- **Step 3：检查并写入。** 先展示目标，按「应用配置」才写；已有文件按原安装机制备份、合并。失败会保留此前日志和备份，修复报错后可重新应用。
- **Step 4：手动步骤与验收。** 页面按选择显示飞书发布与长连接配置、凭据环境变量及三类 Agent 的必要手工步骤。

自动范围：基础配置和 SQLite、Codex MCP（如已存在同名项则原样保留）、Antigravity 全局 Hook/MCP/规则（默认 `~/.gemini/config/`，含权限审查与工作区自动避让；在 Step 2 取消勾选全局 Hook 时改为写入所选项目 `.agents/`）、DSH Cordis 插件。不会修改计划任务或安装全局 Antigravity Sidecar；不会启动网关或发送真实飞书消息。原生授权、Hook 信任、操作者/工作区白名单、真实设备测试由您确认。

如需和现用部署分开，PowerShell 可以单独启动向导：`setup.cmd --workspace <测试项目> --config <测试配置> --codex-home <临时Codex目录> --dsh-home <临时DSH目录> --dsh-assets <临时插件目录>`。不要把测试网关指向生产 SQLite 或同时使用相同端口。

## 跨工作区设置

Codex MCP 与 DSH Cordis 继续使用用户级配置。Antigravity 在 Step 2 默认勾选用户级全局 Hook（`~/.gemini/config/hooks.json`，含权限审查与 `--skip-if-workspace-hook` 工作区避让）及用户级 MCP（如已有同名 MCP 则保留）；如需改为仅挂载单个项目，取消勾选全局 Hook 即可。Codex 可显式勾选用户级完成通知，向导合并用户的 hooks.json，不修改信任设置。首次使用请在 Codex Settings → Hooks 审查，同一项目若已有旧版 Stop/Interrupt Hook，请检查重复项。参见 [Codex Hook 指南](codex-agent-adapter.md) 和 [官方 Hook 文档](https://learn.chatgpt.com/docs/hooks)。

Step 2 可显式填写飞书远程项目根，应用前会显示；不会自动启用远程执行或授权操作者。留空不改已有远程根，新安装默认关闭远程执行。启用时必须配置明确的绝对项目根，并另设操作者白名单；原有 Agent 工作区限制与线程绑定仍然适用。迁移时，已有根目录之外的项目及历史结果卡不得用于飞书启动或续聊；通知与本地 MCP 不因此被禁用。 位于根目录内是必要条件，不等于所有目录都出现在飞书菜单：Codex 可以列出根下一级目录，另外两个客户端仍以已登记或 Adapter 上报的项目为准，也须满足各自的权限与工作区设置。
