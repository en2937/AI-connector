"""双端竞速（电脑原生弹窗 + 飞书卡片 Race Mode）全链路自动化测试。"""

from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import config_to_safe_dict, ensure_config, load_config
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.desktop_prompt import (
    DesktopPromptPresenter,
    DesktopPromptRequest,
    DesktopPromptResponse,
    SubprocessDesktopPromptPresenter,
    is_desktop_gui_available,
)


class FakeDesktopPromptPresenter(DesktopPromptPresenter):
    """线程安全的内存假桌面弹窗，用于确定性验证双端 Race Mode。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handler: Callable[[DesktopPromptResponse], None] | None = None
        self.shown: list[DesktopPromptRequest] = []
        self.closed: list[str] = []
        self.stopped = False

    def set_decision_handler(
        self, handler: Callable[[DesktopPromptResponse], None] | None
    ) -> None:
        with self._lock:
            self._handler = handler

    def show(self, prompt: DesktopPromptRequest) -> bool:
        with self._lock:
            self.shown.append(prompt)
        return True

    def close(self, request_id: str) -> None:
        with self._lock:
            self.closed.append(request_id)

    def stop(self) -> None:
        with self._lock:
            self.stopped = True

    def simulate_user_decision(
        self,
        request_id: str,
        *,
        behavior: str,
        selected_option: str | None = None,
        instruction: str | None = None,
    ) -> None:
        with self._lock:
            handler = self._handler
            target = next((p for p in self.shown if p.request_id == request_id), None)
        assert handler is not None, "未注册决策回调"
        assert target is not None, f"未展示过弹窗: {request_id}"
        handler(
            DesktopPromptResponse(
                request_id=target.request_id,
                plan_hash=target.plan_hash,
                behavior=behavior,
                selected_option=selected_option,
                instruction=instruction,
            )
        )


def _make_config(tmp_path: Path, **approval_overrides):
    cfg_path = tmp_path / "config.toml"
    ensure_config(cfg_path)
    cfg = load_config(cfg_path)
    return replace(
        cfg,
        gateway=replace(cfg.gateway, ipc_mode="tcp_loopback", tcp_port=0),
        approval=replace(cfg.approval, **approval_overrides),
        mobile=replace(cfg.mobile, provider="mock"),
    )


def test_desktop_prompt_config_defaults_and_safe_dict(tmp_path: Path) -> None:
    """配置默认启用双端桌面弹窗、排除 Codex 原生来源，且 pytest 环境默认不拉起真 GUI。"""
    cfg = _make_config(tmp_path)
    assert cfg.approval.desktop_prompt_enabled is True
    assert "antigravity_hook" in cfg.approval.desktop_prompt_sources
    assert "codex_app_server" not in cfg.approval.desktop_prompt_sources
    safe = config_to_safe_dict(cfg)
    assert safe["approval"]["desktop_prompt_enabled"] is True
    assert "antigravity_hook" in safe["approval"]["desktop_prompt_sources"]
    assert is_desktop_gui_available() is False


def test_dual_display_desktop_wins_refreshes_feishu_card(tmp_path: Path) -> None:
    """电脑端与飞书同时显示：电脑先批准后，挂起请求立即放行且飞书卡片原地刷新为电脑端已批准。"""
    cfg = _make_config(tmp_path)
    channel = MockChannel(initially_connected=True)
    presenter = FakeDesktopPromptPresenter()

    with CoreGatewayDaemon(cfg, channel=channel, desktop_presenter=presenter) as daemon:
        assert daemon.get_status()["desktop_prompt_enabled"] is True
        box: dict = {}

        def _submit() -> None:
            box["decision"] = daemon.approval_engine.submit_approval_request(
                {
                    "request_id": "agh_race_desktop_1",
                    "session_id": "conv-other-ws",
                    "source": "antigravity_hook",
                    "tool_name": "edit_file",
                    "tool_input": {"Path": "/external/app/config.json"},
                    "risk_level": "L3",
                    "timeout_seconds": 30,
                    "voice_brief": "权限确认：修改工作区外文件 config.json",
                    "context": {
                        "interaction_kind": "tool_approval",
                        "cwd": "/workspaces/other_project",
                        "command_preview": "修改文件 /external/app/config.json (token=sk-1234567890abcdef123456)",
                    },
                },
                wait=True,
            )

        t = threading.Thread(target=_submit)
        t.start()
        deadline = time.monotonic() + 3.0
        while (not channel.sent_approval_cards or not presenter.shown) and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(channel.sent_approval_cards) == 1
        assert len(presenter.shown) == 1
        shown = presenter.shown[0]
        assert shown.request_id == "agh_race_desktop_1"
        assert shown.cwd == "/workspaces/other_project"
        assert "/external/app/config.json" in shown.detail_text
        assert "sk-1234567890abcdef123456" not in shown.detail_text
        assert shown.feishu_synced is True

        # 用户在电脑端弹窗点击“允许执行”
        presenter.simulate_user_decision("agh_race_desktop_1", behavior="allow")
        t.join(timeout=3.0)

        dec = box["decision"]
        assert dec["behavior"] == "allow"
        assert dec["reason_code"] == "human_approved"
        assert dec["decided_by"] == "human_cli"

        # 飞书卡片被立即刷新为电脑端已批准，且电脑弹窗收到 close
        assert len(channel.updated_cards) == 1
        refreshed = channel.updated_cards[0].payload
        assert "电脑端" in refreshed.card_payload.title
        assert "agh_race_desktop_1" in presenter.closed

    assert presenter.stopped is True


def test_dual_display_feishu_wins_closes_desktop_popup(tmp_path: Path) -> None:
    """电脑端与飞书同时显示：飞书先批准后，电脑端弹窗立即收到 close 关闭指令。"""
    cfg = _make_config(tmp_path)
    channel = MockChannel(initially_connected=True)
    presenter = FakeDesktopPromptPresenter()

    with CoreGatewayDaemon(cfg, channel=channel, desktop_presenter=presenter) as daemon:
        box: dict = {}

        def _submit() -> None:
            box["decision"] = daemon.approval_engine.submit_approval_request(
                {
                    "request_id": "agh_race_feishu_1",
                    "session_id": "conv-other-ws-2",
                    "source": "antigravity_hook",
                    "tool_name": "run_command",
                    "tool_input": {"CommandLine": "git push origin main"},
                    "risk_level": "L3",
                    "timeout_seconds": 30,
                },
                wait=True,
            )

        t = threading.Thread(target=_submit)
        t.start()
        deadline = time.monotonic() + 3.0
        while (not channel.sent_approval_cards or not presenter.shown) and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(presenter.shown) == 1
        channel.simulate_button_click("agh_race_feishu_1", action="allow")
        t.join(timeout=3.0)

        dec = box["decision"]
        assert dec["behavior"] == "allow"
        assert dec["decided_by"] == "human_mobile"
        assert "agh_race_feishu_1" in presenter.closed


def test_dual_display_ask_question_desktop_option_and_timeout_close(tmp_path: Path) -> None:
    """ask_question 在电脑端带选项显示，支持电脑回答并刷新飞书；超时时双端同步关闭。"""
    cfg = _make_config(tmp_path)
    channel = MockChannel(initially_connected=True)
    presenter = FakeDesktopPromptPresenter()

    with CoreGatewayDaemon(cfg, channel=channel, desktop_presenter=presenter) as daemon:
        box: dict = {}

        def _submit_q() -> None:
            box["decision"] = daemon.approval_engine.submit_approval_request(
                {
                    "request_id": "agq_race_1",
                    "session_id": "conv-q-1",
                    "source": "antigravity_hook",
                    "tool_name": "ask_question",
                    "tool_input": {"questions": [{"question": "部署到哪个环境？", "options": ["测试环境", "生产环境"]}]},
                    "risk_level": "L3",
                    "timeout_seconds": 30,
                    "voice_brief": "Agent 提问：部署到哪个环境？",
                    "context": {
                        "interaction_kind": "ask_question",
                        "command_preview": "问题：部署到哪个环境？\n选项：\n1. 测试环境\n2. 生产环境",
                        "options": ["测试环境", "生产环境"],
                        "cwd": "/workspaces/other_ws",
                    },
                },
                wait=True,
            )

        t = threading.Thread(target=_submit_q)
        t.start()
        deadline = time.monotonic() + 3.0
        while not presenter.shown and time.monotonic() < deadline:
            time.sleep(0.02)

        assert presenter.shown[0].interaction_kind == "ask_question"
        assert presenter.shown[0].options == ("测试环境", "生产环境")
        presenter.simulate_user_decision(
            "agq_race_1",
            behavior="allow",
            selected_option="测试环境",
            instruction="先跑冒烟测试",
        )
        t.join(timeout=3.0)

        dec = box["decision"]
        assert dec["behavior"] == "allow"
        assert dec["selected_option"] == "测试环境"
        assert dec["instruction"] == "先跑冒烟测试"
        assert dec["decided_by"] == "human_cli"
        assert len(channel.updated_cards) == 1
        assert "电脑端" in channel.updated_cards[0].payload.card_payload.title

        # 超时后电脑弹窗必须自动关闭
        res_timeout = daemon.approval_engine.submit_approval_request(
            {
                "request_id": "agh_timeout_close_1",
                "session_id": "conv-to-1",
                "source": "antigravity_hook",
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push origin main"},
                "risk_level": "L3",
                "timeout_seconds": 1,
            },
            wait=True,
        )
        assert res_timeout["fail_closed_triggered"] is True
        assert "agh_timeout_close_1" in presenter.closed


def test_desktop_prompt_skips_followup_codex_and_disabled(tmp_path: Path) -> None:
    """task_followup、Codex 桌面问题以及显式关闭开关时不弹出电脑窗口。"""
    cfg = _make_config(tmp_path)
    channel = MockChannel(initially_connected=True)
    presenter = FakeDesktopPromptPresenter()

    with CoreGatewayDaemon(cfg, channel=channel, desktop_presenter=presenter) as daemon:
        # 1. task_followup 不弹电脑窗
        res_f = daemon.approval_engine.submit_approval_request(
            {
                "request_id": "agf_no_popup_1",
                "session_id": "conv-f-1",
                "source": "antigravity_hook",
                "tool_name": "task_completion_followup",
                "tool_input": {},
                "risk_level": "L3",
                "timeout_seconds": 30,
                "context": {"interaction_kind": "task_followup"},
            },
            wait=False,
        )
        assert res_f["status"] == "pending"
        assert len(presenter.shown) == 0

        # 2. codex_app_server 不弹电脑窗（Codex 桌面端已有原生 UI）
        res_c = daemon.approval_engine.submit_approval_request(
            {
                "request_id": "apr_codex_async_abc_0",
                "session_id": "thread-1",
                "source": "codex_app_server",
                "tool_name": "ask_question",
                "tool_input": {},
                "risk_level": "L3",
                "timeout_seconds": 30,
                "context": {"interaction_kind": "ask_question"},
            },
            wait=False,
        )
        assert res_c["status"] == "pending"
        assert len(presenter.shown) == 0

    # 3. desktop_prompt_enabled = False 时不弹电脑窗
    cfg_off = _make_config(tmp_path / "off", desktop_prompt_enabled=False)
    channel2 = MockChannel(initially_connected=True)
    presenter2 = FakeDesktopPromptPresenter()
    with CoreGatewayDaemon(cfg_off, channel=channel2, desktop_presenter=presenter2) as daemon2:
        daemon2.approval_engine.submit_approval_request(
            {
                "request_id": "agh_off_1",
                "session_id": "conv-off",
                "source": "antigravity_hook",
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push"},
                "risk_level": "L3",
                "timeout_seconds": 30,
            },
            wait=False,
        )
        assert len(presenter2.shown) == 0


def test_delayed_forward_with_desktop_prompt_avoids_feishu_interrupt(tmp_path: Path) -> None:
    """延迟转发窗口内电脑先弹窗并批准，取消飞书延迟推卡，手机零打扰。"""
    cfg = _make_config(tmp_path, remote_forward_delay_seconds=3.0)
    channel = MockChannel(initially_connected=True)
    presenter = FakeDesktopPromptPresenter()

    with CoreGatewayDaemon(cfg, channel=channel, desktop_presenter=presenter) as daemon:
        box: dict = {}

        def _submit() -> None:
            box["decision"] = daemon.approval_engine.submit_approval_request(
                {
                    "request_id": "agh_delay_desktop_1",
                    "session_id": "conv-delay",
                    "source": "antigravity_hook",
                    "tool_name": "run_command",
                    "tool_input": {"CommandLine": "git push origin main"},
                    "risk_level": "L3",
                    "timeout_seconds": 15,
                },
                wait=True,
            )

        t = threading.Thread(target=_submit)
        t.start()
        deadline = time.monotonic() + 2.0
        while not presenter.shown and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(presenter.shown) == 1
        assert presenter.shown[0].feishu_synced is False
        assert len(channel.sent_approval_cards) == 0

        presenter.simulate_user_decision("agh_delay_desktop_1", behavior="allow")
        t.join(timeout=3.0)

        assert box["decision"]["behavior"] == "allow"
        assert box["decision"]["decided_by"] == "human_cli"
        assert len(channel.sent_approval_cards) == 0


def test_subprocess_presenter_jsonl_protocol_roundtrip(tmp_path: Path, monkeypatch) -> None:
    """验证 SubprocessDesktopPromptPresenter 与子进程间 show/decision/close/shutdown 协议稳定无泄漏。"""
    fake_mod_dir = tmp_path / "fake_worker_pkg"
    fake_mod_dir.mkdir(parents=True)
    (fake_mod_dir / "fake_desktop_worker.py").write_text(
        """
