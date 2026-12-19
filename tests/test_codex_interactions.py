"""覆盖 Codex 原生交互与桌面终态的本地回环路径。"""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from dataclasses import replace

import pytest

from ai_connector.channels.feishu import FeishuChannel, build_feishu_card_json
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.gateway import codex_adapter
from ai_connector.gateway.codex_app_server import CodexAppServer
from ai_connector.gateway.codex_results import turn_event_id
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.ipc_client import LocalIPCClient
from ai_connector.jcs import compute_approval_plan_hash
from test_agent_launch_and_delegation import TOKEN, _codex_task, _wait_until, codex_config


def _config(config, capability, timeout=10):
    agent, = config.agents
    return replace(config, agents=(replace(agent, capabilities=(*agent.capabilities, capability)),),
                   approval=replace(config.approval, default_timeout_seconds=timeout))


def _reply(db):
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT response FROM decisions").fetchall()
        return [json.loads(payload) for payload, in rows]


@pytest.mark.parametrize(("action", "expected", "reason"), [
    ("allow", "accept", "human_approved"), ("deny", "decline", "human_denied"),
    ("timeout", "cancel", "timeout_fail_closed"), ("disconnect", "cancel", "relay_disconnected_fail_closed"),
    ("wrong_hash", "cancel", "plan_hash_mismatch_fail_closed"),
])
def test_codex_command_bound_to_live_request(codex_config, action, expected, reason):
    config, db, work = codex_config
    config = _config(config, "codex_command_approval", timeout=2 if action == "timeout" else 10)
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex NATIVE_COMMAND", operator_id="ou_owner")
        assert _wait_until(lambda: len(channel.sent_approval_cards) == 1)
        card, = channel.sent_approval_cards
        payload = card.payload.card_payload
        approval_id = payload.approval_id
        stored = daemon.storage.get_approval(approval_id).request
        intent = stored.tool_input
        assert stored.risk_level == "L3" and intent["threadId"] == stored.session_id
        assert intent["rpc_id"] == "native-request" and intent["itemId"] == "native-item"
        assert stored.plan_hash == compute_approval_plan_hash(tool_name="run_command", tool_input=intent,
                                                             session_id=stored.session_id, cwd=str(work))
        assert channel.simulate_button_click(approval_id, action="allow", operator_id="other").toast_type == "error"
        assert not (work / "marker.txt").exists()
        if action == "disconnect":
            channel.simulate_disconnect()
        elif action != "timeout":
            callback = channel.simulate_button_click(approval_id, action=action if action != "wrong_hash" else "allow",
                                                     operator_id="ou_owner",
                                                     plan_hash="sha256:" + "0" * 64 if action == "wrong_hash" else None)
            assert callback.reason_code == reason
        assert _wait_until(lambda: _reply(db))
        assert _reply(db) == [{"id": "native-request", "result": {"decision": expected}}]
        assert (work / "marker.txt").exists() == (action == "allow")
        late = channel.simulate_button_click(approval_id, action="allow", operator_id="ou_owner")
        assert late.toast_type == "warning" and late.reason_code == reason
        assert len(channel.sent_approval_cards) == 1 and len(_reply(db)) == 1


