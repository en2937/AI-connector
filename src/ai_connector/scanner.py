"""AI-connector 跨平台只读环境扫描器（`ai-conn scan`）。

严格遵守 AGENTS.md 边界与安全规范：
1. 全程仅依赖 Python 3.11+ 标准库及 `setup_doctor` 轻量只读检测辅助函数，
   严禁导入 `ai_connector.gateway`、`ai_connector.channels` 或 `lark_oapi`；
2. 全程纯只读：绝不新建或修改任何配置文件，绝不读取或打印环境变量/凭据明文；
3. 对不可读目录、损坏的 JSON/TOML、未安装的 GPU/SLURM 工具一律优雅降级，不中断扫描。
"""

from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ai_connector.deepseek_harness.dsh_plugin import (
    DEFAULT_DSH_PROFILE,
    inspect_dsh_integration,
    resolve_dsh_assets_dir,
    resolve_dsh_home,
)
from ai_connector.setup_doctor import (
    _inspect_antigravity_hooks,
    _inspect_claude_hooks,
    _inspect_mcp_config,
)

SCHEMA_VERSION = "1.0"

_SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        "dist",
        "build",
        ".tox",
        ".mypy_cache",
        ".ruff_cache",
        ".agents",
        ".idea",
        ".vscode",
    }
)

_PYTHON_TRAIN_RE = re.compile(
    r"^(?:train|finetune|pretrain|eval)[a-z0-9_.-]*\.py$",
    re.IGNORECASE,
)
_SHELL_TRAIN_RE = re.compile(
    r"^(?:run_exp|run_train|.*train.*)\.sh$",
    re.IGNORECASE,
)


def _default_run_cmd(cmd: Sequence[str], timeout: float) -> tuple[int, str]:
    """执行只读探测子命令，失败或超时一律安全降级返回 `(-1, "")`。"""
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return int(proc.returncode), proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _inspect_codex_config(path: Path) -> bool:
    """只读检查 Codex CLI `~/.codex/config.toml` 是否已注册 `ai-connector` MCP。"""
    if not _safe_is_file(path):
        return False
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    servers = data.get("mcp_servers")
    return isinstance(servers, dict) and isinstance(servers.get("ai-connector"), dict)


def _inspect_opencode_config(path: Path) -> bool:
    """只读检查 OpenCode `opencode.json` 是否已注册 `ai-connector` MCP。"""
    if not _safe_is_file(path):
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    for key in ("mcp", "mcpServers"):
        section = data.get(key)
        if isinstance(section, dict) and isinstance(section.get("ai-connector"), dict):
            return True
    return False


def _read_dsh_desktop_version(
    *,
    dsh_home: Path,
    dsh_bin_path: str | None,
) -> str | None:
    """只读提取 DeepSeek Harness 的 desktopVersion（优雅降级返回 None）。"""
    candidates: list[Path] = [
        dsh_home / "dsh-runtimes" / "dsh-primary-runtime" / "runtime.json",
        dsh_home / "runtime.json",
    ]
    if dsh_bin_path:
        try:
            resolved_bin = Path(dsh_bin_path).expanduser()
            # 兼容 <install>/resources/runtime/cli/bin/dsh.cmd -> ../../primary-runtime/runtime.json
            candidates.append(
                resolved_bin.parent.parent.parent / "primary-runtime" / "runtime.json"
            )
            candidates.append(resolved_bin.parent.parent / "runtime.json")
        except OSError:
            pass

    for candidate in candidates:
        if not _safe_is_file(candidate):
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            ver = data.get("desktopVersion")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
    return None


