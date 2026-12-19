"""Antigravity 配置模板、飞书联调清单与 test-feishu CLI 校验测试。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

from ai_connector.channels.feishu import FeishuChannel
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.cli import main
from ai_connector.config import ensure_config

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_agents_hooks_json_template_valid(tmp_config_path: Path) -> None:
    """验证 .agents/hooks.json 使用工作目录无关入口并在 .agents/ 与根目录均能正常执行。"""
    hooks_path = REPO_ROOT / ".agents" / "hooks.json"
    assert hooks_path.is_file()
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert "ai-connector" in data
    hook_cfg = data["ai-connector"]
    assert isinstance(hook_cfg["enabled"], bool)

    assert isinstance(hook_cfg["PreToolUse"], list)
    assert len(hook_cfg["PreToolUse"]) == 1
    matcher = hook_cfg["PreToolUse"][0]["matcher"]
    assert matcher == "ask_question"
    for excluded_tool in (
        "call_mcp_tool",
        "run_command",
        "read_file",
        "write_file",
        "edit_file",
    ):
        assert excluded_tool not in matcher
    pre_handler = hook_cfg["PreToolUse"][0]["hooks"][0]
    assert pre_handler["type"] == "command"
    assert "ai-conn-hook" in pre_handler["command"]
    assert "--permission-prompt-mode" not in pre_handler["command"]
    pre_tokens = pre_handler["command"].split()
    if pre_tokens[:2] == ["uv", "run"]:
        assert "--no-sync" in pre_tokens
    assert "src/ai_connector/hooks/antigravity_hook.py" not in pre_handler["command"]
    assert "--directory .." not in pre_handler["command"]
    assert pre_handler["timeout"] > 300

    assert "PostToolUse" not in hook_cfg

    assert isinstance(hook_cfg["Stop"], list)
    stop_handler = hook_cfg["Stop"][0]
    assert stop_handler["type"] == "command"
    assert "ai-conn-hook" in stop_handler["command"]
    stop_tokens = stop_handler["command"].split()
    if stop_tokens[:2] == ["uv", "run"]:
        assert "--no-sync" in stop_tokens
    assert "--wait-followup" not in stop_handler["command"]
    assert "--event Stop" in stop_handler["command"]
    assert "src/ai_connector/hooks/antigravity_hook.py" not in stop_handler["command"]
    assert "--directory .." not in stop_handler["command"]
    assert 10 < stop_handler["timeout"] <= 30

    # 构造隔离临时配置（指向未监听端口），防止测试触碰宿主机运行中的 ~/.ai-connector 网关
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
    ensure_config(tmp_config_path)
    cfg_raw = tmp_config_path.read_text(encoding="utf-8")
    tmp_config_path.write_text(
        cfg_raw.replace("tcp_port = 19780", f"tcp_port = {unused_port}", 1),
        encoding="utf-8",
    )

    hook_env = os.environ.copy()
    hook_env["AI_CONNECTOR_CONFIG"] = str(tmp_config_path)
    hook_env["PYTHONUTF8"] = "1"
    hook_env["PYTHONIOENCODING"] = "utf-8"

    stop_payload = json.dumps(
        {
            "hookEventName": "Stop",
            "fullyIdle": False,
            "terminationReason": "NO_TOOL_CALL",
        },
        ensure_ascii=False,
    )
    for work_dir in (REPO_ROOT / ".agents", REPO_ROOT):
        proc_stop = subprocess.run(
            stop_handler["command"],
            cwd=work_dir,
            input=stop_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            shell=True,
            env=hook_env,
            timeout=15,
            check=False,
        )
        assert proc_stop.returncode == 0, f"cwd={work_dir} stderr={proc_stop.stderr}"
        assert json.loads(proc_stop.stdout.strip()) == {"decision": "stop"}

    pre_payload = json.dumps(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "hook-cwd-test",
            "toolCall": {
                "id": "call_1",
                "name": "ask_question",
                "args": {"questions": [{"question": "继续吗？", "options": ["是", "否"]}]},
            },
        },
        ensure_ascii=False,
    )
    proc_pre = subprocess.run(
        pre_handler["command"],
        cwd=REPO_ROOT / ".agents",
        input=pre_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        shell=True,
        env=hook_env,
        timeout=15,
        check=False,
    )
    assert proc_pre.returncode == 0, proc_pre.stderr
    assert json.loads(proc_pre.stdout.strip()) == {"decision": "allow"}


def test_agents_mcp_config_template_valid() -> None:
    """验证 .agents/mcp_config.json 符合标准 mcpServers Stdio 结构且无本机硬编码路径。"""
    mcp_path = REPO_ROOT / ".agents" / "mcp_config.json"
    assert mcp_path.is_file()
    raw_text = mcp_path.read_text(encoding="utf-8")
    assert "codex_projects" not in raw_text
    assert "D:/" not in raw_text
    assert "--directory" not in raw_text
    data = json.loads(raw_text)
    srv = data["mcpServers"]["ai-connector"]
    assert srv["command"] == "uv"
    assert "ai-conn-mcp" in srv["args"]
    assert srv["env"]["PYTHONUTF8"] == "1"


def test_agent_setup_guide_exists() -> None:
    """验证面向外部 Agent 的自动配置剧本存在且包含安全边界与主流客户端指引。"""
    guide_path = REPO_ROOT / "docs" / "agent-setup-guide.md"
    assert guide_path.is_file()
    text = guide_path.read_text(encoding="utf-8")
    for keyword in (
        "ai-conn scan --json",
        "ai-conn doctor --json",
        "Fail-Closed",
        "Claude Code",
        "Google Antigravity",
        "DeepSeek Harness",
        "install-dsh-plugin",
        "Cursor",
        "Codex CLI",
    ):
        assert keyword in text


def test_feishu_checklist_doc_exists() -> None:
    """验证《飞书应用配置与真机联调操作清单》文档存在且关键章节完整。"""
    doc_path = REPO_ROOT / "docs" / "feishu-live-testing-checklist.md"
    assert doc_path.is_file()
    text = doc_path.read_text(encoding="utf-8")
    for keyword in ("长连接", "card.action.trigger", "im.message.receive_v1", "test-feishu"):
        assert keyword in text


def test_cli_test_feishu_dry_run_missing_and_valid(
    monkeypatch, capsys, tmp_config_path: Path
) -> None:
    """验证 ai-conn test-feishu --dry-run 缺少凭据时报错、配齐后安全预览且不泄露密钥。"""
    ensure_config(tmp_config_path)
    monkeypatch.delenv("AI_CONNECTOR_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("AI_CONNECTOR_FEISHU_APP_SECRET", raising=False)

    rc_missing = main(["test-feishu", "--config", str(tmp_config_path), "--dry-run"])
    assert rc_missing == 1
    assert "飞书联调配置不完整" in capsys.readouterr().err

    raw = tmp_config_path.read_text(encoding="utf-8")
    raw = raw.replace('feishu_receive_id = ""', 'feishu_receive_id = "oc_test_chat_999"')
    tmp_config_path.write_text(raw, encoding="utf-8")

    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_ID", "cli_test_app_123")
    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_SECRET", "super-secret-feishu-key")

    rc_ok = main(["test-feishu", "--config", str(tmp_config_path), "--dry-run"])
    assert rc_ok == 0
    stdout_text = capsys.readouterr().out
    assert "super-secret-feishu-key" not in stdout_text
    preview = json.loads(stdout_text)
    assert preview["ok"] is True
    assert preview["dry_run"] is True
    assert len(preview["voice_brief"]) <= 40
    assert preview["card_preview"]["schema"] == "2.0"
    assert preview["card_preview"]["header"]["template"] == "orange"
    card_text = json.dumps(preview["card_preview"]["body"], ensure_ascii=False)
    assert f"**摘要**：{preview['voice_brief']}" in card_text
    assert "btn_approve" in card_text and "btn_deny" in card_text
    assert "/ui/voice" not in card_text
    assert "语音" not in card_text


def test_cli_test_feishu_wait_sends_orange_card_and_approves(
    monkeypatch, capsys, tmp_config_path: Path
) -> None:
    """回归测试：ai-conn test-feishu --wait 必须下发橙色卡片而非因 PlanHash 失配静默拒绝。"""
    ensure_config(tmp_config_path)
    raw = tmp_config_path.read_text(encoding="utf-8")
    raw = raw.replace('feishu_receive_id = ""', 'feishu_receive_id = "oc_test_chat_999"')
    tmp_config_path.write_text(raw, encoding="utf-8")

    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_ID", "cli_test_app_123")
    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_SECRET", "super-secret-feishu-key")

    mock_channel = MockChannel(initially_connected=True)
    monkeypatch.setattr(
        FeishuChannel,
        "from_config",
        classmethod(lambda cls, _cfg: mock_channel),
    )

    def _auto_approve() -> None:
        deadline = time.monotonic() + 8.0
        while not mock_channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.05)
        if mock_channel.sent_approval_cards:
            card = mock_channel.sent_approval_cards[0]
            assert card.approval_id is not None
            mock_channel.simulate_button_click(card.approval_id, action="allow")

    t = threading.Thread(target=_auto_approve, daemon=True)
    t.start()
    try:
        rc = main(
            ["test-feishu", "--config", str(tmp_config_path), "--wait", "--timeout", "10"]
        )
    finally:
        t.join(timeout=3.0)

    assert rc == 0
    assert len(mock_channel.sent_approval_cards) == 1
    sent_card = mock_channel.sent_approval_cards[0]
    assert sent_card.payload.card_payload.header_template == "orange"

    stdout_text = capsys.readouterr().out
    json_start = stdout_text.index("{")
    decision = json.loads(stdout_text[json_start:])
    assert decision["behavior"] == "allow"
    assert decision["reason_code"] == "human_approved"


def test_agents_feishu_summary_rule_exists() -> None:
    """验证 .agents/rules/feishu-summary.md 与 AGENTS.md 均已配置任务摘要与 250 字上限规范。"""
    rule_path = REPO_ROOT / ".agents" / "rules" / "feishu-summary.md"
    agents_path = REPO_ROOT / "AGENTS.md"
    assert rule_path.is_file()
    assert agents_path.is_file()

    rule_text = rule_path.read_text(encoding="utf-8")
    agents_text = agents_path.read_text(encoding="utf-8")
    for text in (rule_text, agents_text):
        assert "📋 **任务摘要**" in text
        assert "250" in text
        assert "80–200" in text or "80-200" in text
