"""`ai-conn scan` 与 `ai-conn setup --auto-targets` 单元测试（全隔离只读验证）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ai_connector.cli import main
from ai_connector.scanner import format_scan_report, scan_environment


def test_scan_detects_all_seven_harnesses_and_handles_corrupted_configs(tmp_path: Path) -> None:
    """应准确识别 7 类 Harness 的安装/已配置状态，且遇到损坏 JSON/TOML 不崩溃。"""
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    home.mkdir()
    ws.mkdir()

    # 1) Claude Code（已接入）
    claude_settings = home / ".claude" / "settings.json"
    claude_settings.parent.mkdir(parents=True)
    claude_settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PermissionRequest": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": "ai-conn-claude-hook --event PermissionRequest"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    # 2) Antigravity（存在目录但未接入）
    (home / ".gemini" / "antigravity").mkdir(parents=True)

    # 3) Codex CLI（合法 TOML 且已注册 ai-connector）
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text(
        '[mcp_servers.ai-connector]\ncommand = "ai-conn-mcp"\nargs = []\n',
        encoding="utf-8",
    )

    # 4) Cursor（全局 mcp.json 损坏，应安全降级为 configured=False 且不抛异常）
    cursor_cfg = home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text("{broken-json", encoding="utf-8")

    # 5) Windsurf（已注册）
    windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
    windsurf_cfg.parent.mkdir(parents=True)
    windsurf_cfg.write_text(
        json.dumps({"mcpServers": {"ai-connector": {"command": "ai-conn-mcp", "args": []}}}),
        encoding="utf-8",
    )

    # 6) OpenCode（通过工作区 opencode.json 注册）
    opencode_ws = ws / "opencode.json"
    opencode_ws.write_text(
        json.dumps({"mcp": {"ai-connector": {"type": "local", "command": ["ai-conn-mcp"]}}}),
        encoding="utf-8",
    )

    # 7) DeepSeek Harness（存在 ~/.dsh/profiles/desktop 与 runtime.json，但未挂载插件）
    dsh_profile_dir = home / ".dsh" / "profiles" / "desktop"
    dsh_profile_dir.mkdir(parents=True)
    dsh_runtime = home / ".dsh" / "dsh-runtimes" / "dsh-primary-runtime" / "runtime.json"
    dsh_runtime.parent.mkdir(parents=True)
    dsh_runtime.write_text(json.dumps({"desktopVersion": "0.2.2-rc.3"}), encoding="utf-8")

    report = scan_environment(
        workspace_dir=ws,
        home_dir=home,
        which_fn=lambda name: f"/usr/bin/{name}" if name in {"uv", "ai-conn"} else None,
        skip_runtime_probes=True,
        env={},
    )

    by_id = {item["id"]: item for item in report["harnesses"]}
    assert set(by_id.keys()) == {
        "claude-code",
        "antigravity",
        "deepseek-harness",
        "codex",
        "cursor",
        "windsurf",
        "opencode",
    }

    assert by_id["claude-code"]["detected"] is True
    assert by_id["claude-code"]["configured"] is True
    assert by_id["claude-code"]["integration_mode"] == "native_hooks"

    assert by_id["antigravity"]["detected"] is True
    assert by_id["antigravity"]["configured"] is False
    assert str(home / ".gemini" / "config" / "sidecars" / "ai-connector-gateway" / "sidecar.json") in by_id["antigravity"]["config_paths"]
    assert str(home / ".gemini" / "config" / "sidecars" / "ai-connector-bridge" / "sidecar.json") in by_id["antigravity"]["config_paths"]

    assert by_id["codex"]["detected"] is True
    assert by_id["codex"]["configured"] is True
    assert by_id["codex"]["integration_mode"] == "mcp_only"

    assert by_id["cursor"]["detected"] is True
    assert by_id["cursor"]["configured"] is False

    assert by_id["windsurf"]["detected"] is True
    assert by_id["windsurf"]["configured"] is True

    assert by_id["opencode"]["detected"] is True
    assert by_id["opencode"]["configured"] is True

    assert by_id["deepseek-harness"]["detected"] is True
    assert by_id["deepseek-harness"]["configured"] is False
    assert by_id["deepseek-harness"]["desktop_version"] == "0.2.2-rc.3"
    assert by_id["deepseek-harness"]["integration_mode"] == "native_hooks"

    assert report["recommended_setup_targets"] == [
        "claude-code",
        "antigravity",
        "deepseek-harness",
        "mcp",
    ]


def test_scan_compute_nvidia_amd_slurm_and_missing_fallback(tmp_path: Path) -> None:
    """应准确解析 NVIDIA GPU / SLURM / AMD ROCm 探测结果并在缺失时优雅降级。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    home.mkdir()
    ws.mkdir()

    # 场景 A：NVIDIA + SLURM + 工具链
    def _which_nvidia(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in {"nvidia-smi", "sbatch", "squeue", "conda", "torchrun"} else None

    def _run_nvidia(cmd, _timeout):
        if "--query-gpu=name,memory.total" in cmd:
            return 0, "NVIDIA A100-SXM4-80GB, 81920 MiB\nNVIDIA A100-SXM4-80GB, 81920 MiB\n"
        if "--query-compute-apps=pid" in cmd:
            return 0, "1234\n5678\n1234\n"
        if cmd[0] == "squeue":
            return 0, "1001\n1002\n"
        return -1, ""

    rep_nv = scan_environment(
        workspace_dir=ws,
        home_dir=home,
        which_fn=_which_nvidia,
        run_cmd_fn=_run_nvidia,
    )
    gpus = rep_nv["compute"]["gpus"]
    assert gpus["available"] is True
    assert gpus["vendor"] == "nvidia"
    assert gpus["count"] == 2
    assert gpus["active_compute_pids"] == [1234, 5678]
    assert rep_nv["compute"]["slurm"]["available"] is True
    assert rep_nv["compute"]["slurm"]["active_jobs_count"] == 2
    assert rep_nv["compute"]["python_tools"]["conda"] is True
    assert rep_nv["compute"]["python_tools"]["torchrun"] is True

    # 场景 B：AMD ROCm
    rep_amd = scan_environment(
        workspace_dir=ws,
        home_dir=home,
        which_fn=lambda name: "/opt/rocm/bin/rocm-smi" if name == "rocm-smi" else None,
        run_cmd_fn=lambda _cmd, _t: (0, "GPU[0] : Card series: Instinct MI250\n"),
    )
    assert rep_amd["compute"]["gpus"]["available"] is True
    assert rep_amd["compute"]["gpus"]["vendor"] == "amd"
    assert rep_amd["compute"]["gpus"]["count"] == 1

    # 场景 C：无 GPU 与 SLURM
    rep_none = scan_environment(
        workspace_dir=ws,
        home_dir=home,
        which_fn=lambda _name: None,
    )
    assert rep_none["compute"]["gpus"]["available"] is False
    assert rep_none["compute"]["gpus"]["vendor"] == "none"
    assert rep_none["compute"]["slurm"]["available"] is False


def test_scan_workspace_experiments_filtering_and_truncation(tmp_path: Path) -> None:
    """应仅扫描工作区 2 层深度候选脚本，跳过虚拟环境/缓存并正确标记截断。"""
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    home.mkdir()
    ws.mkdir()

    (ws / "train.py").write_text("print('train')\n", encoding="utf-8")
    (ws / "helper.py").write_text("print('ignore')\n", encoding="utf-8")
    (ws / "scripts").mkdir()
    (ws / "scripts" / "finetune_lora.py").write_text("", encoding="utf-8")
    (ws / "scripts" / "run_train.sh").write_text("", encoding="utf-8")
    (ws / "jobs").mkdir()
    (ws / "jobs" / "submit.sbatch").write_text("", encoding="utf-8")
    # 超过 2 层深度与应跳过的目录
    (ws / "scripts" / "nested").mkdir()
    (ws / "scripts" / "nested" / "train_deep.py").write_text("", encoding="utf-8")
    (ws / ".venv").mkdir()
    (ws / ".venv" / "train_ignore.py").write_text("", encoding="utf-8")
    (ws / "node_modules").mkdir()
    (ws / "node_modules" / "train_ignore.py").write_text("", encoding="utf-8")

    rep = scan_environment(
        workspace_dir=ws,
        home_dir=home,
        which_fn=lambda _n: None,
        skip_runtime_probes=True,
    )
    paths = [c["path"] for c in rep["experiments"]["candidates"]]
    assert paths == [
        "jobs/submit.sbatch",
        "scripts/finetune_lora.py",
        "scripts/run_train.sh",
        "train.py",
    ]
    assert rep["experiments"]["truncated"] is False

    rep_trunc = scan_environment(
        workspace_dir=ws,
        home_dir=home,
        which_fn=lambda _n: None,
        skip_runtime_probes=True,
        max_experiment_candidates=2,
    )
    assert len(rep_trunc["experiments"]["candidates"]) == 2
    assert rep_trunc["experiments"]["truncated"] is True


def test_cli_scan_text_json_and_zero_secret_leak(tmp_path: Path, monkeypatch, capsys) -> None:
    """ai-conn scan 的文本与 --json 输出应结构完整、返回 0 且严禁泄露敏感环境变量。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "train_resnet.py").write_text("", encoding="utf-8")
    cfg = tmp_path / "cfg" / "config.toml"

    secret_feishu = "feishu-secret-do-not-leak-123"
    secret_llm = "sk-llm-do-not-leak-456"
    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_SECRET", secret_feishu)
    monkeypatch.setenv("AI_CONNECTOR_LLM_API_KEY", secret_llm)

    rc_text = main(
        [
            "scan",
            "--workspace",
            str(ws),
            "--config",
            str(cfg),
            "--no-runtime-probes",
        ]
    )
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "AI-connector 只读环境扫描报告" in out_text
    assert "train_resnet.py" in out_text
    assert secret_feishu not in out_text
    assert secret_llm not in out_text

    rc_json = main(
        [
            "scan",
            "--workspace",
            str(ws),
            "--config",
            str(cfg),
            "--json",
            "--no-runtime-probes",
        ]
    )
    assert rc_json == 0
    out_json = capsys.readouterr().out
    assert secret_feishu not in out_json
    assert secret_llm not in out_json
    payload = json.loads(out_json)
    assert payload["schema_version"] == "1.0"
    assert payload["platform"]["python_ok"] is True
    assert "ai_connector" in payload
    assert "harnesses" in payload
    assert "compute" in payload
    assert payload["experiments"]["candidates"][0]["path"] == "train_resnet.py"
    assert "scanner" in format_scan_report(payload) or "AI-connector" in format_scan_report(payload)

    # 确认冷启动执行 ai-conn scan 时绝不导入重量级网关或飞书 SDK 模块
    probe_code = (
        "import sys; from ai_connector.cli import main; "
        f"rc = main(['scan', '--workspace', {str(ws)!r}, '--config', {str(cfg)!r}, '--json', '--no-runtime-probes']); "
        "assert rc == 0; "
        "assert 'ai_connector.gateway' not in sys.modules; "
        "assert 'ai_connector.channels' not in sys.modules; "
        "assert 'lark_oapi' not in sys.modules"
    )
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", probe_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["experiments"] == payload["experiments"]


def test_setup_auto_targets_uses_scan_recommendations(tmp_path: Path, monkeypatch, capsys) -> None:
    """ai-conn setup --auto-targets 应按扫描结果自动选择目标并隔离写入，不触碰宿主机。"""
    fake_home = tmp_path / "fake_home"
    (fake_home / ".claude").mkdir(parents=True)
    empty_ws = tmp_path / "empty_ws"
    empty_ws.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    # 隔离宿主机环境变量：否则 setup 会读取真实 DSH_HOME 并污染用户桌面端配置。
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh_home"))
    monkeypatch.chdir(empty_ws)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    cfg_path = tmp_path / "ai_conn" / "config.toml"
    claude_path = fake_home / ".claude" / "settings.json"
    ag_path = empty_ws / ".agents" / "hooks.json"
    mcp_path = empty_ws / ".agents" / "mcp_config.json"

    rc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--auto-targets",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--mcp-config",
            str(mcp_path),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "[auto-targets]" in out
    assert "claude-code" in out
    assert claude_path.is_file()
    assert not ag_path.exists()


def test_setup_auto_targets_installs_antigravity_sidecars_in_fake_home(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """检测到 Antigravity 时，setup --auto-targets 应在 fake_home 自动生成 Gateway 与 Bridge Sidecar。"""
    fake_home = tmp_path / "fake_home"
    (fake_home / ".gemini" / "antigravity").mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    # 隔离宿主机环境变量：否则 setup 会读取真实 DSH_HOME 并污染用户桌面端配置。
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh_home"))
    monkeypatch.chdir(ws)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    cfg_path = tmp_path / "ai_conn" / "config.toml"
    rc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--auto-targets",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "antigravity" in out
    global_hooks = fake_home / ".gemini" / "config" / "hooks.json"
    assert global_hooks.is_file()
    assert not (ws / ".agents" / "hooks.json").exists()
    hooks_data = json.loads(global_hooks.read_text(encoding="utf-8"))
    pre_cmd = hooks_data["ai-connector"]["PreToolUse"][0]["hooks"][0]["command"]
    stop_cmd = hooks_data["ai-connector"]["Stop"][0]["command"]
    assert "--permission-prompt-mode" in pre_cmd
    assert "--skip-if-workspace-hook" in pre_cmd
    assert "--skip-if-workspace-hook" in stop_cmd
    assert (fake_home / ".gemini" / "config" / "mcp_config.json").is_file()
    assert (fake_home / ".gemini" / "config" / "rules" / "feishu-summary.md").is_file()
    assert (fake_home / ".gemini" / "config" / "sidecars" / "ai-connector-gateway" / "sidecar.json").is_file()
    assert (fake_home / ".gemini" / "config" / "sidecars" / "ai-connector-bridge" / "sidecar.json").is_file()


def test_scan_detects_dsh_home_env_and_configured_state(tmp_path: Path) -> None:
    """scan 应支持 DSH_HOME / .dsh-beta 探测，并准确识别已挂载 DeepSeek Harness 插件状态。"""
    from ai_connector.dsh_plugin import install_dsh_plugin

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    home.mkdir()
    ws.mkdir()

    custom_dsh_home = tmp_path / "custom_dsh_home"
    assets_dir = home / ".ai-connector" / "dsh"
    install_dsh_plugin(
        dsh_home=custom_dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        channel="mock",
    )

    report = scan_environment(
        workspace_dir=ws,
        home_dir=home,
        which_fn=lambda _name: None,
        skip_runtime_probes=True,
        env={"DSH_HOME": str(custom_dsh_home)},
    )
    by_id = {item["id"]: item for item in report["harnesses"]}
    dsh = by_id["deepseek-harness"]
    assert dsh["detected"] is True
    assert dsh["configured"] is True
    assert dsh["dsh_home"] == str(custom_dsh_home.resolve())
    assert str(assets_dir / "agent-adapter.mjs") in dsh["existing_config_paths"]
    assert set(dsh["mounted_plugins"]) == {
        "ai-connector-gateway",
        "ai-connector-agent-adapter",
        "ai-connector-mcp",
    }


def test_leftover_dsh_assets_do_not_trigger_reinstallation(tmp_path: Path) -> None:
    """只剩生成文件时仍列出路径，但不让自动安装重新创建客户端配置。"""
    assets = tmp_path / ".ai-connector" / "dsh"
    assets.mkdir(parents=True)
    hook = assets / "hooks.json"
    hook.write_text("{}", encoding="utf-8")
    report = scan_environment(
        workspace_dir=tmp_path, home_dir=tmp_path, which_fn=lambda _: None,
        skip_runtime_probes=True, env={},
    )
    dsh = next(item for item in report["harnesses"] if item["id"] == "deepseek-harness")
    assert dsh["existing_config_paths"] == [str(hook)]
    assert not dsh["detected"] and not dsh["configured"]
    assert "deepseek-harness" not in report["recommended_setup_targets"]
