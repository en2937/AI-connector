"""ai-conn setup 与 ai-conn doctor 单元测试（含备份合并、自检与零密钥泄露验证）。"""

from __future__ import annotations

import json
import os
import socket
import tomllib
from pathlib import Path

from ai_connector.cli import main
from ai_connector.config import ensure_config, load_config
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.setup_doctor import (
    ANTIGRAVITY_ASK_QUESTION_MATCHER,
    ANTIGRAVITY_PERMISSION_PROMPT_MATCHER,
    build_antigravity_hooks_snippet,
)


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_setup_non_interactive_safe_merge_and_backup(tmp_path: Path, capsys) -> None:
    """ai-conn setup --write 必须先备份原有文件，无损合并且保持幂等。"""
    cfg_path = tmp_path / "ai_conn" / "config.toml"
    claude_path = tmp_path / ".claude" / "settings.json"
    ag_path = tmp_path / ".agents" / "hooks.json"
    sidecars_dir = tmp_path / "gemini" / "sidecars"
    mcp_path = tmp_path / ".agents" / "mcp_config.json"
    dsh_home = tmp_path / ".dsh"
    dsh_assets_dir = tmp_path / "ai_conn" / "dsh"

    claude_path.parent.mkdir(parents=True, exist_ok=True)
    original_claude = {
        "theme": "dark",
        "hooks": {
            "PermissionRequest": [
                {
                    "matcher": "CustomTool",
                    "hooks": [{"type": "command", "command": "echo keep-me", "timeout": 10}],
                }
            ],
            "UserCustomEvent": [{"hooks": [{"type": "command", "command": "echo stay"}]}],
        },
    }
    original_claude_text = json.dumps(original_claude, ensure_ascii=False, indent=2)
    claude_path.write_text(original_claude_text, encoding="utf-8")

    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    original_mcp = {
        "mcpServers": {
            "other-tool": {"command": "node", "args": ["server.js"]},
        }
    }
    mcp_path.write_text(json.dumps(original_mcp, indent=2), encoding="utf-8")

    rc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "all",
            "--channel",
            "feishu",
            "--feishu-receive-id",
            "oc_test_group_123",
            "--write",
            "--non-interactive",
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(dsh_assets_dir),
        ]
    )
    assert rc == 0
    out_text = capsys.readouterr().out
    assert "AI-connector 初始化完成" in out_text

    # 验证 config.toml 与 SQLite
    loaded = load_config(cfg_path)
    assert loaded.mobile.provider == "feishu"
    assert loaded.mobile.feishu_receive_id == "oc_test_group_123"
    assert loaded.gateway.db_path.is_file()

    # 验证 Claude settings.json 备份与保留用户配置
    claude_backups = list(claude_path.parent.glob("settings.json.bak.*"))
    assert len(claude_backups) == 1
    assert claude_backups[0].read_text(encoding="utf-8") == original_claude_text

    merged_claude = json.loads(claude_path.read_text(encoding="utf-8"))
    assert merged_claude["theme"] == "dark"
    assert "UserCustomEvent" in merged_claude["hooks"]
    perm_entries = merged_claude["hooks"]["PermissionRequest"]
    assert len(perm_entries) == 2
    assert perm_entries[0]["matcher"] == "CustomTool"
    assert "ai-conn-claude-hook" in perm_entries[1]["hooks"][0]["command"]

    # 验证 MCP 与 Antigravity
    merged_mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
    assert "other-tool" in merged_mcp["mcpServers"]
    assert "ai-connector" in merged_mcp["mcpServers"]
    merged_ag = json.loads(ag_path.read_text(encoding="utf-8"))
    assert merged_ag["ai-connector"]["enabled"] is True
    ag_pre = merged_ag["ai-connector"]["PreToolUse"][0]
    assert ag_pre["matcher"] == ANTIGRAVITY_ASK_QUESTION_MATCHER
    assert "--permission-prompt-mode" not in ag_pre["hooks"][0]["command"]

    # 显式开启 include_permission_prompts=True 时仍可按需生成带权限审查的片段
    ag_perm_snippet = build_antigravity_hooks_snippet(
        repo_dir=None, include_permission_prompts=True
    )
    ag_perm_pre = ag_perm_snippet["ai-connector"]["PreToolUse"][0]
    assert ag_perm_pre["matcher"] == ANTIGRAVITY_PERMISSION_PROMPT_MATCHER
    assert "--permission-prompt-mode" in ag_perm_pre["hooks"][0]["command"]
    gw_sidecar = sidecars_dir / "ai-connector-gateway" / "sidecar.json"
    bridge_sidecar = sidecars_dir / "ai-connector-bridge" / "sidecar.json"
    assert gw_sidecar.is_file()
    assert bridge_sidecar.is_file()
    gw_doc = json.loads(gw_sidecar.read_text(encoding="utf-8"))
    assert gw_doc["restart_policy"] == "always"
    assert gw_doc["display_name"] == "AI-connector Core Gateway"
    assert "gateway" in gw_doc["args"]
    assert str(cfg_path.resolve()) in gw_doc["args"]
    bridge_doc = json.loads(bridge_sidecar.read_text(encoding="utf-8"))
    assert "desktop-bridge" in bridge_doc["args"]
    assert (dsh_assets_dir / "gateway-autostart.mjs").is_file()
    assert (dsh_assets_dir / "hooks.json").is_file()
    assert (dsh_home / "profiles" / "desktop" / "cordis.patch.yml").is_file()

    # 再次执行应保持幂等（不重复追加 Hook 条目）
    rc2 = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "claude-code",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--claude-settings",
            str(claude_path),
        ]
    )
    assert rc2 == 0
    merged_claude_2 = json.loads(claude_path.read_text(encoding="utf-8"))
    assert len(merged_claude_2["hooks"]["PermissionRequest"]) == 2
    assert load_config(cfg_path).mobile.provider == "mock"
    assert len(list(cfg_path.parent.glob("config.toml.bak.*"))) == 1

    # 只有内容实际变化的 Sidecar 需要备份。
    gw_sidecar.write_text('{"command":"old"}', encoding="utf-8")
    rc_ag_again = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "antigravity",
            "--channel",
            "feishu",
            "--write",
            "--non-interactive",
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
        ]
    )
    assert rc_ag_again == 0
    capsys.readouterr()
    [gw_backup] = gw_sidecar.parent.glob("sidecar.json.bak.*")
    assert gw_backup.read_text(encoding="utf-8") == '{"command":"old"}'
    assert json.loads(gw_sidecar.read_text(encoding="utf-8")) == gw_doc
    assert not list(bridge_sidecar.parent.glob("sidecar.json.bak.*"))
    assert not list(ag_path.parent.glob("hooks.json.bak.*"))
    assert len(list(claude_path.parent.glob("settings.json.bak.*"))) == 1


