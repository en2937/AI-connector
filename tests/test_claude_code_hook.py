"""Claude Code 确定性 Hook 转发器端到端测试与零依赖/Fail-Closed 验证。"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import replace
from pathlib import Path

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import ensure_config
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.protocol import MAX_VOICE_BRIEF_CHARS, PROTOCOL_VERSION

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SCRIPT = REPO_ROOT / "src" / "ai_connector" / "hooks" / "claude_code_hook.py"


def _run_hook(
    stdin_payload: bytes | str,
    *,
    event: str | None = None,
    config_path: Path | None = None,
    timeout_arg: float | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [sys.executable, str(HOOK_SCRIPT)]
    if event is not None:
        cmd.extend(["--event", event])
    if config_path is not None:
        cmd.extend(["--config", str(config_path)])
    if timeout_arg is not None:
        cmd.extend(["--timeout", str(timeout_arg)])

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    if extra_env:
        env.update(extra_env)

    raw_bytes = (
        stdin_payload.encode("utf-8")
        if isinstance(stdin_payload, str)
        else stdin_payload
    )
    return subprocess.run(
        cmd,
        input=raw_bytes,
        capture_output=True,
        env=env,
        timeout=15,
    )


def _start_gateway(tmp_config_path: Path):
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
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="claude-hook-token")
    return cfg, channel, daemon


def _write_runtime_config(base_cfg_path: Path, port: int) -> None:
    text = base_cfg_path.read_text(encoding="utf-8")
    text = text.replace('ipc_mode = "auto"', 'ipc_mode = "tcp_loopback"')
    text = re.sub(r"tcp_port\s*=\s*\d+", f"tcp_port = {port}", text)
    base_cfg_path.write_text(text, encoding="utf-8")


def test_claude_code_hook_uses_only_python_stdlib() -> None:
    """claude_code_hook.py 必须仅依赖 Python 标准库，严禁第三方库或跨层导入。"""
    tree = ast.parse(HOOK_SCRIPT.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module.split(".")[0])

    for mod in imported:
        assert mod in sys.stdlib_module_names, f"Hook 违规导入非标准库模块: {mod}"
        assert mod != "ai_connector", "Hook 单文件转发器不得直接导入 ai_connector 包"
        assert mod != "lark_oapi", "Hook 单文件转发器不得直接导入 lark_oapi"


def test_ai_conn_hook_claude_code_subentry_and_settings_example_valid(
    tmp_config_path: Path,
) -> None:
    """验证 pyproject.toml 注册 ai-conn-claude-hook、兼容子入口及示例配置均可用且 Fail-Closed。"""
    pyproject_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject_data["project"]["scripts"]
    assert scripts["ai-conn-claude-hook"] == "ai_connector.hooks.claude_code_hook:main"

    example_path = REPO_ROOT / "docs" / "claude-code-settings.example.json"
    assert example_path.is_file()
    example = json.loads(example_path.read_text(encoding="utf-8"))
    hooks = example["hooks"]
    assert "PermissionRequest" in hooks
    assert "Notification" in hooks
    assert "Stop" in hooks
    perm_cmd = hooks["PermissionRequest"][0]["hooks"][0]["command"]
    assert "ai-conn-claude-hook" in perm_cmd
    assert hooks["PermissionRequest"][0]["hooks"][0]["timeout"] > 300

    # 通过真实入口 ai-conn-claude-hook 与 ai-conn-hook claude-code 测试端到端调用与 Fail-Closed
    ensure_config(tmp_config_path)
    _write_runtime_config(tmp_config_path, 1)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    payload_bytes = json.dumps(
        {
            "hook_event_name": "PermissionRequest",
            "session_id": "cc-entry-check",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    ).encode("utf-8")

    for entry_args in (
        ["uv", "run", "--no-sync", "--quiet", "ai-conn-claude-hook"],
        ["uv", "run", "--no-sync", "--quiet", "ai-conn-hook", "claude-code"],
    ):
        proc = subprocess.run(
            [
                *entry_args,
                "--event",
                "PermissionRequest",
                "--config",
                str(tmp_config_path),
                "--timeout",
                "1",
            ],
            cwd=REPO_ROOT,
            input=payload_bytes,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        out = json.loads(proc.stdout.decode("utf-8"))
        assert out["hookSpecificOutput"]["decision"]["behavior"] == "deny"


def test_permission_request_l1_allow_l3_approve_and_reply_deny(
    tmp_config_path: Path,
) -> None:
    """验证 PermissionRequest 对 L1 放行、L3 批准与回复中文纠偏拒绝的契约。"""
    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        # 1. L1 只读工具自动放行
        p_l1 = _run_hook(
            json.dumps(
                {
                    "hook_event_name": "PermissionRequest",
                    "session_id": "cc-sess-1",
                    "cwd": "d:/codex_projects/AI-connector",
                    "permission_mode": "default",
                    "tool_name": "Read",
                    "tool_input": {"file_path": "README.md"},
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_l1.returncode == 0
        out_l1 = json.loads(p_l1.stdout.decode("utf-8"))
        assert out_l1 == {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "allow"},
            }
        }
        stored_l1 = daemon.storage.list_sessions()
        assert any(s.session_id == "cc-sess-1" and s.source == "claude_code_hook" for s in stored_l1)

        # 2. L3 高危 Bash 挂起 -> Mock 按钮批准
        box_allow: dict = {}

        def _invoke_allow() -> None:
            box_allow["proc"] = _run_hook(
                json.dumps(
                    {
                        "hook_event_name": "PermissionRequest",
                        "session_id": "cc-sess-1",
                        "cwd": "d:/codex_projects/AI-connector",
                        "tool_name": "Bash",
                        "tool_input": {"command": "rm -rf checkpoints/tmp"},
                    },
                    ensure_ascii=False,
                ),
                config_path=tmp_config_path,
                timeout_arg=10,
                extra_env=env,
            )

        t1 = threading.Thread(target=_invoke_allow)
        t1.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        card1 = channel.sent_approval_cards[0]
        assert card1.approval_id is not None
        assert card1.payload.card_payload.source == "claude_code_hook"
        assert 1 <= len(card1.payload.voice_brief) <= MAX_VOICE_BRIEF_CHARS
        channel.simulate_button_click(card1.approval_id, action="allow")
        t1.join(timeout=6.0)
        assert box_allow["proc"].returncode == 0
        assert json.loads(box_allow["proc"].stdout.decode("utf-8")) == {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "allow"},
            }
        }

        # 3. L3 高危 Bash 挂起 -> 回复中文纠偏拒绝
        box_deny: dict = {}

        def _invoke_deny() -> None:
            box_deny["proc"] = _run_hook(
                json.dumps(
                    {
                        "hook_event_name": "PermissionRequest",
                        "session_id": "cc-sess-1",
                        "tool_name": "Bash",
                        "tool_input": {"command": "git push origin main"},
                    },
                    ensure_ascii=False,
                ),
                config_path=tmp_config_path,
                timeout_arg=10,
                extra_env=env,
            )

        t2 = threading.Thread(target=_invoke_deny)
        t2.start()
        deadline = time.monotonic() + 4.0
        while len(channel.sent_approval_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        msg_id2 = channel.sent_approval_cards[-1].message_id
        channel.simulate_reply_text(msg_id2, "先运行 pytest 全量测试再推送")
        t2.join(timeout=6.0)
        assert box_deny["proc"].returncode == 0
        out_deny = json.loads(box_deny["proc"].stdout.decode("utf-8"))
        dec = out_deny["hookSpecificOutput"]["decision"]
        assert dec["behavior"] == "deny"
        assert "先运行 pytest 全量测试再推送" in dec["message"]


def test_permission_request_all_failure_modes_fail_closed(
    tmp_config_path: Path,
) -> None:
    """网关离线、401 鉴权失败、非法 JSON、缺 tool_name、超时一律 exit 0 且输出 deny。"""
    # 1. 网关离线
    ensure_config(tmp_config_path)
    _write_runtime_config(tmp_config_path, 1)
    p_down = _run_hook(
        json.dumps(
            {
                "hook_event_name": "PermissionRequest",
                "session_id": "cc-down",
                "tool_name": "Read",
                "tool_input": {"file_path": "README.md"},
            }
        ),
        event="PermissionRequest",
        config_path=tmp_config_path,
        timeout_arg=2,
    )
    assert p_down.returncode == 0
    d_down = json.loads(p_down.stdout.decode("utf-8"))
    assert d_down["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # 2. 非法 JSON（无论是否带 --event PermissionRequest）
    for ev_arg in ("PermissionRequest", None):
        p_bad = _run_hook(b"{bad-json", event=ev_arg)
        assert p_bad.returncode == 0
        d_bad = json.loads(p_bad.stdout.decode("utf-8"))
        assert d_bad["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # 3. 缺少 tool_name
    p_missing = _run_hook(
        json.dumps({"hook_event_name": "PermissionRequest", "session_id": "cc-missing"}),
        event="PermissionRequest",
    )
    assert p_missing.returncode == 0
    assert json.loads(p_missing.stdout.decode("utf-8"))["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # 4. 真实网关下测试 401 与审批超时 Fail-Closed
    _, _, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)

        p_401 = _run_hook(
            json.dumps(
                {
                    "hook_event_name": "PermissionRequest",
                    "session_id": "cc-401",
                    "tool_name": "Read",
                    "tool_input": {"file_path": "README.md"},
                }
            ),
            config_path=tmp_config_path,
            extra_env={"AI_CONNECTOR_IPC_TOKEN": "wrong-token"},
        )
        assert p_401.returncode == 0
        assert json.loads(p_401.stdout.decode("utf-8"))["hookSpecificOutput"]["decision"]["behavior"] == "deny"

        p_to = _run_hook(
            json.dumps(
                {
                    "hook_event_name": "PermissionRequest",
                    "session_id": "cc-to",
                    "tool_name": "Bash",
                    "tool_input": {"command": "rm -rf cache"},
                }
            ),
            config_path=tmp_config_path,
            timeout_arg=1,
            extra_env={"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token},
        )
        assert p_to.returncode == 0
        d_to = json.loads(p_to.stdout.decode("utf-8"))["hookSpecificOutput"]["decision"]
        assert d_to["behavior"] == "deny"
        assert "timeout_fail_closed" in d_to["message"]


def test_notification_and_stop_hooks_and_offline_degradation(
    tmp_config_path: Path, tmp_path: Path, make_validator
) -> None:
    """验证 Notification 与 Stop 非阻塞事件上报、Schema 合规及网关离线降级。"""
    event_validator = make_validator("ipc_event_notification.schema.json")
    _, channel, daemon = _start_gateway(tmp_config_path)

    transcript = tmp_path / "claude_transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": "实验已跑通。\n\n---\n\n📋 **任务摘要**\n已完成 ResNet50 基线训练评估，验证集准确率达到 94.2%。",
                        }
                    ]
                },
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        # 1. Notification: permission_prompt & idle_prompt
        p_perm = _run_hook(
            json.dumps(
                {
                    "hook_event_name": "Notification",
                    "session_id": "cc-notif",
                    "notification_type": "permission_prompt",
                    "title": "权限确认",
                    "message": "Claude Code 需要确认 Bash 命令执行",
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_perm.returncode == 0
        assert json.loads(p_perm.stdout.decode("utf-8")) == {}

        p_idle = _run_hook(
            json.dumps(
                {
                    "hook_event_name": "Notification",
                    "session_id": "cc-notif",
                    "notification_type": "idle_prompt",
                    "message": "等待下一步实验指令",
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_idle.returncode == 0
        assert json.loads(p_idle.stdout.decode("utf-8")) == {}

        # 2. Stop: 从 transcript_path 提取任务摘要
        p_stop = _run_hook(
            json.dumps(
                {
                    "hook_event_name": "Stop",
                    "session_id": "cc-stop",
                    "transcript_path": str(transcript),
                    "stop_reason": "end_turn",
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_stop.returncode == 0
        assert json.loads(p_stop.stdout.decode("utf-8")) == {}

        # 3. Stop: error 上报 agent_error
        p_stop_err = _run_hook(
            json.dumps(
                {
                    "hook_event_name": "Stop",
                    "session_id": "cc-stop-err",
                    "error": "API timeout during turn",
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_stop_err.returncode == 0
        assert json.loads(p_stop_err.stdout.decode("utf-8")) == {}

        notif_evts = daemon.storage.list_events(session_id="cc-notif", limit=10)
        assert {e.event_type for e in notif_evts} == {"permission_prompt", "idle_prompt"}

        stop_evts = daemon.storage.list_events(session_id="cc-stop", limit=10)
        assert len(stop_evts) == 1
        assert stop_evts[0].event_type == "task_completed"
        assert stop_evts[0].state == "Done"
        assert "94.2%" in (stop_evts[0].summary or "")

        stop_err_evts = daemon.storage.list_events(session_id="cc-stop-err", limit=10)
        assert len(stop_err_evts) == 1
        assert stop_err_evts[0].event_type == "agent_error"
        assert stop_err_evts[0].state == "Error"

        for evt in [*notif_evts, *stop_evts, *stop_err_evts]:
            assert evt.source == "claude_code_hook"
            assert 1 <= len(evt.voice_brief) <= MAX_VOICE_BRIEF_CHARS
            frame = {
                "protocol_version": PROTOCOL_VERSION,
                "frame_type": "event_notification",
                "event_id": evt.event_id,
                "session_id": evt.session_id,
                "source": evt.source,
                "event_type": evt.event_type,
                "state": evt.state,
                "severity": evt.severity,
                "timestamp": evt.created_at,
                "voice_brief": evt.voice_brief,
                "metrics": evt.metrics,
                "metadata": evt.metadata,
            }
            if evt.summary is not None:
                frame["summary"] = evt.summary
            event_validator.validate(frame)

        assert len(channel.sent_event_cards) >= 4

    # 4. 网关离线时 Notification / Stop 非阻塞降级
    _write_runtime_config(tmp_config_path, 1)
    p_stop_offline = _run_hook(
        json.dumps({"hook_event_name": "Stop", "session_id": "cc-offline"}),
        event="Stop",
        config_path=tmp_config_path,
        timeout_arg=1,
    )
    assert p_stop_offline.returncode == 0
    assert json.loads(p_stop_offline.stdout.decode("utf-8")) == {}
    assert "降级忽略" in p_stop_offline.stderr.decode("utf-8", errors="replace")