import json, sys

sys.stdout.buffer.write(b'{"op":"ready"}\\n')
sys.stdout.buffer.flush()
for raw in iter(sys.stdin.buffer.readline, b""):
    line = raw.decode("utf-8", errors="replace").strip()
    if not line:
        continue
    msg = json.loads(line)
    op = msg.get("op")
    if op == "show":
        p = msg["prompt"]
        out = {
            "op": "decision",
            "request_id": p["request_id"],
            "plan_hash": p["plan_hash"],
            "behavior": "allow",
            "selected_option": None,
            "instruction": "worker_ok",
        }
        sys.stdout.buffer.write((json.dumps(out) + "\\n").encode("utf-8"))
        sys.stdout.buffer.flush()
    elif op == "shutdown":
        break
""".strip()
        + "\n",
        encoding="utf-8",
    )
    existing_pp = str(fake_mod_dir)
    if prev := __import__("os").environ.get("PYTHONPATH"):
        existing_pp = f"{existing_pp}{__import__('os').pathsep}{prev}"
    monkeypatch.setenv("PYTHONPATH", existing_pp)

    received: list[DesktopPromptResponse] = []
    done = threading.Event()

    def _on_dec(resp: DesktopPromptResponse) -> None:
        received.append(resp)
        done.set()

    presenter = SubprocessDesktopPromptPresenter(
        python_executable=sys.executable,
        worker_module="fake_desktop_worker",
    )
    presenter.set_decision_handler(_on_dec)
    try:
        ok = presenter.show(
            DesktopPromptRequest(
                request_id="agh_proto_1",
                plan_hash="sha256:" + "a" * 64,
                interaction_kind="tool_approval",
                source_label="Antigravity",
                title="AI-connector · 权限确认",
                voice_brief="权限确认：执行测试命令",
                detail_text="git push origin main",
            )
        )
        assert ok is True
        assert done.wait(timeout=5.0)
        assert len(received) == 1
        assert received[0].request_id == "agh_proto_1"
        assert received[0].behavior == "allow"
        assert received[0].instruction == "worker_ok"
        presenter.close("agh_proto_1")
    finally:
        presenter.stop()
