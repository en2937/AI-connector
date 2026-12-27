"""独立进程 Stdio MCP Server 端到端集成测试与隔离验证。"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import ensure_config
from ai_connector.gateway.daemon import CoreGatewayDaemon

MCP_SERVER_FILE = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "ai_connector"
    / "mcp"
    / "server.py"
)


def _write_runtime_config(base_cfg_path: Path, port: int) -> None:
    text = base_cfg_path.read_text(encoding="utf-8")
    text = text.replace('ipc_mode = "auto"', 'ipc_mode = "tcp_loopback"')
    text = re.sub(r"tcp_port\s*=\s*\d+", f"tcp_port = {port}", text)
    base_cfg_path.write_text(text, encoding="utf-8")


def _rpc_call(proc: subprocess.Popen[bytes], payload: dict) -> dict:
    assert proc.stdin is not None and proc.stdout is not None
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "MCP Server 意外关闭 stdout"
    return json.loads(line.decode("utf-8"))


def _rpc_notify(proc: subprocess.Popen[bytes], payload: dict) -> None:
    assert proc.stdin is not None
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()


def test_mcp_server_process_boundary_isolation() -> None:
    """MCP Server 必须严禁跨层导入 gateway、channels 或 lark_oapi。"""
    tree = ast.parse(MCP_SERVER_FILE.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)

    for mod in imported:
        assert not mod.startswith("ai_connector.gateway"), f"MCP 违规导入网关: {mod}"
        assert not mod.startswith("ai_connector.channels"), f"MCP 违规导入通道: {mod}"
        assert not mod.startswith("lark_oapi"), f"MCP 禁止导入 lark_oapi: {mod}"


def test_mcp_stdio_end_to_end_with_gateway_and_fail_closed(tmp_config_path: Path) -> None:
    """跨独立子进程 Stdio 验证 initialize、tools/list、notify_progress、request_remote_decision 及断连 Fail-Closed。"""
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            sweep_interval_seconds=0.1,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="mcp-test-token")

    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AI_CONNECTOR_IPC_TOKEN"] = daemon.auth_token

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ai_connector.mcp.server",
                "--config",
                str(tmp_config_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            # 1. initialize & notifications/initialized & ping
            init_resp = _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
            )
            assert init_resp["result"]["serverInfo"]["name"] == "ai-connector"
            _rpc_notify(
                proc,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            ping_resp = _rpc_call(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            assert ping_resp["result"] == {}

            # 2. tools/list
            tools_resp = _rpc_call(
                proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
            )
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            assert tool_names == {
                "notify_progress",
                "request_remote_decision",
                "send_artifact",
                "list_agents",
                "delegate_task",
                "get_task_status",
                "wait_task",
                "cancel_task",
            }

            # 3. tools/call notify_progress
            notify_resp = _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "notify_progress",
                        "arguments": {
                            "session_id": "sess-mcp",
                            "state": "Running",
                            "event_type": "metric_high",
                            "voice_brief": "ResNet50 验证集准确率达到 94.2%，刷新新高。",
                            "metrics": {"val_acc": 0.942},
                        },
                    },
                },
            )
            assert notify_resp["result"]["isError"] is False
            evts = daemon.storage.list_events(session_id="sess-mcp")
            assert len(evts) == 1
            assert evts[0].event_type == "metric_high"

            # 4. tools/call request_remote_decision -> 远程批准（带 selected_option）
            decision_box: dict = {}

            def _call_decision() -> None:
                decision_box["resp"] = _rpc_call(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "request_remote_decision",
                            "arguments": {
                                "session_id": "sess-mcp",
                                "action_summary": "GPU 显存不足，请选择续跑方案",
                                "parameters": {"batch_size": 16, "grad_ckpt": True},
                                "options": ["降批次至 16 续跑", "中止实验"],
                                "timeout_seconds": 10,
                            },
                        },
                    },
                )

            t = threading.Thread(target=_call_decision)
            t.start()
            deadline = time.monotonic() + 4.0
            while not channel.sent_approval_cards and time.monotonic() < deadline:
                time.sleep(0.02)
            card = channel.sent_approval_cards[0]
            assert card.approval_id is not None
            channel.simulate_button_click(
                card.approval_id,
                action="allow",
                selected_option="降批次至 16 续跑",
            )
            t.join(timeout=6.0)
            dec_data = json.loads(decision_box["resp"]["result"]["content"][0]["text"])
            assert dec_data["behavior"] == "allow"
            assert dec_data["selected_option"] == "降批次至 16 续跑"
            assert dec_data["plan_hash"].startswith("sha256:")

            rejected = _rpc_call(proc, {
                "jsonrpc": "2.0", "id": 175, "method": "tools/call",
                "params": {"name": "request_remote_decision", "arguments": {
                    "action_summary": "测试误导性选项", "options": ["拒绝（测试拒绝路径）"], "timeout_seconds": 10,
                }},
            })
            denial = json.loads(rejected["result"]["content"][0]["text"])
            assert denial["behavior"] == "deny"
            assert "options 是批准后执行的预案" in denial["instruction"]
            assert len(channel.sent_approval_cards) == 1

            # 5. 通道断连后调用 request_remote_decision -> Fail-Closed deny
            channel.simulate_disconnect("ws_lost")
            fc_resp = _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "request_remote_decision",
                        "arguments": {
                            "session_id": "sess-mcp",
                            "action_summary": "尝试在断连状态下提交高危任务",
                            "timeout_seconds": 5,
                        },
                    },
                },
            )
            fc_data = json.loads(fc_resp["result"]["content"][0]["text"])
            assert fc_data["behavior"] == "deny"
            assert fc_data["fail_closed_triggered"] is True
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=5)
            assert proc.returncode == 0


def test_mcp_stdio_reloads_token_created_after_startup(tmp_config_path: Path) -> None:
    """模拟 MCP 先启动、网关后生成 gateway.token，不重启 MCP 进程即可成功上报进度。"""
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            sweep_interval_seconds=0.1,
        ),
    )
    token_path = cfg.gateway.auth_token_path
    if token_path.exists():
        token_path.unlink()

    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="mcp-late-token")

    with daemon:
        assert daemon.ipc_port is not None
        assert not token_path.exists()
        _write_runtime_config(tmp_config_path, daemon.ipc_port)

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env.pop("AI_CONNECTOR_IPC_TOKEN", None)

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ai_connector.mcp.server",
                "--config",
                str(tmp_config_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            init_resp = _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
            )
            assert init_resp["result"]["serverInfo"]["name"] == "ai-connector"
            _rpc_notify(
                proc,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            )

            # 在 MCP 子进程已经完成启动并初始化之后，才生成 gateway.token 文件
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text("mcp-late-token", encoding="utf-8")

            notify_resp = _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "notify_progress",
                        "arguments": {
                            "session_id": "sess-late-token",
                            "state": "Running",
                            "event_type": "progress_update",
                            "voice_brief": "后生成 Token 动态加载联调成功。",
                        },
                    },
                },
            )
            assert notify_resp["result"]["isError"] is False
            evts = daemon.storage.list_events(session_id="sess-late-token")
            assert len(evts) == 1
            assert evts[0].voice_brief == "后生成 Token 动态加载联调成功。"
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=5)
            assert proc.returncode == 0


def test_mcp_stdio_send_artifact_and_notify_attachments(
    tmp_config_path: Path, tmp_path: Path, monkeypatch
) -> None:
    """跨独立子进程 Stdio 验证 send_artifact 推送图片/文件、拦截 .env 与 notify_progress 附带附件。"""
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir()
    monkeypatch.chdir(workspace_dir)
    plot_png = workspace_dir / "loss_curve.png"
    plot_png.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-content")
    report_txt = workspace_dir / "metrics.txt"
    report_txt.write_text("val_acc=0.961\n", encoding="utf-8")
    env_file = workspace_dir / ".env"
    env_file.write_text("API_KEY=sk-secret-123\n", encoding="utf-8")

    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            sweep_interval_seconds=0.1,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="mcp-art-token")

    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AI_CONNECTOR_IPC_TOKEN"] = daemon.auth_token

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ai_connector.mcp.server",
                "--config",
                str(tmp_config_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
            )
            _rpc_notify(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

            for name, args in (
                ("send_artifact", {"paths": [str(report_txt)], "cwd": ".."}),
                ("notify_progress", {"attachments": [str(report_txt)], "cwd": str(tmp_path),
                                     "voice_brief": "测试进度", "state": "Running"}),
            ):
                denied = _rpc_call(proc, {
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                })
                assert denied["error"]["code"] == -32602
                assert "cwd" in denied["error"]["message"]
            assert not channel.sent_files and not channel.sent_event_cards

            # 1. 调用 send_artifact 主动推送图片、文档与敏感 .env（.env 必须被拦截）
            art_resp = _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "send_artifact",
                        "arguments": {
                            "session_id": "sess-art",
                            "cwd": str(workspace_dir),
                            "paths": [
                                str(plot_png),
                                str(report_txt),
                                str(env_file),
                            ],
                            "caption": "第 10 轮训练结果",
                        },
                    },
                },
            )
            assert art_resp["result"]["isError"] is False
            art_data = json.loads(art_resp["result"]["content"][0]["text"])
            assert art_data["ok"] is True
            assert {s["name"] for s in art_data["sent"]} == {"loss_curve.png", "metrics.txt"}
            assert len(art_data["rejected"]) == 1
            assert art_data["rejected"][0]["name"] == ".env"
            assert art_data["rejected"][0]["reason_code"] == "sensitive_file_blocked"
            assert len(channel.sent_images) == 1
            assert len(channel.sent_files) == 1

            # 2. 调用 notify_progress 附带图片与文档，卡片应内嵌图片并发送文件
            notify_resp = _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "notify_progress",
                        "arguments": {
                            "session_id": "sess-art",
                            "state": "Done",
                            "event_type": "task_completed",
                            "voice_brief": "训练完成，已附带曲线图与报告。",
                            "cwd": str(workspace_dir),
                            "attachments": [str(plot_png), str(report_txt)],
                        },
                    },
                },
            )
            assert notify_resp["result"]["isError"] is False
            assert len(channel.sent_event_cards) == 1
            evt_card = channel.sent_event_cards[0].payload.card_payload
            assert len(evt_card.embedded_images) == 1
            assert len(channel.sent_files) == 2
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            proc.wait(timeout=5)
            assert proc.returncode == 0
