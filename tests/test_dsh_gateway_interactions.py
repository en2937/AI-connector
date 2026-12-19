"""DeepSeek Harness 完成卡片、持久化续聊与附件路由的网关侧测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import (
    AgentConfig,
    DelegationConfig,
    ensure_config,
)
from ai_connector.gateway.daemon import CoreGatewayDaemon

TOKEN = "dsh-gateway-test-token"
AGENT_ID = "deepseek-harness"


def _make_daemon(tmp_path: Path, tmp_config_path: Path, workspace: Path):
    cfg, _ = ensure_config(tmp_config_path)
    agent = AgentConfig(
        agent_id=AGENT_ID,
        display_name="DeepSeek Harness",
        enabled=True,
        capabilities=("code.edit",),
        workspace_roots=(workspace,),
        allowed_delegators=(),
    )
    delegation = DelegationConfig(
        enabled=True,
        default_agent=AGENT_ID,
        max_depth=1,
        allowed_pairs=(),
        task_timeout_seconds=60,
        max_concurrent_tasks=2,
    )
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "gateway_state.db",
            auth_token_path=tmp_path / "gateway.token",
            sweep_interval_seconds=0.05,
        ),
        agents=(agent,),
        delegation=delegation,
        remote_launch=replace(
            cfg.remote_launch,
            enabled=True,
            allowed_operator_ids=("ou_op",),
            workspace_base_dir=tmp_path,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    return channel, daemon


def test_dsh_completion_event_marks_task_result_and_reply_creates_followup_task(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """DSH 完成事件必须是 task_result 卡片、带回复提示并写入 dsh 卡片会话。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    with daemon:
        _, card_message_id = daemon.approval_engine.submit_event_with_receipt(
            {
                "event_id": "dsh_evt_completion_001",
                "session_id": "dsh-session-abc123",
                "source": "deepseek_harness_hook",
                "event_type": "task_completed",
                "state": "Done",
                "severity": "info",
                "voice_brief": "任务已完成。",
                "summary": "DSH 已完成实验脚本整理。",
                "metadata": {
                    "cwd": str(ws),
                    "agent_id": "deepseek-harness",
                    "allowed_roots": [str(ws)],
                },
            }
        )
        assert card_message_id
        card_record = next(
            rec
            for rec in channel.sent_event_cards
            if rec.message_id == card_message_id
        )
        card = card_record.payload.card_payload
        assert card.interaction_kind == "task_result"
        assert card.reply_hint and "直接回复本卡片消息" in card.reply_hint
        assert card.source == "deepseek_harness_hook"

        session = daemon.storage.get_card_session(card_message_id)
        assert session is not None
        assert session.card_kind == "task_result"
        assert session.harness == "dsh"
        assert session.agent_id == "dsh"
        assert session.conversation_id == "dsh-session-abc123"
        assert session.workspace_path == str(ws)

        # 直接回复完成卡片：应创建根任务投递到 DSH Agent 并续跑同一 DSH 会话。
        handled = daemon.remote_task_manager.handle_reply_text(
            card_message_id, "请继续运行下一组实验", "ou_op"
        )
        assert handled is True
        tasks = daemon.storage.list_agent_tasks(to_agent=AGENT_ID, limit=10)
        assert len(tasks) == 1
        task = tasks[0]
        assert task.status == "queued"
        assert task.session_id == "dsh-session-abc123"
        assert task.metadata.get("dsh", {}).get("session_id") == "dsh-session-abc123"
        assert task.metadata.get("card_message_id") == card_message_id
        assert task.operator_id == "ou_op"
        assert task.workspace_path == str(ws)
        assert any("续聊任务" in text for text in channel.sent_text_messages)


def test_antigravity_completion_event_remains_task_result_and_reply_hint(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """泛化后 Antigravity 完成事件仍保持 task_result 交互与 harness=antigravity 映射。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    with daemon:
        _, card_message_id = daemon.approval_engine.submit_event_with_receipt(
            {
                "event_id": "ag_evt_completion_001",
                "session_id": "ag-conv-xyz789",
                "source": "antigravity_hook",
                "event_type": "task_completed",
                "state": "Done",
                "severity": "info",
                "voice_brief": "任务已完成。",
                "summary": "Antigravity 已完成实验脚本整理。",
                "metadata": {
                    "cwd": str(ws),
                    "workspace_paths": [str(ws)],
                },
            }
        )
        assert card_message_id
        card_record = next(
            rec
            for rec in channel.sent_event_cards
            if rec.message_id == card_message_id
        )
        card = card_record.payload.card_payload
        assert card.interaction_kind == "task_result"
        assert card.reply_hint
        session = daemon.storage.get_card_session(card_message_id)
        assert session is not None
        assert session.harness == "antigravity"
        assert session.conversation_id == "ag-conv-xyz789"


def test_dsh_card_reply_requires_declared_agent_and_delegation(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """未声明 DSH Agent 或未开启委派时，卡片回复不得崩溃且需明确告警。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_port=0,
            db_path=tmp_path / "no_agent_state.db",
            auth_token_path=tmp_path / "no_agent.token",
            sweep_interval_seconds=0.05,
        ),
        remote_launch=replace(
            cfg.remote_launch,
            enabled=True,
            allowed_operator_ids=("ou_op",),
            workspace_base_dir=tmp_path,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    with daemon:
        _, card_message_id = daemon.approval_engine.submit_event_with_receipt(
            {
                "event_id": "dsh_evt_no_agent_001",
                "session_id": "dsh-session-no-agent",
                "source": "deepseek_harness_hook",
                "event_type": "task_completed",
                "state": "Done",
                "severity": "info",
                "voice_brief": "任务已完成。",
                "summary": "DSH 完成事件。",
                "metadata": {"cwd": str(ws)},
            }
        )
        assert card_message_id
        handled = daemon.remote_task_manager.handle_reply_text(
            card_message_id, "继续", "ou_op"
        )
        assert handled is True
        assert daemon.storage.list_agent_tasks(limit=10) == []
        assert any("未找到可用的 DSH Agent" in text for text in channel.sent_text_messages)
