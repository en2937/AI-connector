# Agent source layout

| Agent | Dedicated implementation |
| --- | --- |
| Codex | `src/ai_connector/codex/`: App Server, desktop questions, interactions, result projection and desktop hooks |
| Antigravity | `src/ai_connector/antigravity/`: CLI/desktop launch, workspace discovery, bridge and hooks |
| DeepSeek Harness | `src/ai_connector/deepseek_harness/`: Cordis setup, native JavaScript adapter template and Hook entry |

The common configuration, gateway, SQLite, IPC, MCP, approval, Feishu channels,
task router, and launcher contracts still live in shared modules. Claude Code
and the compatible low-level Hook transport are intentionally shared.
Existing console commands, `python -m` Hook/Sidecar entry points and old import
paths are compatibility shims; users do not need to reinstall their Hook
configuration just because the source moved.