def test_reinstall_preserves_unchanged_files_and_backups(tmp_path: Path) -> None:
    """两个接入目标重复安装时不改文件时间，不生成冗余备份。"""
    args = [
        "setup", "--config", str(tmp_path / "config.toml"),
        "--target", "antigravity", "--target", "deepseek-harness",
        "--channel", "mock", "--write", "--non-interactive",
        "--antigravity-hooks", str(tmp_path / ".agents" / "hooks.json"),
        "--antigravity-sidecars-dir", str(tmp_path / "sidecars"),
        "--dsh-home", str(tmp_path / "dsh_home"),
        "--dsh-assets-dir", str(tmp_path / "assets"),
    ]
    assert main(args) == 0
    config = tmp_path / "config.toml"
    raw = config.read_text(encoding="utf-8")
    config.write_text(raw.replace('provider = "mock"', "provider = 'mock'  # 保留注释"), encoding="utf-8")
    mcp = tmp_path / ".agents" / "mcp_config.json"
    # 用户自己的 JSON 缩进应在语义相同时完整保留。
    mcp.write_text(json.dumps(json.loads(mcp.read_text(encoding="utf-8"))), encoding="utf-8")
    files = [
        path for path in tmp_path.rglob("*")
        if path.suffix in {".toml", ".json", ".yml", ".mjs", ".md"}
    ]
    assert {mcp, tmp_path / "config.toml", tmp_path / "assets" / "agent-adapter.mjs"} <= set(files)
    for path in files:
        os.utime(path, (1_000_000_000, 1_000_000_000))
    before = {path: path.stat().st_mtime_ns for path in files}
    assert main(args) == 0
    assert not list(tmp_path.rglob("*.bak.*"))
    assert {path: path.stat().st_mtime_ns for path in files} == before


