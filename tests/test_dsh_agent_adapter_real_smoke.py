"""真实 DeepSeek Harness 冒烟测试（需显式启用，默认跳过）。

运行方式（示例）：
    AI_CONNECTOR_RUN_DSH_SMOKE=1 uv run pytest -q tests/test_dsh_agent_adapter_real_smoke.py

要求本机存在可运行的 DSH 安装，并能通过 DSH_NODE_EXECUTABLE / DSH_INSTALL_DIR
环境变量定位。测试全程使用临时 DSH_HOME、临时工作区与本地 Mock Messages SSE 服务，
不读取/不写入用户真实 .credentials.yaml，也不修改 DSH 安装目录。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import AgentConfig, DelegationConfig, ensure_config
from ai_connector.dsh_plugin import install_dsh_plugin
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.ipc_client import LocalIPCClient

TOKEN = "real-dsh-smoke-token"
AGENT_ID = "deepseek-harness"

_LLM_STATE: dict[str, Any] = {"mode": "success", "delay": 0.0, "requests": 0, "payloads": []}


def _contains_tool_result(payload: dict[str, Any]) -> bool:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                return True
    return False


def _text_sse_events(text: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "message_start",
            "message": {
                "id": "msg_smoke",
                "type": "message",
                "role": "assistant",
                "model": "deepseek-flash",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 0},
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 24},
        },
        {"type": "message_stop"},
    ]


def _tool_use_sse_events(tool_id: str, name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "message_start",
            "message": {
                "id": "msg_smoke_tool",
                "type": "message",
                "role": "assistant",
                "model": "deepseek-flash",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 0},
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": tool_id,
                "name": name,
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps(args, ensure_ascii=False),
            },
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use", "stop_sequence": None},
            "usage": {"output_tokens": 24},
        },
        {"type": "message_stop"},
    ]


class _MockMessagesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict):
            _LLM_STATE.setdefault("payloads", []).append(payload)
        if not self.path.endswith("/messages"):
            self.send_response(404)
            self.end_headers()
            return
        _LLM_STATE["requests"] = int(_LLM_STATE["requests"]) + 1
        delay = float(_LLM_STATE.get("delay") or 0.0)
        if delay > 0:
            time.sleep(delay)
        mode = _LLM_STATE.get("mode")
        if mode == "error":
            body = json.dumps(
                {"type": "error", "error": {"type": "api_error", "message": "mock LLM 失败"}},
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if mode == "pwsh_approval":
            if _contains_tool_result(payload):
                events = _text_sse_events(
                    "已完成真实 DSH 权限审批冒烟。\n\n---\n\n"
                    "📋 **任务摘要**\n真实 DSH 权限审批经飞书卡片批准后执行成功。"
                )
            else:
                events = _tool_use_sse_events(
                    "toolu_smoke_pwsh",
                    "pwsh",
                    {
                        "description": "Print a harmless smoke marker",
                        "command": "Write-Output 'smoke-approved'",
                        "sandbox_permissions": "danger-full-access",
                        "justification": "验证远程权限审批桥接",
                    },
                )
        elif mode == "ask_question":
            if _contains_tool_result(payload):
                events = _text_sse_events(
                    "问题已收到，图表如下：\n![chart](artifacts/chart.png)\n\n---\n\n"
                    "📋 **任务摘要**\n真实 DSH 远程问答与附件推送完成。"
                )
            else:
                events = _tool_use_sse_events(
                    "toolu_smoke_question",
                    "ask_user_question",
                    {
                        "questions": [
                            {
                                "id": "q1",
                                "question": "真实 DSH 冒烟：选择执行方案？",
                                "options": [
                                    {"label": "方案A"},
                                    {"label": "方案B"},
                                ],
                            }
                        ]
                    },
                )
        else:
            events = _text_sse_events(
                "已完成真实 DSH 冒烟任务。\n\n---\n\n"
                "📋 **任务摘要**\n真实 DSH 冒烟任务已完成，会话创建与事件回传正常。"
            )
        body = "".join(
            f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(404)
        self.end_headers()


def _skip_reason() -> str | None:
    if os.environ.get("AI_CONNECTOR_RUN_DSH_SMOKE") != "1":
        return "未设置 AI_CONNECTOR_RUN_DSH_SMOKE=1，跳过真实 DSH 冒烟"
    if not os.environ.get("DSH_NODE_EXECUTABLE") or not os.environ.get("DSH_INSTALL_DIR"):
        return "缺少 DSH_NODE_EXECUTABLE / DSH_INSTALL_DIR"
    if not Path(os.environ["DSH_NODE_EXECUTABLE"]).is_file():
        return "未找到 DSH_NODE_EXECUTABLE"
    return None


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _wait(predicate, timeout: float, interval: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def _read_json_with_retry(path: Path, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            last_error = exc
            time.sleep(0.1)
    raise AssertionError(f"无法读取 JSON 文件 {path}: {last_error}")


def _start_dsh(
    exe: str,
    bin_path: Path,
    env: dict[str, str],
    stdout_path: Path,
    stderr_path: Path,
    patch_path: Path,
) -> subprocess.Popen[str]:
    out_f = stdout_path.open("w", encoding="utf-8")
    err_f = stderr_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            exe,
            str(bin_path),
            "--profile",
            "smoke",
            "--patch",
            str(patch_path),
            "--no-open",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
        ],
        env=env,
        stdout=out_f,
        stderr=err_f,
        text=True,
        encoding="utf-8",
    )
    # 子进程持有文件句柄；父进程关闭自己的句柄不影响输出落盘。
    out_f.close()
    err_f.close()
    return proc


@pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "skip")
def test_real_dsh_adapter_success_error_and_restart(tmp_path: Path) -> None:
    """真实 DSH：提交任务→创建会话→执行→事件回传→Done/Error，并覆盖一次重启续跑。"""
    exe = os.environ["DSH_NODE_EXECUTABLE"]
    install_dir = Path(os.environ["DSH_INSTALL_DIR"])
    bin_path = install_dir / "lib" / "bin.js"
    env_base = dict(os.environ)
    env_base["ELECTRON_RUN_AS_NODE"] = "1"
    dsh_home = tmp_path / "dsh_home"
    dsh_home.mkdir()
    env_base["DSH_HOME"] = str(dsh_home)

    # 1) 以 web 模板初始化临时 smoke profile（不触碰用户真实 profile）
    init_proc = subprocess.run(
        [
            exe,
            str(bin_path),
            "--profile",
            "smoke",
            "--from-default-profile",
            "web",
            "--dump-config",
        ],
        env=env_base,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert init_proc.returncode == 0, init_proc.stderr[-2000:]

    workspace = tmp_path / "ws"
    workspace.mkdir()
    assets_dir = tmp_path / "assets"
    node_config = tmp_path / "node_config.toml"
    token_path = tmp_path / "gateway.token"
    token_path.write_text(TOKEN, encoding="utf-8")

    cfg, _ = ensure_config(tmp_path / "default-config.toml")
    agent = AgentConfig(
        agent_id=AGENT_ID,
        display_name="DeepSeek Harness",
        enabled=True,
        capabilities=("code.edit",),
        workspace_roots=(workspace,),
        allowed_delegators=(),
    )
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "state.db",
            auth_token_path=token_path,
            sweep_interval_seconds=0.2,
        ),
        agents=(agent,),
        delegation=DelegationConfig(
            enabled=True,
            default_agent=AGENT_ID,
            max_depth=1,
            allowed_pairs=(),
            task_timeout_seconds=120,
            max_concurrent_tasks=2,
        ),
        remote_launch=replace(cfg.remote_launch, enabled=True, allowed_operator_ids=("ou_op",),
                              workspace_base_dir=tmp_path),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    llm_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockMessagesHandler)
    llm_thread = threading.Thread(target=llm_server.serve_forever, daemon=True)
    llm_thread.start()
    llm_port = llm_server.server_address[1]

    # 关闭自动重试，便于错误路径快速返回
    retry_overlay = tmp_path / "smoke-overlay.yml"
    retry_overlay.write_text("- id: llm-retry\n  disabled: true\n", encoding="utf-8")

    proc: subprocess.Popen[str] | None = None
    try:
        with daemon:
            assert daemon.ipc_port is not None
            node_config.write_text(
                "\n".join(
                    [
                        "[gateway]",
                        'ipc_mode = "tcp_loopback"',
                        'tcp_host = "127.0.0.1"',
                        f"tcp_port = {daemon.ipc_port}",
                        f'auth_token_path = "{token_path.as_posix()}"',
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            install_dsh_plugin(
                dsh_home=dsh_home,
                profile="smoke",
                assets_dir=assets_dir,
                config_path=node_config,
                channel="mock",
                dsh_agent_id=AGENT_ID,
            )
            env = dict(env_base)
            env.update(
                {
                    "DEEPSEEK_API_KEY": "smoke-dummy-key",
                    "DEEPSEEK_BASE_URL": f"http://127.0.0.1:{llm_port}",
                    "AI_CONNECTOR_CONFIG": str(node_config),
                }
            )
            client = LocalIPCClient(
                host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=30.0
            )

            def _adapter_online() -> bool:
                agents = client.list_agents()
                runtime = (agents.get("runtime") or {}).get(AGENT_ID) or {}
                return runtime.get("status") == "online"

            def _start() -> subprocess.Popen[str]:
                started_at = time.time() - 0.5
                p = _start_dsh(
                    exe,
                    bin_path,
                    env,
                    tmp_path / "dsh-stdout.log",
                    tmp_path / "dsh-stderr.log",
                    retry_overlay,
                )

                def _fresh_adapter_registered() -> bool:
                    status_path = assets_dir / "adapter-status.json"
                    if not status_path.exists() or status_path.stat().st_mtime < started_at:
                        return False
                    doc = json.loads(status_path.read_text(encoding="utf-8"))
                    return doc.get("registered") is True

                assert _wait(_fresh_adapter_registered, 45) and _wait(_adapter_online, 10), (
                    "adapter 未在真实 DSH 中上线: "
                    + (tmp_path / "dsh-stderr.log").read_text(encoding="utf-8", errors="replace")[-2000:]
                )
                return p

            def _delegate(instruction: str) -> str:
                created = client.delegate_task(
                    {
                        "instruction": instruction,
                        "operator_id": "ou_op",
                        "workspace_path": str(workspace),
                        "session_id": "sess-real-smoke",
                    }
                )
                return created["task"]["task_id"]

            proc = _start()
            _LLM_STATE.update({"mode": "success", "delay": 0.0, "requests": 0})

            # 2) 成功任务：提交→会话创建→执行→Done→事件回传
            ok_task = _delegate("请完成真实 DSH 冒烟测试并输出摘要")
            waited = client.wait_task(ok_task, wait_seconds=25, timeout=35)
            assert waited["task"]["status"] == "completed", waited["task"]
            assert waited["task"]["state"] == "Done"
            mapping = _read_json_with_retry(assets_dir / "task-sessions.json")
            entry = mapping["tasks"][ok_task]
            assert entry["session_id"].startswith("aiconn-task-")
            session_id = entry["session_id"]
            assert _wait(
                lambda: any(
                    rec.event_type == "task_completed"
                    for rec in daemon.storage.list_events(session_id=session_id, limit=50)
                ),
                10,
            ), "等待 adapter 终态事件通知落盘超时"
            event_log = daemon.storage.list_events(session_id=session_id, limit=50)
            assert event_log
            assert {rec.source for rec in event_log} == {"deepseek_harness_hook"}
            assert any(rec.event_type == "task_completed" for rec in event_log)
            assert _wait(
                lambda: len(
                    [
                        rec
                        for rec in channel.sent_event_cards
                        if rec.payload.card_payload.source == "deepseek_harness_hook"
                        and "完成" in (rec.payload.card_payload.voice_brief or "")
                    ]
                )
                == 1,
                10,
            ), "等待完成卡片推送超时"
            completion_cards = [
                rec
                for rec in channel.sent_event_cards
                if rec.payload.card_payload.source == "deepseek_harness_hook"
                and "完成" in (rec.payload.card_payload.voice_brief or "")
            ]
            assert len(completion_cards) == 1

            # 3) 错误任务：Mock LLM 返回 500，adapter 必须 Fail-Closed 上报 Error
            _LLM_STATE.update({"mode": "error", "delay": 0.0})
            err_task = _delegate("请触发真实 DSH 错误路径")
            waited_err = client.wait_task(err_task, wait_seconds=25, timeout=35)
            assert waited_err["task"]["status"] == "failed", waited_err["task"]
            assert waited_err["task"]["state"] == "Error"
            assert (waited_err["task"].get("error") or {}).get("fail_closed") is True
            mapping = _read_json_with_retry(assets_dir / "task-sessions.json")
            err_session = mapping["tasks"][err_task]["session_id"]
            assert _wait(
                lambda: any(
                    rec.event_type == "agent_error"
                    for rec in daemon.storage.list_events(session_id=err_session, limit=50)
                ),
                10,
            ), "等待 agent_error 事件通知落盘超时"
            err_events = daemon.storage.list_events(session_id=err_session, limit=50)
            assert any(rec.event_type == "agent_error" for rec in err_events)

            # 4) 重启续跑：任务运行中杀掉 DSH，重启同一 DSH_HOME 后 adapter 恢复映射并续跑完成
            _LLM_STATE.update({"mode": "success", "delay": 4.0})
            restart_task = _delegate("请执行重启续跑任务")
            assert _wait(
                lambda: any(
                    evt["event_type"] == "task_started"
                    for evt in client.get_task(restart_task)["events"]
                ),
                15,
            ), "重启前任务未进入 task_started"
            time.sleep(0.5)
            _kill_tree(proc)
            proc = None
            mid = client.get_task(restart_task)["task"]
            assert mid["status"] == "running", mid
            mapping_mid = _read_json_with_retry(assets_dir / "task-sessions.json")
            restart_session = mapping_mid["tasks"][restart_task]["session_id"]
            assert mapping_mid["tasks"][restart_task]["status"] == "active"

            _LLM_STATE.update({"mode": "success", "delay": 0.0})
            proc = _start()
            waited_restart = client.wait_task(restart_task, wait_seconds=25, timeout=40)
            assert waited_restart["task"]["status"] == "completed", json.dumps(
                waited_restart["task"], ensure_ascii=False
            )
            assert _wait(
                lambda: (
                    _read_json_with_retry(assets_dir / "task-sessions.json")["tasks"]
                    .get(restart_task, {})
                    .get("status")
                    == "completed"
                ),
                10,
            ), "等待 adapter 重启续跑后的映射状态更新超时"
            mapping_after = _read_json_with_retry(assets_dir / "task-sessions.json")
            assert mapping_after["tasks"][restart_task]["session_id"] == restart_session
            assert mapping_after["tasks"][restart_task]["status"] == "completed"
    finally:
        if proc is not None:
            _kill_tree(proc)
        llm_server.shutdown()
        llm_server.server_close()
        # 清理可能残留的临时 MCP 子进程（通过命令行匹配临时目录）
        if os.name == "nt":
            wmic_like = str(tmp_path)
            ps = (
                "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '*"
                + wmic_like.replace("\\", "\\\\").replace("'", "''")
                + "*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                check=False,
                timeout=20,
            )


@pytest.mark.skipif(_skip_reason() is not None, reason=_skip_reason() or "skip")
def test_real_dsh_interaction_bridge(tmp_path: Path) -> None:
    """真实 DSH：权限审批、远程问答、附件与完成卡片回复续跑联调。"""
    exe = os.environ["DSH_NODE_EXECUTABLE"]
    install_dir = Path(os.environ["DSH_INSTALL_DIR"])
    bin_path = install_dir / "lib" / "bin.js"
    env_base = dict(os.environ)
    env_base["ELECTRON_RUN_AS_NODE"] = "1"
    dsh_home = tmp_path / "dsh_home"
    dsh_home.mkdir()
    env_base["DSH_HOME"] = str(dsh_home)
    env_base["DSH_PERMISSION_MODE"] = "workspace-write"
    init_proc = subprocess.run(
        [
            exe,
            str(bin_path),
            "--profile",
            "smoke",
            "--from-default-profile",
            "web",
            "--dump-config",
        ],
        env=env_base,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert init_proc.returncode == 0, init_proc.stderr[-2000:]

    workspace = tmp_path / "ws"
    workspace.mkdir()
    artifacts = workspace / "artifacts"
    artifacts.mkdir()
    (artifacts / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nchart")
    assets_dir = tmp_path / "assets"
    token_path = tmp_path / "gateway.token"
    token_path.write_text(TOKEN, encoding="utf-8")
    cfg, _ = ensure_config(tmp_path / "default-config.toml")
    agent = AgentConfig(
        agent_id=AGENT_ID,
        display_name="DeepSeek Harness",
        enabled=True,
        capabilities=("code.edit",),
        workspace_roots=(workspace,),
        allowed_delegators=(),
    )
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "state.db",
            auth_token_path=token_path,
            sweep_interval_seconds=0.2,
        ),
        agents=(agent,),
        delegation=DelegationConfig(
            enabled=True,
            default_agent=AGENT_ID,
            max_depth=1,
            allowed_pairs=(),
            task_timeout_seconds=120,
            max_concurrent_tasks=2,
        ),
        remote_launch=replace(cfg.remote_launch, enabled=True, allowed_operator_ids=("ou_op",),
                              workspace_base_dir=tmp_path),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    llm_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockMessagesHandler)
    llm_thread = threading.Thread(target=llm_server.serve_forever, daemon=True)
    llm_thread.start()
    llm_port = llm_server.server_address[1]
    node_config = tmp_path / "node_config.toml"
    retry_overlay = tmp_path / "smoke-overlay.yml"
    retry_overlay.write_text("- id: llm-retry\n  disabled: true\n", encoding="utf-8")
    proc: subprocess.Popen[str] | None = None
    try:
        with daemon:
            assert daemon.ipc_port is not None
            node_config.write_text(
                "\n".join(
                    [
                        "[gateway]",
                        'ipc_mode = "tcp_loopback"',
                        'tcp_host = "127.0.0.1"',
                        f"tcp_port = {daemon.ipc_port}",
                        f'auth_token_path = "{token_path.as_posix()}"',
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            install_dsh_plugin(
                dsh_home=dsh_home,
                profile="smoke",
                assets_dir=assets_dir,
                config_path=node_config,
                channel="mock",
                dsh_agent_id=AGENT_ID,
            )
            env = dict(env_base)
            env.update(
                {
                    "DEEPSEEK_API_KEY": "smoke-dummy-key",
                    "DEEPSEEK_BASE_URL": f"http://127.0.0.1:{llm_port}",
                    "AI_CONNECTOR_CONFIG": str(node_config),
                }
            )
            client = LocalIPCClient(
                host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=30.0
            )
            started_at = time.time() - 0.5
            proc = _start_dsh(
                exe,
                bin_path,
                env,
                tmp_path / "dsh-stdout.log",
                tmp_path / "dsh-stderr.log",
                retry_overlay,
            )

            def _adapter_ready() -> bool:
                status_path = assets_dir / "adapter-status.json"
                if not status_path.exists() or status_path.stat().st_mtime < started_at:
                    return False
                try:
                    doc = json.loads(status_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return False
                if doc.get("registered") is not True:
                    return False
                agents_res = client.list_agents()
                runtime = (agents_res.get("runtime") or {}).get(AGENT_ID) or {}
                return runtime.get("status") == "online"

            assert _wait(_adapter_ready, 45), (
                "真实 DSH adapter 未上线: "
                + (tmp_path / "dsh-stderr.log").read_text(encoding="utf-8", errors="replace")[-2000:]
            )

            def _delegate(instruction: str) -> str:
                created = client.delegate_task(
                    {
                        "instruction": instruction,
                        "operator_id": "ou_op",
                        "workspace_path": str(workspace),
                        "session_id": "sess-real-interaction",
                    }
                )
                return created["task"]["task_id"]

            def _wait_pending(tool_name: str, timeout: float = 40.0):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    for rec in list(channel.sent_approval_cards):
                        if not rec.approval_id:
                            continue
                        stored = daemon.storage.get_approval(rec.approval_id)
                        if (
                            stored is not None
                            and stored.request.source == "deepseek_harness_hook"
                            and stored.request.tool_name == tool_name
                            and stored.request.status == "pending"
                        ):
                            return stored
                    time.sleep(0.1)
                raise AssertionError(f"未等到真实 DSH 的 {tool_name} 审批卡片")

            # 1) 权限审批：真实 DSH pwsh 沙箱升级请求 → 飞书卡片 → 人类批准 → 执行成功
            _LLM_STATE.update(
                {"mode": "pwsh_approval", "delay": 0.0, "requests": 0, "payloads": []}
            )
            approval_task = _delegate("请申请权限执行一条无害 PowerShell 命令")
            pending = _wait_pending("pwsh")
            client.submit_decision(
                pending.request.request_id,
                {
                    "behavior": "allow",
                    "reason_code": "human_approved",
                    "decided_by": "human_mobile",
                    "plan_hash": pending.request.plan_hash,
                },
            )
            waited_approval = client.wait_task(approval_task, wait_seconds=25, timeout=35)
            assert waited_approval["task"]["status"] == "completed", waited_approval["task"]
            assert any(
                "smoke-approved" in json.dumps(payload, ensure_ascii=False)
                for payload in _LLM_STATE.get("payloads", [])
            ), "批准后 DSH 未执行被审批的 pwsh 命令"

            # 2) 远程问答 + 附件：真实 ask_user_question → 飞书问题卡片 → 结构化答案
            _LLM_STATE.update(
                {"mode": "ask_question", "delay": 0.0, "requests": 0, "payloads": []}
            )
            question_task = _delegate("请用 ask_user_question 询问执行方案")
            question_pending = _wait_pending("ask_user_question")
            assert question_pending.request.context.get("interaction_kind") == "ask_question"
            client.submit_decision(
                question_pending.request.request_id,
                {
                    "behavior": "allow",
                    "reason_code": "human_approved",
                    "decided_by": "human_mobile",
                    "plan_hash": question_pending.request.plan_hash,
                    "selected_option": "方案B",
                },
            )
            waited_question = client.wait_task(question_task, wait_seconds=25, timeout=35)
            assert waited_question["task"]["status"] == "completed", waited_question["task"]
            assert any(
                "方案B" in json.dumps(payload, ensure_ascii=False)
                for payload in _LLM_STATE.get("payloads", [])
            ), "飞书选择的答案未回传到 DSH 会话"
            assert _wait(
                lambda: any(
                    Path(item["path"]).name == "chart.png"
                    for item in channel.uploaded_images
                ),
                10,
            ), "DSH 完成回复引用的结果图片未被自动推送"

            mapping = _read_json_with_retry(assets_dir / "task-sessions.json")
            question_session = mapping["tasks"][question_task]["session_id"]
            completion_cards = [
                rec
                for rec in channel.sent_event_cards
                if rec.payload.card_payload.source == "deepseek_harness_hook"
                and "完成" in (rec.payload.card_payload.voice_brief or "")
            ]
            assert completion_cards
            card_id = completion_cards[-1].message_id
            card_session = daemon.storage.get_card_session(card_id)
            assert card_session is not None
            assert card_session.harness == "dsh"
            assert card_session.agent_id == "dsh"
            assert card_session.conversation_id == question_session
            assert completion_cards[-1].payload.card_payload.interaction_kind == "task_result"

            # 3) 完成卡片回复续聊：回复卡片 → 任务总线 → adapter 续跑同一 DSH 会话
            _LLM_STATE.update({"mode": "success", "delay": 0.0, "requests": 0, "payloads": []})
            before_ids = {
                task.task_id for task in daemon.storage.list_agent_tasks(to_agent=AGENT_ID, limit=50)
            }
            handled = daemon.remote_task_manager.handle_reply_text(
                card_id, "请继续真实 DSH 续聊任务", "ou_op"
            )
            assert handled is True
            new_tasks = [
                task
                for task in daemon.storage.list_agent_tasks(to_agent=AGENT_ID, limit=50)
                if task.task_id not in before_ids
            ]
            assert len(new_tasks) == 1
            followup_task = new_tasks[0]
            assert followup_task.metadata.get("dsh", {}).get("session_id") == question_session
            waited_followup = client.wait_task(
                followup_task.task_id, wait_seconds=25, timeout=35
            )
            assert waited_followup["task"]["status"] == "completed", waited_followup["task"]
            mapping_after = _read_json_with_retry(assets_dir / "task-sessions.json")
            assert mapping_after["tasks"][followup_task.task_id]["session_id"] == question_session
    finally:
        if proc is not None:
            _kill_tree(proc)
        llm_server.shutdown()
        llm_server.server_close()
        if os.name == "nt":
            wmic_like = str(tmp_path)
            ps = (
                "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '*"
                + wmic_like.replace("\\", "\\\\").replace("'", "''")
                + "*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                check=False,
                timeout=20,
            )
