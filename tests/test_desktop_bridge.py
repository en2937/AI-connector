"""Antigravity 桌面端原生对话桥接、Sidecar 续聊与防双重推卡自动化测试。"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from ai_connector.channels.base import IncomingMessage, LauncherActionCallback
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import (
    ConfigValidationError,
    GatewayConfig,
    MobileConfig,
    RemoteLaunchConfig,
    config_to_safe_dict,
    ensure_config,
    load_config,
    render_example_config,
)
from ai_connector.cli import main as cli_main
from ai_connector.desktop_bridge_sidecar import (
    build_send_message_command,
    generate_gateway_sidecar_config,
    generate_sidecar_config,
)
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.desktop_bridge import (
    DesktopBridgeRegistry,
    read_desktop_latest_reply,
)
from ai_connector.gateway.task_launcher import (
    AntigravityCLILauncher,
    AntigravityDesktopLauncher,
    HybridAgentLauncher,
    LaunchRequest,
    LaunchResult,
    RunningProcessHandle,
)
from ai_connector.gateway.workspace_registry import path_to_folder_uri
from ai_connector.ipc_client import LocalIPCClient


def _write_project_json(projects_dir: Path, pid: str, name: str, folder_path: Path) -> None:
    projects_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "id": pid,
        "name": name,
        "projectResources": {
            "resources": [{"folderUri": path_to_folder_uri(folder_path)}]
        },
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
    }
    (projects_dir / f"{pid}.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _write_planner_transcript(
    app_data_dir: Path,
    conversation_id: str,
    replies: list[str],
) -> Path:
    transcript_path = (
        app_data_dir
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"type": "PLANNER_RESPONSE", "content": txt}, ensure_ascii=False)
        for txt in replies
    ]
    transcript_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return transcript_path


class _FakeAntigravityServer:
    """本地回环假 ConversationService + Sidecar 桥接服务器，用于全链路无外部依赖测试。"""

    def __init__(
        self,
        *,
        app_data_dir: Path,
        expected_csrf: str = "csrf-secret-123",
        expected_bridge_token: str = "bridge-secret-456",
        auto_finish_delay: float = 0.12,
        never_idle: bool = False,
    ) -> None:
        self.app_data_dir = app_data_dir
        self.expected_csrf = expected_csrf
        self.expected_bridge_token = expected_bridge_token
        self.auto_finish_delay = auto_finish_delay
        self.never_idle = never_idle

        self.lock = threading.Lock()
        self.created_requests: list[dict[str, Any]] = []
        self.send_requests: list[dict[str, Any]] = []
        self.conversations: dict[str, dict[str, Any]] = {}
        self.conv_counter = 0
        self.turn_counter = 0

        parent = self

        class _LSHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _reply(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                if self.headers.get("x-antigravity-csrf-token") != parent.expected_csrf:
                    self._reply(HTTPStatus.UNAUTHORIZED, {"error": "bad csrf"})
                    return
                if self.headers.get("Connect-Protocol-Version") != "1":
                    self._reply(HTTPStatus.BAD_REQUEST, {"error": "missing connect header"})
                    return

                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

                if self.path == "/product.v1.ConversationService/CreateConversation":
                    with parent.lock:
                        parent.conv_counter += 1
                        parent.turn_counter += 1
                        cid = f"desk-conv-{parent.conv_counter:04d}"
                        parent.created_requests.append(data)
                        conv = {
                            "id": cid,
                            "metadata": {"projectId": data.get("projectId", "")},
                            "annotations": {"title": data.get("title", "")},
                            "state": {
                                "runState": "RUN_STATE_RUNNING",
                                "updateTime": f"2026-12-14T14:00:{parent.turn_counter:02d}Z",
                                "summary": "桌面端原生生成中",
                            },
                        }
                        parent.conversations[cid] = conv
                    parent._schedule_finish(
                        cid,
                        reply_text=f"桌面端原生回复：已处理（第{parent.turn_counter}轮）\n\n---\n\n📋 **任务摘要**\n桌面端原生对话已完成本轮处理并同步生成任务摘要，可供飞书查收与继续回复。",
                    )
                    self._reply(HTTPStatus.OK, {"conversation": conv})
                    return

                if self.path == "/product.v1.ConversationService/GetConversation":
                    cid = str(data.get("conversationId") or "")
                    with parent.lock:
                        conv = parent.conversations.get(cid)
                    if conv is None:
                        self._reply(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                    self._reply(HTTPStatus.OK, conv)
                    return

                if self.path == "/product.v1.ConversationService/ListConversations":
                    parent_cid = str(data.get("parentConversationId") or "").strip()
                    with parent.lock:
                        items = [
                            c
                            for c in parent.conversations.values()
                            if not parent_cid
                            or str((c.get("metadata") or {}).get("parentConversationId") or "").strip()
                            == parent_cid
                        ]
                    self._reply(HTTPStatus.OK, {"conversations": items})
                    return

                self._reply(HTTPStatus.NOT_FOUND, {"error": "unknown method"})

        class _SidecarHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _reply(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {parent.expected_bridge_token}":
                    self._reply(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
                    return
                if self.path != "/v1/conversations/send":
                    self._reply(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                cid = str(data.get("conversation_id") or "")
                with parent.lock:
                    parent.turn_counter += 1
                    turn = parent.turn_counter
                    parent.send_requests.append(data)
                    if cid in parent.conversations:
                        parent.conversations[cid]["state"]["runState"] = "RUN_STATE_RUNNING"
                        parent.conversations[cid]["state"]["updateTime"] = f"2026-12-14T14:01:{turn:02d}Z"
                parent._schedule_finish(
                    cid,
                    reply_text=f"桌面端续聊回复（第{turn}轮）：收到 {data.get('prompt', '')}\n\n---\n\n📋 **任务摘要**\n已完成同一桌面端原生对话的第{turn}轮续聊指令，更新了本地回复并保持窗口连续。",
                )
                self._reply(HTTPStatus.OK, {"ok": True})

        self._ls_server = ThreadingHTTPServer(("127.0.0.1", 0), _LSHandler)
        self._ls_server.daemon_threads = True
        self._sidecar_server = ThreadingHTTPServer(("127.0.0.1", 0), _SidecarHandler)
        self._sidecar_server.daemon_threads = True
        self._threads = [
            threading.Thread(target=self._ls_server.serve_forever, daemon=True),
            threading.Thread(target=self._sidecar_server.serve_forever, daemon=True),
        ]

    @property
    def ls_address(self) -> str:
        port = int(self._ls_server.server_address[1])
        return f"127.0.0.1:{port}"

    @property
    def bridge_url(self) -> str:
        port = int(self._sidecar_server.server_address[1])
        return f"http://127.0.0.1:{port}"

    def _schedule_finish(self, cid: str, *, reply_text: str) -> None:
        if self.never_idle:
            return

        def _done() -> None:
            time.sleep(self.auto_finish_delay)
            with self.lock:
                transcript = (
                    self.app_data_dir
                    / "brain"
                    / cid
                    / ".system_generated"
                    / "logs"
                    / "transcript.jsonl"
                )
                transcript.parent.mkdir(parents=True, exist_ok=True)
                with transcript.open("a", encoding="utf-8") as fp:
                    fp.write(
                        json.dumps({"type": "PLANNER_RESPONSE", "content": reply_text}, ensure_ascii=False)
                        + "\n"
                    )
                if cid in self.conversations:
                    self.conversations[cid]["state"]["runState"] = "RUN_STATE_IDLE"

        threading.Thread(target=_done, daemon=True).start()

    def __enter__(self) -> _FakeAntigravityServer:
        for t in self._threads:
            t.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._ls_server.shutdown()
        self._ls_server.server_close()
        self._sidecar_server.shutdown()
        self._sidecar_server.server_close()


def test_remote_launch_desktop_config_validation_and_safe_export(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    content = render_example_config(base_dir=tmp_path)
    cfg_path.write_text(
        content.replace('launcher = "agy"', 'launcher = "antigravity_desktop"').replace(
            'desktop_model = ""', 'desktop_model = "flash"'
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.remote_launch.launcher == "antigravity_desktop"
    assert cfg.remote_launch.desktop_model == "flash"
    assert cfg.remote_launch.desktop_poll_interval_seconds == 1.5
    safe = config_to_safe_dict(cfg)
    assert safe["remote_launch"]["launcher"] == "antigravity_desktop"
    assert safe["remote_launch"]["desktop_model"] == "flash"
    assert "desktop_app_data_dir" in safe["remote_launch"]

    bad_launcher = tmp_path / "bad_launcher.toml"
    bad_launcher.write_text(
        '[remote_launch]\nlauncher = "unknown_mode"\n', encoding="utf-8"
    )
    with pytest.raises(ConfigValidationError, match="remote_launch.launcher"):
        load_config(bad_launcher)

    bad_poll = tmp_path / "bad_poll.toml"
    bad_poll.write_text(
        "[remote_launch]\ndesktop_poll_interval_seconds = 0.05\n", encoding="utf-8"
    )
    with pytest.raises(ConfigValidationError, match="desktop_poll_interval_seconds"):
        load_config(bad_poll)


def test_desktop_bridge_registry_loopback_security_and_merge() -> None:
    reg = DesktopBridgeRegistry()

    with pytest.raises(ValueError, match="非回环"):
        reg.register({"ls_address": "192.168.1.20:55763", "csrf_token": "abc"})

    with pytest.raises(ValueError, match="非回环"):
        reg.register(
            {
                "ls_address": "127.0.0.1:55763",
                "csrf_token": "abc",
                "bridge_url": "http://10.0.0.5:8080",
                "bridge_token": "tok",
                "supports_send_as_user": True,
            }
        )

    summary = reg.register(
        {
            "ls_address": "127.0.0.1:55763",
            "csrf_token": "super-secret-csrf",
            "bridge_url": "http://127.0.0.1:61234",
            "bridge_token": "super-secret-bridge",
            "supports_send_as_user": True,
            "source": "sidecar",
        }
    )
    assert summary["connected"] is True
    assert summary["supports_send_as_user"] is True
    assert summary["source"] == "sidecar"
    # 脱敏摘要绝不能包含任何 token
    summary_text = json.dumps(summary)
    assert "super-secret-csrf" not in summary_text
    assert "super-secret-bridge" not in summary_text

    # 同一 ls_address 上来自 hook 的被动上报不得降级 Sidecar 续聊能力
    merged = reg.register(
        {
            "ls_address": "127.0.0.1:55763",
            "csrf_token": "refreshed-csrf",
            "supports_send_as_user": False,
            "source": "hook",
        }
    )
    assert merged["source"] == "sidecar"
    assert merged["supports_send_as_user"] is True
    ep = reg.get_active_endpoint()
    assert ep is not None
    assert ep.csrf_token == "refreshed-csrf"
    assert ep.bridge_url == "http://127.0.0.1:61234"

    # 若 ls_address 变更为新实例，则替换为新端点
    changed = reg.register(
        {
            "ls_address": "localhost:55999",
            "csrf_token": "new-csrf",
            "supports_send_as_user": False,
            "source": "hook",
        }
    )
    assert changed["source"] == "hook"
    assert changed["supports_send_as_user"] is False


def test_desktop_launcher_create_plan_send_cancel_and_hybrid(tmp_path: Path) -> None:
    app_data_dir = tmp_path / "antigravity"
    reg = DesktopBridgeRegistry(default_app_data_dir=app_data_dir)
    launcher = AntigravityDesktopLauncher(
        bridge_registry=reg,
        default_app_data_dir=app_data_dir,
        poll_interval_seconds=0.05,
    )

    # 未连接桌面端时，antigravity_desktop 必须明确报错而不是静默降级
    with pytest.raises(RuntimeError, match="Antigravity"):
        launcher.start(
            LaunchRequest(
                task_id="rt_1",
                project_id="proj-1",
                project_name="Demo",
                workspace_path=tmp_path,
                prompt="hello",
            )
        )

    with _FakeAntigravityServer(app_data_dir=app_data_dir, auto_finish_delay=0.06) as fake:
        reg.register(
            {
                "ls_address": fake.ls_address,
                "csrf_token": fake.expected_csrf,
                "app_data_dir": str(app_data_dir),
                "supports_send_as_user": False,
                "source": "hook",
            }
        )

        # plan 模式自动前置 /plan，且可立即拿到桌面端原生 conversation_id
        handle = launcher.start(
            LaunchRequest(
                task_id="rt_2",
                project_id="proj-uuid-1",
                project_name="Demo",
                workspace_path=tmp_path,
                prompt="设计新模块",
                mode="plan",
                timeout_seconds=10,
            )
        )
        assert handle.initial_conversation_id == "desk-conv-0001"
        res = handle.wait()
        assert res.ok is True
        assert res.conversation_id == "desk-conv-0001"
        assert "桌面端原生回复" in res.response_text
        assert fake.created_requests[0]["projectId"] == "proj-uuid-1"
        assert fake.created_requests[0]["prompt"] == [{"text": "/plan 设计新模块"}]

        # 未启用 Sidecar 时，向已有桌面端对话续聊给出明确提示
        with pytest.raises(RuntimeError, match="Automations"):
            launcher.start(
                LaunchRequest(
                    task_id="rt_3",
                    project_id="proj-uuid-1",
                    project_name="Demo",
                    workspace_path=tmp_path,
                    prompt="继续下一步",
                    conversation_id="desk-conv-0001",
                )
            )

        # 注册完整 Sidecar 后即可向同一桌面端对话续聊
        reg.register(
            {
                "ls_address": fake.ls_address,
                "csrf_token": fake.expected_csrf,
                "app_data_dir": str(app_data_dir),
                "bridge_url": fake.bridge_url,
                "bridge_token": fake.expected_bridge_token,
                "supports_send_as_user": True,
                "source": "sidecar",
            }
        )
        handle2 = launcher.start(
            LaunchRequest(
                task_id="rt_4",
                project_id="proj-uuid-1",
                project_name="Demo",
                workspace_path=tmp_path,
                prompt="继续下一步",
                conversation_id="desk-conv-0001",
                timeout_seconds=10,
            )
        )
        res2 = handle2.wait()
        assert res2.ok is True
        assert "桌面端续聊回复" in res2.response_text
        assert fake.send_requests[0]["conversation_id"] == "desk-conv-0001"

    # 测试取消等待与 HybridAgentLauncher 回退
    with _FakeAntigravityServer(app_data_dir=app_data_dir, never_idle=True) as hanging:
        reg.register(
            {
                "ls_address": hanging.ls_address,
                "csrf_token": hanging.expected_csrf,
                "app_data_dir": str(app_data_dir),
                "source": "hook",
            }
        )
        h_cancel = launcher.start(
            LaunchRequest(
                task_id="rt_cancel",
                project_id="proj-uuid-1",
                project_name="Demo",
                workspace_path=tmp_path,
                prompt="long task",
                timeout_seconds=30,
            )
        )
        threading.Timer(0.1, h_cancel.cancel).start()
        cancel_res = h_cancel.wait()
        assert cancel_res.ok is False
        assert cancel_res.cancelled is True

    # HybridAgentLauncher 在桌面端清零后自动回退 CLI 启动器
    reg.clear()

    class _DummyCLI(AntigravityCLILauncher):
        def start(self, request: LaunchRequest) -> RunningProcessHandle:
            class _H(RunningProcessHandle):
                def cancel(self) -> None:
                    pass

                def wait(self) -> LaunchResult:
                    return LaunchResult(
                        ok=True,
                        conversation_id="cli-conv-99",
                        response_text="cli fallback ok",
                    )

            return _H()

    hybrid = HybridAgentLauncher(
        desktop_launcher=launcher,
        cli_launcher=_DummyCLI(),
        bridge_registry=reg,
    )
    cli_res = hybrid.start(
        LaunchRequest(
            task_id="rt_hybrid",
            project_id="proj-1",
            project_name="Demo",
            workspace_path=tmp_path,
            prompt="hello",
        )
    ).wait()
    assert cli_res.conversation_id == "cli-conv-99"


def test_daemon_desktop_bridge_ipc_and_deduplicated_cards(tmp_path: Path) -> None:
    ws_dir = tmp_path / "workspaces" / "ProjDesk"
    ws_dir.mkdir(parents=True)
    projects_dir = tmp_path / "projects"
    _write_project_json(projects_dir, "proj-desk-1", "ProjDesk", ws_dir)
    app_data_dir = tmp_path / "antigravity"

    cfg, _ = ensure_config(tmp_path / "config.toml")
    from dataclasses import replace

    cfg = replace(
        cfg,
        gateway=GatewayConfig(
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "state.db",
            auth_token_path=tmp_path / "gateway.token",
        ),
        mobile=MobileConfig(provider="mock", privacy_mode="strict"),
        remote_launch=RemoteLaunchConfig(
            enabled=True,
            allowed_operator_ids=("ou_tester",),
            workspace_base_dir=tmp_path / "workspaces",
            projects_dir=projects_dir,
            conversation_db_paths=(),
            launcher="antigravity_desktop",
            desktop_app_data_dir=app_data_dir,
            desktop_poll_interval_seconds=0.05,
        ),
    )

    mock_ch = MockChannel(initially_connected=True)
    with _FakeAntigravityServer(app_data_dir=app_data_dir, auto_finish_delay=0.1) as fake:
        with CoreGatewayDaemon(cfg, channel=mock_ch, auth_token="ipc-tok-123") as daemon:
            assert daemon.ipc_port is not None
            base_url = f"http://127.0.0.1:{daemon.ipc_port}"

            # 未带 Bearer Token 必须 401
            req_unauth = urllib.request.Request(
                f"{base_url}/v1/desktop-bridge/status", method="GET"
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req_unauth, timeout=3)
            assert exc_info.value.code == 401

            ipc = LocalIPCClient(
                host="127.0.0.1", port=daemon.ipc_port, auth_token="ipc-tok-123"
            )
            reg_res = ipc.register_desktop_bridge(
                {
                    "ls_address": fake.ls_address,
                    "csrf_token": fake.expected_csrf,
                    "app_data_dir": str(app_data_dir),
                    "bridge_url": fake.bridge_url,
                    "bridge_token": fake.expected_bridge_token,
                    "supports_send_as_user": True,
                    "source": "sidecar",
                }
            )
            assert reg_res["connected"] is True
            assert reg_res["supports_send_as_user"] is True

            status_res = ipc.get_status()
            assert status_res["remote_launcher"] == "antigravity_desktop"
            assert status_res["desktop_bridge"]["connected"] is True
            assert fake.expected_csrf not in json.dumps(status_res)
            assert fake.expected_bridge_token not in json.dumps(status_res)

            # 场景 A：无 Stop Hook 工作区，手机触发 /task 并提交新建桌面端对话
            daemon.remote_task_manager.handle_incoming_message(
                IncomingMessage(
                    message_id="msg_in_1",
                    text="/task",
                    operator_id="ou_tester",
                    chat_id="oc_chat_1",
                    chat_type="p2p",
                )
            )
            launcher_msg_id = mock_ch.sent_raw_cards[-1][0]
            assert launcher_msg_id

            ack = daemon.remote_task_manager.handle_launcher_action(
                LauncherActionCallback(
                    action="submit_task",
                    operator_id="ou_tester",
                    open_message_id=launcher_msg_id,
                    form_value={
                        "project_select": "proj-desk-1",
                        "conversation_select": "__NEW__",
                        "prompt": "帮我检查桌面端原生窗口",
                    },
                )
            )
            assert ack.toast_type == "success"

            # 等待运行完成并推送结果卡片
            deadline = time.time() + 5.0
            while len(mock_ch.sent_raw_cards) < 2 and time.time() < deadline:
                time.sleep(0.05)
            assert len(mock_ch.sent_raw_cards) == 2
            result_msg_id = mock_ch.sent_raw_cards[-1][0]
            assert result_msg_id

            # 在飞书回复该结果卡片，验证通过 Sidecar 续聊同一桌面端对话
            handled = daemon.remote_task_manager.handle_reply_text(
                result_msg_id, "继续做第二步", "ou_tester"
            )
            assert handled is True
            deadline = time.time() + 5.0
            while len(mock_ch.sent_raw_cards) < 4 and time.time() < deadline:
                time.sleep(0.05)
            assert len(fake.send_requests) == 1
            assert fake.send_requests[0]["conversation_id"] == "desk-conv-0001"

            # 场景 B：有 Stop Hook 的工作区，模拟 Stop Hook 抢先推送 task_completion_followup 卡片，网关不得重复发送结果卡
            before_raw_count = len(mock_ch.sent_raw_cards)
            before_approval_count = len(mock_ch.sent_approval_cards)
            ack2 = daemon.remote_task_manager.handle_launcher_action(
                LauncherActionCallback(
                    action="submit_task",
                    operator_id="ou_tester",
                    open_message_id=launcher_msg_id,
                    form_value={
                        "project_select": "proj-desk-1",
                        "conversation_select": "__NEW__",
                        "prompt": "测试 Stop Hook 防重推卡",
                    },
                )
            )
            assert ack2.toast_type == "success"
            # 模拟新对话 desk-conv-0002 在完成后触发 Stop Hook
            ipc.request_approval(
                {
                    "request_id": "agf_hook_dedup_01",
                    "session_id": "desk-conv-0002",
                    "source": "antigravity_hook",
                    "tool_name": "task_completion_followup",
                    "tool_input": {"termination_reason": "NO_TOOL_CALL"},
                    "risk_level": "L3",
                    "timeout_seconds": 30,
                    "fail_closed": True,
                    "voice_brief": "桌面端已完成任务。",
                    "context": {
                        "interaction_kind": "task_followup",
                        "command_preview": "Stop Hook 推送的唯一完成卡片",
                    },
                },
                wait=False,
            )
            assert len(mock_ch.sent_approval_cards) == before_approval_count + 1
            hook_card_id = mock_ch.sent_approval_cards[-1].message_id
            assert hook_card_id is not None

            # 执行器先退出活跃集合，任务收尾随后才写入续聊映射。
            deadline = time.monotonic() + 5.0
            saved_session = daemon.storage.get_card_session(hook_card_id)
            while saved_session is None and time.monotonic() < deadline:
                time.sleep(0.05)
                saved_session = daemon.storage.get_card_session(hook_card_id)
            assert saved_session is not None
            assert saved_session.conversation_id == "desk-conv-0002"
            # Stop Hook 已推送完成卡片，网关跳过重复的结果卡片。
            assert len(mock_ch.sent_raw_cards) == before_raw_count

            # 场景 C：新版非阻塞 Stop Hook (/v1/events) 推送完成卡片时，同样防重复推卡且保留无限期续聊能力
            before_raw_c = len(mock_ch.sent_raw_cards)
            before_evt_c = len(mock_ch.sent_event_cards)
            ack3 = daemon.remote_task_manager.handle_launcher_action(
                LauncherActionCallback(
                    action="submit_task",
                    operator_id="ou_tester",
                    open_message_id=launcher_msg_id,
                    form_value={
                        "project_select": "proj-desk-1",
                        "conversation_select": "__NEW__",
                        "prompt": "测试非阻塞 Stop 事件防重推卡",
                    },
                )
            )
            assert ack3.toast_type == "success"
            ipc.send_event(
                {
                    "event_id": "ags_hook_dedup_02",
                    "session_id": "desk-conv-0003",
                    "source": "antigravity_hook",
                    "event_type": "task_completed",
                    "state": "Done",
                    "severity": "info",
                    "voice_brief": "桌面端已完成任务。",
                    "summary": "非阻塞 Stop 事件推送的唯一完成卡片",
                    "metadata": {"cwd": str(ws_dir), "workspace_paths": [str(ws_dir)]},
                }
            )
            deadline = time.time() + 5.0
            while daemon.remote_task_manager.active_task_count() > 0 and time.time() < deadline:
                time.sleep(0.05)

            assert len(mock_ch.sent_event_cards) == before_evt_c + 1
            assert len(mock_ch.sent_raw_cards) == before_raw_c
            evt_card_id = mock_ch.sent_event_cards[-1].message_id
            saved_evt_session = daemon.storage.get_card_session(evt_card_id)
            assert saved_evt_session is not None
            assert saved_evt_session.card_kind == "task_result"
            assert saved_evt_session.conversation_id == "desk-conv-0003"


def test_sidecar_command_builder_and_config_generator(tmp_path: Path) -> None:
    cmd = build_send_message_command(
        r"C:\Antigravity\language_server.exe",
        conversation_id="conv-123",
        prompt="--help 不是开关",
        model="flash",
    )
    assert cmd == [
        r"C:\Antigravity\language_server.exe",
        "agentapi",
        "send-message",
        "--as-user",
        "--model=flash",
        "--",
        "conv-123",
        "--help 不是开关",
    ]

    sidecar_dir = tmp_path / "sidecars" / "ai-connector-bridge"
    cfg_json_path = tmp_path / "config.json"
    cfg_json_path.write_text('{"keep": true}', encoding="utf-8")

    written = generate_sidecar_config(
        sidecar_dir,
        repo_dir=tmp_path,
        uv_binary="uv",
    )
    assert written == sidecar_dir / "sidecar.json"
    data = json.loads(written.read_text(encoding="utf-8"))
    assert data["restart_policy"] == "always"
    assert data["display_name"] == "AI-connector Desktop Bridge"
    assert data["args"][:3] == ["run", "--no-sync", "--quiet"]
    assert "ai-conn" in data["args"]
    assert "desktop-bridge" in data["args"]
    # 严禁修改宿主 config.json
    assert cfg_json_path.read_text(encoding="utf-8") == '{"keep": true}'


def test_gateway_sidecar_config_generator_and_cli(tmp_path: Path, monkeypatch, capsys) -> None:
    """验证 Core Gateway Sidecar 生成策略、备份机制、无密钥约束与 CLI 入口。"""
    import sys

    sidecar_dir = tmp_path / "sidecars" / "ai-connector-gateway"
    cfg_json_path = tmp_path / "config.json"
    cfg_json_path.write_text('{"keep": true}', encoding="utf-8")
    custom_cfg = tmp_path / "custom" / "config.toml"

    # 1) repo_dir + uv 模式
    written = generate_gateway_sidecar_config(
        sidecar_dir,
        repo_dir=tmp_path,
        config_path=custom_cfg,
        channel="feishu",
        uv_binary="/usr/local/bin/uv",
    )
    assert written == sidecar_dir / "sidecar.json"
    doc = json.loads(written.read_text(encoding="utf-8"))
    assert doc["command"] == "/usr/local/bin/uv"
    assert doc["args"] == [
        "run",
        "--no-sync",
        "--quiet",
        "--directory",
        str(tmp_path.resolve()),
        "ai-conn",
        "gateway",
        "--channel",
        "feishu",
        "--config",
        str(custom_cfg.resolve()),
    ]
    assert doc["env"] == {"PYTHONUTF8": "1"}
    assert doc["restart_policy"] == "always"
    assert doc["display_name"] == "AI-connector Core Gateway"
    assert "AI_CONNECTOR_FEISHU_APP_SECRET" not in json.dumps(doc)

    # 2) 无 repo_dir 时优先全局 ai-conn，且 backup_existing=True 应备份旧文件
    written_global = generate_gateway_sidecar_config(
        sidecar_dir,
        repo_dir=None,
        channel="mock",
        ai_conn_binary=r"C:\tools\ai-conn.exe",
        backup_existing=True,
    )
    assert len(list(sidecar_dir.glob("sidecar.json.bak.*"))) == 1
    doc_global = json.loads(written_global.read_text(encoding="utf-8"))
    assert doc_global["command"] == r"C:\tools\ai-conn.exe"
    assert doc_global["args"] == ["gateway", "--channel", "mock"]

    # 3) 无 uv 且无全局 ai-conn 时回退至当前 Python -m ai_connector.cli
    monkeypatch.setattr("shutil.which", lambda _name: None)
    written_py = generate_gateway_sidecar_config(
        sidecar_dir,
        repo_dir=None,
        channel="auto",
        uv_binary=None,
        ai_conn_binary=None,
    )
    doc_py = json.loads(written_py.read_text(encoding="utf-8"))
    assert doc_py["command"] == sys.executable
    assert doc_py["args"] == ["-m", "ai_connector.cli", "gateway", "--channel", "auto"]

    # 4) 非法 channel 应抛出 ValueError
    with pytest.raises(ValueError, match="不支持的 gateway sidecar 通道"):
        generate_gateway_sidecar_config(sidecar_dir, channel="invalid")

    # 5) CLI `ai-conn install-gateway-sidecar` 应正常生成 sidecar.json 且不碰 config.json
    cli_sidecar_dir = tmp_path / "cli_sidecar"
    rc = cli_main(
        [
            "install-gateway-sidecar",
            "--sidecar-dir",
            str(cli_sidecar_dir),
            "--channel",
            "auto",
        ]
    )
    assert rc == 0
    out_text = capsys.readouterr().out
    assert "AI-connector Core Gateway" in out_text
    assert (cli_sidecar_dir / "sidecar.json").is_file()
    assert cfg_json_path.read_text(encoding="utf-8") == '{"keep": true}'


def test_read_desktop_latest_reply_reads_last_planner_response(tmp_path: Path) -> None:
    app_data = tmp_path / "antigravity"
    _write_planner_transcript(
        app_data,
        "conv-abc",
        ["第一轮回答", "第二轮完整回答\n\n\n末尾"],
    )
    text, size = read_desktop_latest_reply(app_data, "conv-abc")
    assert text == "第二轮完整回答\n\n末尾"
    assert size > 0


def test_desktop_bridge_registry_reserves_harness_field() -> None:
    """DesktopBridgeRegistry 应向后兼容默认 antigravity 并支持预留自定义 harness 标识。"""
    reg = DesktopBridgeRegistry()
    default_empty = reg.get_status_summary()
    assert default_empty["harness"] is None

    summary_default = reg.register({"ls_address": "127.0.0.1:19881", "csrf_token": "tok-1"})
    assert summary_default["harness"] == "antigravity"
    ep_default = reg.get_active_endpoint()
    assert ep_default is not None
    assert ep_default.harness == "antigravity"

    summary_dsh = reg.register(
        {
            "ls_address": "127.0.0.1:19882",
            "csrf_token": "tok-2",
            "harness": "deepseek-harness",
            "source": "dsh_plugin",
        }
    )
    assert summary_dsh["harness"] == "deepseek-harness"
    ep_dsh = reg.get_active_endpoint()
    assert ep_dsh is not None
    assert ep_dsh.harness == "deepseek-harness"


def test_desktop_task_handle_waits_for_active_subagent_and_pending_approval(
    tmp_path: Path,
) -> None:
    """主对话处于 IDLE 但子代理运行中或存在 pending 审批/未完结 tool_calls 时，绝不提前判完成。"""
    app_data_dir = tmp_path / "antigravity"
    reg = DesktopBridgeRegistry(default_app_data_dir=app_data_dir)
    pending_state = {"active": False}
    launcher = AntigravityDesktopLauncher(
        bridge_registry=reg,
        default_app_data_dir=app_data_dir,
        poll_interval_seconds=0.05,
        pending_approval_checker=lambda _cid: pending_state["active"],
    )

    with _FakeAntigravityServer(app_data_dir=app_data_dir, never_idle=True) as fake:
        reg.register(
            {
                "ls_address": fake.ls_address,
                "csrf_token": fake.expected_csrf,
                "app_data_dir": str(app_data_dir),
                "supports_send_as_user": False,
                "source": "hook",
            }
        )
        handle = launcher.start(
            LaunchRequest(
                task_id="rt_sub_wait",
                project_id="proj-1",
                project_name="Demo",
                workspace_path=tmp_path,
                prompt="生成图片并发送",
                timeout_seconds=10,
            )
        )
        parent_cid = handle.initial_conversation_id
        assert parent_cid == "desk-conv-0001"

        # 模拟父对话先变 IDLE 且正在等待运行中的子代理
        sub_cid = "desk-sub-0001"
        with fake.lock:
            fake.conversations[parent_cid]["state"]["runState"] = "RUN_STATE_IDLE"
            fake.conversations[sub_cid] = {
                "id": sub_cid,
                "metadata": {"parentConversationId": parent_cid},
                "state": {"runState": "RUN_STATE_RUNNING"},
            }

        box: dict = {}
        t = threading.Thread(target=lambda: box.setdefault("res", handle.wait()))
        t.start()

        # 等待 0.25s 期间，虽然父对话一直是 IDLE，但子代理在跑，绝不能判完成
        time.sleep(0.25)
        assert "res" not in box

        # 子代理结束，但父对话处于 pending 审批 + 末尾停在 tool_calls
        transcript = (
            app_data_dir
            / "brain"
            / parent_cid
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "正在请求权限发送图片",
                    "tool_calls": [{"name": "call_mcp_tool", "args": {}}],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        pending_state["active"] = True
        with fake.lock:
            fake.conversations[sub_cid]["state"]["runState"] = "RUN_STATE_IDLE"

        time.sleep(0.25)
        assert "res" not in box

        # 审批通过且工具执行完毕，写出最终文本答复 -> 此时才真正结束
        pending_state["active"] = False
        with transcript.open("a", encoding="utf-8") as fp:
            fp.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "content": "图片已发送完成。\n\n---\n\n📋 **任务摘要**\n已生成鸡蛋图片并通过 MCP 工具发送至飞书，全流程已完成。",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

        t.join(timeout=5.0)
        assert "res" in box
        res = box["res"]
        assert res.ok is True
        assert "已生成鸡蛋图片" in res.response_text