def test_setup_refuses_corrupted_json_without_overwrite(tmp_path: Path, capsys) -> None:
    """遇到语法损坏的目标 JSON 文件时，setup 必须拒绝覆盖并返回非零退出码。"""
    cfg_path = tmp_path / "config.toml"
    broken_claude = tmp_path / "settings.json"
    broken_claude.write_text("{broken-json", encoding="utf-8")

    rc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "claude-code",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--claude-settings",
            str(broken_claude),
        ]
    )
    assert rc == 1
    assert broken_claude.read_text(encoding="utf-8") == "{broken-json"
    assert "拒绝覆盖" in capsys.readouterr().err


def test_setup_interactive_flow(tmp_path: Path, monkeypatch, capsys) -> None:
    """交互式 setup 通过输入选择后应生成合法配置且可被 tomllib 解析。"""
    cfg_path = tmp_path / "interactive" / "config.toml"
    claude_path = tmp_path / "claude" / "settings.json"
    answers = iter(["1", "2", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    rc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(claude_path),
        ]
    )
    assert rc == 0
    capsys.readouterr()

    parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["mobile"]["provider"] == "mock"
    assert claude_path.is_file()


def test_doctor_offline_online_failure_and_no_secret_leak(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """doctor 应准确检测离线/在线/缺失异常，并在文本与 JSON 输出中严守零密钥泄露。"""
    cfg_path = tmp_path / "cfg" / "config.toml"
    claude_path = tmp_path / ".claude" / "settings.json"
    ag_path = tmp_path / ".agents" / "hooks.json"
    sidecars_dir = tmp_path / "gemini" / "sidecars"
    mcp_path = tmp_path / ".agents" / "mcp_config.json"
    dsh_home = tmp_path / ".dsh"
    dsh_assets_dir = tmp_path / "dsh_assets"

    # 1) 未初始化配置时 doctor 应返回 1 并提示修复建议
    rc_missing = main(
        [
            "doctor",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(dsh_assets_dir),
        ]
    )
    assert rc_missing == 1
    out_missing = capsys.readouterr().out
    assert "[FAIL]" in out_missing
    assert "ai-conn setup" in out_missing

    # 2) 使用 setup 初始化 mock 模式 + 挂载 Hook
    assert (
        main(
            [
                "setup",
                "--config",
                str(cfg_path),
                "--target",
                "claude-code",
                "--channel",
                "mock",
                "--write",
                "--non-interactive",
                "--claude-settings",
                str(claude_path),
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 调整为随机空闲端口，避免碰撞宿主机进程
    port = _free_loopback_port()
    raw_cfg = cfg_path.read_text(encoding="utf-8").replace("tcp_port = 19780", f"tcp_port = {port}", 1)
    cfg_path.write_text(raw_cfg, encoding="utf-8")

    # 注入敏感测试环境变量，用于验证全程零泄露
    secret_app_id = "cli_secret_app_id_xyz"
    secret_app_secret = "feishu-secret-never-print-999"
    secret_llm_key = "sk-llm-secret-never-print-888"
    secret_ipc_token = "ipc-token-never-print-777"
    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_ID", secret_app_id)
    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_SECRET", secret_app_secret)
    monkeypatch.setenv("AI_CONNECTOR_LLM_API_KEY", secret_llm_key)
    monkeypatch.setenv("AI_CONNECTOR_IPC_TOKEN", secret_ipc_token)

    # 3) 离线状态（mock 通道）应返回 0，gateway_connectivity 为 WARN，无 FAIL
    rc_offline = main(
        [
            "doctor",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(dsh_assets_dir),
            "--json",
        ]
    )
    assert rc_offline == 0
    offline_text = capsys.readouterr().out
    for secret in (secret_app_id, secret_app_secret, secret_llm_key, secret_ipc_token):
        assert secret not in offline_text
    offline_report = json.loads(offline_text)
    assert offline_report["ok"] is True
    checks_by_name = {item["name"]: item for item in offline_report["checks"]}
    assert checks_by_name["gateway_connectivity"]["status"] == "WARN"
    assert checks_by_name["plan_hash_golden_vectors"]["status"] == "PASS"
    assert checks_by_name["hooks_and_mcp"]["status"] == "PASS"

    # 4) 启动 CoreGatewayDaemon 后，在线体检 gateway_connectivity 必须为 PASS
    cfg = load_config(cfg_path)
    if os.name == "posix":
        # 确保 Linux/macOS 下也走一致加载，daemon.start() 自动创建 IPC 端点
        pass
    with CoreGatewayDaemon(cfg, channel_mode="mock"):
        rc_online = main(
            [
                "doctor",
                "--config",
                str(cfg_path),
                "--claude-settings",
                str(claude_path),
                "--antigravity-hooks",
                str(ag_path),
                "--antigravity-sidecars-dir",
                str(sidecars_dir),
                "--mcp-config",
                str(mcp_path),
                "--dsh-home",
                str(dsh_home),
                "--dsh-assets-dir",
                str(dsh_assets_dir),
                "--json",
            ]
        )
        assert rc_online == 0
        online_text = capsys.readouterr().out
        for secret in (secret_app_id, secret_app_secret, secret_llm_key, secret_ipc_token):
            assert secret not in online_text
        online_report = json.loads(online_text)
        online_by_name = {item["name"]: item for item in online_report["checks"]}
        assert online_by_name["gateway_connectivity"]["status"] == "PASS"
        assert online_by_name["ipc_endpoint"]["status"] == "PASS"

    # 5) feishu 模式缺少环境变量时应返回 1 且明确列出缺少项
    cfg_feishu = tmp_path / "feishu_cfg" / "config.toml"
    ensure_config(cfg_feishu)
    raw_fs = cfg_feishu.read_text(encoding="utf-8").replace('provider = "none"', 'provider = "feishu"', 1)
    cfg_feishu.write_text(raw_fs, encoding="utf-8")
    monkeypatch.delenv("AI_CONNECTOR_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("AI_CONNECTOR_FEISHU_APP_SECRET", raising=False)

    rc_feishu_fail = main(
        [
            "doctor",
            "--config",
            str(cfg_feishu),
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(dsh_assets_dir),
        ]
    )
    assert rc_feishu_fail == 1
    fail_out = capsys.readouterr().out
    assert "[FAIL] 移动端交互通道与飞书凭据" in fail_out
    assert "AI_CONNECTOR_FEISHU_APP_ID" in fail_out


def test_setup_antigravity_sidecar_skip_preview_and_doctor_validation(
    tmp_path: Path, capsys
) -> None:
    """验证 --no-antigravity-sidecars、预览模式不写盘及 doctor 对 Sidecar 的校验。"""
    cfg_path = tmp_path / "cfg" / "config.toml"
    ag_path = tmp_path / ".agents" / "hooks.json"
    sidecars_dir = tmp_path / "sidecars"
    claude_path = tmp_path / ".claude" / "settings.json"
    mcp_path = tmp_path / ".agents" / "mcp_config.json"
    dsh_home = tmp_path / ".dsh"
    dsh_assets_dir = tmp_path / "dsh_assets"

    # 1) 预览模式（无 --write）不得写入 hooks.json 或 sidecar.json
    rc_preview = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "antigravity",
            "--channel",
            "mock",
            "--non-interactive",
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
        ]
    )
    assert rc_preview == 0
    preview_out = capsys.readouterr().out
    assert "Antigravity Core Gateway Sidecar" in preview_out
    assert not ag_path.exists()
    assert not (sidecars_dir / "ai-connector-gateway" / "sidecar.json").exists()

    # 2) --no-antigravity-sidecars 仅写 hooks.json，跳过 Sidecar
    rc_no_sc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "antigravity",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--no-antigravity-sidecars",
        ]
    )
    assert rc_no_sc == 0
    capsys.readouterr()
    assert ag_path.is_file()
    assert not (sidecars_dir / "ai-connector-gateway" / "sidecar.json").exists()

    # 3) 写入完整 Sidecar 后，doctor --json 应同时检出 Gateway 与 Bridge Sidecar
    rc_full = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "antigravity",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
        ]
    )
    assert rc_full == 0
    capsys.readouterr()

    # 将临时 config.toml 指向空闲未监听端口，避免宿主机真实运行在 19780 的网关触发 401 误报
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
    cfg_raw = cfg_path.read_text(encoding="utf-8")
    cfg_path.write_text(
        cfg_raw.replace("tcp_port = 19780", f"tcp_port = {unused_port}", 1),
        encoding="utf-8",
    )

    rc_doc_ok = main(
        [
            "doctor",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(dsh_assets_dir),
            "--json",
        ]
    )
    assert rc_doc_ok == 0
    doc_ok = json.loads(capsys.readouterr().out)
    hooks_check = {c["name"]: c for c in doc_ok["checks"]}["hooks_and_mcp"]
    assert hooks_check["status"] == "PASS"
    assert "Antigravity Gateway Sidecar" in hooks_check["summary"]
    assert "Antigravity Bridge Sidecar" in hooks_check["summary"]

    # 4) 损坏 Gateway sidecar.json 时，doctor 必须报 FAIL
    (sidecars_dir / "ai-connector-gateway" / "sidecar.json").write_text(
        "{broken", encoding="utf-8"
    )
    rc_doc_bad = main(
        [
            "doctor",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(dsh_assets_dir),
            "--json",
        ]
    )
    assert rc_doc_bad == 1
    doc_bad = json.loads(capsys.readouterr().out)
    assert {c["name"]: c for c in doc_bad["checks"]}["hooks_and_mcp"]["status"] == "FAIL"


