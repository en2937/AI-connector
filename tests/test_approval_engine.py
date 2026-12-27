"""异步审批挂起状态机与 Fail-Closed 全场景单元测试。"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from ai_connector.channels.base import ChannelHandlers
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import ApprovalConfig, SemanticConfig
from ai_connector.gateway.approval_engine import ApprovalEngine
from ai_connector.gateway.info_generator import DualLayerInfoGenerator
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.storage import SQLiteStorage


def _build_engine(
    db_path: Path,
    *,
    initially_connected: bool = True,
    remote_forward_delay_seconds: float = 0.0,
) -> tuple[SQLiteStorage, MockChannel, ApprovalEngine]:
    storage = SQLiteStorage(db_path)
    storage.initialize()
    channel = MockChannel(initially_connected=initially_connected)
    ap_cfg = ApprovalConfig(remote_forward_delay_seconds=remote_forward_delay_seconds)
    engine = ApprovalEngine(
        storage=storage,
        risk_engine=RiskEngine(ap_cfg),
        info_generator=DualLayerInfoGenerator(SemanticConfig()),
        approval_config=ap_cfg,
        channel=channel,
    )
    channel.start(
        ChannelHandlers(
            on_card_action=engine.handle_channel_card_action,
            on_reply_text=engine.handle_channel_reply_text,
            on_disconnect=engine.on_channel_disconnected,
        )
    )
    return storage, channel, engine


def test_l1_and_l2_auto_allow_without_channel_push(tmp_db_path: Path) -> None:
    """L1/L2 不推送审批卡片直接放行，L2 同步落盘状态流水。"""
    storage, channel, engine = _build_engine(tmp_db_path)
    try:
        d1 = engine.submit_approval_request(
            {
                "request_id": "req-l1",
                "session_id": "sess-1",
                "source": "claude_code_hook",
                "tool_name": "Read",
                "tool_input": {"file_path": "README.md"},
            }
        )
        assert d1["behavior"] == "allow"
        assert d1["reason_code"] == "auto_l1"
        assert d1["fail_closed_triggered"] is False

        d2 = engine.submit_approval_request(
            {
                "request_id": "req-l2",
                "session_id": "sess-1",
                "source": "claude_code_hook",
                "tool_name": "Write",
                "tool_input": {"file_path": "docs/draft.md", "content": "hi"},
            }
        )
        assert d2["behavior"] == "allow"
        assert d2["reason_code"] == "auto_l2"
        assert channel.sent_approval_cards == []
        events = storage.list_events(session_id="sess-1")
        assert len(events) == 1
        assert events[0].state == "Running"
    finally:
        storage.close()


def test_l3_async_wait_and_approve_via_mock_channel(tmp_db_path: Path) -> None:
    """L3 挂起等待，在另一线程通过 Mock 卡片按钮批准后立即唤醒并返回 allow。"""
    storage, channel, engine = _build_engine(tmp_db_path)
    result_box: dict = {}

    def _worker() -> None:
        result_box["decision"] = engine.submit_approval_request(
            {
                "request_id": "req-l3-ok",
                "session_id": "sess-l3",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf checkpoints/tmp"},
                "timeout_seconds": 10,
            },
            wait=True,
        )

    try:
        t = threading.Thread(target=_worker)
        t.start()

        deadline = time.monotonic() + 3.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(channel.sent_approval_cards) == 1

        ack = channel.simulate_button_click("req-l3-ok", action="allow")
        assert ack.toast_type == "success"
        assert ack.decision_behavior == "allow"
        assert ack.refreshed_payload is not None
        assert ack.refreshed_payload.card_payload.header_template == "green"

        t.join(timeout=3.0)
        assert not t.is_alive()
        assert result_box["decision"]["behavior"] == "allow"
        assert result_box["decision"]["reason_code"] == "human_approved"
    finally:
        storage.close()


def test_l3_reply_text_denies_with_instruction_and_refreshes_card(tmp_db_path: Path) -> None:
    """直接回复审批卡片文本应触发 deny、透传修正指令并原地刷新原卡片。"""
    storage, channel, engine = _build_engine(tmp_db_path)
    result_box: dict = {}

    def _worker() -> None:
        result_box["decision"] = engine.submit_approval_request(
            {
                "request_id": "req-l3-reply",
                "session_id": "sess-reply",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"},
                "timeout_seconds": 10,
            },
            wait=True,
        )

    try:
        t = threading.Thread(target=_worker)
        t.start()

        deadline = time.monotonic() + 3.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        msg_id = channel.sent_approval_cards[0].message_id

        engine.handle_channel_reply_text(msg_id, "先跑完测试再推到 dev 分支", "ou_alice")
        t.join(timeout=3.0)
        assert not t.is_alive()

        dec = result_box["decision"]
        assert dec["behavior"] == "deny"
        assert dec["reason_code"] == "human_denied"
        assert dec["instruction"] == "先跑完测试再推到 dev 分支"
        assert len(channel.updated_cards) == 1
        assert channel.updated_cards[0].payload.card_payload.header_template == "red"
    finally:
        storage.close()


def test_fail_closed_on_timeout(tmp_db_path: Path) -> None:
    """超过 timeout_seconds 未审批必须自动执行 Fail-Closed 返回 deny。"""
    storage, channel, engine = _build_engine(tmp_db_path)
    try:
        dec = engine.submit_approval_request(
            {
                "request_id": "req-timeout",
                "session_id": "sess-timeout",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf /tmp/old_ckpts"},
                "timeout_seconds": 1,
            },
            wait=True,
        )
        assert dec["behavior"] == "deny"
        assert dec["reason_code"] == "timeout_fail_closed"
        assert dec["fail_closed_triggered"] is True
        assert len(channel.updated_cards) == 1
        assert channel.updated_cards[0].payload.card_payload.header_template == "red"

        # 超时后迟到的批准点击不可逆转结果
        ack = channel.simulate_button_click("req-timeout", action="allow")
        assert ack.toast_type == "warning"
        assert ack.decision_behavior == "deny"
    finally:
        storage.close()


def test_fail_closed_on_plan_hash_tampering(tmp_db_path: Path) -> None:
    """入口或按钮回调携带被篡改的 PlanHash 时必须强制 Fail-Closed 拒绝。"""
    storage, channel, engine = _build_engine(tmp_db_path)
    try:
        # 场景 A：请求入口传入被篡改的 plan_hash
        bad_entry = engine.submit_approval_request(
            {
                "request_id": "req-bad-entry",
                "session_id": "sess-sec",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf a"},
                "plan_hash": "sha256:" + ("0" * 64),
            },
            wait=True,
        )
        assert bad_entry["behavior"] == "deny"
        assert bad_entry["reason_code"] == "plan_hash_mismatch_fail_closed"
        assert bad_entry["fail_closed_triggered"] is True
        assert channel.sent_approval_cards == []

        # 场景 B：挂起期间按钮回调携带篡改的 plan_hash
        valid_hash = compute_approval_plan_hash(
            session_id="sess-sec",
            tool_name="Bash",
            tool_input={"command": "git push origin main"},
        )
        result_box: dict = {}

        def _worker() -> None:
            result_box["decision"] = engine.submit_approval_request(
                {
                    "request_id": "req-tamper-cb",
                    "session_id": "sess-sec",
                    "source": "claude_code_hook",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git push origin main"},
                    "plan_hash": valid_hash,
                    "timeout_seconds": 10,
                },
                wait=True,
            )

        t = threading.Thread(target=_worker)
        t.start()
        deadline = time.monotonic() + 3.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)

        ack = channel.simulate_button_click(
            "req-tamper-cb",
            action="allow",
            plan_hash="sha256:" + ("e" * 64),
        )
        assert ack.toast_type == "error"
        assert ack.decision_behavior == "deny"
        assert ack.reason_code == "plan_hash_mismatch_fail_closed"

        t.join(timeout=3.0)
        assert result_box["decision"]["behavior"] == "deny"
        assert result_box["decision"]["reason_code"] == "plan_hash_mismatch_fail_closed"
    finally:
        storage.close()


def test_fail_closed_on_channel_disconnect(tmp_db_path: Path) -> None:
    """通道未连接时发起直接拒绝；挂起中途断连立即唤醒并返回 deny。"""
    storage, channel, engine = _build_engine(tmp_db_path, initially_connected=False)
    try:
        dec_offline = engine.submit_approval_request(
            {
                "request_id": "req-offline",
                "session_id": "sess-net",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf cache"},
            },
            wait=True,
        )
        assert dec_offline["behavior"] == "deny"
        assert dec_offline["reason_code"] == "relay_disconnected_fail_closed"
        assert dec_offline["fail_closed_triggered"] is True

        # 重连后挂起，中途突然断连
        channel.simulate_reconnect()
        result_box: dict = {}

        def _worker() -> None:
            result_box["decision"] = engine.submit_approval_request(
                {
                    "request_id": "req-mid-drop",
                    "session_id": "sess-net",
                    "source": "claude_code_hook",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git push origin main"},
                    "timeout_seconds": 30,
                },
                wait=True,
            )

        t = threading.Thread(target=_worker)
        t.start()
        deadline = time.monotonic() + 3.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)

        channel.simulate_disconnect("ws_eof")
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert result_box["decision"]["behavior"] == "deny"
        assert result_box["decision"]["reason_code"] == "relay_disconnected_fail_closed"
        assert result_box["decision"]["fail_closed_triggered"] is True
    finally:
        storage.close()


def test_remote_forward_delay_skips_feishu_when_handled_locally(tmp_db_path: Path) -> None:
    """开启防打扰延迟转发后，倒计时内在本机取消的请求不会推卡。"""
    storage, channel, engine = _build_engine(
        tmp_db_path,
        remote_forward_delay_seconds=0.35,
    )
    result_box: dict = {}

    def _worker() -> None:
        result_box["decision"] = engine.submit_approval_request(
            {
                "request_id": "req-delay-local",
                "session_id": "sess-delay",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf tmp_cache"},
                "timeout_seconds": 10,
            },
            wait=True,
        )

    try:
        t = threading.Thread(target=_worker)
        t.start()

        # 等待请求落盘为 pending 后立刻从本机取消
        deadline = time.monotonic() + 2.0
        while storage.get_approval("req-delay-local") is None and time.monotonic() < deadline:
            time.sleep(0.01)

        assert channel.sent_approval_cards == []
        engine.cancel_pending_approval("req-delay-local", reason="人在电脑前已取消")
        t.join(timeout=2.0)
        assert not t.is_alive()
        assert result_box["decision"]["behavior"] == "deny"
        assert result_box["decision"]["decided_by"] == "human_cli"

        # 超过原延迟时间后，确认自始至终未向通道发卡。
        time.sleep(0.45)
        assert channel.sent_approval_cards == []
    finally:
        storage.close()


def test_remote_forward_delay_forwards_after_countdown_and_keeps_fail_closed_timeout(
    tmp_db_path: Path,
) -> None:
    """倒计时无人处理时自动转发卡片，超时窗口先结束时仍执行 Fail-Closed。"""
    storage, channel, engine = _build_engine(
        tmp_db_path,
        remote_forward_delay_seconds=0.15,
    )
    result_box: dict = {}

    def _worker() -> None:
        result_box["decision"] = engine.submit_approval_request(
            {
                "request_id": "req-delay-forward",
                "session_id": "sess-delay",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"},
                "timeout_seconds": 10,
            },
            wait=True,
        )

    try:
        # 1. 倒计时结束后应自动推卡，随后手机点击批准唤醒
        t = threading.Thread(target=_worker)
        t.start()
        deadline = time.monotonic() + 2.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(channel.sent_approval_cards) == 1

        ack = channel.simulate_button_click("req-delay-forward", action="allow")
        assert ack.toast_type == "success"
        t.join(timeout=2.0)
        assert result_box["decision"]["behavior"] == "allow"

        # 2. 若超时窗口（1s）先于或配合延迟触发，仍准时触发 timeout_fail_closed 且不发迟到卡片
        storage2, channel2, engine2 = _build_engine(
            tmp_db_path.parent / "delay_timeout.db",
            remote_forward_delay_seconds=2.5,
        )
        try:
            t_start = time.monotonic()
            dec_timeout = engine2.submit_approval_request(
                {
                    "request_id": "req-delay-timeout",
                    "session_id": "sess-delay",
                    "source": "claude_code_hook",
                    "tool_name": "Bash",
                    "tool_input": {"command": "rm -rf /tmp/x"},
                    "timeout_seconds": 1,
                },
                wait=True,
            )
            elapsed = time.monotonic() - t_start
            assert elapsed < 2.2
            assert dec_timeout["behavior"] == "deny"
            assert dec_timeout["reason_code"] == "timeout_fail_closed"
            assert dec_timeout["fail_closed_triggered"] is True
            assert channel2.sent_approval_cards == []
        finally:
            storage2.close()
    finally:
        storage.close()

def test_dsh_tool_approval_rejects_pure_denial_labels_before_persistence(tmp_db_path):
    import pytest
    storage, channel, engine = _build_engine(tmp_db_path)
    try:
        labels = ["拒绝", "拒绝执行", "拒絕執行", "取消执行", "取消", "DENY!", "reject", "不同意", "不允许", "放弃", "暂不执行",
                  "拒绝（测试拒绝路径）", "　不同意！", "拒 绝。"]
        for i, option in enumerate(labels):
            key = f"dsh-denial-{i}"
            with pytest.raises(ValueError, match="options 是批准后执行的预案"):
                engine.submit_approval_request({
                    "request_id": key, "source": "mcp_server", "tool_name": "Bash",
                    "tool_input": {"command": "git push"}, "risk_level": "L3",
                    "context": {"agent_id": "dsh", "options": [option]},
                }, wait=False)
            assert storage.get_approval(key) is None
        assert channel.sent_approval_cards == []
        assert not engine._is_rejection_option("拒绝写入并改为只读检查")
        assert not engine._is_rejection_option("拒绝（写入）并改为只读检查")
    finally:
        storage.close()
