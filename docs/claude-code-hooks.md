# Claude Code Hooks 标准挂载指南

`ai-conn-claude-hook`（并同步提供兼容子入口 `ai-conn-hook claude-code`，底层均调用 `src/ai_connector/hooks/claude_code_hook.py`）是纯 Python 3.11+ 标准库实现的确定性 Hook 转发器，保证毫秒级冷启动，并将 `PermissionRequest` 严格锁定为 **Fail-Closed**（网关未启动、401 鉴权失败、JSON 异常或审批超时一律返回 `deny`）。

## 1. 推荐安装方式

在实验室服务器或本机推荐通过 `uv tool install` 或 `pipx` 独立环境安装，避免污染科研实验的 Conda / PyTorch 环境：

```bash
uv tool install .
```

安装后即可全局直接调用 `ai-conn-claude-hook`（或 `ai-conn-hook claude-code`）以及 `ai-conn`、`ai-conn-mcp`。

## 2. 挂载到 `~/.claude/settings.json` 或 `.claude/settings.json`

参考 [docs/claude-code-settings.example.json](claude-code-settings.example.json)，将 `hooks` 节合并到你的 `~/.claude/settings.json`（全局生效）或项目目录 `.claude/settings.json`（仅当前项目生效）：

```json
{
  "hooks": {
    "PermissionRequest": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "ai-conn-claude-hook --event PermissionRequest --timeout 300",
            "timeout": 315
          }
        ]
      }
    ],
    "Notification": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "ai-conn-claude-hook --event Notification --timeout 2",
            "timeout": 5
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "ai-conn-claude-hook --event Stop --timeout 2",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

## 3. 兼容子入口与开发态用法

- **兼容子入口**：如果环境中已有 `ai-conn-hook`，也可直接使用 `ai-conn-hook claude-code --event PermissionRequest --timeout 300`。
- **开发态 `uv run`**：未全局安装时可将上述 `command` 替换为：
  ```text
  uv run --no-sync --quiet --directory /path/to/AI-connector ai-conn-claude-hook --event PermissionRequest --timeout 300
  ```
  其中 `--no-sync` 用于跳过每次触发 Hook 时的 `.venv` 自动同步重建，既能降低冷启动延迟，也能避免在 Windows 下与运行中的 `ai-conn` / `ai-conn-mcp` 进程产生 `.venv` 文件锁冲突。
- **极简单文件直连**：也可直接用系统 Python 3.11+ 运行单文件 `python3 /path/to/AI-connector/src/ai_connector/hooks/claude_code_hook.py --event PermissionRequest --timeout 300`，无需任何虚拟环境依赖。

## 4. 关键安全与超时说明

- **Fail-Closed 超时匹配**：外层 Claude Code Hook 的 `timeout`（示例为 `315` 秒）必须大于内层 `--timeout`（示例为 `300` 秒），确保网关超时拒绝回执能够完整返回给 Claude Code，而不会被外层直接强杀。
- **非阻塞通知**：`Notification`（支持 `permission_prompt` 与 `idle_prompt`）和 `Stop`（自动提取 `📋 **任务摘要**` 并提炼成 `<=40` 字短文本摘要 `voice_brief`）均使用短超时上报 `/v1/events`，即使网关未启动也仅写 `stderr` 降级，绝不阻塞 Claude Code 退出。