def test_setup_install_and_doctor_for_deepseek_harness(tmp_path: Path, capsys) -> None:
    """验证 setup --target dsh/deepseek-harness、install-dsh-plugin 与 doctor 全链路隔离校验。"""
    cfg_path = tmp_path / "cfg" / "config.toml"
    dsh_home = tmp_path / "dsh_home"
    assets_dir = tmp_path / "dsh_assets"
    claude_path = tmp_path / ".claude" / "settings.json"
    ag_path = tmp_path / ".agents" / "hooks.json"
    sidecars_dir = tmp_path / "sidecars"
    mcp_path = tmp_path / ".agents" / "mcp_config.json"

    # 1) 预览模式（无 --write）绝不创建 cordis.patch.yml 或资产文件
    rc_preview = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "dsh",
            "--channel",
            "mock",
            "--non-interactive",
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(assets_dir),
        ]
    )
    assert rc_preview == 0
    preview_out = capsys.readouterr().out
    assert "DeepSeek Harness" in preview_out
    assert not (dsh_home / "profiles" / "desktop" / "cordis.patch.yml").exists()
    assert not (assets_dir / "gateway-autostart.mjs").exists()

    # 2) 写入模式初始化 DeepSeek Harness 并确保 config 使用空闲隔离端口
    rc_write = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "deepseek-harness",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(assets_dir),
        ]
    )
    assert rc_write == 0
    capsys.readouterr()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
    cfg_raw = cfg_path.read_text(encoding="utf-8")
    cfg_path.write_text(
        cfg_raw.replace("tcp_port = 19780", f"tcp_port = {unused_port}", 1),
        encoding="utf-8",
    )

    rc_doc_ok = main(
        [
            "doctor",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(assets_dir),
            "--json",
        ]
    )
    assert rc_doc_ok == 0
    doc_ok = json.loads(capsys.readouterr().out)
    hooks_check = {c["name"]: c for c in doc_ok["checks"]}["hooks_and_mcp"]
    assert hooks_check["status"] == "PASS"
    assert "DeepSeek Harness 已挂载" in hooks_check["summary"]

    # 3) install-dsh-plugin 单独更新 (--keep-alive-on-exit) 与 --uninstall
    rc_reinstall = main(
        [
            "install-dsh-plugin",
            "--dsh-home",
            str(dsh_home),
            "--assets-dir",
            str(assets_dir),
            "--config",
            str(cfg_path),
            "--channel",
            "mock",
            "--keep-alive-on-exit",
        ]
    )
    assert rc_reinstall == 0
    capsys.readouterr()
    patch_file = dsh_home / "profiles" / "desktop" / "cordis.patch.yml"
    assert "keepAliveOnExit: true" in patch_file.read_text(encoding="utf-8")

    # 4) 缺失自启插件文件时 doctor 应检测出 FAIL
    (assets_dir / "gateway-autostart.mjs").unlink()
    rc_doc_bad = main(
        [
            "doctor",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(claude_path),
            "--antigravity-hooks",
            str(ag_path),
            "--antigravity-sidecars-dir",
            str(sidecars_dir),
            "--mcp-config",
            str(mcp_path),
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(assets_dir),
            "--json",
        ]
    )
    assert rc_doc_bad == 1
    doc_bad = json.loads(capsys.readouterr().out)
    assert {c["name"]: c for c in doc_bad["checks"]}["hooks_and_mcp"]["status"] == "FAIL"

    # 5) --uninstall 安全移除托管区块并恢复 []
    rc_uninstall = main(
        [
            "install-dsh-plugin",
            "--dsh-home",
            str(dsh_home),
            "--uninstall",
        ]
    )
    assert rc_uninstall == 0
    capsys.readouterr()
    assert patch_file.read_text(encoding="utf-8").strip() == "[]"