@pytest.mark.parametrize("answer", ["Blue", "一段自定义文本"])
def test_codex_original_question_receives_option_or_custom_text(codex_config, answer):
    config, db, _ = codex_config
    channel = MockChannel()
    with CoreGatewayDaemon(_config(config, "codex_plan"), channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex NATIVE_QUESTION", operator_id="ou_owner")
        assert _wait_until(lambda: len(channel.sent_approval_cards) == 1)
        card, = channel.sent_approval_cards
        assert "Choose a color" in card.payload.card_payload.command_or_summary
        if answer == "Blue":
            channel.simulate_button_click(card.payload.card_payload.approval_id, action="allow",
                                          operator_id="ou_owner", selected_option=answer)
        else:
            channel.simulate_reply_text(card.message_id, answer, operator_id="ou_owner")
        assert _wait_until(lambda: _reply(db))
        assert _reply(db) == [{"id": "native-request", "result": {"answers": {"color": {"answers": [answer]}}}}]
        _codex_task(daemon, "NATIVE_QUESTION", "completed")


def test_codex_app_server_disconnect_expires_original_approval(codex_config):
    config, db, work = codex_config
    channel = MockChannel()
    with CoreGatewayDaemon(_config(config, "codex_command_approval"), channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex NATIVE_DROP", operator_id="ou_owner")
        assert _wait_until(lambda: len(channel.sent_approval_cards) == 1)
        card, = channel.sent_approval_cards
        approval_id = card.payload.card_payload.approval_id
        assert _wait_until(lambda: daemon.storage.get_approval(approval_id).decision)
        callback = channel.simulate_button_click(approval_id, action="allow", operator_id="ou_owner")
        assert callback.toast_type == "warning" and callback.reason_code == "relay_disconnected_fail_closed"
        assert not _reply(db) and not (work / "marker.txt").exists()


def test_codex_stop_verified_and_deduplicated_with_guarded_attachments(codex_config, make_validator, tmp_path):
    config, db, work = codex_config
    channel = MockChannel()
    for file in (work / "chart.png", work / "report.pdf", work / ".env", tmp_path / "outside.pdf"):
        file.write_bytes(b"attachment fixture")
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex SEED", operator_id="ou_owner")
        task = _codex_task(daemon, "SEED", "completed")
        tracked = daemon.storage.get_codex_delivery(task.task_id)
        turn, cancelled, outside_turn, child_thread, child_turn = (str(uuid.uuid4()) for _ in range(5))
        prompt = "[图](chart.png) [文档](report.pdf) [.env](.env)\n\n📋 **任务摘要**\n图表和文档已生成。"
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO threads VALUES (?, ?, 2)", (child_thread, str(work)))
            conn.executemany("INSERT INTO turns VALUES (?, ?, NULL, ?, ?)", [
                (turn, task.session_id, prompt, "completed"),
                (cancelled, task.session_id, "已取消", "interrupted"),
                (outside_turn, task.session_id, "[越界](../outside.pdf)", "completed"),
                (child_turn, child_thread, prompt, "completed"),
            ])
        client = LocalIPCClient(auth_token=TOKEN, port=daemon.ipc_port)

        def hint(thread_id, turn_id):
            body = {"thread_id": thread_id, "turn_id": turn_id, "workspace_path": str(work)}
            make_validator("codex_turn_hint.schema.json").validate(body)
            assert client._request("POST", "/v1/codex/turns/hint", body=body) == {"accepted": True}

        hint(task.session_id, tracked.turn_id)
        hint(task.session_id, turn)
        hint(task.session_id, turn)
        hint(task.session_id, outside_turn)
        hint(child_thread, child_turn)
        hint(task.session_id, cancelled)
        assert _wait_until(lambda: any(row.event_type == "task_cancelled" for row in daemon.storage.list_events()))
        assert len([row for row in daemon.storage.list_events() if row.event_type == "task_completed"]) == 3
        assert any(row.summary == "图表和文档已生成。" for row in daemon.storage.list_events())
        assert {row["path"] for row in channel.uploaded_images} == {str(work / "chart.png")}
        assert {row["path"] for row in channel.sent_files} == {str(work / "report.pdf")}
        assert not daemon.storage.list_events(session_id=child_thread)


def test_codex_hook_forwards_only_identity(codex_config, tmp_path):
    config, db, work = codex_config
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        channel = daemon.channel
        channel.simulate_incoming_message("/to codex SEED", operator_id="ou_owner")
        task = _codex_task(daemon, "SEED", "completed")
        turn = str(uuid.uuid4())
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO turns VALUES (?, ?, NULL, 'authoritative', 'completed')", (turn, task.session_id))
        path = tmp_path / "hook.toml"
        path.write_text(f'[gateway]\nipc_mode = "tcp"\ntcp_port = {daemon.ipc_port}\n', encoding="utf-8")
        frame = {"hook_event_name": "Stop", "session_id": task.session_id, "turn_id": turn, "cwd": str(work),
                 "last_assistant_message": "untrusted hook summary"}
        process = subprocess.run([sys.executable, "-m", "ai_connector.hooks.codex_hook", "--config", str(path)],
                                 input=json.dumps(frame).encode(), capture_output=True, check=True,
                                 env={**os.environ, "AI_CONNECTOR_IPC_TOKEN": TOKEN})
        assert json.loads(process.stdout) == {}
        assert _wait_until(lambda: any(row.summary == "完成 authoritative" for row in daemon.storage.list_events()))


def _desktop_turn(config, db, work, status="completed"):
    """准备仅由桌面创建的对话，网关尚无登记任务或投递记录。"""
    launch = config.agents[0].remote_launch
    with CodexAppServer([launch.binary, *launch.args], work, threading.Event()) as client:
        thread = client.call("thread/start", {"cwd": str(work)})["thread"]["id"]
    turn = str(uuid.uuid4())
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE threads SET desktop = 1 WHERE id = ?", (thread,))
        conn.execute("INSERT INTO turns VALUES (?, ?, NULL, '原始任务', ?)", (turn, thread, status))
    return {"thread_id": thread, "turn_id": turn, "workspace_path": str(work)}


def _hint(daemon, body):
    """走原有回环接口，等桌面终态核验并收到发卡回执。"""
    client = LocalIPCClient(auth_token=TOKEN, port=daemon.ipc_port)
    assert client._request("POST", "/v1/codex/turns/hint", body=body) == {"accepted": True}
    assert _wait_until(lambda: daemon.channel.sent_event_cards)
    return daemon.channel.sent_event_cards[0]


def test_desktop_result_reply_after_restart_and_repeated_feishu_callback(codex_config, monkeypatch):
    """桌面发起、网关重启、飞书重复投递，同一会话只收到一次续聊。"""
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

    config, db, work = codex_config
    body = _desktop_turn(config, db, work)
    thread = body["thread_id"]
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        card = _hint(daemon, body)
        assert _wait_until(lambda: daemon.storage.get_card_session(card.message_id))
        session = daemon.storage.get_card_session(card.message_id)
        assert (session.harness, session.card_kind, session.operator_id) == ("codex", "task_result", "ou_owner")
        assert session.task_id == turn_event_id(thread, body["turn_id"])
        assert session.conversation_id == thread and session.workspace_path == str(work)
        assert not daemon.storage.list_agent_tasks()
        assert card.payload.card_payload.interaction_kind == "task_result"
        elements = build_feishu_card_json(card.payload, interactive=False)["body"]["elements"]
        assert any("直接回复本卡片" in item.get("content", "") for item in elements)

    opened = []

    def consume(url):
        """模拟桌面只消费原线程队列中的用户消息。"""
        opened.append(url)
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO turns SELECT id, thread, client, prompt, 'completed' FROM queued WHERE thread=?",
                         (thread,))
            conn.execute("DELETE FROM queued WHERE thread=?", (thread,))

    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", consume)
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        event = P2ImMessageReceiveV1({"event": {
            "sender": {"sender_id": {"open_id": "ou_owner"}},
            "message": {"parent_id": card.message_id, "message_id": "om_reply_1", "message_type": "text",
                        "content": json.dumps({"text": "继续检查结果"}, ensure_ascii=False)},
        }})
        for _ in range(2):
            FeishuChannel.handle_message_receive(channel, event)
        follow = _codex_task(daemon, "继续检查结果", "completed")
        assert follow.session_id == thread and len(daemon.storage.list_agent_tasks()) == 1
        assert _wait_until(lambda: daemon.storage.get_card_session(follow.card_message_id))
        assert daemon.storage.get_card_session(follow.card_message_id).conversation_id == thread
        channel.simulate_reply_text(card.message_id, "另一条指令", operator_id="ou_owner",
                                    reply_message_id="om_reply_2")
        assert _codex_task(daemon, "另一条指令", "completed").session_id == thread
    assert opened == [f"codex://threads/{thread}"] * 2
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT thread, prompt FROM turns ORDER BY rowid").fetchall() == [
            (thread, "原始任务"), (thread, "继续检查结果"), (thread, "另一条指令"),
        ]


