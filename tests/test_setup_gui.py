from pathlib import Path
import tomllib
from dataclasses import replace
from unittest.mock import patch
import pytest

from ai_connector.setup_gui import Plan, apply_plan, codex_mcp


def make_plan(tmp, agents):
    ws = tmp / "workspace"
    ws.mkdir(exist_ok=True)
    return Plan(agents, ws, tmp/"connector"/"config.toml", tmp/"codex",
                tmp/"dsh", tmp/"dsh-assets", "mock")


def test_preview_is_read_only_and_only_includes_selected_agent(tmp_path):
    p = make_plan(tmp_path, ("codex",))
    assert str(p.codex_home/"config.toml") in p.preview()
    assert str(p.dsh_home) not in p.preview()
    assert ".agents" not in p.preview()
    assert not p.config.exists() and not p.codex_home.exists()
    assert "Settings → Hooks" in p.manual()
    assert "Cordis" not in p.manual()
    with pytest.raises(ValueError):
        replace(p, agents=()).validate()


def test_codex_mcp_append_and_repeat_preserve_existing(tmp_path):
    target = tmp_path / "config.toml"
    seed = b'# preserve exact bytes\n[mcp_servers.other]\ncommand = "other"\n'
    target.write_bytes(seed)
    codex_mcp(target, tmp_path/"ai.toml", r"C:\Python\python.exe")
    installed = target.read_bytes()
    assert installed.startswith(seed.rstrip())
    assert tomllib.loads(installed.decode())["mcp_servers"]["ai-connector"]["args"][-2:] == [
        "--config", str(tmp_path/"ai.toml")]
    backups = list(tmp_path.glob("config.toml.bak.*"))
    assert len(backups) == 1 and backups[0].read_bytes() == seed
    assert "原样保留" in codex_mcp(target, tmp_path/"ai.toml")
    assert target.read_bytes() == installed
    assert list(tmp_path.glob("config.toml.bak.*")) == backups


def test_invalid_codex_toml_keeps_contents_and_can_retry(tmp_path):
    target = tmp_path/"config.toml"
    target.write_text("mcp_servers = {}\n")
    with pytest.raises(ValueError):
        codex_mcp(target, tmp_path/"ai.toml")
    assert target.read_text() == "mcp_servers = {}\n"
    target.write_text("# fixed\n")
    assert "已写入" in codex_mcp(target, tmp_path/"ai.toml")


def test_failure_keeps_completed_steps_and_can_reapply(tmp_path):
    p = make_plan(tmp_path, ("codex", "antigravity"))
    def previous_setup(**kwargs):
        assert kwargs["targets"] == ("antigravity",)
        kwargs["stdout"].write("existing step completed\n")
        return 0
    with patch("ai_connector.setup_gui.run_setup", side_effect=previous_setup):
        with patch("ai_connector.setup_gui.codex_mcp", side_effect=ValueError("fix config")):
            ok, log = apply_plan(p)
        assert not ok and "existing step completed" in log and "fix config" in log
        assert apply_plan(p)[0]


def test_real_setup_only_requested_agents_in_isolated_directories(tmp_path):
    p = make_plan(tmp_path, ("codex",))
    for _ in range(2):
        ok, log = apply_plan(p)
        assert ok, log
    assert p.config.is_file()
    assert (p.codex_home/"config.toml").is_file()
    assert not p.dsh_home.exists()
    assert not (p.workspace/".agents").exists()

    p = replace(p, agents=("antigravity", "deepseek-harness"))
    ok, log = apply_plan(p)
    assert ok, log
    assert (p.workspace/".agents"/"hooks.json").is_file()
    assert (p.workspace/".agents"/"mcp_config.json").is_file()
    assert (p.dsh_home/"profiles"/"desktop"/"cordis.patch.yml").is_file()
    assert (p.dsh_assets/"agent-adapter.mjs").is_file()