def test_setup_antigravity_defaults_to_global_hooks_and_avoids_bare_venv_binary(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """ai-conn setup --target antigravity 默认写入全局 hooks/mcp/rules，且不把仓库 .venv 误写成裸命令。"""
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    ws = tmp_path / "some_workspace"
    ws.mkdir()
    cfg_path = tmp_path / "cfg" / "config.toml"

    fake_repo = tmp_path / "repo"
    scripts_dir = fake_repo / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    scripts_dir.mkdir(parents=True)
    hook_script = fake_repo / "src" / "ai_connector" / "antigravity" / "antigravity_hook.py"
    hook_script.parent.mkdir(parents=True)
    hook_script.write_text("# stub\n", encoding="utf-8")
    (fake_repo / "pyproject.toml").write_text("[project]\nname='ai-connector'\n", encoding="utf-8")
    venv_py = scripts_dir / ("python.exe" if os.name == "nt" else "python")
    venv_py.write_text("", encoding="utf-8")
    venv_hook = scripts_dir / ("ai-conn-hook.exe" if os.name == "nt" else "ai-conn-hook")
    venv_hook.write_text("", encoding="utf-8")
    venv_mcp = scripts_dir / ("ai-conn-mcp.exe" if os.name == "nt" else "ai-conn-mcp")
    venv_mcp.write_text("", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.chdir(ws)
    monkeypatch.setattr(
        "ai_connector.setup_doctor.detect_repo_dir",
        lambda _explicit=None: fake_repo,
    )
    # 模拟处于仓库 .venv 中：shutil.which 命中 .venv 下入口
    monkeypatch.setattr(
        "shutil.which",
        lambda name: str(venv_hook) if name == "ai-conn-hook" else (str(venv_mcp) if name == "ai-conn-mcp" else None),
    )

    rc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "antigravity",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--no-antigravity-sidecars",
        ]
    )
    assert rc == 0
    capsys.readouterr()

    global_hooks = fake_home / ".gemini" / "config" / "hooks.json"
    global_mcp = fake_home / ".gemini" / "config" / "mcp_config.json"
    summary_rule = fake_home / ".gemini" / "config" / "rules" / "feishu-summary.md"
    delegation_rule = fake_home / ".gemini" / "config" / "rules" / "agent-delegation.md"
    assert global_hooks.is_file()
    assert global_mcp.is_file()
    assert summary_rule.is_file()
    assert "trigger: always_on" in summary_rule.read_text(encoding="utf-8")
    assert delegation_rule.is_file()
    assert not (ws / ".agents" / "hooks.json").exists()

    hooks_data = json.loads(global_hooks.read_text(encoding="utf-8"))
    pre = hooks_data["ai-connector"]["PreToolUse"][0]
    assert pre["matcher"] == ANTIGRAVITY_PERMISSION_PROMPT_MATCHER
    pre_cmd = pre["hooks"][0]["command"]
    stop_cmd = hooks_data["ai-connector"]["Stop"][0]["command"]
    assert str(venv_py) in pre_cmd
    assert str(hook_script) in pre_cmd
    assert "--permission-prompt-mode" in pre_cmd
    assert "--skip-if-workspace-hook" in pre_cmd
    assert "--skip-if-workspace-hook" in stop_cmd

    mcp_data = json.loads(global_mcp.read_text(encoding="utf-8"))
    ai_mcp = mcp_data["mcpServers"]["ai-connector"]
    assert ai_mcp["command"] == str(venv_mcp)
    assert ai_mcp["env"]["AI_CONNECTOR_AGENT_ID"] == "antigravity"

    # doctor 在不显式传 --antigravity-hooks 时应自动检出全局 hooks.json 与 mcp_config.json
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8").replace("tcp_port = 19780", f"tcp_port = {unused_port}", 1),
        encoding="utf-8",
    )
    rc_doc = main(
        [
            "doctor",
            "--config",
            str(cfg_path),
            "--claude-settings",
            str(tmp_path / "no_claude.json"),
            "--antigravity-sidecars-dir",
            str(tmp_path / "no_sidecars"),
            "--dsh-home",
            str(tmp_path / "no_dsh"),
            "--dsh-assets-dir",
            str(tmp_path / "no_dsh_assets"),
            "--json",
        ]
    )
    assert rc_doc == 0
    doc = json.loads(capsys.readouterr().out)
    hooks_check = {c["name"]: c for c in doc["checks"]}["hooks_and_mcp"]
    assert hooks_check["status"] == "PASS"
    assert str(global_hooks) in hooks_check["summary"]
    assert str(global_mcp) in hooks_check["summary"]

    # 已存在的自定义 feishu-summary.md 必须原样保留
    summary_rule.write_text("CUSTOM_RULE", encoding="utf-8")
    assert main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "antigravity",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--no-antigravity-sidecars",
        ]
    ) == 0
    capsys.readouterr()
    assert summary_rule.read_text(encoding="utf-8") == "CUSTOM_RULE"