@pytest.mark.parametrize("status", ["interrupted", "failed"])
def test_desktop_result_guards_owner_and_event_binding(codex_config, status):
    """异常与中断卡可续聊，但缺少回复 ID、操作者不符或映射错位都不能启动任务。"""
    config, db, work = codex_config
    body = _desktop_turn(config, db, work, status)
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        card = _hint(daemon, body)
        assert _wait_until(lambda: daemon.storage.get_card_session(card.message_id))
        assert card.payload.card_payload.reply_hint and "异常" in card.payload.card_payload.title
        session = daemon.storage.get_card_session(card.message_id)
        channel.simulate_reply_text(card.message_id, "越权", operator_id="ou_other")
        daemon._route_reply_text(card.message_id, "缺少消息 ID", "ou_owner")
        daemon.storage.upsert_card_session({**vars(session), "conversation_id": str(uuid.uuid4())})
        channel.simulate_reply_text(card.message_id, "错位", operator_id="ou_owner")
        daemon.storage.upsert_card_session({**vars(session), "task_id": "evt_codex_turn_unknown"})
        channel.simulate_reply_text(card.message_id, "伪造", operator_id="ou_owner")
        assert not daemon.storage.list_agent_tasks()


def test_desktop_result_without_unique_owner_is_notification_only(codex_config):
    """多人白名单下无法确定桌面操作者时不创建可写会话。"""
    config, db, work = codex_config
    body = _desktop_turn(config, db, work)
    config = replace(config, remote_launch=replace(config.remote_launch,
                                                   allowed_operator_ids=("ou_owner", "ou_other")))
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        card = _hint(daemon, body)
        assert not card.payload.card_payload.reply_hint
        assert not daemon.storage.get_card_session(card.message_id)
        assert not daemon.channel.simulate_reply_text(card.message_id, "不应执行", operator_id="ou_owner")
        assert not daemon.storage.list_agent_tasks()


def test_desktop_result_rechecks_thread_before_delivery(codex_config):
    """发卡后原线程变为不可续聊的子代理，拒绝写入并保留原始消息。"""
    config, db, work = codex_config
    body = _desktop_turn(config, db, work)
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        card = _hint(daemon, body)
        assert _wait_until(lambda: daemon.storage.get_card_session(card.message_id))
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE threads SET desktop=2 WHERE id=?", (body["thread_id"],))
        daemon.channel.simulate_reply_text(card.message_id, "核实原会话", operator_id="ou_owner")
        task = _codex_task(daemon, "核实原会话", "failed")
        assert task.error["code"] == "codex_thread_unavailable"
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM queued").fetchone() == (0,)
            assert conn.execute("SELECT prompt FROM turns").fetchall() == [("原始任务",)]
