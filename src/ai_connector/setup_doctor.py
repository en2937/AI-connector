"""AI-connector 一键初始化引导（`ai-conn setup`）与全链路自检（`ai-conn doctor`）。

严格遵守 AGENTS.md 与跨进程边界规范：
1. 全程仅依赖 Python 3.11+ 标准库及轻量配置/协议/IPC 客户端模块，绝不导入 `lark_oapi` 或网关重型模块；
2. 写入任意已存在的 `config.toml` 或 Hook/MCP JSON 前强制创建时间戳备份，且只合并 `ai-connector` 相关键，绝不覆盖用户无关配置；
3. 全程脱敏：绝不在终端日志、JSON 报告或引导输出中打印任何 Secret、Token 或环境变量明文值。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import socket
import sys
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Sequence, TextIO

from ai_connector.config import (
    AppConfig,
    ConfigError,
    load_config,
    read_env_var,
    resolve_config_path,
    write_example_config,
)
from ai_connector.delegation_contract import build_antigravity_delegation_rule
from ai_connector.antigravity.desktop_bridge_sidecar import (
    DEFAULT_BRIDGE_SIDECAR_NAME,
    DEFAULT_GATEWAY_SIDECAR_NAME,
    build_bridge_sidecar_doc,
    build_gateway_sidecar_doc,
    write_sidecar_json,
)
from ai_connector.deepseek_harness.dsh_plugin import (
    DEFAULT_DSH_PROFILE,
    build_cordis_managed_block,
    build_dsh_hooks_doc,
    inspect_dsh_integration,
    install_dsh_plugin,
    resolve_cordis_patch_path,
    resolve_dsh_assets_dir,
    resolve_dsh_home,
)
from ai_connector.install_utils import (
    create_timestamped_backup,
    detect_repo_dir,
    format_command_line,
    write_generated_text,
)
from ai_connector.ipc_client import (
    IPCAuthError,
    IPCClientError,
    IPCConnectionError,
    LocalIPCClient,
)
from ai_connector.jcs import JCSValidationError, canonicalize_jcs, compute_plan_hash
from ai_connector.protocol import get_protocol_root
from ai_connector.storage import SQLiteStorage

ALLOWED_SETUP_TARGETS = ("claude-code", "antigravity", "deepseek-harness", "mcp")
ALLOWED_SETUP_CHANNELS = ("feishu", "mock")
ALLOWED_RECEIVE_ID_TYPES = ("chat_id", "open_id", "user_id")

_SECTION_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_TOML_KV_RE = re.compile(r"^(\s*)([A-Za-z0-9_-]+)\s*=")


@dataclass(frozen=True)
class DoctorCheckResult:
    """单项自检结果（严格不含任何明文密钥）。"""

    name: str
    title: str
    status: str  # "PASS" | "WARN" | "FAIL"
    summary: str
    hint: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def update_toml_section_keys(
    content: str,
    *,
    section: str,
    updates: dict[str, str],
) -> str:
    """在不破坏其他配置节和注释的前提下，精准更新或插入指定 TOML 节的键值。"""
    if not updates:
        return content

    newline = "\r\n" if "\r\n" in content else "\n"
    lines = content.splitlines()
    sec_start: int | None = None
    sec_end = len(lines)

    for idx, line in enumerate(lines):
        if sec_start is not None and line.lstrip().startswith("[["):
            sec_end = idx
            break
        match = _SECTION_HEADER_RE.match(line)
        if not match:
            continue
        sec_name = match.group(1).strip()
        if sec_start is None and sec_name == section:
            sec_start = idx
        elif sec_start is not None:
            sec_end = idx
            break

    rendered = {k: f"{k} = {_toml_quote(v)}" for k, v in updates.items()}

    if sec_start is None:
        new_lines = list(lines)
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        new_lines.append(f"[{section}]")
        for key in updates:
            new_lines.append(rendered[key])
        return newline.join(new_lines) + newline

    replaced_keys: set[str] = set()
    for idx in range(sec_start + 1, sec_end):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        kv_match = _TOML_KV_RE.match(lines[idx])
        if not kv_match:
            continue
        indent, key = kv_match.group(1), kv_match.group(2)
        if key in rendered and key not in replaced_keys:
            lines[idx] = f"{indent}{rendered[key]}"
            replaced_keys.add(key)

    missing_keys = [k for k in updates if k not in replaced_keys]
    if missing_keys:
        insert_pos = sec_end
        while insert_pos > sec_start + 1 and not lines[insert_pos - 1].strip():
            insert_pos -= 1
        for offset, key in enumerate(missing_keys):
            lines.insert(insert_pos + offset, rendered[key])

    return newline.join(lines) + newline


def default_antigravity_global_hooks_path() -> Path:
    """返回 Google Antigravity 全局生命周期 Hooks 路径（覆盖本机全部工作区）。"""
    return Path.home() / ".gemini" / "config" / "hooks.json"


def default_antigravity_global_mcp_path() -> Path:
    """返回 Google Antigravity 全局 MCP 配置路径。"""
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


def _is_antigravity_global_hooks_path(path: Path) -> bool:
    """判断路径是否指向 `~/.gemini/config/hooks.json` 全局 Hooks 配置。"""
    lowered = [part.lower() for part in path.parts]
    return len(lowered) >= 3 and lowered[-3:] == [".gemini", "config", "hooks.json"]


def _is_path_inside(candidate: Path, parent: Path) -> bool:
    try:
        resolved_cand = candidate.resolve()
        resolved_parent = parent.resolve()
    except OSError:
        return False
    if os.name == "nt":
        c_str = os.path.normcase(str(resolved_cand))
        p_str = os.path.normcase(str(resolved_parent)).rstrip("\\/")
        return c_str == p_str or c_str.startswith(p_str + os.sep)
    return resolved_cand == resolved_parent or resolved_cand.is_relative_to(resolved_parent)


def _find_global_binary(binary_name: str, *, repo_dir: Path | None) -> str | None:
    """查找位于系统全局 PATH 的入口；排除仓库私有 `.venv`，避免桌面端脱离虚拟环境后失效。"""
    found = shutil.which(binary_name)
    if not found:
        return None
    if repo_dir is not None and _is_path_inside(Path(found), repo_dir / ".venv"):
        return None
    return binary_name


def _resolve_command_prefix(
    binary_name: str,
    *,
    repo_dir: Path | None,
    prefer_global: bool = True,
    prefer_absolute_venv: bool = False,
) -> tuple[str, list[str]]:
    """返回可执行命令及其参数前缀；优先真实全局 PATH，仓库开发态按需用绝对路径或 uv run。"""
    if prefer_global and _find_global_binary(binary_name, repo_dir=repo_dir):
        return binary_name, []
    if prefer_absolute_venv and repo_dir is not None:
        scripts_dir = repo_dir / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        if binary_name == "ai-conn-hook":
            venv_py = scripts_dir / ("python.exe" if os.name == "nt" else "python")
            hook_script = (
                repo_dir / "src" / "ai_connector" / "antigravity" / "antigravity_hook.py"
            )
            if venv_py.is_file() and hook_script.is_file():
                return str(venv_py), ["-B", str(hook_script)]
        venv_bin = scripts_dir / (f"{binary_name}.exe" if os.name == "nt" else binary_name)
        if venv_bin.is_file():
            return str(venv_bin), []
    if repo_dir is not None and shutil.which("uv"):
        return "uv", [
            "run",
            "--no-sync",
            "--quiet",
            "--directory",
            repo_dir.as_posix(),
            binary_name,
        ]
    return binary_name, []


def build_claude_code_hooks_snippet(*, repo_dir: Path | None) -> dict[str, Any]:
    """生成 Claude Code settings.json 所需的 hooks 配置片段。"""
    cmd_bin, prefix = _resolve_command_prefix("ai-conn-claude-hook", repo_dir=repo_dir)
    return {
        "hooks": {
            "PermissionRequest": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_command_line(
                                cmd_bin,
                                prefix,
                                ["--event", "PermissionRequest", "--timeout", "300"],
                            ),
                            "timeout": 315,
                        }
                    ],
                }
            ],
            "Notification": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_command_line(
                                cmd_bin,
                                prefix,
                                ["--event", "Notification", "--timeout", "2"],
                            ),
                            "timeout": 5,
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_command_line(
                                cmd_bin,
                                prefix,
                                ["--event", "Stop", "--timeout", "2"],
                            ),
                            "timeout": 5,
                        }
                    ],
                }
            ],
        }
    }


ANTIGRAVITY_ASK_QUESTION_MATCHER = "ask_question"
ANTIGRAVITY_PERMISSION_PROMPT_MATCHER = (
    "ask_question|call_mcp_tool|run_command|"
    "read_file|write_file|edit_file|view_file|"
    "replace_file_content|multi_replace_file_content"
)


def build_antigravity_hooks_snippet(
    *,
    repo_dir: Path | None,
    include_permission_prompts: bool = False,
    skip_if_workspace_hook: bool = False,
    global_mode: bool = False,
) -> dict[str, Any]:
    """生成 Antigravity 全局或工作区 hooks.json 所需的 ai-connector 配置片段。"""
    cmd_bin, prefix = _resolve_command_prefix(
        "ai-conn-hook",
        repo_dir=repo_dir,
        prefer_absolute_venv=global_mode,
    )
    if include_permission_prompts:
        matcher = ANTIGRAVITY_PERMISSION_PROMPT_MATCHER
        pre_args = [
            "--event",
            "PreToolUse",
            "--timeout",
            "300",
            "--permission-prompt-mode",
        ]
    else:
        matcher = ANTIGRAVITY_ASK_QUESTION_MATCHER
        pre_args = [
            "--event",
            "PreToolUse",
            "--timeout",
            "300",
        ]
    stop_args = ["--event", "Stop", "--timeout", "10"]
    if skip_if_workspace_hook:
        pre_args.append("--skip-if-workspace-hook")
        stop_args.append("--skip-if-workspace-hook")
    return {
        "ai-connector": {
            "enabled": True,
            "PreToolUse": [
                {
                    "matcher": matcher,
                    "hooks": [
                        {
                            "type": "command",
                            "command": format_command_line(
                                cmd_bin,
                                prefix,
                                pre_args,
                            ),
                            "timeout": 315,
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": format_command_line(
                        cmd_bin,
                        prefix,
                        stop_args,
                    ),
                    "timeout": 15,
                }
            ],
        }
    }


def _build_global_feishu_summary_rule(repo_dir: Path | None) -> str:
    """构造带 always_on frontmatter 的全局飞书任务摘要规则文本。"""
    frontmatter = (
        "---\n"
        "trigger: always_on\n"
        "description: 每次任务完成输出最终回复时，在末尾附带 80–200 字（不超过 250 字）的飞书任务摘要块\n"
        "---\n\n"
    )
    if repo_dir is not None:
        src_rule = repo_dir / ".agents" / "rules" / "feishu-summary.md"
        if src_rule.is_file():
            body = src_rule.read_text(encoding="utf-8").lstrip()
            if body.startswith("---\n"):
                return body
            return frontmatter + body
    return (
        frontmatter
        + "# 任务完成反馈与飞书精简摘要规范\n\n"
        + "每次完成任务并输出最终回复时，于回复最末尾空一行加分隔线 `---` 后附带：\n\n"
        + "```markdown\n---\n\n📋 **任务摘要**\n<80–200 字、不超过 250 字的纯文本摘要>\n```\n\n"
        + "摘要块内禁止使用代码块、链接、图片或表格，严禁包含密钥或敏感绝对路径。\n"
    )


def build_mcp_server_snippet(
    *,
    repo_dir: Path | None,
    agent_id: str | None = None,
    prefer_absolute_venv: bool = False,
) -> dict[str, Any]:
    """生成标准 mcpServers.ai-connector Stdio 配置片段。

    传入 agent_id 时注入 AI_CONNECTOR_AGENT_ID，供网关识别调用者身份；
    未传入时保持旧配置兼容（不写入该变量）。
    """
    cmd_bin, prefix = _resolve_command_prefix(
        "ai-conn-mcp",
        repo_dir=repo_dir,
        prefer_absolute_venv=prefer_absolute_venv,
    )
    env: dict[str, str] = {"PYTHONUTF8": "1"}
    cleaned_agent = (agent_id or "").strip()
    if cleaned_agent:
        env["AI_CONNECTOR_AGENT_ID"] = cleaned_agent
    return {
        "mcpServers": {
            "ai-connector": {
                "command": cmd_bin,
                "args": prefix,
                "env": env,
            }
        }
    }


def _looks_like_antigravity_mcp_path(path: Path) -> bool:
    """根据路径判断 MCP 配置是否属于 Antigravity 工作区/全局配置。"""
    lowered = [part.lower() for part in path.parts]
    return ".gemini" in lowered or ".agents" in lowered


def _is_ai_connector_claude_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks_list = entry.get("hooks")
    if not isinstance(hooks_list, list):
        return False
    for item in hooks_list:
        if not isinstance(item, dict):
            continue
        cmd = str(item.get("command") or "")
        if "ai-conn-claude-hook" in cmd or "ai-conn-hook claude-code" in cmd:
            return True
    return False


def _merge_claude_settings(existing: dict[str, Any], snippet: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    hooks_obj = merged.get("hooks")
    if hooks_obj is None:
        hooks_dict: dict[str, Any] = {}
    elif isinstance(hooks_obj, dict):
        hooks_dict = dict(hooks_obj)
    else:
        raise ValueError("现有 Claude settings.json 中 `hooks` 字段不是 JSON 对象，拒绝覆盖。")

    new_hooks: dict[str, Any] = snippet["hooks"]
    for event_name, desired_entries in new_hooks.items():
        desired = desired_entries[0]
        cur_val = hooks_dict.get(event_name)
        if cur_val is None:
            hooks_dict[event_name] = [desired]
            continue
        if not isinstance(cur_val, list):
            raise ValueError(
                f"现有 Claude settings.json 中 `hooks.{event_name}` 不是数组，拒绝覆盖。"
            )
        updated_list: list[Any] = []
        replaced = False
        for item in cur_val:
            if _is_ai_connector_claude_hook_entry(item):
                if not replaced:
                    updated_list.append(desired)
                    replaced = True
            else:
                updated_list.append(item)
        if not replaced:
            updated_list.append(desired)
        hooks_dict[event_name] = updated_list

    merged["hooks"] = hooks_dict
    return merged


def _merge_antigravity_hooks(existing: dict[str, Any], snippet: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    merged["ai-connector"] = snippet["ai-connector"]
    return merged


def _merge_mcp_config(existing: dict[str, Any], snippet: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    servers_obj = merged.get("mcpServers")
    if servers_obj is None:
        servers_dict: dict[str, Any] = {}
    elif isinstance(servers_obj, dict):
        servers_dict = dict(servers_obj)
    else:
        raise ValueError("现有 MCP 配置文件中 `mcpServers` 字段不是 JSON 对象，拒绝覆盖。")
    servers_dict["ai-connector"] = snippet["mcpServers"]["ai-connector"]
    merged["mcpServers"] = servers_dict
    return merged


def safe_merge_json_file(
    target_path: Path,
    *,
    snippet: dict[str, Any],
    merge_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> tuple[Path, Path | None]:
    """安全备份并合并写入 JSON 文件；若原文件不是合法 JSON 对象则拒绝写入。"""
    existing: dict[str, Any] = {}
    backup_path: Path | None = None

    exists = target_path.exists()
    if exists:
        raw = target_path.read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"目标文件 {target_path} 不是合法 JSON，已拒绝覆盖以避免丢失原有配置: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise ValueError(
                f"目标文件 {target_path} 顶层必须是 JSON 对象，已拒绝覆盖。"
            )
        existing = parsed

    merged = merge_fn(existing, snippet)
    if exists:
        if merged == existing:
            return target_path, None
        backup_path = create_timestamped_backup(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target_path, backup_path


def _normalize_targets(raw_targets: Sequence[str] | None) -> list[str]:
    if not raw_targets:
        return []
    alias_tokens = {"dsh": "deepseek-harness"}
    result: list[str] = []
    for item in raw_targets:
        for part in str(item).split(","):
            tok = part.strip().lower()
            if not tok:
                continue
            tok = alias_tokens.get(tok, tok)
            if tok == "all":
                for t in ALLOWED_SETUP_TARGETS:
                    if t not in result:
                        result.append(t)
            elif tok in ALLOWED_SETUP_TARGETS:
                if tok not in result:
                    result.append(tok)
            else:
                raise ValueError(
                    f"不支持的接入目标 {tok!r}，可选：{', '.join(ALLOWED_SETUP_TARGETS)} 或 all"
                )
    return result


def _prompt_targets(
    input_fn: Callable[[str], str],
    out: TextIO,
) -> list[str]:
    out.write(
        "\n[1/4] 请选择要接入的对象（可多选，逗号分隔，回车默认 claude-code）：\n"
        "  1) claude-code      — Claude Code Hooks (~/.claude/settings.json)\n"
        "  2) antigravity      — Google Antigravity Hooks + Sidecars (Gateway & Desktop Bridge)\n"
        "  3) deepseek-harness — DeepSeek Harness Cordis 自启插件 + Hooks + MCP\n"
        "  4) mcp              — 通用 Stdio MCP Server (.agents/mcp_config.json)\n"
        "  5) all              — 全部生成\n"
    )
    out.flush()
    raw = input_fn("请输入选项 [1]: ").strip().lower()
    if not raw:
        return ["claude-code"]
    alias_map = {
        "1": "claude-code",
        "2": "antigravity",
        "3": "deepseek-harness",
        "4": "mcp",
        "5": "all",
    }
    mapped = [alias_map.get(tok.strip(), tok.strip()) for tok in raw.split(",") if tok.strip()]
    return _normalize_targets(mapped)


def _prompt_channel(
    input_fn: Callable[[str], str],
    out: TextIO,
) -> str:
    out.write(
        "\n[2/4] 请选择交互通道模式（回车默认 feishu）：\n"
        "  1) feishu — 飞书自建应用 WebSocket 双向卡片（推荐）\n"
        "  2) mock   — 本地离线模拟通道（无需手机，适合本机验证）\n"
    )
    out.flush()
    raw = input_fn("请输入通道 [1]: ").strip().lower()
    if not raw or raw in {"1", "feishu"}:
        return "feishu"
    if raw in {"2", "mock"}:
        return "mock"
    raise ValueError(f"不支持的通道模式 {raw!r}，仅支持 feishu 或 mock")


def _prompt_feishu_receive(
    input_fn: Callable[[str], str],
    out: TextIO,
    *,
    default_type: str,
) -> tuple[str, str]:
    out.write(
        "\n[3/4] 配置飞书接收目标（App ID / Secret 请通过环境变量注入，切勿写入配置文件）：\n"
        "  提示：可直接回车跳过，稍后在 config.toml 的 [mobile].feishu_receive_id 补填。\n"
    )
    out.flush()
    receive_id = input_fn("请输入 feishu_receive_id（chat_id / open_id，可留空）: ").strip()
    if not receive_id:
        return "", default_type
    if receive_id.startswith("ou_"):
        inferred_type = "open_id"
    elif receive_id.startswith("oc_"):
        inferred_type = "chat_id"
    else:
        inferred_type = default_type
    raw_type = input_fn(
        f"请输入 feishu_receive_id_type (chat_id/open_id/user_id) [{inferred_type}]: "
    ).strip()
    id_type = raw_type or inferred_type
    if id_type not in ALLOWED_RECEIVE_ID_TYPES:
        raise ValueError(f"非法的 feishu_receive_id_type: {id_type!r}")
    return receive_id, id_type


def _prompt_write_hooks(
    input_fn: Callable[[str], str],
    out: TextIO,
) -> bool:
    out.write(
        "\n[4/4] 是否自动备份原文件并安全合并写入 Hook / MCP 配置？（输入 n 仅在终端打印片段）\n"
    )
    out.flush()
    raw = input_fn("自动合并写入？[Y/n]: ").strip().lower()
    return raw in {"", "y", "yes"}


def run_setup(
    *,
    config_path: Path | None = None,
    targets: Sequence[str] | None = None,
    channel: str | None = None,
    feishu_receive_id: str | None = None,
    feishu_receive_id_type: str = "chat_id",
    write_hooks: bool | None = None,
    non_interactive: bool = False,
    auto_targets: bool = False,
    config_only: bool = False,
    claude_settings_path: Path | None = None,
    antigravity_hooks_path: Path | None = None,
    antigravity_sidecars_dir: Path | None = None,
    install_antigravity_sidecars: bool = True,
    install_antigravity_mcp: bool = True,
    mcp_config_path: Path | None = None,
    mcp_agent_id: str | None = None,
    dsh_home: Path | None = None,
    dsh_profile: str = DEFAULT_DSH_PROFILE,
    dsh_assets_dir: Path | None = None,
    dsh_keep_alive_on_exit: bool = False,
    dsh_hooks_bridge: bool = False,
    repo_dir: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    stdout: TextIO | None = None,
) -> int:
    """执行一键引导：初始化 config.toml + SQLite，并生成或安全合并 Hook/MCP 配置。"""
    out = stdout if stdout is not None else sys.stdout
    prompt_fn = input_fn if input_fn is not None else input
    resolved_targets = _normalize_targets(targets)
    resolved_channel = channel.strip().lower() if channel else None
    if resolved_channel is not None and resolved_channel not in ALLOWED_SETUP_CHANNELS:
        raise ValueError(
            f"不支持的通道 {resolved_channel!r}，仅支持：{', '.join(ALLOWED_SETUP_CHANNELS)}"
        )
    if feishu_receive_id_type not in ALLOWED_RECEIVE_ID_TYPES:
        raise ValueError(f"非法的 feishu_receive_id_type: {feishu_receive_id_type!r}")

    if not resolved_targets and auto_targets:
        from ai_connector.scanner import scan_environment

        scan_report = scan_environment(
            config_path=config_path,
            skip_runtime_probes=True,
        )
        detected_targets = _normalize_targets(scan_report.get("recommended_setup_targets"))
        if detected_targets:
            resolved_targets = detected_targets
            out.write(f"[auto-targets] 自动识别接入目标: {', '.join(resolved_targets)}\n")
        else:
            resolved_targets = ["claude-code"]
            out.write("[auto-targets] 未检测到已安装的特定 Harness，已回退默认目标: claude-code\n")

    if not non_interactive:
        if not resolved_targets:
            resolved_targets = _prompt_targets(prompt_fn, out)
        if resolved_channel is None:
            resolved_channel = _prompt_channel(prompt_fn, out)
        if resolved_channel == "feishu" and feishu_receive_id is None:
            feishu_receive_id, feishu_receive_id_type = _prompt_feishu_receive(
                prompt_fn, out, default_type=feishu_receive_id_type
            )
        if write_hooks is None:
            write_hooks = _prompt_write_hooks(prompt_fn, out)
    else:
        if not resolved_targets and not config_only:
            resolved_targets = ["claude-code"]
        if resolved_channel is None:
            resolved_channel = "feishu"
        if write_hooks is None:
            write_hooks = False

    target_cfg_path = resolve_config_path(config_path)
    cfg_existed = target_cfg_path.exists()
    if not cfg_existed:
        write_example_config(target_cfg_path, overwrite=False)
    raw_toml = target_cfg_path.read_text(encoding="utf-8")

    mobile_updates: dict[str, str] = {"provider": resolved_channel}
    if feishu_receive_id is not None and feishu_receive_id.strip():
        mobile_updates["feishu_receive_id"] = feishu_receive_id.strip()
        mobile_updates["feishu_receive_id_type"] = feishu_receive_id_type
    elif resolved_channel == "feishu" and feishu_receive_id_type != "chat_id":
        mobile_updates["feishu_receive_id_type"] = feishu_receive_id_type

    # 忽略取值相同的键，保留用户原有的行内注释和引号格式。
    mobile = tomllib.loads(raw_toml).get("mobile", {})
    if isinstance(mobile, dict):
        mobile_updates = {k: v for k, v in mobile_updates.items() if mobile.get(k) != v}
    updated_toml = update_toml_section_keys(
        raw_toml,
        section="mobile",
        updates=mobile_updates,
    )
    cfg_backup = None
    cfg_action = "配置未变" if cfg_existed else "已创建配置"
    if updated_toml != raw_toml:
        if cfg_existed:
            cfg_backup = create_timestamped_backup(target_cfg_path)
            cfg_action = "已备份并更新配置"
        target_cfg_path.write_text(updated_toml, encoding="utf-8")
    if os.name == "posix":
        try:
            os.chmod(target_cfg_path, 0o600)
        except OSError:
            pass

    cfg = load_config(target_cfg_path)
    with SQLiteStorage(cfg.gateway.db_path) as storage:
        storage.initialize()

    out.write("\n=== AI-connector 初始化完成 ===\n")
    out.write(f"- {cfg_action}: {target_cfg_path}\n")
    if cfg_backup is not None:
        out.write(f"- 原配置备份: {cfg_backup}\n")
    out.write(f"- SQLite 状态库: {cfg.gateway.db_path}\n")
    out.write(f"- 通道模式: {cfg.mobile.provider} (privacy_mode={cfg.mobile.privacy_mode})\n")

    effective_repo_dir = detect_repo_dir(repo_dir)
    target_paths = {
        "claude-code": (claude_settings_path or (Path.home() / ".claude" / "settings.json")).expanduser(),
        "antigravity": (antigravity_hooks_path or default_antigravity_global_hooks_path()).expanduser(),
        "mcp": (mcp_config_path or (Path.cwd() / ".agents" / "mcp_config.json")).expanduser(),
    }
    is_global_ag_hooks = _is_antigravity_global_hooks_path(target_paths["antigravity"])
    explicit_mcp_agent_id = (mcp_agent_id or "").strip() or None

    for target_name in resolved_targets:
        if target_name == "deepseek-harness":
            continue
        dest_path = target_paths[target_name]
        if target_name == "claude-code":
            snippet = build_claude_code_hooks_snippet(repo_dir=effective_repo_dir)
            merge_fn = _merge_claude_settings
            label = "Claude Code Hooks"
        elif target_name == "antigravity":
            snippet = build_antigravity_hooks_snippet(
                repo_dir=effective_repo_dir,
                include_permission_prompts=is_global_ag_hooks,
                skip_if_workspace_hook=is_global_ag_hooks,
                global_mode=is_global_ag_hooks,
            )
            merge_fn = _merge_antigravity_hooks
            label = "Antigravity 全局 Hooks" if is_global_ag_hooks else "Antigravity Hooks"
        else:
            inferred_agent_id = explicit_mcp_agent_id or (
                "antigravity"
                if (
                    "antigravity" in resolved_targets
                    or _looks_like_antigravity_mcp_path(dest_path)
                )
                else None
            )
            snippet = build_mcp_server_snippet(
                repo_dir=effective_repo_dir,
                agent_id=inferred_agent_id,
                prefer_absolute_venv=_looks_like_antigravity_mcp_path(dest_path),
            )
            merge_fn = _merge_mcp_config
            label = (
                f"MCP Server (AI_CONNECTOR_AGENT_ID={inferred_agent_id})"
                if inferred_agent_id
                else "MCP Server"
            )

        if write_hooks:
            written_path, json_backup = safe_merge_json_file(
                dest_path,
                snippet=snippet,
                merge_fn=merge_fn,
            )
            out.write(f"- [{label}] 已安全合并写入: {written_path}\n")
            if json_backup is not None:
                out.write(f"  原文件已备份至: {json_backup}\n")
        else:
            out.write(f"\n--- [{label}] 建议配置片段（目标路径: {dest_path}）---\n")
            out.write(json.dumps(snippet, ensure_ascii=False, indent=2) + "\n")

    if "antigravity" in resolved_targets:
        ag_hooks_path = target_paths["antigravity"]
        ag_mcp_path = ag_hooks_path.parent / "mcp_config.json"
        mcp_dest = target_paths["mcp"]
        same_mcp_path = False
        try:
            same_mcp_path = ag_mcp_path.resolve() == mcp_dest.resolve()
        except OSError:
            same_mcp_path = ag_mcp_path == mcp_dest
        # Antigravity 全局/工作区 MCP 必须注入调用者身份 AI_CONNECTOR_AGENT_ID=antigravity；
        # 若 mcp 目标已写入同一路径则跳过，避免重复备份与冲突。
        if install_antigravity_mcp and not ("mcp" in resolved_targets and same_mcp_path):
            ag_mcp_snippet = build_mcp_server_snippet(
                repo_dir=effective_repo_dir,
                agent_id="antigravity",
                prefer_absolute_venv=is_global_ag_hooks,
            )
            if write_hooks:
                written_mcp, mcp_backup = safe_merge_json_file(
                    ag_mcp_path,
                    snippet=ag_mcp_snippet,
                    merge_fn=_merge_mcp_config,
                )
                out.write(
                    f"- [Antigravity MCP Server] 已安全合并写入: {written_mcp}"
                    "（AI_CONNECTOR_AGENT_ID=antigravity）\n"
                )
                if mcp_backup is not None:
                    out.write(f"  原文件已备份至: {mcp_backup}\n")
            else:
                out.write(
                    f"\n--- [Antigravity MCP Server] 建议配置片段（目标路径: {ag_mcp_path}）---\n"
                )
                out.write(json.dumps(ag_mcp_snippet, ensure_ascii=False, indent=2) + "\n")
        rule_path = ag_hooks_path.parent / "rules" / "agent-delegation.md"
        if write_hooks:
            written_rule, rule_backup = write_generated_text(
                rule_path, build_antigravity_delegation_rule()
            )
            out.write(f"- [Antigravity 委派规则] 已写入: {written_rule}\n")
            if rule_backup is not None:
                out.write(f"  原文件已备份至: {rule_backup}\n")
        else:
            out.write(
                f"\n--- [Antigravity 委派规则] 建议写入路径: {rule_path}（使用 --write 自动生成）---\n"
            )
        if is_global_ag_hooks:
            summary_rule_path = ag_hooks_path.parent / "rules" / "feishu-summary.md"
            if write_hooks:
                # 仅在尚无全局摘要规则时写入，保留用户可能定制过的版本
                if not summary_rule_path.is_file():
                    written_summary, _ = write_generated_text(
                        summary_rule_path,
                        _build_global_feishu_summary_rule(effective_repo_dir),
                        backup_existing=False,
                    )
                    out.write(f"- [Antigravity 全局摘要规则] 已写入: {written_summary}\n")
                else:
                    out.write(f"- [Antigravity 全局摘要规则] 已存在，原样保留: {summary_rule_path}\n")
            else:
                out.write(
                    f"\n--- [Antigravity 全局摘要规则] 建议写入路径: {summary_rule_path}（使用 --write 且不存在时自动生成）---\n"
                )

    dsh_enabled = "deepseek-harness" in resolved_targets
    if dsh_enabled:
        resolved_dsh_home = resolve_dsh_home(dsh_home)
        resolved_dsh_assets = resolve_dsh_assets_dir(dsh_assets_dir)
        dsh_patch_path = resolve_cordis_patch_path(resolved_dsh_home, profile=dsh_profile)
        dsh_autostart_path = resolved_dsh_assets / "gateway-autostart.mjs"
        dsh_hooks_path = resolved_dsh_assets / "hooks.json"

        if write_hooks:
            dsh_res = install_dsh_plugin(
                dsh_home=resolved_dsh_home,
                profile=dsh_profile,
                assets_dir=resolved_dsh_assets,
                repo_dir=effective_repo_dir,
                config_path=config_path,
                channel="auto",
                keep_alive_on_exit=dsh_keep_alive_on_exit,
                include_hooks_bridge=dsh_hooks_bridge,
                backup_existing=True,
            )
            out.write(f"- [DeepSeek Harness 自启插件] 已生成: {dsh_res['autostart_mjs_path']}\n")
            if dsh_res.get("agent_adapter_mjs_path"):
                out.write(
                    f"- [DeepSeek Harness 原生 Agent adapter] 已生成: {dsh_res['agent_adapter_mjs_path']}\n"
                )
            out.write(f"- [DeepSeek Harness 专用 Hooks] 已生成: {dsh_res['hooks_json_path']}\n")
            out.write(f"- [DeepSeek Harness Cordis 配置] 已安全合并写入: {dsh_res['cordis_patch_path']}\n")
            if dsh_res.get("patch_backup_path"):
                out.write(f"  原 cordis.patch.yml 已备份至: {dsh_res['patch_backup_path']}\n")
        else:
            dsh_hooks_preview = build_dsh_hooks_doc(
                repo_dir=effective_repo_dir,
                config_path=config_path,
            )
            dsh_patch_preview = build_cordis_managed_block(
                autostart_mjs_path=dsh_autostart_path,
                hooks_json_path=dsh_hooks_path,
                repo_dir=effective_repo_dir,
                config_path=config_path,
                channel="auto",
                keep_alive_on_exit=dsh_keep_alive_on_exit,
                include_hooks_bridge=dsh_hooks_bridge,
            )
            out.write(
                f"\n--- [DeepSeek Harness 专用 Hooks] 建议配置片段（目标路径: {dsh_hooks_path}）---\n"
            )
            out.write(json.dumps(dsh_hooks_preview, ensure_ascii=False, indent=2) + "\n")
            out.write(
                f"\n--- [DeepSeek Harness Cordis 托管区块] 建议配置片段（目标路径: {dsh_patch_path}）---\n"
            )
            out.write(dsh_patch_preview)

    ag_sidecar_enabled = "antigravity" in resolved_targets and install_antigravity_sidecars
    if ag_sidecar_enabled:
        sidecars_root = (
            antigravity_sidecars_dir or (Path.home() / ".gemini" / "config" / "sidecars")
        ).expanduser()
        gateway_doc = build_gateway_sidecar_doc(
            repo_dir=effective_repo_dir, config_path=config_path, channel="auto"
        )
        bridge_doc = build_bridge_sidecar_doc(repo_dir=effective_repo_dir)
        for name, doc in (
            (DEFAULT_GATEWAY_SIDECAR_NAME, gateway_doc),
            (DEFAULT_BRIDGE_SIDECAR_NAME, bridge_doc),
        ):
            sidecar_dir = sidecars_root / name
            label = doc["display_name"].removeprefix("AI-connector ")
            if write_hooks:
                written, backup = write_sidecar_json(sidecar_dir, doc)
                out.write(f"- [Antigravity {label} Sidecar] 已配置: {written}\n")
                if backup is not None:
                    out.write(f"  原文件已备份至: {backup}\n")
            else:
                out.write(
                    f"\n--- [Antigravity {label} Sidecar] 建议配置片段（目标路径: {sidecar_dir / 'sidecar.json'}）---\n"
                )
                out.write(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")

    out.write("\n=== 下一步（<= 3 分钟完成首次审批）===\n")
    step_no = 1
    if resolved_channel == "feishu":
        out.write(
            f"{step_no}. 在终端设置飞书凭据环境变量（切勿写入仓库）：\n"
            f"   PowerShell: $env:{cfg.mobile.feishu_app_id_env}=\"cli_xxx\"; "
            f"$env:{cfg.mobile.feishu_app_secret_env}=\"xxx\"\n"
            f"   Bash:       export {cfg.mobile.feishu_app_id_env}=cli_xxx "
            f"{cfg.mobile.feishu_app_secret_env}=xxx\n"
        )
        if ag_sidecar_enabled or dsh_enabled:
            out.write(
                "   提示：使用桌面端自动托管网关时，请将上述飞书凭据设为系统/用户级持久化环境变量并重启客户端（切勿写入 sidecar.json、cordis.patch.yml 或 config.toml）。\n"
            )
        step_no += 1
        if not cfg.mobile.feishu_receive_id:
            out.write(
                f"{step_no}. 在 {target_cfg_path} 的 [mobile] 节填入 feishu_receive_id = \"oc_xxx\" 或 \"ou_xxx\"\n"
            )
            step_no += 1
    out.write(f"{step_no}. 运行全链路体检: ai-conn doctor\n")
    step_no += 1
    if ag_sidecar_enabled:
        out.write(
            f"{step_no}. 在 Google Antigravity 的 Automations 面板启用 "
            "\"AI-connector Core Gateway\" 与 \"AI-connector Desktop Bridge\"（启用后随应用自动启动，无需每次手动运行 `ai-conn gateway`）\n"
        )
        if dsh_enabled:
            step_no += 1
    if dsh_enabled:
        out.write(
            f"{step_no}. 重启 DeepSeek Harness 桌面端生效（打开桌面端即自动启用 Core Gateway，关闭桌面端默认自动退出；"
            "若网关已由其他终端或 Antigravity 启动，则自动复用且退出时不误杀）\n"
        )
    elif not ag_sidecar_enabled:
        out.write(f"{step_no}. 启动中枢网关:     ai-conn gateway --channel {resolved_channel}\n")
    if resolved_channel == "feishu":
        step_no += 1
        out.write(f"{step_no}. 真机联调卡片:     ai-conn test-feishu --wait\n")

    out.flush()
    return 0


def _probe_ipc_socket(cfg: AppConfig) -> tuple[bool, str]:
    """对本地 IPC 端点执行轻量连通性探针（不泄露密钥）。"""
    gw = cfg.gateway
    unix_supported = os.name == "posix" and hasattr(socket, "AF_UNIX")
    use_unix = gw.ipc_mode == "unix_socket" or (
        gw.ipc_mode == "auto" and unix_supported and gw.unix_socket_path.exists()
    )
    if use_unix:
        sock_path = gw.unix_socket_path
        if not sock_path.exists():
            return False, f"Unix Socket 尚未创建 ({sock_path})"
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            return False, "当前平台不支持 AF_UNIX"
        try:
            with socket.socket(af_unix, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                s.connect(str(sock_path))
            return True, f"Unix Socket 可连接 ({sock_path})"
        except OSError as exc:
            return False, f"Unix Socket 不可达 ({sock_path}): {exc}"

    addr = (gw.tcp_host, gw.tcp_port)
    try:
        with socket.create_connection(addr, timeout=0.5):
            return True, f"回环端口监听中 ({gw.tcp_host}:{gw.tcp_port})"
    except OSError:
        return False, f"回环端口暂未监听 ({gw.tcp_host}:{gw.tcp_port})"


def _inspect_claude_hooks(path: Path) -> tuple[str, str]:
    if not path.is_file():
        return "missing", f"未发现 {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return "invalid", f"{path} 解析失败: {exc}"
    if not isinstance(data, dict):
        return "invalid", f"{path} 顶层不是 JSON 对象"
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return "unconfigured", f"{path} 存在，但未挂载 ai-connector Hooks"
    matched_events = [
        ev
        for ev in ("PermissionRequest", "Notification", "Stop")
        if isinstance(hooks.get(ev), list)
        and any(_is_ai_connector_claude_hook_entry(item) for item in hooks[ev])
    ]
    if matched_events:
        return "ok", f"Claude Code 已挂载 ({', '.join(matched_events)})"
    return "unconfigured", f"{path} 存在，但未挂载 ai-connector Hooks"


def _inspect_antigravity_hooks(path: Path) -> tuple[str, str]:
    if not path.is_file():
        return "missing", f"未发现 {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return "invalid", f"{path} 解析失败: {exc}"
    if not isinstance(data, dict):
        return "invalid", f"{path} 顶层不是 JSON 对象"
    section = data.get("ai-connector")
    if isinstance(section, dict) and section.get("enabled") is True:
        return "ok", f"Antigravity Hooks 已启用 ({path})"
    return "unconfigured", f"{path} 存在，但未启用 ai-connector"


def _inspect_mcp_config(path: Path) -> tuple[str, str]:
    if not path.is_file():
        return "missing", f"未发现 {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return "invalid", f"{path} 解析失败: {exc}"
    if not isinstance(data, dict):
        return "invalid", f"{path} 顶层不是 JSON 对象"
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and isinstance(servers.get("ai-connector"), dict):
        server_cfg = servers.get("ai-connector")
        env = server_cfg.get("env") if isinstance(server_cfg, dict) else None
        agent_id = (
            env.get("AI_CONNECTOR_AGENT_ID")
            if isinstance(env, dict) and isinstance(env.get("AI_CONNECTOR_AGENT_ID"), str)
            else ""
        )
        agent_note = (
            f"，AI_CONNECTOR_AGENT_ID={agent_id.strip()}"
            if agent_id.strip()
            else "，未注入 AI_CONNECTOR_AGENT_ID（旧配置兼容）"
        )
        return "ok", f"MCP Server 已配置 ({path}){agent_note}"
    return "unconfigured", f"{path} 存在，但未注册 ai-connector MCP"


def _inspect_antigravity_sidecar(
    path: Path,
    *,
    expected_token: str,
    label: str,
) -> tuple[str, str]:
    """只读检查 Antigravity Sidecar `sidecar.json` 是否存在且包含预期子命令。"""
    if not path.is_file():
        return "missing", f"未发现 {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return "invalid", f"{path} 解析失败: {exc}"
    if not isinstance(data, dict):
        return "invalid", f"{path} 顶层不是 JSON 对象"
    command = data.get("command")
    args = data.get("args")
    has_command = isinstance(command, str) and bool(command.strip())
    has_expected_arg = isinstance(args, list) and any(
        isinstance(item, str) and expected_token in item for item in args
    )
    if has_command and has_expected_arg:
        return "ok", f"{label} 已配置 ({path})"
    return "unconfigured", f"{path} 存在，但未配置有效 {expected_token} 启动参数"


def collect_doctor_checks(
    *,
    config_path: Path | None = None,
    claude_settings_path: Path | None = None,
    antigravity_hooks_path: Path | None = None,
    antigravity_sidecars_dir: Path | None = None,
    mcp_config_path: Path | None = None,
    dsh_home: Path | None = None,
    dsh_profile: str = DEFAULT_DSH_PROFILE,
    dsh_assets_dir: Path | None = None,
) -> list[DoctorCheckResult]:
    """执行全链路 7 项离线+在线体检，返回脱敏后的诊断列表。"""
    results: list[DoctorCheckResult] = []

    # 1. Python 版本检查
    ver = sys.version_info
    ver_str = f"{ver.major}.{ver.minor}.{ver.micro}"
    if (ver.major, ver.minor) >= (3, 11):
        results.append(
            DoctorCheckResult(
                name="python_version",
                title="Python 运行时版本",
                status="PASS",
                summary=f"Python {ver_str}（满足 >= 3.11 要求）",
            )
        )
    else:
        results.append(
            DoctorCheckResult(
                name="python_version",
                title="Python 运行时版本",
                status="FAIL",
                summary=f"当前 Python {ver_str} 低于最低要求 3.11",
                hint="请使用 Python 3.11+ 或 `uv python install 3.12` 重建虚拟环境。",
            )
        )

    # 2. 配置文件与安全基线检查
    target_cfg_path = resolve_config_path(config_path)
    cfg: AppConfig | None = None
    if not target_cfg_path.is_file():
        results.append(
            DoctorCheckResult(
                name="config_security",
                title="配置文件与安全基线",
                status="FAIL",
                summary=f"配置文件不存在: {target_cfg_path}",
                hint="请运行 `ai-conn setup` 或 `ai-conn init` 初始化配置与 SQLite 数据库。",
            )
        )
    else:
        try:
            cfg = load_config(target_cfg_path)
            db_ready = cfg.gateway.db_path.is_file()
            db_desc = "SQLite 已就绪" if db_ready else "SQLite 尚未创建（启动网关时会自动建库）"
            results.append(
                DoctorCheckResult(
                    name="config_security",
                    title="配置文件与安全基线",
                    status="PASS",
                    summary=(
                        f"{target_cfg_path} 校验通过（fail_closed=true, "
                        f"privacy_mode={cfg.mobile.privacy_mode}, semantic={cfg.semantic.provider}, {db_desc}）"
                    ),
                )
            )
        except ConfigError as exc:
            results.append(
                DoctorCheckResult(
                    name="config_security",
                    title="配置文件与安全基线",
                    status="FAIL",
                    summary=f"配置校验失败: {exc}",
                    hint="请根据报错修正 config.toml，或运行 `ai-conn config validate` 复查。",
                )
            )

    # 3. IPC 端点与鉴权 Token 检查（绝不打印 Token 值）
    if cfg is None:
        results.append(
            DoctorCheckResult(
                name="ipc_endpoint",
                title="本地 IPC 端点与鉴权 Token",
                status="WARN",
                summary="配置文件未就绪，跳过 IPC 端点校验",
                hint="先运行 `ai-conn setup` 生成配置文件。",
            )
        )
    else:
        gw = cfg.gateway
        env_token_set = bool(os.environ.get(gw.auth_token_env, "").strip())
        file_token_exists = gw.auth_token_path.expanduser().is_file()
        token_sources: list[str] = []
        if env_token_set:
            token_sources.append(f"环境变量 {gw.auth_token_env}(已设置)")
        if file_token_exists:
            token_sources.append(f"Token 文件({gw.auth_token_path})")
        token_desc = "、".join(token_sources) if token_sources else "尚未生成（首次启动网关将自动生成）"

        reachable, probe_desc = _probe_ipc_socket(cfg)
        ipc_summary = f"mode={gw.ipc_mode}, {probe_desc}, 鉴权={token_desc}"
        results.append(
            DoctorCheckResult(
                name="ipc_endpoint",
                title="本地 IPC 端点与鉴权 Token",
                status="PASS" if reachable or env_token_set or file_token_exists else "WARN",
                summary=ipc_summary,
                hint="" if reachable else "当前无网关监听该端点；如需联调请运行 `ai-conn gateway`。",
            )
        )

    # 4. Core Gateway 连通性检查
    if cfg is None:
        results.append(
            DoctorCheckResult(
                name="gateway_connectivity",
                title="Core Gateway 在线连通性",
                status="WARN",
                summary="配置文件未就绪，跳过网关连通性探测",
                hint="先完成配置初始化后运行 `ai-conn gateway`。",
            )
        )
    else:
        client = LocalIPCClient.from_config(cfg, timeout=2.0)
        try:
            health = client.healthz(timeout=2.0)
            status_data = client.get_status(timeout=2.0)
            ch_name = status_data.get("channel_name", "unknown")
            ch_conn = status_data.get("channel_connected", False)
            results.append(
                DoctorCheckResult(
                    name="gateway_connectivity",
                    title="Core Gateway 在线连通性",
                    status="PASS",
                    summary=(
                        f"在线 ({status_data.get('ipc_address', 'local')}), "
                        f"channel={ch_name}, connected={ch_conn}, health={health.get('status', 'ok')}"
                    ),
                )
            )
        except IPCAuthError:
            results.append(
                DoctorCheckResult(
                    name="gateway_connectivity",
                    title="Core Gateway 在线连通性",
                    status="FAIL",
                    summary="网关可连接但 Bearer Token 鉴权失败 (401)",
                    hint=(
                        f"请检查环境变量 {cfg.gateway.auth_token_env} 与 "
                        f"{cfg.gateway.auth_token_path} 是否一致。"
                    ),
                )
            )
        except IPCConnectionError:
            results.append(
                DoctorCheckResult(
                    name="gateway_connectivity",
                    title="Core Gateway 在线连通性",
                    status="WARN",
                    summary="Core Gateway 当前未运行（离线状态）",
                    hint=(
                        f"运行 `ai-conn gateway --channel {cfg.mobile.provider if cfg.mobile.provider != 'none' else 'mock'}` 启动守护进程，"
                        "或通过 `ai-conn install-gateway-sidecar` 交由 Antigravity 自动托管。"
                    ),
                )
            )
        except IPCClientError as exc:
            results.append(
                DoctorCheckResult(
                    name="gateway_connectivity",
                    title="Core Gateway 在线连通性",
                    status="FAIL",
                    summary=f"网关状态查询异常: {exc}",
                    hint="请检查目标端口是否被其他服务占用。",
                )
            )

    # 5. 飞书凭据与通道检查（严格仅检查环境变量是否存在，绝不读取打印明文）
    if cfg is None:
        results.append(
            DoctorCheckResult(
                name="feishu_credentials",
                title="移动端交互通道与飞书凭据",
                status="WARN",
                summary="配置文件未就绪，跳过通道检查",
            )
        )
    else:
        mob = cfg.mobile
        has_lark = importlib.util.find_spec("lark_oapi") is not None
        app_id_set = bool(read_env_var(mob.feishu_app_id_env))
        app_secret_set = bool(read_env_var(mob.feishu_app_secret_env))
        receive_set = bool(mob.feishu_receive_id.strip())

        if mob.provider == "mock":
            results.append(
                DoctorCheckResult(
                    name="feishu_credentials",
                    title="移动端交互通道与飞书凭据",
                    status="PASS",
                    summary="当前处于本地离线测试模式 (mobile.provider=mock)，无需飞书凭据",
                )
            )
        elif mob.provider == "none":
            results.append(
                DoctorCheckResult(
                    name="feishu_credentials",
                    title="移动端交互通道与飞书凭据",
                    status="WARN",
                    summary="mobile.provider=none（尚未启用飞书或 mock 通道）",
                    hint="运行 `ai-conn setup --channel feishu` 或 `ai-conn setup --channel mock` 完成通道选择。",
                )
            )
        else:
            missing_items: list[str] = []
            if not has_lark:
                missing_items.append("Python 依赖 lark-oapi")
            if not app_id_set:
                missing_items.append(f"环境变量 {mob.feishu_app_id_env}")
            if not app_secret_set:
                missing_items.append(f"环境变量 {mob.feishu_app_secret_env}")
            if not receive_set:
                missing_items.append("配置项 [mobile].feishu_receive_id")

            if missing_items:
                results.append(
                    DoctorCheckResult(
                        name="feishu_credentials",
                        title="移动端交互通道与飞书凭据",
                        status="FAIL",
                        summary="飞书通道缺少必要项: " + ", ".join(missing_items),
                        hint="请按提示设置环境变量与 feishu_receive_id 后运行 `ai-conn test-feishu --dry-run` 验证。",
                    )
                )
            else:
                results.append(
                    DoctorCheckResult(
                        name="feishu_credentials",
                        title="移动端交互通道与飞书凭据",
                        status="PASS",
                        summary=(
                            f"飞书凭据与接收端就绪 ({mob.feishu_app_id_env}=已设置, "
                            f"{mob.feishu_app_secret_env}=已设置, receive_id_type={mob.feishu_receive_id_type})"
                        ),
                    )
                )

    # 6. Hook / MCP / Antigravity Sidecar 挂载状态检查
    claude_path = (claude_settings_path or (Path.home() / ".claude" / "settings.json")).expanduser()
    if antigravity_hooks_path is not None:
        ag_status, ag_summary = _inspect_antigravity_hooks(antigravity_hooks_path.expanduser())
    else:
        ag_global_status, ag_global_summary = _inspect_antigravity_hooks(
            default_antigravity_global_hooks_path()
        )
        ag_ws_status, ag_ws_summary = _inspect_antigravity_hooks(
            Path.cwd() / ".agents" / "hooks.json"
        )
        if ag_global_status == "invalid" or ag_ws_status == "invalid":
            ag_status = "invalid"
            ag_summary = "; ".join(
                s for st, s in ((ag_global_status, ag_global_summary), (ag_ws_status, ag_ws_summary))
                if st == "invalid"
            )
        elif ag_global_status == "ok":
            ag_status, ag_summary = "ok", ag_global_summary
        elif ag_ws_status == "ok":
            ag_status, ag_summary = "ok", ag_ws_summary
        elif ag_global_status == "unconfigured":
            ag_status, ag_summary = ag_global_status, ag_global_summary
        else:
            ag_status, ag_summary = ag_ws_status, ag_ws_summary
    sidecars_root = (
        antigravity_sidecars_dir or (Path.home() / ".gemini" / "config" / "sidecars")
    ).expanduser()
    ag_gw_sidecar_path = sidecars_root / DEFAULT_GATEWAY_SIDECAR_NAME / "sidecar.json"
    ag_bridge_sidecar_path = sidecars_root / DEFAULT_BRIDGE_SIDECAR_NAME / "sidecar.json"
    if mcp_config_path is not None:
        mcp_status, mcp_summary = _inspect_mcp_config(mcp_config_path.expanduser())
    else:
        mcp_global_status, mcp_global_summary = _inspect_mcp_config(
            default_antigravity_global_mcp_path()
        )
        mcp_ws_status, mcp_ws_summary = _inspect_mcp_config(
            Path.cwd() / ".agents" / "mcp_config.json"
        )
        if mcp_global_status == "invalid" or mcp_ws_status == "invalid":
            mcp_status = "invalid"
            mcp_summary = "; ".join(
                s for st, s in ((mcp_global_status, mcp_global_summary), (mcp_ws_status, mcp_ws_summary))
                if st == "invalid"
            )
        elif mcp_global_status == "ok":
            mcp_status, mcp_summary = "ok", mcp_global_summary
        elif mcp_ws_status == "ok":
            mcp_status, mcp_summary = "ok", mcp_ws_summary
        else:
            mcp_status, mcp_summary = mcp_ws_status, mcp_ws_summary
    resolved_dsh_home = resolve_dsh_home(dsh_home)
    resolved_dsh_assets = resolve_dsh_assets_dir(dsh_assets_dir)
    dsh_res = inspect_dsh_integration(
        resolved_dsh_home,
        profile=dsh_profile,
        assets_dir=resolved_dsh_assets,
    )

    inspections = [
        ("Claude Code", *_inspect_claude_hooks(claude_path)),
        ("Antigravity", ag_status, ag_summary),
        (
            "Antigravity Gateway Sidecar",
            *_inspect_antigravity_sidecar(
                ag_gw_sidecar_path,
                expected_token="gateway",
                label="Antigravity Gateway Sidecar",
            ),
        ),
        (
            "Antigravity Bridge Sidecar",
            *_inspect_antigravity_sidecar(
                ag_bridge_sidecar_path,
                expected_token="desktop-bridge",
                label="Antigravity Bridge Sidecar",
            ),
        ),
        ("DeepSeek Harness", dsh_res["status"], dsh_res["summary"]),
        ("MCP", mcp_status, mcp_summary),
    ]
    invalid_msgs = [desc for _, st, desc in inspections if st == "invalid"]
    ok_msgs = [desc for _, st, desc in inspections if st == "ok"]
    if invalid_msgs:
        results.append(
            DoctorCheckResult(
                name="hooks_and_mcp",
                title="Hook / MCP 挂载状态",
                status="FAIL",
                summary="; ".join(invalid_msgs),
                hint="请修复损坏的 JSON / Cordis 配置文件后重新运行 `ai-conn doctor`。",
            )
        )
    elif ok_msgs:
        unconf = [name for name, st, _ in inspections if st != "ok"]
        extra = f"；未挂载项：{', '.join(unconf)}" if unconf else ""
        results.append(
            DoctorCheckResult(
                name="hooks_and_mcp",
                title="Hook / MCP 挂载状态",
                status="PASS",
                summary="; ".join(ok_msgs) + extra,
            )
        )
    else:
        results.append(
            DoctorCheckResult(
                name="hooks_and_mcp",
                title="Hook / MCP 挂载状态",
                status="WARN",
                summary="当前用户目录或工作区尚未检测到 Claude Code / Antigravity / DeepSeek Harness / MCP 挂载",
                hint="运行 `ai-conn setup --target claude-code --write`（或指定 antigravity / deepseek-harness / mcp）一键安全挂载。",
            )
        )

    # 7. RFC 8785 (JCS) PlanHash 黄金向量自检
    try:
        vec_file = get_protocol_root() / "golden_vectors" / "jcs_plan_hash_v1.json"
        doc = json.loads(vec_file.read_text(encoding="utf-8"))
        vectors = doc.get("vectors", [])
        pairs = doc.get("equivalence_pairs", [])
        if not vectors:
            raise ValueError("黄金向量列表为空")
        for vec in vectors:
            obj = json.loads(vec["input_json"])
            if canonicalize_jcs(obj) != vec["canonical_json"]:
                raise ValueError(f"规范化不匹配: {vec['id']}")
            if compute_plan_hash(obj) != vec["plan_hash"]:
                raise ValueError(f"PlanHash 不匹配: {vec['id']}")
        for pair in pairs:
            ha = compute_plan_hash(json.loads(pair["input_a_json"]))
            hb = compute_plan_hash(json.loads(pair["input_b_json"]))
            if ha != pair["plan_hash"] or hb != pair["plan_hash"]:
                raise ValueError(f"等价向量不匹配: {pair['id']}")

        results.append(
            DoctorCheckResult(
                name="plan_hash_golden_vectors",
                title="PlanHash (RFC 8785) 黄金向量自检",
                status="PASS",
                summary=f"全部 {len(vectors)} 条标准向量与 {len(pairs)} 组等价向量校验一致",
            )
        )
    except (OSError, ValueError, KeyError, json.JSONDecodeError, JCSValidationError) as exc:
        results.append(
            DoctorCheckResult(
                name="plan_hash_golden_vectors",
                title="PlanHash (RFC 8785) 黄金向量自检",
                status="FAIL",
                summary=f"黄金向量校验失败: {exc}",
                hint="请确认包完整性或重新安装 ai-conn。",
            )
        )

    return results


def run_doctor(
    *,
    config_path: Path | None = None,
    claude_settings_path: Path | None = None,
    antigravity_hooks_path: Path | None = None,
    antigravity_sidecars_dir: Path | None = None,
    mcp_config_path: Path | None = None,
    dsh_home: Path | None = None,
    dsh_profile: str = DEFAULT_DSH_PROFILE,
    dsh_assets_dir: Path | None = None,
    as_json: bool = False,
    stdout: TextIO | None = None,
) -> int:
    """运行全链路自检并输出人类可读清单或 JSON 报告。"""
    out = stdout if stdout is not None else sys.stdout
    checks = collect_doctor_checks(
        config_path=config_path,
        claude_settings_path=claude_settings_path,
        antigravity_hooks_path=antigravity_hooks_path,
        antigravity_sidecars_dir=antigravity_sidecars_dir,
        mcp_config_path=mcp_config_path,
        dsh_home=dsh_home,
        dsh_profile=dsh_profile,
        dsh_assets_dir=dsh_assets_dir,
    )
    pass_count = sum(1 for c in checks if c.status == "PASS")
    warn_count = sum(1 for c in checks if c.status == "WARN")
    fail_count = sum(1 for c in checks if c.status == "FAIL")

    if as_json:
        payload = {
            "ok": fail_count == 0,
            "summary": {
                "pass": pass_count,
                "warn": warn_count,
                "fail": fail_count,
            },
            "checks": [c.to_dict() for c in checks],
        }
        out.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        out.flush()
        return 0 if fail_count == 0 else 1

    out.write("AI-connector 全链路诊断报告 (ai-conn doctor)\n")
    out.write("=" * 56 + "\n")
    for item in checks:
        out.write(f"[{item.status}] {item.title}: {item.summary}\n")
        if item.hint:
            out.write(f"       建议: {item.hint}\n")
    out.write("-" * 56 + "\n")
    out.write(f"汇总: {pass_count} 通过, {warn_count} 警告, {fail_count} 失败\n")
    out.flush()
    return 0 if fail_count == 0 else 1