def test_user_mcp_keeps_existing_entries_and_does_not_touch_new_workspace(tmp_path):
    import json
    from ai_connector.setup_gui import antigravity_user_mcp
    settings = tmp_path / "mcp_config.json"
    settings.write_text('{"mcpServers":{"another":{"command":"example"}}}')
    antigravity_user_mcp(settings, tmp_path / "connector.toml")
    raw = settings.read_bytes()
    servers = json.loads(raw)["mcpServers"]
    assert servers["another"] == {"command": "example"}
    assert servers["ai-connector"]["env"]["AI_CONNECTOR_AGENT_ID"] == "antigravity"
    new = tmp_path / "new-workspace"
    new.mkdir()
    antigravity_user_mcp(settings, tmp_path / "different.toml")
    assert settings.read_bytes() == raw and not list(new.iterdir())


def test_remote_root_update_does_not_enable_or_change_operators(tmp_path):
    import tomllib
    import pytest
    from ai_connector.setup_gui import explicit_project_root, write_remote_root
    root = tmp_path / "projects"
    root.mkdir()
    config = tmp_path / "config.toml"
    config.write_text('[remote_launch]\nenabled = false\nallowed_operator_ids = ["example"]\nworkspace_base_dir = "old"\n\n[mobile]\nprovider = "mock"\n')
    write_remote_root(config, root)
    result = tomllib.loads(config.read_text())
    assert result["remote_launch"] == {"enabled": False, "allowed_operator_ids": ["example"], "workspace_base_dir": str(root)}
    assert result["mobile"] == {"provider": "mock"}
    with pytest.raises(ValueError):
        explicit_project_root(Path(root.anchor))
    with pytest.raises(ValueError):
        explicit_project_root(root / "..")


def test_flybook_remote_root_new_project_and_path_escapes(tmp_path):
    from types import SimpleNamespace
    from ai_connector.gateway.task_launcher import RemoteTaskManager
    root = tmp_path / "projects"
    root.mkdir()
    sibling = tmp_path / "projects-other"
    sibling.mkdir()
    new = root / "new"
    new.mkdir()
    manager = SimpleNamespace(_registry=SimpleNamespace(workspace_base_dir=root))
    allowed = lambda path: RemoteTaskManager._within_remote_root(manager, path)
    assert allowed(new)
    assert not allowed(sibling)
    assert not allowed(root / ".." / sibling.name)
    assert not allowed(None)
    link = root / "linked"
    try:
        link.symlink_to(sibling, target_is_directory=True)
    except OSError:
        return  # Windows 开发者模式未开启时仍验证其他边界。
    assert not allowed(link)


def test_codex_optional_user_hooks_preserve_unrelated_hooks(tmp_path):
    import json
    from ai_connector.setup_gui import codex_user_hooks
    path = tmp_path / "hooks.json"
    original = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "other"}]}]}}
    path.write_text(json.dumps(original))
    codex_user_hooks(path, tmp_path / "connector.toml")
    first = path.read_bytes()
    got = json.loads(first)
    assert got["hooks"]["Stop"][0] == original["hooks"]["Stop"][0]
    for event in ("Stop", "Interrupt"):
        assert "ai_connector.hooks.codex_hook" in got["hooks"][event][-1]["hooks"][0]["command"]
    codex_user_hooks(path, tmp_path / "connector.toml")
    assert path.read_bytes() == first


def test_gui_plan_supports_antigravity_global_hooks(tmp_path):
    import json
    p = make_plan(tmp_path, ("antigravity",))
    global_dir = tmp_path / "home" / ".gemini" / "config"
    p = replace(
        p,
        antigravity_user_hooks=global_dir / "hooks.json",
        antigravity_user_mcp=global_dir / "mcp_config.json",
    )
    assert str(global_dir / "hooks.json") in p.preview()
    assert str(p.workspace / ".agents") not in p.preview()
    ok, log = apply_plan(p)
    assert ok, log
    assert (global_dir / "hooks.json").is_file()
    assert (global_dir / "mcp_config.json").is_file()
    assert (global_dir / "rules" / "feishu-summary.md").is_file()
    assert not (p.workspace / ".agents" / "hooks.json").exists()
    hooks_data = json.loads((global_dir / "hooks.json").read_text(encoding="utf-8"))
    pre_cmd = hooks_data["ai-connector"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "--permission-prompt-mode" in pre_cmd
    assert "--skip-if-workspace-hook" in pre_cmd