def _scan_harnesses(
    *,
    home_dir: Path,
    workspace_dir: Path,
    which_fn: Callable[[str], str | None],
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """扫描主流 AI Agent Harness 的本地安装与接入状态。"""
    harnesses: list[dict[str, Any]] = []

    # 1. Claude Code（原生 Hook 拦截）
    claude_dir = home_dir / ".claude"
    claude_settings = claude_dir / "settings.json"
    claude_bin = bool(which_fn("claude"))
    claude_existing = [str(p) for p in (claude_settings,) if _safe_is_file(p)]
    claude_status, _ = _inspect_claude_hooks(claude_settings)
    harnesses.append(
        {
            "id": "claude-code",
            "name": "Claude Code",
            "binary_name": "claude",
            "binary_found": claude_bin,
            "detected": claude_bin or _safe_exists(claude_dir) or bool(claude_existing),
            "configured": claude_status == "ok",
            "integration_mode": "native_hooks",
            "setup_target": "claude-code",
            "config_paths": [str(claude_settings)],
            "existing_config_paths": claude_existing,
            "recommended_command": "ai-conn setup --target claude-code --channel feishu --write --non-interactive",
            "notes": "支持 PermissionRequest / Notification / Stop 原生 Hook 确定性拦截与审批。",
        }
    )

    # 2. Google Antigravity（默认全局 Hook + 全局 MCP + Sidecar）
    ag_dir = home_dir / ".gemini" / "antigravity"
    gemini_cfg_dir = home_dir / ".gemini" / "config"
    ag_global_hooks = gemini_cfg_dir / "hooks.json"
    ag_ws_hooks = workspace_dir / ".agents" / "hooks.json"
    ag_mcp = gemini_cfg_dir / "mcp_config.json"
    ag_gateway_sidecar = gemini_cfg_dir / "sidecars" / "ai-connector-gateway" / "sidecar.json"
    ag_bridge_sidecar = gemini_cfg_dir / "sidecars" / "ai-connector-bridge" / "sidecar.json"
    ag_cfg_paths = [ag_global_hooks, ag_ws_hooks, ag_mcp, ag_gateway_sidecar, ag_bridge_sidecar]
    ag_existing = [str(p) for p in ag_cfg_paths if _safe_is_file(p)]
    ag_bin = bool(which_fn("agy"))
    ag_global_hooks_status, _ = _inspect_antigravity_hooks(ag_global_hooks)
    ag_ws_hooks_status, _ = _inspect_antigravity_hooks(ag_ws_hooks)
    ag_mcp_status, _ = _inspect_mcp_config(ag_mcp)
    harnesses.append(
        {
            "id": "antigravity",
            "name": "Google Antigravity",
            "binary_name": "agy",
            "binary_found": ag_bin,
            "detected": (
                ag_bin
                or _safe_exists(ag_dir)
                or _safe_exists(gemini_cfg_dir)
                or bool(ag_existing)
            ),
            "configured": (
                ag_global_hooks_status == "ok"
                or ag_ws_hooks_status == "ok"
                or ag_mcp_status == "ok"
            ),
            "integration_mode": "native_hooks",
            "setup_target": "antigravity",
            "config_paths": [str(p) for p in ag_cfg_paths],
            "existing_config_paths": ag_existing,
            "recommended_command": "ai-conn setup --target antigravity --channel feishu --write --non-interactive",
            "notes": "默认支持全局 Hooks（~/.gemini/config/hooks.json，含权限审查与工作区避让）、全局 MCP、Core Gateway 自动托管 Sidecar 与 Desktop Bridge Sidecar。",
        }
    )

    # 3. Codex CLI（仅 Stdio MCP）
    codex_dir = home_dir / ".codex"
    codex_cfg = codex_dir / "config.toml"
    codex_existing = [str(p) for p in (codex_cfg,) if _safe_is_file(p)]
    codex_bin = bool(which_fn("codex"))
    harnesses.append(
        {
            "id": "codex",
            "name": "Codex CLI",
            "binary_name": "codex",
            "binary_found": codex_bin,
            "detected": codex_bin or _safe_exists(codex_dir) or bool(codex_existing),
            "configured": _inspect_codex_config(codex_cfg),
            "integration_mode": "mcp_only",
            "setup_target": "mcp",
            "config_paths": [str(codex_cfg)],
            "existing_config_paths": codex_existing,
            "recommended_command": "按 docs/agent-setup-guide.md 备份 ~/.codex/config.toml 并追加 [mcp_servers.ai-connector]",
            "notes": "仅支持 Stdio MCP 主动工具调用（notify_progress / request_remote_decision / send_artifact），不支持底层 Hook 拦截。",
        }
    )

    # 4. Cursor（仅 Stdio MCP）
    cursor_dir = home_dir / ".cursor"
    cursor_global_mcp = cursor_dir / "mcp.json"
    cursor_ws_mcp = workspace_dir / ".cursor" / "mcp.json"
    cursor_cfg_paths = [cursor_global_mcp, cursor_ws_mcp]
    cursor_existing = [str(p) for p in cursor_cfg_paths if _safe_is_file(p)]
    cursor_bin = bool(which_fn("cursor"))
    cursor_configured = any(
        _inspect_mcp_config(p)[0] == "ok" for p in cursor_cfg_paths
    )
    harnesses.append(
        {
            "id": "cursor",
            "name": "Cursor",
            "binary_name": "cursor",
            "binary_found": cursor_bin,
            "detected": cursor_bin or _safe_exists(cursor_dir) or bool(cursor_existing),
            "configured": cursor_configured,
            "integration_mode": "mcp_only",
            "setup_target": "mcp",
            "config_paths": [str(p) for p in cursor_cfg_paths],
            "existing_config_paths": cursor_existing,
            "recommended_command": "ai-conn setup --target mcp --mcp-config ~/.cursor/mcp.json --write --non-interactive",
            "notes": "仅支持 Stdio MCP 主动工具接入，不支持原生底层工具拦截 Hook。",
        }
    )

    # 5. Windsurf（仅 Stdio MCP）
    windsurf_dir = home_dir / ".codeium" / "windsurf"
    windsurf_mcp = windsurf_dir / "mcp_config.json"
    windsurf_existing = [str(p) for p in (windsurf_mcp,) if _safe_is_file(p)]
    windsurf_bin = bool(which_fn("windsurf"))
    windsurf_status, _ = _inspect_mcp_config(windsurf_mcp)
    harnesses.append(
        {
            "id": "windsurf",
            "name": "Windsurf",
            "binary_name": "windsurf",
            "binary_found": windsurf_bin,
            "detected": windsurf_bin or _safe_exists(windsurf_dir) or bool(windsurf_existing),
            "configured": windsurf_status == "ok",
            "integration_mode": "mcp_only",
            "setup_target": "mcp",
            "config_paths": [str(windsurf_mcp)],
            "existing_config_paths": windsurf_existing,
            "recommended_command": "ai-conn setup --target mcp --mcp-config ~/.codeium/windsurf/mcp_config.json --write --non-interactive",
            "notes": "仅支持 Stdio MCP 主动工具接入，不支持原生底层工具拦截 Hook。",
        }
    )

    # 6. OpenCode（仅 Stdio MCP）
    opencode_dir = home_dir / ".config" / "opencode"
    opencode_global = opencode_dir / "opencode.json"
    opencode_ws = workspace_dir / "opencode.json"
    opencode_cfg_paths = [opencode_global, opencode_ws]
    opencode_existing = [str(p) for p in opencode_cfg_paths if _safe_is_file(p)]
    opencode_bin = bool(which_fn("opencode"))
    opencode_configured = any(
        _inspect_opencode_config(p) for p in opencode_cfg_paths
    )
    harnesses.append(
        {
            "id": "opencode",
            "name": "OpenCode",
            "binary_name": "opencode",
            "binary_found": opencode_bin,
            "detected": opencode_bin or _safe_exists(opencode_dir) or bool(opencode_existing),
            "configured": opencode_configured,
            "integration_mode": "mcp_only",
            "setup_target": "mcp",
            "config_paths": [str(p) for p in opencode_cfg_paths],
            "existing_config_paths": opencode_existing,
            "recommended_command": "按 docs/agent-setup-guide.md 在 opencode.json 注册 ai-conn-mcp Stdio MCP",
            "notes": "仅支持 Stdio MCP 主动工具接入。",
        }
    )

    # 7. DeepSeek Harness 的插件文件可能在卸载后保留，不能据此判断客户端仍在。
    dsh_home = resolve_dsh_home(home_dir=home_dir, env=env)
    dsh_assets_dir = resolve_dsh_assets_dir(home_dir=home_dir)
    dsh_bin_path = which_fn("dsh") or which_fn("dsh.cmd")
    dsh_bin = bool(dsh_bin_path)
    dsh_desktop_version = _read_dsh_desktop_version(
        dsh_home=dsh_home,
        dsh_bin_path=dsh_bin_path,
    )
    dsh_inspection = inspect_dsh_integration(
        dsh_home,
        profile=DEFAULT_DSH_PROFILE,
        assets_dir=dsh_assets_dir,
    )
    dsh_cfg_paths = [
        dsh_inspection[key]
        for key in ("cordis_patch_path", "autostart_mjs_path", "agent_adapter_mjs_path", "hooks_json_path")
    ]
    harnesses.append(
        {
            "id": "deepseek-harness",
            "name": "DeepSeek Harness",
            "binary_name": "dsh",
            "binary_found": dsh_bin,
            "detected": dsh_bin or _safe_is_dir(dsh_home),
            "configured": dsh_inspection["status"] == "ok",
            "integration_mode": "native_hooks",
            "setup_target": "deepseek-harness",
            "dsh_home": str(dsh_home),
            "desktop_version": dsh_desktop_version,
            "mounted_plugins": dsh_inspection.get("mounted_plugins", []),
            "config_paths": dsh_cfg_paths,
            "existing_config_paths": [p for p in dsh_cfg_paths if _safe_is_file(Path(p))],
            "recommended_command": "ai-conn setup --target deepseek-harness --channel feishu --write --non-interactive",
            "notes": (
                "支持 Cordis 网关自启、原生 Agent adapter、"
                f"Stdio MCP 与可选 Hooks 桥接（desktopVersion={dsh_desktop_version or 'unknown'}）。"
            ),
        }
    )

    return harnesses


def _scan_compute(
    *,
    which_fn: Callable[[str], str | None],
    run_cmd_fn: Callable[[Sequence[str], float], tuple[int, str]],
    skip_runtime_probes: bool,
) -> dict[str, Any]:
    """探测 GPU、SLURM 调度器与常见科研实验命令行工具。"""
    gpus: dict[str, Any] = {
        "available": False,
        "vendor": "none",
        "count": 0,
        "devices": [],
        "active_compute_pids": [],
    }

    has_nvidia = bool(which_fn("nvidia-smi"))
    has_rocm = bool(which_fn("rocm-smi"))

    if not skip_runtime_probes and has_nvidia:
        rc, out = run_cmd_fn(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            2.0,
        )
        devices: list[dict[str, str]] = []
        if rc == 0:
            for line in out.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if "," in stripped:
                    dev_name, mem = stripped.split(",", 1)
                    devices.append(
                        {
                            "name": dev_name.strip(),
                            "memory_total": mem.strip(),
                        }
                    )
                else:
                    devices.append({"name": stripped, "memory_total": ""})

        pids: list[int] = []
        if devices:
            rc_pid, out_pid = run_cmd_fn(
                ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
                2.0,
            )
            if rc_pid == 0:
                pid_set: set[int] = set()
                for line in out_pid.splitlines():
                    tok = line.strip()
                    if tok.isdigit():
                        val = int(tok)
                        if val > 0:
                            pid_set.add(val)
                pids = sorted(pid_set)
            gpus = {
                "available": True,
                "vendor": "nvidia",
                "count": len(devices),
                "devices": devices,
                "active_compute_pids": pids,
            }

    if not gpus["available"] and not skip_runtime_probes and has_rocm:
        rc_amd, out_amd = run_cmd_fn(["rocm-smi", "--showproductname"], 2.0)
        amd_devices: list[dict[str, str]] = []
        if rc_amd == 0:
            for line in out_amd.splitlines():
                if "GPU" in line and ":" in line:
                    amd_devices.append({"name": line.strip(), "memory_total": ""})
        gpus = {
            "available": True,
            "vendor": "amd",
            "count": len(amd_devices) if amd_devices else 1,
            "devices": amd_devices,
            "active_compute_pids": [],
        }

    slurm_cmds = {
        "sbatch": bool(which_fn("sbatch")),
        "squeue": bool(which_fn("squeue")),
        "sacct": bool(which_fn("sacct")),
    }
    active_jobs = 0
    if not skip_runtime_probes and slurm_cmds["squeue"]:
        rc_sq, out_sq = run_cmd_fn(["squeue", "--me", "-h", "-o", "%i"], 2.0)
        if rc_sq == 0:
            active_jobs = sum(1 for line in out_sq.splitlines() if line.strip())

    slurm = {
        "available": any(slurm_cmds.values()),
        "commands": slurm_cmds,
        "active_jobs_count": active_jobs,
    }

    python_tools = {
        tool: bool(which_fn(tool))
        for tool in ("conda", "uv", "torchrun", "accelerate", "wandb", "tensorboard", "mlflow")
    }

    return {
        "gpus": gpus,
        "slurm": slurm,
        "python_tools": python_tools,
    }


def _classify_experiment_file(file_path: Path, rel_posix: str) -> dict[str, str] | None:
    name = file_path.name
    if _PYTHON_TRAIN_RE.match(name):
        return {
            "path": rel_posix,
            "kind": "python_train",
            "recommended_command": f"ai-conn run -- python {rel_posix}",
        }
    suffix_lower = file_path.suffix.lower()
    if suffix_lower in {".sbatch", ".slurm"}:
        return {
            "path": rel_posix,
            "kind": "slurm_script",
            "recommended_command": f"sbatch {rel_posix}",
        }
    if _SHELL_TRAIN_RE.match(name):
        return {
            "path": rel_posix,
            "kind": "shell_script",
            "recommended_command": f"ai-conn run -- bash {rel_posix}",
        }
    return None


def _scan_experiments(
    *,
    workspace_dir: Path,
    max_candidates: int,
) -> dict[str, Any]:
    """在工作区最多 2 层深度内只读查找候选实验脚本，跳过虚拟环境与缓存目录。"""
    limit = max(1, int(max_candidates))
    if not _safe_is_dir(workspace_dir):
        return {
            "workspace_dir": str(workspace_dir),
            "candidates": [],
            "truncated": False,
        }

    found: list[tuple[str, dict[str, str]]] = []
    try:
        top_entries = list(workspace_dir.iterdir())
    except OSError:
        top_entries = []

    for entry in top_entries:
        try:
            is_file = entry.is_file()
            is_dir = not is_file and entry.is_dir()
        except OSError:
            continue

        if is_file:
            rel = entry.name
            item = _classify_experiment_file(entry, rel)
            if item is not None:
                found.append((rel, item))
        elif is_dir and entry.name not in _SKIP_SCAN_DIRS:
            try:
                sub_entries = list(entry.iterdir())
            except OSError:
                continue
            for sub in sub_entries:
                try:
                    if not sub.is_file():
                        continue
                except OSError:
                    continue
                rel = f"{entry.name}/{sub.name}"
                item = _classify_experiment_file(sub, rel)
                if item is not None:
                    found.append((rel, item))

    found.sort(key=lambda pair: pair[0].lower())
    truncated = len(found) > limit
    candidates = [pair[1] for pair in found[:limit]]
    return {
        "workspace_dir": str(workspace_dir),
        "candidates": candidates,
        "truncated": truncated,
    }


def scan_environment(
    *,
    workspace_dir: Path | None = None,
    home_dir: Path | None = None,
    config_path: Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    run_cmd_fn: Callable[[Sequence[str], float], tuple[int, str]] | None = None,
    skip_runtime_probes: bool = False,
    max_experiment_candidates: int = 20,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """执行跨平台只读环境扫描，返回脱敏结构化字典。"""
    resolved_workspace = (workspace_dir or Path.cwd()).expanduser().resolve()
    resolved_home = (home_dir or Path.home()).expanduser().resolve()
    if config_path is not None:
        resolved_cfg = Path(config_path).expanduser()
    else:
        resolved_cfg = resolved_home / ".ai-connector" / "config.toml"

    which = which_fn or shutil.which
    run_cmd = run_cmd_fn or _default_run_cmd

    ver = sys.version_info
    platform_info = {
        "os": platform.system(),
        "release": platform.release(),
        "python_version": f"{ver.major}.{ver.minor}.{ver.micro}",
        "python_ok": (ver.major, ver.minor) >= (3, 11),
    }

    ai_connector_info = {
        "binaries": {
            name: bool(which(name))
            for name in (
                "ai-conn",
                "ai-conn-hook",
                "ai-conn-claude-hook",
                "ai-conn-dsh-hook",
                "ai-conn-mcp",
                "uv",
                "pipx",
            )
        },
        "config_path": str(resolved_cfg),
        "config_exists": _safe_is_file(resolved_cfg),
    }

    harnesses = _scan_harnesses(
        home_dir=resolved_home,
        workspace_dir=resolved_workspace,
        which_fn=which,
        env=env,
    )
    compute = _scan_compute(
        which_fn=which,
        run_cmd_fn=run_cmd,
        skip_runtime_probes=skip_runtime_probes,
    )
    experiments = _scan_experiments(
        workspace_dir=resolved_workspace,
        max_candidates=max_experiment_candidates,
    )

    recommended_targets: list[str] = []
    has_mcp_only = False
    for item in harnesses:
        if not item["detected"]:
            continue
        if item["setup_target"] in {"claude-code", "antigravity", "deepseek-harness"}:
            if item["setup_target"] not in recommended_targets:
                recommended_targets.append(item["setup_target"])
        elif item["integration_mode"] == "mcp_only":
            has_mcp_only = True
    if has_mcp_only and "mcp" not in recommended_targets:
        recommended_targets.append("mcp")

    return {
        "schema_version": SCHEMA_VERSION,
        "platform": platform_info,
        "workspace_dir": str(resolved_workspace),
        "ai_connector": ai_connector_info,
        "harnesses": harnesses,
        "compute": compute,
        "experiments": experiments,
        "recommended_setup_targets": recommended_targets,
    }


def format_scan_report(report: dict[str, Any]) -> str:
    """将扫描结果格式化为简洁易读的简体中文终端报告。"""
    plat = report["platform"]
    ai_conn = report["ai_connector"]
    bins = ai_conn["binaries"]
    lines: list[str] = [
        "AI-connector 只读环境扫描报告 (ai-conn scan)",
        "=" * 56,
        f"系统平台: {plat['os']} {plat['release']} | Python {plat['python_version']} ({'OK' if plat['python_ok'] else '需 >=3.11'})",
        f"当前工作区: {report['workspace_dir']}",
        (
            "本地安装状态: "
            f"ai-conn={'已就绪' if bins['ai-conn'] else '未在PATH'}, "
            f"uv={'有' if bins['uv'] else '无'}, "
            f"配置文件={'已存在' if ai_conn['config_exists'] else '未初始化'} ({ai_conn['config_path']})"
        ),
        "",
        "[1] 检测到的 AI Harness:",
    ]

    detected_harnesses = [h for h in report["harnesses"] if h["detected"]]
    if not detected_harnesses:
        lines.append("  - 未检测到已知 AI Harness（仍可通过 `ai-conn setup --target mcp` 配置通用 MCP）")
    else:
        for h in detected_harnesses:
            state_label = "已接入" if h["configured"] else "未接入"
            mode_label = "原生Hook" if h["integration_mode"] == "native_hooks" else "仅MCP"
            lines.append(
                f"  - {h['name']} ({h['id']}) [{mode_label} | {state_label}]"
            )
            lines.append(f"    建议命令: {h['recommended_command']}")

    compute = report["compute"]
    gpus = compute["gpus"]
    slurm = compute["slurm"]
    lines.append("")
    lines.append("[2] 算力与科研实验环境:")
    if gpus["available"]:
        dev_desc = ", ".join(
            f"{d['name']} ({d['memory_total']})" if d.get("memory_total") else d["name"]
            for d in gpus["devices"]
        ) or f"{gpus['vendor']} x{gpus['count']}"
        lines.append(
            f"  - GPU: {gpus['vendor'].upper()} x{gpus['count']} [{dev_desc}]"
            + (
                f" | 运行中计算进程 PID: {gpus['active_compute_pids']}"
                if gpus["active_compute_pids"]
                else ""
            )
        )
    else:
        lines.append("  - GPU: 未检测到可用 NVIDIA/AMD GPU（或已跳过运行时探测）")

    if slurm["available"]:
        cmds = [k for k, v in slurm["commands"].items() if v]
        lines.append(
            f"  - SLURM: 可用 ({', '.join(cmds)}) | 当前用户活跃作业数: {slurm['active_jobs_count']}"
        )
    else:
        lines.append("  - SLURM: 未检测到 sbatch/squeue/sacct")

    avail_tools = [k for k, v in compute["python_tools"].items() if v]
    lines.append(
        "  - 工具链: " + (", ".join(avail_tools) if avail_tools else "未在 PATH 检测到 conda/uv/torchrun/wandb")
    )

    exps = report["experiments"]
    lines.append("")
    lines.append("[3] 当前工作区候选实验脚本:")
    if not exps["candidates"]:
        lines.append("  - 未发现常见训练/评测脚本（仍可使用 `ai-conn run -- <你的命令>` 监控任意实验）")
    else:
        for item in exps["candidates"]:
            lines.append(f"  - [{item['kind']}] {item['path']} -> `{item['recommended_command']}`")
        if exps["truncated"]:
            lines.append("  - （候选数量较多，已截断显示）")

    rec_targets = report["recommended_setup_targets"]
    lines.append("")
    if rec_targets:
        joined = " --target ".join(rec_targets)
        lines.append(
            f"推荐初始化命令: ai-conn setup --target {joined} --channel feishu --write --non-interactive"
        )
    else:
        lines.append(
            "推荐初始化命令: ai-conn setup --auto-targets --channel feishu --write --non-interactive"
        )
    return "\n".join(lines) + "\n"


def run_scan(
    *,
    workspace_dir: Path | None = None,
    home_dir: Path | None = None,
    config_path: Path | None = None,
    as_json: bool = False,
    skip_runtime_probes: bool = False,
    stdout: Any | None = None,
) -> int:
    """运行环境扫描并在终端输出人类可读报告或脱敏 JSON。"""
    out = stdout if stdout is not None else sys.stdout
    report = scan_environment(
        workspace_dir=workspace_dir,
        home_dir=home_dir,
        config_path=config_path,
        skip_runtime_probes=skip_runtime_probes,
    )
    if as_json:
        out.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        out.write(format_scan_report(report))
    out.flush()
    return 0
