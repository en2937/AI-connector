"""Core Gateway 本地 IPC 端到端集成测试与进程边界隔离测试。"""

from __future__ import annotations

import ast
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import ensure_config, render_example_config
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.server import LoopbackHTTPIPCServer
from ai_connector.ipc_client import (
    IPCAuthError,
    IPCClientError,
    IPCConnectionError,
    LocalIPCClient,
    build_fail_closed_decision,
)
from ai_connector.jcs import compute_approval_plan_hash


def _make_daemon(tmp_config_path: Path, *, sweep_interval: float = 0.1):
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            sweep_interval_seconds=sweep_interval,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel)
    return cfg, channel, daemon


def test_ipc_auth_and_status_endpoints(tmp_config_path: Path) -> None:
    """验证 /healthz 探活、Bearer Token 强制鉴权与 /v1/status 状态查询。"""
    _, _, daemon = _make_daemon(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        good_client = LocalIPCClient(
            host="127.0.0.1",
            port=daemon.ipc_port,
            auth_token=daemon.auth_token,
            timeout=10.0,
        )
        assert good_client.healthz()["status"] == "ok"
        status = good_client.get_status()
        assert status["status"] == "running"
        assert status["channel_name"] == "mock"
        assert status["channel_connected"] is True

        # 无 Token 或错误 Token 必须 401 拒绝
        bad_client = LocalIPCClient(
            host="127.0.0.1",
            port=daemon.ipc_port,
            auth_token="wrong-token",
            timeout=5.0,
        )
        with pytest.raises(IPCAuthError):
            bad_client.get_status()

        no_token_client = LocalIPCClient(
            host="127.0.0.1",
            port=daemon.ipc_port,
            auth_token="",
            timeout=5.0,
        )
        with pytest.raises(IPCAuthError):
            no_token_client.get_status()


def test_retired_voice_routes_and_tokens_cannot_access_approvals(
    tmp_config_path: Path,
) -> None:
    """主 Bearer 访问已退役路由时收到 404，旧令牌无法查询或写入审批。"""
    _, _, daemon = _make_daemon(tmp_config_path)
    with daemon:
        approval_id = "ipc-retired-voice"
        pending = daemon.approval_engine.submit_approval_request(
            {
                "request_id": approval_id,
                "session_id": "sess-retired-voice",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"},
            },
            wait=False,
        )
        assert pending["status"] == "pending"
        assert daemon.ipc_port is not None
        origin = f"http://127.0.0.1:{daemon.ipc_port}"
        approval_path = f"/v1/approvals/{approval_id}"
        detail_path = f"/ui/approvals/{approval_id}"
        voice_routes = (
            ("GET", "/ui/voice"),
            ("GET", "/ui/voice/api/state"),
            ("POST", f"/ui/voice/api/approvals/{approval_id}/decision"),
            ("POST", "/v1/voice-tokens"),
        )
        for method, path in voice_routes:
            req = urllib.request.Request(
                origin + path,
                headers={"Authorization": f"Bearer {daemon.auth_token}"},
                method=method,
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req, timeout=5)
            assert exc_info.value.code == 404

        protected_routes = (
            *voice_routes,
            ("GET", detail_path),
            ("GET", approval_path),
            ("POST", f"{approval_path}/decision"),
        )
        for method, path in protected_routes:
            for query, headers in (
                ("?vt=retired-token", {}),
                ("", {"X-Voice-Token": "retired-token"}),
            ):
                req = urllib.request.Request(origin + path + query, headers=headers, method=method)
                with pytest.raises(urllib.error.HTTPError) as exc_info:
                    urllib.request.urlopen(req, timeout=5)
                assert exc_info.value.code == 401

        approval = daemon.storage.get_approval(approval_id)
        assert approval is not None
        assert approval.request.status == "pending"
        assert approval.decision is None


def test_gateway_stays_silent_with_legacy_voice_config(
    tmp_config_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧配置开启播报时，待审批、完成和异常仍正常推卡且没有语音副作用。"""
    legacy = render_example_config(base_dir=tmp_config_path.parent).replace(
        "[mobile]\n",
        '[mobile]\ntts_enabled = true\ntts_command = "unused-test-command {text}"\n'
        'language = "en-US"\n',
        1,
    )
    tmp_config_path.write_text(legacy, encoding="utf-8")
    monkeypatch.delenv("AI_CONNECTOR_DISABLE_NATIVE_TTS", raising=False)
    popen = Mock(side_effect=AssertionError("网关不应启动外部进程"))
    monkeypatch.setattr(subprocess, "Popen", popen)
    _, channel, daemon = _make_daemon(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=daemon.auth_token,
        )
        status = client.get_status()
        assert status["tts_enabled"] is False
        assert status["tts_language"] == "zh-CN"
        assert "unused-test-command" not in str(status)

        pending = client.request_approval(
            {
                "request_id": "ipc-silent-approval",
                "session_id": "sess-silent",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"},
            },
            wait=False,
        )
        assert pending["status"] == "pending"
        assert len(channel.sent_approval_cards) == 1

        for event_type, state, severity in (
            ("task_completed", "Done", "info"),
            ("gpu_oom", "Error", "error"),
        ):
            event = client.send_event(
                {
                    "event_id": f"evt-silent-{state}",
                    "session_id": "sess-silent",
                    "source": "cli_probe",
                    "event_type": event_type,
                    "state": state,
                    "severity": severity,
                    "voice_brief": f"测试摘要 {state}",
                }
            )
            assert event["state"] == state
        assert len(channel.sent_event_cards) == 2
        assert all("tts" not in thread.name.lower() for thread in threading.enumerate())
    popen.assert_not_called()


def test_ipc_end_to_end_approvals_fail_closed_and_schema(
    tmp_config_path: Path, make_validator
) -> None:
    """跨本地 TCP Socket 验证 L1/L2/L3 审批、Fail-Closed 场景及协议 Schema 一致性。"""
    decision_validator = make_validator("ipc_approval_decision.schema.json")
    _, channel, daemon = _make_daemon(tmp_config_path, sweep_interval=0.1)

    with daemon:
        assert daemon.ipc_port is not None
        client = LocalIPCClient(
            host="127.0.0.1",
            port=daemon.ipc_port,
            auth_token=daemon.auth_token,
            timeout=15.0,
        )

        # 1. L1 自动放行
        d_l1 = client.request_approval(
            {
                "request_id": "ipc-l1-1",
                "session_id": "sess-ipc",
                "source": "claude_code_hook",
                "tool_name": "Read",
                "tool_input": {"file_path": "AGENTS.md"},
            }
        )
        decision_validator.validate(d_l1)
        assert d_l1["behavior"] == "allow"
        assert d_l1["reason_code"] == "auto_l1"

        # 2. L3 并发挂起 -> 模拟按钮批准
        box: dict = {}

        def _req_l3() -> None:
            box["res"] = client.request_approval(
                {
                    "request_id": "ipc-l3-allow",
                    "session_id": "sess-ipc",
                    "source": "claude_code_hook",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git push origin main"},
                    "timeout_seconds": 10,
                }
            )

        t = threading.Thread(target=_req_l3)
        t.start()
        deadline = time.monotonic() + 3.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        channel.simulate_button_click("ipc-l3-allow", action="allow")
        t.join(timeout=5.0)
        decision_validator.validate(box["res"])
        assert box["res"]["behavior"] == "allow"
        assert box["res"]["reason_code"] == "human_approved"

        # 3. L3 回复文本作为拒绝原因
        box_reply: dict = {}

        def _req_l3_reply() -> None:
            box_reply["res"] = client.request_approval(
                {
                    "request_id": "ipc-l3-reply",
                    "session_id": "sess-ipc",
                    "source": "claude_code_hook",
                    "tool_name": "Bash",
                    "tool_input": {"command": "rm -rf tmp_dir"},
                    "timeout_seconds": 10,
                }
            )

        t2 = threading.Thread(target=_req_l3_reply)
        t2.start()
        deadline = time.monotonic() + 3.0
        while len(channel.sent_approval_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        msg_id = channel.sent_approval_cards[-1].message_id
        channel.simulate_reply_text(msg_id, "只删除缓存子目录即可")
        t2.join(timeout=5.0)
        decision_validator.validate(box_reply["res"])
        assert box_reply["res"]["behavior"] == "deny"
        assert box_reply["res"]["instruction"] == "只删除缓存子目录即可"

        # 4. L3 入口 PlanHash 篡改 Fail-Closed
        d_tamper = client.request_approval(
            {
                "request_id": "ipc-l3-tamper",
                "session_id": "sess-ipc",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf data"},
                "plan_hash": "sha256:" + ("1" * 64),
            }
        )
        decision_validator.validate(d_tamper)
        assert d_tamper["behavior"] == "deny"
        assert d_tamper["reason_code"] == "plan_hash_mismatch_fail_closed"
        assert d_tamper["fail_closed_triggered"] is True

        # 5. L3 超时 Fail-Closed
        d_timeout = client.request_approval(
            {
                "request_id": "ipc-l3-timeout",
                "session_id": "sess-ipc",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf old_logs"},
                "timeout_seconds": 1,
            }
        )
        decision_validator.validate(d_timeout)
        assert d_timeout["behavior"] == "deny"
        assert d_timeout["reason_code"] == "timeout_fail_closed"
        assert d_timeout["fail_closed_triggered"] is True

        # 6. 事件上报与会话列表查询
        evt_resp = client.send_event(
            {
                "event_id": "evt-ipc-1",
                "session_id": "sess-ipc",
                "source": "cli_probe",
                "event_type": "task_completed",
                "state": "Done",
                "severity": "info",
                "voice_brief": "端到端验证已完成。",
            }
        )
        assert evt_resp["event_id"] == "evt-ipc-1"
        sessions = client.list_sessions()
        assert any(s["session_id"] == "sess-ipc" for s in sessions)

        # 7. 通道断连 Fail-Closed
        channel.simulate_disconnect("network_down")
        d_disc = client.request_approval(
            {
                "request_id": "ipc-l3-disc",
                "session_id": "sess-ipc",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "git push"},
            }
        )
        decision_validator.validate(d_disc)
        assert d_disc["behavior"] == "deny"
        assert d_disc["reason_code"] == "relay_disconnected_fail_closed"


def test_ipc_client_dynamic_token_reload_from_file(
    tmp_config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证长驻 LocalIPCClient 在 gateway.token 后生成或轮换时可动态重读并自动恢复鉴权。"""
    monkeypatch.delenv("AI_CONNECTOR_IPC_TOKEN", raising=False)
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

    daemon = CoreGatewayDaemon(
        cfg,
        channel=MockChannel(initially_connected=True),
        auth_token="token-v1",
    )
    with daemon:
        assert daemon.ipc_port is not None
        assert not token_path.exists()
        client_cfg = replace(
            cfg,
            gateway=replace(cfg.gateway, tcp_port=daemon.ipc_port),
        )

        # 1. token 文件尚未生成时构造客户端：先 401，写入后无需重建即可成功
        client = LocalIPCClient.from_config(client_cfg, timeout=5.0)
        with pytest.raises(IPCAuthError):
            client.get_status()

        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text("token-v1", encoding="utf-8")
        assert client.get_status()["status"] == "running"

        # 2. 客户端启动时持有过期 token：写入新 token 后 401 自动重试一次成功
        token_path.write_text("stale-token", encoding="utf-8")
        stale_client = LocalIPCClient.from_config(client_cfg, timeout=5.0)
        token_path.write_text("token-v1", encoding="utf-8")
        assert stale_client.get_status()["status"] == "running"

        # 3. 文件中的 token 依然错误时，稳定抛出 IPCAuthError（不无限重试）
        token_path.write_text("still-wrong-token", encoding="utf-8")
        wrong_client = LocalIPCClient.from_config(client_cfg, timeout=5.0)
        with pytest.raises(IPCAuthError):
            wrong_client.get_status()


def test_ipc_client_connection_error_and_fail_closed_helper(make_validator) -> None:
    """网关未启动时，LocalIPCClient 抛 IPCConnectionError 且兜底函数产出合法 deny 帧。"""
    client = LocalIPCClient(host="127.0.0.1", port=1, auth_token="x", timeout=1.0)
    with pytest.raises(IPCConnectionError):
        client.healthz(timeout=0.5)

    fallback = build_fail_closed_decision(
        request_id="req-down",
        session_id="sess-down",
        plan_hash=compute_approval_plan_hash(
            session_id="sess-down", tool_name="Bash", tool_input={"command": "ls"}
        ),
    )
    make_validator("ipc_approval_decision.schema.json").validate(fallback)
    assert fallback["behavior"] == "deny"
    assert fallback["fail_closed_triggered"] is True


def test_process_boundary_and_cold_start_isolation() -> None:
    """严格断言 ipc_client.py 与 cli.py 不在导入时耦合 gateway、channels 或 lark_oapi。"""
    ipc_file = Path(__file__).resolve().parents[1] / "src" / "ai_connector" / "ipc_client.py"
    tree = ast.parse(ipc_file.read_text(encoding="utf-8"))
    imported_modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.append(node.module)

    for mod in imported_modules:
        assert not mod.startswith("ai_connector.gateway"), f"违规跨层导入: {mod}"
        assert not mod.startswith("ai_connector.channels"), f"违规跨层导入: {mod}"
        assert not mod.startswith("lark_oapi"), f"ipc_client 禁止导入 lark_oapi: {mod}"

    # 子进程冷启动隔离校验：导入 ipc_client 与 cli 时绝不加载 lark_oapi 或 gateway
    code = (
        "import sys, ai_connector.ipc_client, ai_connector.cli; "
        "assert 'lark_oapi' not in sys.modules, 'lark_oapi loaded on cold start'; "
        "assert 'ai_connector.gateway' not in sys.modules, 'gateway loaded on cli import'; "
        "print('COLD_START_ISOLATION_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "COLD_START_ISOLATION_OK" in proc.stdout


def test_shutdown_drains_inflight_events_before_closing_sqlite(tmp_config_path, monkeypatch):
    """完成事件在落库前阻塞时，关闭拒绝新请求并等待已接收的事件。"""
    from concurrent.futures import ThreadPoolExecutor
    import json

    cfg, channel, daemon = _make_daemon(tmp_config_path)
    daemon.start()
    entered, release, draining = threading.Event(), threading.Event(), threading.Event()
    engine = daemon.approval_engine
    generate = engine._info_generator.generate_for_event
    drain = engine.drain_ipc_events

    def slow_generate(**kwargs):
        entered.set()
        assert release.wait(5)
        return generate(**kwargs)

    def tracked_drain():
        draining.set()
        drain()

    monkeypatch.setattr(engine._info_generator, "generate_for_event", slow_generate)
    monkeypatch.setattr(engine, "drain_ipc_events", tracked_drain)
    monkeypatch.setattr(engine, "_is_subagent_session", lambda _: False)
    url = f"http://127.0.0.1:{daemon.ipc_port}/v1/events"

    def post(event_id):
        return urllib.request.urlopen(urllib.request.Request(
            url, method="POST", headers={"Authorization": f"Bearer {daemon.auth_token}",
            "Content-Type": "application/json"},
            data=json.dumps({"event_id": event_id, "session_id": "stop-race",
                             "source": "antigravity_hook", "event_type": "task_completed",
                             "state": "Done", "summary": "Durable completion"}).encode()
        ), timeout=5)

    with ThreadPoolExecutor(2) as pool:
        posted = pool.submit(post, "evt_stop_race")
        try:
            assert entered.wait(2)
            stopping = pool.submit(daemon.stop)
            assert draining.wait(2)
            assert not stopping.done()
            with pytest.raises(urllib.error.HTTPError) as error:
                post("evt_too_late")
            assert error.value.code == 503
            with error.value as response:
                assert json.load(response)["error"] == "gateway_stopping"
        finally:
            release.set()
        with posted.result(timeout=5) as response:
            assert json.load(response)["event_id"] == "evt_stop_race"
        stopping.result(timeout=5)

    from ai_connector.storage import SQLiteStorage
    reopened = SQLiteStorage(cfg.gateway.db_path)
    try:
        assert [e.event_id for e in reopened.list_events(session_id="stop-race")] == ["evt_stop_race"]
        assert len(channel.sent_event_cards) == 1
    finally:
        reopened.close()


def test_loopback_exclusive_bind_and_restart(tmp_config_path: Path) -> None:
    """重复监听必须失败，首个网关仍可服务，关闭后端口可重新绑定。"""
    _, _, daemon = _make_daemon(tmp_config_path)
    with daemon:
        port = daemon.ipc_port
        assert port is not None
        options = dict(
            host="127.0.0.1", port=port, auth_token=daemon.auth_token,
            approval_engine=daemon.approval_engine, storage=daemon.storage,
            status_provider=lambda: {"status": "running"},
        )
        with pytest.raises(OSError) as error:
            LoopbackHTTPIPCServer(**options)
        if sys.platform == "win32":
            assert error.value.winerror in (10013, 10048)
        client = LocalIPCClient(host="127.0.0.1", port=port, auth_token=daemon.auth_token)
        assert client.healthz()["status"] == "ok"
        assert client.get_status()["status"] == "running"
    restarted = LoopbackHTTPIPCServer(**options)
    restarted.start_background()
    try:
        assert client.healthz()["status"] == "ok"
    finally:
        restarted.shutdown()


def test_approval_options_location_and_denial_labels(tmp_config_path: Path) -> None:
    """错位字段和纯拒绝预案不得入库，合法替代方案和问答选项仍可发卡。"""
    _, channel, daemon = _make_daemon(tmp_config_path)
    with daemon:
        client = LocalIPCClient(host="127.0.0.1", port=daemon.ipc_port, auth_token=daemon.auth_token)
        frame = {
            "source": "antigravity_hook", "tool_name": "Bash",
            "tool_input": {"command": "python train.py"},
        }
        for i, fields in enumerate((
            {"options": ["拒绝执行"]},
            {"options": ["预案一"], "context": {"options": ["预案二"]}},
            {"context": {"options": ["只读检查", "拒绝执行（不运行）"]}},
        )):
            request_id = f"invalid-options-{i}"
            with pytest.raises(IPCClientError, match="status=400"):
                client.request_approval({**frame, "request_id": request_id, **fields}, wait=False)
            assert daemon.storage.get_approval(request_id) is None
        assert not channel.sent_approval_cards
        for kind, label in (
            ("tool_approval", "拒绝写入并改为只读检查"),
            ("ask_question", "拒绝执行"),
            ("task_followup", "取消"),
        ):
            context = {"interaction_kind": kind, "options": [label]}
            result = client.request_approval({**frame, "context": context}, wait=False)
            assert result["status"] == "pending"
            assert channel.sent_approval_cards[-1].payload.card_payload.options == (label,)
