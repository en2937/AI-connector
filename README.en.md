# AI-connector

[中文](README.md) | **English**

AI-connector is a local-first AI agent gateway. Use one local gateway and a Feishu bot to start tasks across Codex, Google Antigravity, and DeepSeek Harness, receive completion updates, and handle approvals or questions where supported. Claude Code Hooks, generic Stdio MCP, and research probes are also available.

This is **0.1.0 Alpha**. Start from a full source checkout and verify locally with **Mock** before connecting Feishu. MCP installation and native remote execution are separate steps.

## Quickstart

### Windows setup wizard

Download or clone the full source and double-click `setup.cmd`. If there is no usable project environment, install [uv](https://docs.astral.sh/uv/getting-started/installation/) first. The script asks before running `uv sync --locked --no-dev`. The wizard needs Python 3.11+ with Tkinter.

- **Step 1:** Detect and select one or more agents.
- **Step 2:** Choose the workspace and channel. Start with Mock.
- **Step 3:** Review the files and confirm before applying the changes.
- **Step 4:** Follow the manual setup and verification instructions for the selected agents.

Once configured, run `uv run --no-sync ai-conn doctor` and `uv run --no-sync ai-conn gateway --channel mock` from the checkout. In another terminal, run `uv run --no-sync ai-conn status`. If you chose a custom configuration file, set `AI_CONNECTOR_CONFIG` to the same path in both terminals. Do not start a second gateway on the same port.

The wizard does not install desktop apps, collect Feishu secrets, start the gateway, register scheduled tasks, or install global Antigravity sidecars. See the [wizard guide](docs/setup-gui.md) and the optional [shared Windows gateway](docs/windows-shared-gateway.md).

### Command line from source

```bash
uv tool install .
ai-conn scan --json
ai-conn setup
ai-conn doctor
ai-conn gateway --channel mock
```

Alternatively, use `pipx install .`. Pick explicit targets before writing configuration; detection does not imply authorization. See the [agent setup guide](docs/agent-setup-guide.md).

| Agent | What the wizard configures | What still needs setup or verification |
| --- | --- | --- |
| Codex | Stdio MCP; preserves existing entries with the same name | Desktop Hook installation and trust; App Server, thread binding and workspace policy for native execution. [Adapter guide](docs/codex-agent-adapter.md) |
| Google Antigravity | Workspace Hooks, MCP and delegation rules | Client trust and Desktop Bridge for native desktop launch or continuation. [Setup guide](docs/agent-setup-guide.md) |
| DeepSeek Harness (`dsh`) | Cordis plugin and MCP | Reopen the client, verify adapter registration, then configure delegation and allowed workspaces if needed. [Adapter guide](docs/dsh-agent-adapter.md) |

### Connect Feishu

Create and publish a custom app with bot messaging and WebSocket events/callbacks (`im.message.receive_v1`, `card.action.trigger`) using the [live checklist](docs/feishu-live-testing-checklist.md). Set `AI_CONNECTOR_FEISHU_APP_ID` and `AI_CONNECTOR_FEISHU_APP_SECRET` in the local process environment; set `[mobile].feishu_receive_id` and explicitly allow the operators and workspace root needed for remote tasks. Do not store secrets in the repository or launcher configs.

Use `ai-conn doctor` to check the configuration. `ai-conn test-feishu --wait` sends a **real test card**; run it manually once the recipient and test environment are confirmed. Then launch `ai-conn gateway --channel feishu`, check the actual WebSocket connection, and use `/task` in the intended Feishu conversation. `channel_connected=true` alone does not verify delivery or callbacks.

## Security and privacy

The gateway uses local IPC by default. Feishu and optional external LLM processing can send redacted content out of the machine; approved attachments may also be uploaded to Feishu. `blind` mode disables external LLM summaries and local attachment uploads. Keep secrets, logs, SQLite and generated backups out of Git.

L3 approvals use an RFC 8785 `PlanHash` and fail closed on disconnects, mismatches or timeout. Approving a plan explicitly approves the original action. Use the dedicated Deny button to refuse; question answers do not constitute approval decisions.

### Upgrading from a Release with Voice Features

Local TTS, the H5 approval page, browser speech recognition, and dedicated voice tokens have been retired. Voice links in older cards have expired. The gateway ignores legacy `[mobile]` keys `tts_enabled`, `tts_command`, and `language`, so existing TOML files still load.

Use the Feishu buttons to approve or deny a request, or reply with a correction in text. Set `[mobile].detail_web_base_url` to include a read-only `/ui/approvals/{id}` link on approval cards. Open it locally or over a private tunnel using an HTTP client that can send the gateway's `Authorization: Bearer` header. The IPC field `voice_brief` continues to carry the short text summary for existing clients and SQLite data.

---

## Capability Matrix

| Layer | Capabilities | Entrypoints / Protocols / Highlights |
| :--- | :--- | :--- |
| **Core Gateway** | Async approval state machine + risk engine + SQLite WAL persistence | `ai-conn gateway`; L1 (auto-allow read-only) / L2 (silent log) / L3 (blocking HITL `Fail-Closed`), optional `remote_forward_delay_seconds` |
| **Codex** | App Server remote runs and continuation; supported desktop Q&A and completion updates | Configure MCP, desktop Hooks, and native execution separately. See the [adapter guide](docs/codex-agent-adapter.md). |
| **Claude Code Hooks** | Deterministic tool-call interception & completion reporting | `ai-conn-claude-hook` (`PermissionRequest`, `Notification`, `Stop`), fast startup, `Fail-Closed` deny on errors |
| **Google Antigravity** | 3-mode `PreToolUse` interception/forwarding, smart non-blocking `Stop`, dual Sidecars & native desktop remote continuation | `ai-conn-hook`: `PreToolUse` handles `ask_question` remote answers (with quick options & local fallback), optional `--permission-prompt-mode` prompt forwarding (returning `permissionOverrides`), and `Fail-Closed` blocking for regular high-risk tools; `Stop` skips subagents and pending `tool_calls`, extracts `📋 **任务摘要**` plus up to 3 result attachments, and persists card sessions for unlimited-time reply follow-ups; `ai-conn setup --target antigravity --write` configures Hooks plus **Core Gateway** (auto-keepalive) & **Desktop Bridge** (`ConversationService` native chat creation & `agentapi` continuation) Sidecars; Feishu cards show `[Antigravity]` badges |
| **DeepSeek Harness** | Zero-dep Cordis autostart plugin (optional gateway owner; use only the adapter when a shared gateway owns the process) + native turn-completion/error card auto-push & summary prompt + native Agent adapter (register/heartbeat/task pull, session create/resume, `approval/request` permission approval, `user-questions/request` remote Q&A with continued answers, completion-card reply continuation, up to 3 auto-pushed result attachments) + Stdio MCP | `ai-conn setup --target deepseek-harness --write` / `ai-conn install-dsh-plugin` writes `~/.ai-connector/dsh/` and merges `cordis.patch.yml` (built-in native lifecycle push + Agent adapter by default without external `dsh-hooks-claude-code`; opt in with `--with-hooks-bridge`; `--no-approval-bridge` / `--no-question-bridge` / `--no-attachments` disable interaction bridges; a zero-privacy `runtime-status.json` / `adapter-status.json` is written next to the plugin after load); Feishu cards display `[DeepSeek Harness]` source badges |
| **Stdio MCP Server** | Standard MCP tools for Cursor, OpenClaw, and custom agents | `ai-conn-mcp` / `ai-conn mcp` exposing `notify_progress`, `send_artifact`, and `request_remote_decision` |
| **Research Probe** | Detects `CUDA out of memory`, `Loss NaN`, SLURM states & best metrics | `ai-conn run -- python train.py`, optional `--auto-diagnose` generating recovery plans for L3 approval |
| **2-Line PyTorch SDK** | Zero-dependency training telemetry & exception capture | `import ai_connector as ac` + `ac.connect(...)` / `with ac.watch(...) as p:` |
| **Feishu WebSocket Cards** | Outbound-only WSS + 4-color status cards + in-place card updates | Focused on **Feishu (`feishu`)** and local **`mock`** channel, supporting button picks and text follow-ups |
| **Local Approval Details** | Read full tool parameters, context, and the decision receipt | Optional `detail_web_base_url`. `/ui/approvals/{id}` requires the gateway Bearer token |
| **LLM Semantic Compressor** | Compresses long traces and diffs into a short text `voice_brief` of up to 40 characters | Supports `rule_based`, `ollama`, and `openai_compatible`. Redacts input first, disables external LLMs in `blind`, and falls back to rules on timeout |
| **Protocol & Phase 2 BLE** | Language-agnostic JSON Schemas & 4-state hardware profiles | Frozen under `protocol/schemas/` and `protocol/golden_vectors/`, ready for Phase 2 BLE GATT micro-hardware |

---

## Four-Layer Decoupled Architecture

```text
[Workstation / Linux GPU Server]
  ├── Agent Adapters:  Codex App Server / Hooks | Claude Code Hooks | Antigravity Hooks & Bridge | DeepSeek Harness (Cordis/Hooks/MCP) | Stdio MCP
  └── Research Probes: `ai-conn run` wrapper | 2-line zero-dep PyTorch SDK (OOM / NaN / SLURM)
          │  (Local Unix Domain Socket / 127.0.0.1 loopback HTTP + Bearer Token boundary)
          ▼
[Core Gateway (Local-First)]
  ├── Risk Engine:     L1 auto-allow | L2 silent log | L3 blocking HITL approval
  ├── Remote Launcher: `/task` allowlisted workspace/session picker + desktop native chat / CLI execution + unlimited follow-up
  ├── Sanitizer & LLM: strict/blind/debug redaction + short text summary (<=40 chars) + RFC 8785 PlanHash
  └── State Machine:   Running(Blue) / Done(Green) / NeedApproval(Amber) / Error(Red) · Fail-Closed
          │  (Outbound-only encrypted WebSocket / Tailscale — no public IP needed)
          ▼
[Mobile Interaction] ──▶ Feishu Interactive Cards (feishu / mock) + text replies + optional read-only approval details
          │  (Phase 2 BLE GATT 4-command protocol)
          ▼
[Phase 2 Wearable Micro-Hardware] (Button + RGB breathing LED + LRA haptics, with voice under consideration)
```

---

## Common Recipes

### 1. Enable Local Ollama / OpenAI-Compatible Semantic Compression

Update `[semantic]` in `~/.ai-connector/config.toml` (the API key is read only from the `api_key_env` environment variable; timeouts or HTTP failures transparently fall back to `rule_based`):

```toml
[semantic]
max_voice_brief_chars = 40
provider = "ollama"                  # "rule_based" | "ollama" | "openai_compatible"
endpoint = "http://127.0.0.1:11434/v1"
model = "qwen2.5:3b"
api_key_env = "AI_CONNECTOR_LLM_API_KEY"
timeout_seconds = 4.0
```

### 2. Embed the 2-Line PyTorch Probe SDK

```python
import ai_connector as ac

with ac.watch("resnet50-ablation") as probe:
    for epoch in range(1, 100):
        loss, val_acc = train_one_epoch()
        probe.report(epoch=epoch, loss=loss, val_acc=val_acc)
```

### 3. Wrap Training Commands with Auto-Diagnosis

```bash
ai-conn run --auto-diagnose -- python train.py --epochs 50
```

### 4. Enable Native Antigravity Desktop Remote Tasks & Optional Permission Prompt Forwarding

Configure `[remote_launch]` in `~/.ai-connector/config.toml` (opens native desktop chats and continues via `agentapi` when **Desktop Bridge Sidecar** is online, falling back to `agy` CLI when offline), then send `/task`, `/new`, or `新建任务` in Feishu:

```toml
[remote_launch]
enabled = true
allowed_operator_ids = ["ou_your_open_id"]
workspace_base_dir = "~/projects"
launcher = "auto"                    # "agy" | "antigravity_desktop" | "auto"
desktop_model = ""                   # empty uses default model; supports "flash", "pro", etc.
```

- To also forward Antigravity permission prompts (ungranted MCP calls, out-of-workspace file access, and non-auto/high-risk commands) to Feishu, enable `--permission-prompt-mode` in `.agents/hooks.json` (see [docs/agent-setup-guide.md](docs/agent-setup-guide.md) and [docs/feishu-live-testing-checklist.md](docs/feishu-live-testing-checklist.md)).

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `ai-conn scan [--json]` | Read-only scan of local AI harnesses, GPU/SLURM environment, and candidate experiment scripts |
| `ai-conn setup` | Guided or `--non-interactive` setup for config, SQLite, and safe Hook/MCP/Sidecar merging (supports `--target` & `--auto-targets`) |
| `ai-conn init [--force]` | Generate example `~/.ai-connector/config.toml` and initialize the SQLite database |
| `ai-conn doctor [--json]` | 7-point offline + online health check (supports `--json` redacted output) |
| `ai-conn gateway [--channel auto\|feishu\|mock\|none]` | Start the Local-First Core Gateway daemon |
| `ai-conn status` | Query running Core Gateway status, channel state, and `desktop_bridge` status over local IPC |
| `ai-conn test-feishu [--dry-run \| --wait]` | Validate Feishu credentials and run an interactive card smoke test |
| `ai-conn run [--auto-diagnose] -- <cmd...>` | Wrap a training/research command to monitor OOM / NaN / SLURM / metrics |
| `ai-conn mcp` | Run the Stdio MCP Server |
| `ai-conn desktop-bridge [--register-once]` | Run the Antigravity Desktop Bridge Sidecar or register the local LS endpoint once |
| `ai-conn install-desktop-bridge` | Generate `sidecar.json` for `AI-connector Desktop Bridge` under `~/.gemini/config/sidecars` |
| `ai-conn install-gateway-sidecar [--channel ...]` | Install the `AI-connector Core Gateway` `sidecar.json` managed automatically by Google Antigravity |
| `ai-conn install-dsh-plugin` | Generate DeepSeek Harness Cordis autostart plugin, native Agent adapter, dedicated `hooks.json`, and merge `cordis.patch.yml` (mounts autostart gateway + adapter + Stdio MCP by default; supports interaction switches, `--with-hooks-bridge`, `--uninstall`) |
| `ai-conn config validate` / `show` | Validate config security baseline / print redacted config |
| `ai-conn plan-hash <json>` | Compute RFC 8785 (JCS) canonical JSON and SHA-256 `PlanHash` |

---

## Documentation Index

- [AGENTS.md](AGENTS.md): Engineering invariants, IPC isolation boundaries, and Feishu task summary format for coding agents
- [Windows wizard](docs/setup-gui.md) and [shared gateway](docs/windows-shared-gateway.md): installation and lifecycle are configured separately.
- [Agent source layout](docs/agent-code-layout.md), [Codex adapter](docs/codex-agent-adapter.md), [DSH adapter](docs/dsh-agent-adapter.md), and [multi-agent runtime](docs/multi-agent-runtime.md).
- [docs/agent-setup-guide.md](docs/agent-setup-guide.md): Automated scanning and safe client setup playbook for external coding agents
- [docs/feishu-live-testing-checklist.md](docs/feishu-live-testing-checklist.md): Feishu long-connection setup, Antigravity end-to-end testing, and remote task launching
- [docs/claude-code-hooks.md](docs/claude-code-hooks.md): Claude Code Hooks mounting and timeout alignment guide
- [protocol/README.md](protocol/README.md): Language-agnostic JSON Schemas, 4-state hardware profiles, BLE GATT commands, and RFC 8785 golden vectors
- [docs/mvp-execution-roadmap.md](docs/mvp-execution-roadmap.md): Academic adoption strategy and four-layer MVP hardware/software roadmap

---

## Development & Testing

```bash
uv sync --python 3.12 --dev
uv run pytest -q
```

---

**Verification scope:** On Windows, `uv run pytest -q` passed 394 tests and skipped 2 opt-in DSH runtime smoke tests. `setup.cmd --check-ui` has passed on Windows from a clean source copy. Local tests, mock-backed tests with a real DSH runtime, and live Feishu acceptance are distinct checks. Testing one does not establish the others for every desktop version.

## Before publishing

Do not upload the entire working checkout. Generated local configuration such as `.codex/hooks.json` can contain absolute paths; exclude it or publish a placeholder-only example. Audit the actual staged contents, including earlier staged changes, for secrets, recipient IDs, experiment logs, SQLite files, backups, and private paths. Roadmap items are not shipped features.

## License

This project is licensed under the [MIT License](LICENSE). Audit the initial commit contents before a public release. See [docs/mvp-execution-roadmap.md](docs/mvp-execution-roadmap.md) and [AGENTS.md](AGENTS.md) for the full architecture and roadmap.

Codex user-level completion Hooks are opt-in and still require client review. The wizard can register user-level Antigravity MCP for new workspaces. Antigravity completion notifications still require project Hooks. The optional Feishu project root does not enable remote execution or add operators.
