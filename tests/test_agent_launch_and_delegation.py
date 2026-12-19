"""人工 /task 与 /to 入口、Antigravity→DSH 委派、父子结果回传与重启恢复测试。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import (
    AgentConfig,
    ConfigValidationError,
    DelegationConfig,
    DelegationPair,
    MobileConfig,
    ensure_config,
    load_config,
    render_example_config,
)
from ai_connector.delegation_contract import (
    build_antigravity_delegation_rule,
    extract_task_context_task_id,
)
from ai_connector.gateway import codex_adapter, task_launcher
from ai_connector.gateway.agent_worker import MockAgentWorker
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.task_launcher import (
    AgentLauncher,
    LaunchRequest,
    LaunchResult,
    RunningProcessHandle,
)
from ai_connector.ipc_client import LocalIPCClient
from ai_connector.mcp.server import MCPStdioServer
from ai_connector.setup_doctor import build_mcp_server_snippet

TOKEN = "launch-delegation-test-token"


@pytest.fixture
def codex_config(tmp_path: Path, monkeypatch):
    """启动独立 App Server 替身和网关数据库，不依赖 Codex 登录。"""
    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", None)
    work = tmp_path / "workspace"
    work.mkdir()
    db = tmp_path / "codex-server.db"
    agent = _agent("codex", work, launcher="codex_app_server")
    agent = replace(agent, remote_launch=replace(
        agent.remote_launch, enabled=True, binary=sys.executable, max_concurrent_tasks=2,
        args=(str(Path(__file__).parent / "helpers" / "codex_app_server_double.py"), str(db)),
    ))
    config = _make_cfg(tmp_path, agents=(agent,), delegation=_delegation(default_agent="codex"),
                       base_dir=work, projects_dir=tmp_path / "projects")
    return config, db, work


def _codex_task(daemon, prompt: str, status: str):
    def find():
        return next((task for task in daemon.storage.list_agent_tasks(to_agent="codex")
                     if task.instruction == prompt and task.status == status
                     and (status in {"running", "queued"} or task.card_message_id)), None)

    assert _wait_until(find), [(t.instruction, t.status, t.error) for t in daemon.storage.list_agent_tasks()]
    return find()


def _codex_reply(channel, parent_id, prompt, message_id):
    return channel.simulate_reply_text(parent_id, prompt, operator_id="ou_owner", reply_message_id=message_id)


def _assert_codex_running_card_finished(channel, message_id, label):
    def card_finished():
        return next((card for mid, card in channel.updated_raw_cards
                     if mid == message_id and card["header"]["title"]["content"].endswith(label)), None)

    assert _wait_until(card_finished)
    assert _find_element(card_finished(), "btn_cancel_task") is None


def test_codex_mock_channel_launch_and_old_card_recovery(codex_config):
    """通过 /task、重复回调、续聊和进程重启仍保持同一原生线程。"""
    config, codex_db, work = codex_config
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/task", operator_id="ou_owner")
        panel, card = channel.sent_raw_cards[0]
        assert _find_element(card, "select_agent")["initial_option"] == "codex"
        form = {"agent_select": "codex", "prompt": "FIRST"}
        ack = channel.simulate_launcher_action(
            "submit_task", message_id=panel, operator_id="ou_owner", form_value=form,
        )
        assert ack.toast_type == "success"
        assert ack.refreshed_raw_card is not None
        assert _find_element(ack.refreshed_raw_card, "btn_cancel_task")
        assert _find_element(ack.refreshed_raw_card, "btn_submit_task") is None
        duplicate = channel.simulate_launcher_action(
            "submit_task", message_id=panel, operator_id="ou_owner", form_value=form,
        )
        assert duplicate.toast_type == "info"
        assert duplicate.refreshed_raw_card is None
        first = _codex_task(daemon, "FIRST", "completed")
        _assert_codex_running_card_finished(channel, panel, "已完成")
        assert [raw for mid, raw in channel.updated_raw_cards
                if mid == panel and _find_element(raw, "btn_cancel_task")] == [ack.refreshed_raw_card]
        card = daemon.storage.get_card_session(first.card_message_id)
        assert (card.harness, card.workspace_path, card.conversation_id) == ("codex", str(work), first.session_id)
        assert channel.sent_event_cards[-1].payload.card_payload.interaction_kind == "task_result"
        assert daemon.storage.get_card_session(panel).conversation_id == first.session_id
        for _ in range(2):
            _codex_reply(channel, card.message_id, "EXIT_AFTER_ACCEPT", "reply-one")
        follow = _codex_task(daemon, "EXIT_AFTER_ACCEPT", "completed")
        assert follow.session_id == first.session_id
        assert len(channel.sent_event_cards) == 2

    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        _codex_reply(channel, card.message_id, "EXIT_AFTER_ACCEPT", "reply-one")
        _codex_reply(channel, card.message_id, "OLD_CARD", "reply-old-card")
        old = _codex_task(daemon, "OLD_CARD", "completed")
        assert old.session_id == first.session_id
        assert len(daemon.storage.list_agent_tasks(to_agent="codex")) == 3
        assert len(channel.sent_event_cards) == 1
    with sqlite3.connect(codex_db) as conn:
        assert conn.execute("SELECT thread, prompt FROM turns ORDER BY rowid").fetchall() == [
            (first.session_id, "FIRST"), (first.session_id, "EXIT_AFTER_ACCEPT"), (first.session_id, "OLD_CARD"),
        ]


@pytest.mark.parametrize("action", ["submit_task", "create_workspace"])
def test_codex_feishu_launch_ack_precedes_terminal_update(codex_config, monkeypatch, action):
    """飞书表单只由回调换卡，快速完成时终态更新也要等回调窗口结束。"""
    import lark_oapi as lark
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

    from ai_connector.channels.feishu import FeishuChannel

    config, _, _ = codex_config
    config = replace(config, gateway=replace(config.gateway, sweep_interval_seconds=60))
    now = 100.0
    monkeypatch.setattr(task_launcher, "time", SimpleNamespace(monotonic=lambda: now))
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/task", operator_id="ou_owner")
        panel, _ = channel.sent_raw_cards[0]
        form = {"prompt": "FIRST"}
        if action == "create_workspace":
            channel.simulate_launcher_action("open_new_workspace", message_id=panel, operator_id="ou_owner")
            form = {"workspace_name": "new-project", "initial_prompt": "FIRST"}
            channel.updated_raw_cards.clear()

        # 用真实 SDK 解析并序列化回调，对外发送和 PATCH 仍由 MockChannel 记录。
        feishu = FeishuChannel(app_id="test", app_secret="test", receive_id="oc_mock")
        feishu._handlers = channel._handlers
        trigger = P2CardActionTrigger({"event": {
            "operator": {"open_id": "ou_owner"},
            "context": {"open_message_id": panel},
            "action": {"tag": "button", "value": {"kind": "remote_launcher", "action": action},
                       "form_value": form},
        }})
        response = json.loads(lark.JSON.marshal(feishu.handle_card_action_trigger(trigger)))
        assert response["toast"]["type"] == "success"
        assert response["card"]["type"] == "raw"
        cancel = _find_element(response["card"]["data"], "btn_cancel_task")
        task = _codex_task(daemon, "FIRST", "completed")
        assert cancel["behaviors"][0]["value"]["task_id"] == task.task_id
        daemon.remote_task_manager.refresh_finished_codex_cards()
        assert not channel.updated_raw_cards
        assert len(channel.sent_raw_cards) == 1

        now += 3.0
        daemon.remote_task_manager.refresh_finished_codex_cards()
        daemon.remote_task_manager.refresh_finished_codex_cards()
        _assert_codex_running_card_finished(channel, panel, "已完成")
        assert len(channel.updated_raw_cards) == 1


def test_codex_workspace_selection_with_dsh_and_antigravity(codex_config, tmp_path):
    """三种 Agent 共用同一卡片，并在无 Antigravity 项目登记时按 Codex 目录选择。"""
    config, codex_db, first = codex_config
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    chosen = allowed / "第二工作区"
    chosen.mkdir()
    outside = tmp_path / "outside-base"
    outside.mkdir()
    another = allowed / "另一个工作区"
    another.mkdir()
    config = replace(
        config,
        remote_launch=replace(config.remote_launch, workspace_base_dir=allowed),
        agents=(replace(config.agents[0], workspace_roots=(another, allowed, outside)),
                _agent("dsh", first), _agent("antigravity", first, launcher="agy")),
        delegation=replace(config.delegation, default_agent="dsh"),
    )
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/task", operator_id="ou_owner")
        panel, card = channel.sent_raw_cards[0]
        agents = _find_element(card, "select_agent")
        assert agents["initial_option"] == "dsh"
        assert {option["value"] for option in agents["options"]} == {"antigravity", "codex", "dsh"}
        ack = channel.simulate_launcher_action("select_agent", message_id=panel, operator_id="ou_owner",
                                               selected_option="codex")
        projects = _find_element(ack.refreshed_raw_card, "select_project")
        assert [item["text"]["content"] for item in projects["options"]] == [
            "另一个工作区（Codex 工作区）", "allowed（Codex 工作区）", "第二工作区（Codex 工作区）",
        ]
        picked = projects["options"][2]["value"]
        assert str(chosen) not in picked
        ack = channel.simulate_launcher_action("select_project", message_id=panel, operator_id="ou_owner",
                                               selected_option=picked)
        assert _find_element(ack.refreshed_raw_card, "select_project")["initial_option"] == picked
        ack = channel.simulate_launcher_action("submit_task", message_id=panel, operator_id="ou_owner",
                                               form_value={"prompt": "SECOND_WORKSPACE"})
        assert ack.toast_type == "success"
        task = _codex_task(daemon, "SECOND_WORKSPACE", "completed")
        assert Path(task.workspace_path) == chosen
    with sqlite3.connect(codex_db) as conn:
        assert conn.execute("SELECT cwd FROM threads WHERE id = ?", (task.session_id,)).fetchone() == (str(chosen),)


@pytest.mark.parametrize("target", ["dsh", "antigravity"])
def test_switching_from_codex_restores_legacy_launch_route(codex_config, tmp_path, target):
    """切回既有执行器时恢复原生候选，拒绝延迟提交的 Codex 选项。"""
    config, _, base = codex_config
    projects = config.remote_launch.projects_dir
    ag_workspace = _prepare_workspace(tmp_path, base, projects)
    dsh_workspace = base / "dsh-native"
    dsh_workspace.mkdir()
    config = replace(
        config,
        agents=(*config.agents, _agent("dsh", base), _agent("antigravity", base, launcher="agy")),
    )
    channel = MockChannel()
    launcher = _ControlledLauncher()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN, task_launcher=launcher) as daemon:
        daemon.agent_task_manager.register_agent("dsh", metadata={
            "workspace_registry": True,
            "workspaces": [{"id": "native", "title": "DSH native", "path": str(dsh_workspace)}],
        })
        channel.simulate_incoming_message("/task", operator_id="ou_owner")
        panel = channel.sent_raw_cards[0][0]

        def action(name, *, option=None, form=None):
            return channel.simulate_launcher_action(
                name, message_id=panel, operator_id="ou_owner", selected_option=option, form_value=form
            )

        project_files = set(projects.glob("*.json"))
        assert action("open_new_workspace").toast_type == "info"
        created = action("create_workspace", form={"workspace_name": "codex-only"})
        assert created.toast_type == "success"
        assert (base / "codex-only").is_dir()
        assert set(projects.glob("*.json")) == project_files
        codex_project = _find_element(created.refreshed_raw_card, "select_project")["initial_option"]
        assert codex_project.startswith("codexws:")

        switched = action("select_agent", option=target)
        projects_field = _find_element(switched.refreshed_raw_card, "select_project")
        assert all(not option["value"].startswith("codexws:") for option in projects_field["options"])
        selected = projects_field["initial_option"]
        if target == "dsh":
            assert selected == "agentws:dsh:native"
        assert action("select_project", option=codex_project).toast_type == "error"
        assert action("submit_task", form={"prompt": "STALE", "agent_select": "codex"}).toast_type == "error"
        assert action("submit_task", form={"prompt": "STALE", "project_select": codex_project}).toast_type == "error"
        assert daemon.storage.list_agent_tasks() == []

        result = action("submit_task", form={
            "prompt": "RUN", "agent_select": target, "project_select": selected
        })
        assert result.toast_type == "success"
        assert result.refreshed_raw_card is not None
        task, = daemon.storage.list_agent_tasks(to_agent=target)
        if target == "dsh":
            assert Path(task.workspace_path) == dsh_workspace
            assert task.metadata["dsh_workspace_id"] == "native"
        else:
            assert Path(task.workspace_path) == ag_workspace
            assert launcher.requests[0].workspace_path == ag_workspace


def test_codex_opens_desktop_thread_after_releasing_writer(codex_config, monkeypatch):
    """需要网关处理审批时，首轮结束且写入进程退出后由桌面接管。"""
    config, codex_db, _ = codex_config
    config = replace(config, agents=(replace(config.agents[0], capabilities=("chat", "codex_command_approval")),))
    opened = []
    writer_closed = threading.Event()
    original_close = codex_adapter.CodexAppServer.close

    def close(client):
        original_close(client)
        writer_closed.set()

    monkeypatch.setattr(codex_adapter.CodexAppServer, "close", close)
    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", lambda url: opened.append((url, writer_closed.is_set())))
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex HOLD", operator_id="ou_owner")
        held = _codex_task(daemon, "HOLD", "running")
        assert _wait_until(lambda: (delivery := daemon.storage.get_codex_delivery(held.task_id)) and delivery.turn_id)
        assert opened == []
        with sqlite3.connect(codex_db) as conn:
            conn.execute("UPDATE turns SET status = 'completed' WHERE prompt = 'HOLD'")
        first = _codex_task(daemon, "HOLD", "completed")
        assert _wait_until(lambda: bool(opened))
        assert opened == [(f"codex://threads/{first.session_id}", True)]

        _codex_reply(channel, first.card_message_id, "FOLLOW", "after-desktop-open")
        follow = _codex_task(daemon, "FOLLOW", "completed")
        assert follow.session_id == first.session_id
        assert len(opened) == 1


def test_codex_desktop_consumes_first_turn_and_recovers_queued_task(codex_config, monkeypatch):
    """桌面执行首轮及续聊，重启后仍由桌面接手未消费的同一条指令。"""
    config, codex_db, _ = codex_config
    opened = []
    closed = []
    original_close = codex_adapter.CodexAppServer.close

    def close(client):
        original_close(client)
        closed.append(client.connection_id)

    def open_desktop(url):
        thread_id = url.removeprefix("codex://threads/")
        with sqlite3.connect(codex_db) as conn:
            assert conn.execute("SELECT 1 FROM desktop_prepared WHERE thread = ?", (thread_id,)).fetchone()
            queued = conn.execute("SELECT prompt FROM queued WHERE thread = ?", (thread_id,)).fetchone()
        opened.append((thread_id, queued[0], len(closed)))

    def run_desktop_turn(thread_id, status):
        with sqlite3.connect(codex_db) as conn:
            conn.execute("UPDATE threads SET desktop = 1 WHERE id = ?", (thread_id,))
            moved = conn.execute("INSERT INTO turns SELECT id, thread, client, prompt, ? FROM queued WHERE thread = ?",
                                 (status, thread_id))
            assert moved.rowcount == 1
            conn.execute("DELETE FROM queued WHERE thread = ?", (thread_id,))

    monkeypatch.setattr(codex_adapter.CodexAppServer, "close", close)
    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", open_desktop)
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex FIRST", operator_id="ou_owner")
        task = _codex_task(daemon, "FIRST", "running")
        assert _wait_until(lambda: len(opened) == 1)
        first_id = daemon.storage.get_codex_delivery(task.task_id).thread_id
        assert opened[0] == (first_id, "FIRST", 2)
        run_desktop_turn(first_id, "inProgress")
        assert _wait_until(lambda: daemon.storage.get_codex_delivery(task.task_id).turn_id)
        assert daemon.storage.get_agent_task(task.task_id).status == "running"
        with sqlite3.connect(codex_db) as conn:
            conn.execute("UPDATE turns SET status = 'completed' WHERE thread = ?", (first_id,))
            conn.execute("UPDATE threads SET desktop = 0 WHERE id = ?", (first_id,))
        first = _codex_task(daemon, "FIRST", "completed")

        _codex_reply(channel, first.card_message_id, "FOLLOW", "foreground-follow")
        assert _wait_until(lambda: len(opened) == 2)
        assert opened[1][:2] == (first_id, "FOLLOW")

    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        assert _wait_until(lambda: len(opened) == 3)
        assert opened[2][:2] == (first_id, "FOLLOW")
        run_desktop_turn(first_id, "completed")
        assert _codex_task(daemon, "FOLLOW", "completed").session_id == first_id
    with sqlite3.connect(codex_db) as conn:
        assert conn.execute("SELECT prompt FROM turns ORDER BY rowid").fetchall() == [("FIRST",), ("FOLLOW",)]
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone() == (0,)


def test_codex_desktop_refuses_if_saved_permissions_change(codex_config, monkeypatch):
    """恢复权限不符时不投递远程指令，也不打开桌面。"""
    config, codex_db, _ = codex_config
    opened = []
    original_call = codex_adapter.CodexAppServer.call

    def call(client, method, params):
        result = original_call(client, method, params)
        if method == "thread/resume":
            result["sandbox"]["type"] = "workspaceWrite"
        return result

    monkeypatch.setattr(codex_adapter.CodexAppServer, "call", call)
    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", opened.append)
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex FIRST", operator_id="ou_owner")
        task = _codex_task(daemon, "FIRST", "failed")
        assert task.error["code"] == "codex_desktop_prepare_failed"
        assert opened == []
    with sqlite3.connect(codex_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM queued").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone() == (0,)


def test_codex_same_thread_cancel_failure_and_restart_in_flight(codex_config):
    """同一线程串行执行，取消精确到轮次，重启后核对在途消息。"""
    config, codex_db, _ = codex_config
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        for _ in range(2):
            channel.simulate_incoming_message("/to codex ROOT", operator_id="ou_owner", message_id="root")
        first = _codex_task(daemon, "ROOT", "completed")
        _codex_reply(channel, first.card_message_id, "HOLD", "held-turn")
        held = _codex_task(daemon, "HOLD", "running")
        assert _wait_until(lambda: (d := daemon.storage.get_codex_delivery(held.task_id)) and d.turn_id)
        _codex_reply(channel, first.card_message_id, "FAIL", "second-turn")
        assert _codex_task(daemon, "FAIL", "queued")
        held_card, failed_card = [message_id for message_id, _ in channel.sent_raw_cards[-2:]]
        ack = channel.simulate_launcher_action("cancel_task", message_id=held_card,
                                               task_id=held.task_id, operator_id="ou_owner")
        assert ack.toast_type == "info"
        _codex_task(daemon, "HOLD", "cancelled")
        failed = _codex_task(daemon, "FAIL", "failed")
        assert failed.error["code"] == "codex_turn_failed"
        _assert_codex_running_card_finished(channel, held_card, "已中止")
        _assert_codex_running_card_finished(channel, failed_card, "执行失败")
        for _ in range(2):
            _codex_reply(channel, first.card_message_id, "RESTART", "restart-turn")
        active = _codex_task(daemon, "RESTART", "running")
        assert _wait_until(lambda: (d := daemon.storage.get_codex_delivery(active.task_id)) and d.turn_id)

    with sqlite3.connect(codex_db) as conn:
        assert conn.execute("SELECT status FROM turns WHERE prompt = 'HOLD'").fetchone() == ("interrupted",)
        conn.execute("UPDATE turns SET status = 'completed' WHERE prompt = 'RESTART'")
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        recovered = _codex_task(daemon, "RESTART", "completed")
        assert recovered.task_id == active.task_id and recovered.session_id == first.session_id
    with sqlite3.connect(codex_db) as conn:
        assert conn.execute("SELECT prompt FROM turns ORDER BY rowid").fetchall() == [
            ("ROOT",), ("HOLD",), ("FAIL",), ("RESTART",),
        ]


def test_codex_register_desktop_queue_and_delete(codex_config):
    """登记桌面线程，经队列续聊和取消，并保持原生线程及操作者边界。"""
    config, codex_db, work = codex_config
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex SEED", operator_id="ou_owner")
        first = _codex_task(daemon, "SEED", "completed")
        with sqlite3.connect(codex_db) as conn:
            conn.execute("UPDATE threads SET desktop = 1 WHERE id = ?", (first.session_id,))
        client = _client(daemon)
        registered = client.register_codex_thread(first.session_id, str(work), "ou_owner")
        assert registered["created"]
        assert "codex_requested_thread" not in registered["task"]["metadata"]
        assert not client.register_codex_thread(first.session_id, str(work), "ou_owner")["created"]
        desktop = _codex_task(daemon, "登记 Codex 桌面会话", "completed")
        assert desktop.session_id == first.session_id
        _codex_reply(channel, desktop.card_message_id, "QUEUED", "queued-turn")
        queued = _codex_task(daemon, "QUEUED", "running")

        def get_submission():
            with sqlite3.connect(codex_db) as conn:
                return conn.execute("SELECT * FROM queued").fetchone()

        assert _wait_until(get_submission)
        assert get_submission()[1] == desktop.session_id
        daemon.agent_task_manager.cancel_task(queued.task_id, operator_id="ou_owner")
        assert _wait_until(lambda: get_submission() is None)
        assert daemon.storage.get_codex_delivery(queued.task_id).phase == "settled"
        _codex_reply(channel, desktop.card_message_id, "DESKTOP_REPLY", "desktop-reply-id")
        assert _wait_until(get_submission)
        with sqlite3.connect(codex_db) as conn:
            conn.execute("INSERT INTO turns SELECT id, thread, client, prompt, 'completed' FROM queued")
            conn.execute("DELETE FROM queued")
        assert _codex_task(daemon, "DESKTOP_REPLY", "completed").session_id == desktop.session_id


def test_codex_unconfirmed_delivery_never_resubmits(codex_config):
    """进程退出且空队列、空历史不能证明发送失败，超时仍保留投递凭据。"""
    config, codex_db, _ = codex_config
    channel = MockChannel()

    def attempted():
        if not codex_db.exists():
            return False
        with sqlite3.connect(codex_db) as conn:
            return conn.execute("SELECT 1 FROM attempts WHERE prompt = 'NO_RECEIPT'").fetchone()

    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex NO_RECEIPT", operator_id="ou_owner")
        task = _codex_task(daemon, "NO_RECEIPT", "running")
        assert _wait_until(lambda: (d := daemon.storage.get_codex_delivery(task.task_id)) and d.phase == "sent")
        assert _wait_until(attempted)
    recovery_channel = MockChannel()
    with CoreGatewayDaemon(config, channel=recovery_channel, auth_token=TOKEN) as daemon:
        assert _codex_task(daemon, "NO_RECEIPT", "running").task_id == task.task_id
        daemon.agent_task_manager.sweep_expired(now_utc=datetime.now(timezone.utc) + timedelta(minutes=2))
        assert _codex_task(daemon, "NO_RECEIPT", "timeout").error["fail_closed"]
        assert daemon.storage.get_codex_delivery(task.task_id).phase == "sent"
        _assert_codex_running_card_finished(recovery_channel, channel.sent_raw_cards[0][0], "已超时")
    with sqlite3.connect(codex_db) as conn:
        assert conn.execute("SELECT prompt FROM attempts").fetchall() == [("NO_RECEIPT",)]
        assert conn.execute("SELECT count(*) FROM turns").fetchone() == (0,)


def _agent(
    agent_id: str,
    root: Path,
    *,
    capabilities: tuple[str, ...] = ("code.edit",),
    delegators: tuple[str, ...] = (),
    enabled: bool = True,
    launcher: str = "auto",
) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        display_name=agent_id.upper(),
        enabled=enabled,
        capabilities=capabilities,
        workspace_roots=(root,),
        allowed_delegators=delegators,
        remote_launch=replace(
            AgentConfig(agent_id=agent_id, display_name=agent_id).remote_launch,
            launcher=launcher,
        ),
    )


def _delegation(
    *,
    default_agent: str,
    pairs: tuple[tuple[str, str], ...] = (),
    max_depth: int = 1,
    max_children: int = 8,
    timeout: int = 60,
    concurrent: int = 3,
) -> DelegationConfig:
    return DelegationConfig(
        enabled=True,
        default_agent=default_agent,
        max_depth=max_depth,
        allowed_pairs=tuple(DelegationPair(src, dst) for src, dst in pairs),
        task_timeout_seconds=timeout,
        max_concurrent_tasks=concurrent,
        max_children_per_parent=max_children,
    )


def _make_cfg(
    tmp_path: Path,
    *,
    agents: tuple[AgentConfig, ...],
    delegation: DelegationConfig,
    operators: tuple[str, ...] = ("ou_owner",),
    base_dir: Path,
    projects_dir: Path,
    launcher: str = "agy",
) -> Any:
    cfg, _ = ensure_config(tmp_path / "cfg" / "config.toml")
    return replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "state.db",
            auth_token_path=tmp_path / "gateway.token",
            sweep_interval_seconds=0.05,
        ),
        mobile=MobileConfig(provider="mock", privacy_mode="strict"),
        remote_launch=replace(
            cfg.remote_launch,
            enabled=True,
            allowed_operator_ids=operators,
            workspace_base_dir=base_dir,
            projects_dir=projects_dir,
            conversation_db_paths=(),
            launcher=launcher,
            default_mode="default",
            task_timeout_seconds=120,
            max_concurrent_tasks=4,
        ),
        agents=agents,
        delegation=delegation,
    )


def _prepare_workspace(tmp_path: Path, base_dir: Path, projects_dir: Path) -> Path:
    """创建隔离的工作区目录并登记为 Antigravity 项目。"""
    from ai_connector.gateway.workspace_registry import WorkspaceRegistry

    base_dir.mkdir(parents=True, exist_ok=True)
    registry = WorkspaceRegistry(
        workspace_base_dir=base_dir,
        projects_dir=projects_dir,
        conversation_db_paths=(),
    )
    created = registry.create_workspace("LabA")
    assert created.workspace_path is not None
    return created.workspace_path


def _client(daemon: CoreGatewayDaemon) -> LocalIPCClient:
    assert daemon.ipc_port is not None
    return LocalIPCClient(
        host="127.0.0.1",
        port=daemon.ipc_port,
        auth_token=TOKEN,
        timeout=20.0,
    )


def _wait_until(predicate, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class _ControlledHandle(RunningProcessHandle):
    """可手动放行的 Antigravity 假句柄，用于模拟父子任务重叠运行。"""

    def __init__(self) -> None:
        self._done = threading.Event()
        self._cancelled = threading.Event()
        self._result: LaunchResult | None = None

    def release(self, result: LaunchResult) -> None:
        self._result = result
        self._done.set()

    def cancel(self) -> None:
        self._cancelled.set()
        self._done.set()

    def wait(self) -> LaunchResult:
        self._done.wait(timeout=10.0)
        if self._result is not None:
            return self._result
        return LaunchResult(
            ok=False,
            conversation_id=None,
            response_text="",
            error="用户已中止任务",
            cancelled=True,
        )


class _ControlledLauncher(AgentLauncher):
    """记录启动请求并返回可控制完成时机的假启动器。"""

    def __init__(self) -> None:
        self.requests: list[LaunchRequest] = []
        self.handles: list[_ControlledHandle] = []

    def start(self, request: LaunchRequest) -> RunningProcessHandle:
        self.requests.append(request)
        handle = _ControlledHandle()
        self.handles.append(handle)
        return handle


def _find_element(card: dict[str, Any], element_id: str) -> dict[str, Any] | None:
    if isinstance(card, dict):
        if card.get("element_id") == element_id:
            return card
        for value in card.values():
            found = _find_element(value, element_id)
            if found is not None:
                return found
    elif isinstance(card, list):
        for item in card:
            found = _find_element(item, element_id)
            if found is not None:
                return found
    return None


def test_task_panel_agent_selection_routes_to_dsh_and_to_quick_entry(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """人工 /task 选择 Agent 后任务进入任务总线并由 DSH adapter 完成；/to 走同一路由。"""
    base_dir = tmp_path / "ws_base"
    projects_dir = tmp_path / "projects"
    workspace_path = _prepare_workspace(tmp_path, base_dir, projects_dir)
    agents = (
        _agent("dsh", workspace_path, capabilities=("code.edit", "shell.exec")),
        _agent("ghost", workspace_path, enabled=False, capabilities=("chat",)),
    )
    cfg = _make_cfg(
        tmp_path,
        agents=agents,
        delegation=_delegation(default_agent="dsh", max_children=2),
        base_dir=base_dir,
        projects_dir=projects_dir,
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    with daemon:
        client = _client(daemon)
        worker = MockAgentWorker(client, "dsh", poll_wait_seconds=0.2)
        worker.start()
        try:
            channel.simulate_incoming_message(
                "/task", operator_id="ou_owner", chat_type="p2p"
            )
            assert len(channel.sent_raw_cards) == 1
            panel_id, panel_card = channel.sent_raw_cards[0]
            select_agent = _find_element(panel_card, "select_agent")
            assert select_agent is not None
            # 默认选中配置的 default_agent；展示启用状态与能力标签
            assert select_agent["initial_option"] == "dsh"
            options_text = json.dumps(select_agent, ensure_ascii=False)
            assert "dsh" in options_text and "启用" in options_text
            assert "code.edit" in options_text and "shell.exec" in options_text
            assert "ghost" in options_text and "已禁用" in options_text
            panel_session = daemon.storage.get_card_session(panel_id)
            assert panel_session is not None and panel_session.agent_id == "dsh"

            # 禁用 Agent 选择后提交必须被 Fail-Closed 拒绝
            ack_disabled = channel.simulate_launcher_action(
                "select_agent",
                message_id=panel_id,
                selected_option="ghost",
                operator_id="ou_owner",
            )
            assert ack_disabled.toast_type == "success"
            ack_reject = channel.simulate_launcher_action(
                "submit_task",
                message_id=panel_id,
                form_value={"prompt": "不应执行"},
                operator_id="ou_owner",
            )
            assert ack_reject.toast_type == "error"
            assert "禁用" in ack_reject.toast_content

            # 切回 dsh 并提交任务
            channel.simulate_launcher_action(
                "select_agent",
                message_id=panel_id,
                selected_option="dsh",
                operator_id="ou_owner",
            )
            ack = channel.simulate_launcher_action(
                "submit_task",
                message_id=panel_id,
                form_value={"prompt": "运行第一组实验"},
                operator_id="ou_owner",
            )
            assert ack.toast_type == "success"
            assert ack.refreshed_raw_card is not None
            running_text = json.dumps(ack.refreshed_raw_card, ensure_ascii=False)
            assert "远程任务运行中" in running_text
            assert "btn_cancel_task" in running_text
            assert _wait_until(
                lambda: any(
                    t.status == "completed"
                    for t in daemon.storage.list_agent_tasks(to_agent="dsh", limit=10)
                )
            )
            tasks = daemon.storage.list_agent_tasks(to_agent="dsh", limit=10)
            task = tasks[0]
            assert task.from_agent == "operator"
            assert task.to_agent == "dsh"
            assert task.metadata.get("suppress_created_card") is True
            assert task.metadata.get("source") == "agent_delegation"
            assert task.card_message_id
            card_session = daemon.storage.get_card_session(task.card_message_id)
            assert card_session is not None
            assert card_session.harness == "agent_delegation"
            assert card_session.agent_id == "dsh"
            completed_cards = [
                rec
                for rec in channel.sent_event_cards
                if rec.payload.card_payload.voice_brief.startswith("Mock worker 已完成")
            ]
            assert completed_cards
            fields = dict(completed_cards[-1].payload.card_payload.detail_fields)
            assert fields["Agent 路由"] == "[operator → dsh]"
            assert "[operator → dsh]" in completed_cards[-1].payload.card_payload.subtitle

            # /to 快捷入口直接创建根任务，不弹启动器面板
            raw_cards_before = len(channel.sent_raw_cards)
            channel.simulate_incoming_message(
                "/to dsh 运行第二组快捷实验",
                operator_id="ou_owner",
                chat_type="p2p",
            )
            assert _wait_until(
                lambda: len(
                    daemon.storage.list_agent_tasks(to_agent="dsh", limit=10)
                )
                == 2
                and all(
                    t.status == "completed"
                    for t in daemon.storage.list_agent_tasks(to_agent="dsh", limit=10)
                )
            )
            assert len(channel.sent_raw_cards) == raw_cards_before + 1
            all_tasks = daemon.storage.list_agent_tasks(to_agent="dsh", limit=10)
            quick = next(t for t in all_tasks if "快捷实验" in (t.instruction or ""))
            assert quick.from_agent == "operator"
            assert quick.operator_id == "ou_owner"
            assert not any("拒绝" in text for text in channel.sent_text_messages)
        finally:
            worker.stop()


def test_task_panel_lists_dsh_workspaces_and_routes_selected_workspace(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """/task 选择 DSH 后展示其原生工作区；提交与 /to 都把任务路由到所选工作区。"""
    base_dir = tmp_path / "ws_base"
    projects_dir = tmp_path / "projects"
    _prepare_workspace(tmp_path, base_dir, projects_dir)  # Antigravity 项目 LabA
    dsh_workspace = base_dir / "DshLab"
    dsh_workspace.mkdir(parents=True, exist_ok=True)
    outside_workspace = tmp_path / "outside"
    outside_workspace.mkdir(parents=True, exist_ok=True)
    agents = (
        _agent("antigravity", base_dir, launcher="agy"),
        _agent("dsh", base_dir, capabilities=("code.edit",)),
    )
    cfg = _make_cfg(
        tmp_path,
        agents=agents,
        delegation=_delegation(default_agent="dsh", max_children=4),
        base_dir=base_dir,
        projects_dir=projects_dir,
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    with daemon:
        client = _client(daemon)
        worker = MockAgentWorker(client, "dsh", poll_wait_seconds=0.2)
        worker.start()
        try:
            # 模拟 DSH adapter 心跳上报原生工作区
            daemon.agent_task_manager.register_agent(
                "dsh",
                metadata={
                    "workspace_registry": True,
                    "workspaces": [
                        {
                            "id": "ws-dsh-1",
                            "title": "AI-connector",
                            "path": str(dsh_workspace),
                        },
                        {
                            "id": "ws-outside",
                            "title": "Outside",
                            "path": str(outside_workspace),
                        },
                    ],
                },
            )
            channel.simulate_incoming_message(
                "/task", operator_id="ou_owner", chat_type="p2p"
            )
            panel_id, panel_card = channel.sent_raw_cards[-1]
            select_project = _find_element(panel_card, "select_project")
            assert select_project is not None
            options = {
                opt["value"]: opt["text"]["content"]
                for opt in select_project["options"]
            }
            dsh_key = "agentws:dsh:ws-dsh-1"
            assert dsh_key in options
            assert "DSH 工作区" in options[dsh_key]
            # 位于 Agent workspace_roots 之外的 DSH 工作区不得出现在卡片候选中
            assert "agentws:dsh:ws-outside" not in options
            ag_key = next(key for key in options if key.startswith("ag:"))
            assert "将创建 DSH 工作区" in options[ag_key]
            assert select_project["initial_option"] == dsh_key

            # 切到 Antigravity 时应恢复其原始项目 id，且不带 DSH 来源前缀
            ack_agent = channel.simulate_launcher_action(
                "select_agent",
                message_id=panel_id,
                selected_option="antigravity",
                operator_id="ou_owner",
            )
            assert ack_agent.toast_type == "success"
            assert ack_agent.refreshed_raw_card is not None
            proj_card = _find_element(ack_agent.refreshed_raw_card, "select_project")
            assert proj_card is not None
            antigravity_values = [opt["value"] for opt in proj_card["options"]]
            assert antigravity_values
            assert all(
                not value.startswith(("agentws:", "ag:"))
                for value in antigravity_values
            )

            # 切回 DSH 并选择既有 DSH 工作区后提交
            channel.simulate_launcher_action(
                "select_agent",
                message_id=panel_id,
                selected_option="dsh",
                operator_id="ou_owner",
            )
            channel.simulate_launcher_action(
                "select_project",
                message_id=panel_id,
                selected_option=dsh_key,
                operator_id="ou_owner",
            )
            ack = channel.simulate_launcher_action(
                "submit_task",
                message_id=panel_id,
                form_value={"prompt": "在既有 DSH 工作区执行实验"},
                operator_id="ou_owner",
            )
            assert ack.toast_type == "success"
            assert _wait_until(
                lambda: any(
                    t.status == "completed"
                    and "既有 DSH 工作区执行实验" in (t.instruction or "")
                    for t in daemon.storage.list_agent_tasks(to_agent="dsh", limit=20)
                )
            )
            task = next(
                t
                for t in daemon.storage.list_agent_tasks(to_agent="dsh", limit=20)
                if "既有 DSH 工作区执行实验" in (t.instruction or "")
            )
            assert Path(task.workspace_path).resolve() == dsh_workspace.resolve()
            assert task.metadata.get("workspace_name") == "AI-connector"
            assert task.metadata.get("dsh_workspace_id") == "ws-dsh-1"
            assert task.metadata.get("dsh", {}).get("workspace_id") == "ws-dsh-1"

            # /to 快捷入口优先复用上报的原生工作区
            before = len(daemon.storage.list_agent_tasks(to_agent="dsh", limit=20))
            channel.simulate_incoming_message(
                "/to dsh 快捷复用原生工作区",
                operator_id="ou_owner",
                chat_type="p2p",
            )
            assert _wait_until(
                lambda: len(
                    daemon.storage.list_agent_tasks(to_agent="dsh", limit=20)
                )
                >= before + 1
            )
            quick = next(
                t
                for t in daemon.storage.list_agent_tasks(to_agent="dsh", limit=20)
                if "快捷复用原生工作区" in (t.instruction or "")
            )
            assert Path(quick.workspace_path).resolve() == dsh_workspace.resolve()
        finally:
            worker.stop()


def test_antigravity_delegates_to_dsh_parent_result_and_retry_limits(
    tmp_path: Path, tmp_config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity 通过 MCP delegate_task 委派 DSH，子结果回传父任务并阻断超限重试。"""
    base_dir = tmp_path / "ws_base"
    projects_dir = tmp_path / "projects"
    workspace_path = _prepare_workspace(tmp_path, base_dir, projects_dir)
    agents = (
        _agent("antigravity", workspace_path, launcher="agy"),
        _agent(
            "dsh",
            workspace_path,
            delegators=("antigravity",),
            capabilities=("code.edit", "shell.exec"),
        ),
        _agent("other", workspace_path),
    )
    cfg = _make_cfg(
        tmp_path,
        agents=agents,
        delegation=_delegation(
            default_agent="antigravity",
            pairs=(("antigravity", "dsh"),),
            max_depth=1,
            max_children=1,
            concurrent=1,
        ),
        base_dir=base_dir,
        projects_dir=projects_dir,
    )
    channel = MockChannel(initially_connected=True)
    launcher = _ControlledLauncher()
    daemon = CoreGatewayDaemon(
        cfg, channel=channel, auth_token=TOKEN, task_launcher=launcher
    )
    with daemon:
        client = _client(daemon)
        worker = MockAgentWorker(client, "dsh", poll_wait_seconds=0.2)
        worker.start()
        try:
            channel.simulate_incoming_message(
                "/task", operator_id="ou_owner", chat_type="p2p"
            )
            panel_id, _ = channel.sent_raw_cards[0]
            ack = channel.simulate_launcher_action(
                "submit_task",
                message_id=panel_id,
                form_value={"prompt": "父任务：协调实验"},
                operator_id="ou_owner",
            )
            assert ack.toast_type == "success"
            assert _wait_until(lambda: len(launcher.requests) == 1)
            request = launcher.requests[0]
            assert request.agent_id == "antigravity"
            assert request.agent_task_id
            root_task_id = request.agent_task_id
            # prompt 注入任务上下文，父任务 id 可供 MCP 解析
            assert extract_task_context_task_id(request.prompt) == root_task_id
            parent = daemon.storage.get_agent_task(root_task_id)
            assert parent is not None
            assert parent.to_agent == "antigravity"
            assert parent.status == "running"
            assert parent.metadata.get("execution_mode") == "push"
            # 推送型根任务不占用轮询 Worker 并发名额（concurrent=1 仍可拉取子任务）
            assert parent.metadata.get("suppress_card_projection") is True

            # 模拟 Antigravity 进程内 MCP（环境变量注入 antigravity）调用 delegate_task
            monkeypatch.setenv("AI_CONNECTOR_AGENT_ID", "antigravity")
            mcp = MCPStdioServer(
                client,
                in_stream=__import__("io").BytesIO(),
                out_stream=__import__("io").BytesIO(),
            )
            resp = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "delegate_task",
                        "arguments": {
                            "instruction": "子任务：运行消融实验",
                            "to_agent": "dsh",
                            "parent_task_id": root_task_id,
                            "workspace_path": str(workspace_path),
                            "client_request_id": "root-step-1",
                        },
                    },
                }
            )
            assert resp is not None and "result" in resp
            assert resp["result"]["isError"] is False
            created_payload = json.loads(resp["result"]["content"][0]["text"])
            child = created_payload["task"]
            assert child["parent_task_id"] == root_task_id
            assert child["from_agent"] == "antigravity"
            assert child["to_agent"] == "dsh"
            assert child["depth"] == 1
            assert created_payload["created"] is True

            # 子任务卡片带 [Antigravity → DSH] 路由标签
            created_cards = [
                rec
                for rec in channel.sent_event_cards
                if rec.payload.card_payload.state == "Running"
                and any(
                    f == ("Agent 路由", "[antigravity → dsh]")
                    for f in rec.payload.card_payload.detail_fields
                )
            ]
            assert created_cards
            assert "[antigravity → dsh]" in created_cards[-1].payload.card_payload.subtitle

            # 等待 DSH Mock Worker 完成子任务；结果写入父任务 result_summary 与事件流水
            assert _wait_until(
                lambda: (
                    (t := daemon.storage.get_agent_task(child["task_id"])) is not None
                    and t.status == "completed"
                )
            )
            assert _wait_until(
                lambda: "Mock worker 已完成" in (
                    daemon.storage.get_agent_task(root_task_id).result_summary or ""
                )
            )
            parent_after = daemon.storage.get_agent_task(root_task_id)
            assert parent_after is not None
            assert parent_after.status == "running"
            parent_events = daemon.storage.list_agent_task_events(task_id=root_task_id)
            assert any(
                evt.metadata.get("child_task_id") == child["task_id"]
                for evt in parent_events
            )
            parent_snapshot = client.get_task(root_task_id)
            assert any(
                item["task_id"] == child["task_id"]
                for item in parent_snapshot.get("children", [])
            )
            child_wait = client.wait_task(child["task_id"], wait_seconds=1)
            assert child_wait["terminal"] is True
            assert child_wait["task"]["status"] == "completed"

            # 父任务子任务上限：新幂等键被拒绝（阻断无限重试/扇出）
            resp_limit = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "delegate_task",
                        "arguments": {
                            "instruction": "重复重试子任务",
                            "to_agent": "dsh",
                            "parent_task_id": root_task_id,
                            "workspace_path": str(workspace_path),
                            "client_request_id": "root-step-2",
                        },
                    },
                }
            )
            assert resp_limit is not None
            assert resp_limit["result"]["isError"] is True
            assert "上限" in resp_limit["result"]["content"][0]["text"]
            # 同一幂等键重放返回既有任务，不创建新任务也不触发无限重试
            resp_replay = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "delegate_task",
                        "arguments": {
                            "instruction": "子任务：运行消融实验",
                            "to_agent": "dsh",
                            "parent_task_id": root_task_id,
                            "workspace_path": str(workspace_path),
                            "client_request_id": "root-step-1",
                        },
                    },
                }
            )
            assert resp_replay is not None
            assert resp_replay["result"]["isError"] is False
            replay_payload = json.loads(resp_replay["result"]["content"][0]["text"])
            assert replay_payload["created"] is False
            assert replay_payload["task"]["task_id"] == child["task_id"]
            assert len(daemon.storage.list_agent_tasks(parent_task_id=root_task_id)) == 1

            # 未授权目标必须被拒绝
            resp_denied = mcp.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "delegate_task",
                        "arguments": {
                            "instruction": "越权目标",
                            "to_agent": "other",
                            "parent_task_id": root_task_id,
                            "workspace_path": str(workspace_path),
                            "client_request_id": "root-step-3",
                        },
                    },
                }
            )
            assert resp_denied is not None
            assert resp_denied["result"]["isError"] is True
            assert "未授权" in resp_denied["result"]["content"][0]["text"]

            # 父任务最终完成，任务总线记录同步为 completed
            launcher.handles[0].release(
                LaunchResult(
                    ok=True,
                    conversation_id="conv-parent-1",
                    response_text=(
                        "父任务完成。\n\n---\n\n📋 **任务摘要**\n父任务已汇总子任务结果并完成。"
                    ),
                )
            )
            assert _wait_until(
                lambda: (
                    (t := daemon.storage.get_agent_task(root_task_id)) is not None
                    and t.status == "completed"
                )
            )
            final_parent = daemon.storage.get_agent_task(root_task_id)
            assert final_parent is not None
            assert final_parent.state == "Done"
        finally:
            worker.stop()


def test_agent_card_reply_and_restart_recovery(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """启动器选择与任务卡会话持久化：网关重启后回复面板/结果卡片仍能路由到目标 Agent。"""
    base_dir = tmp_path / "ws_base"
    projects_dir = tmp_path / "projects"
    workspace_path = _prepare_workspace(tmp_path, base_dir, projects_dir)
    agents = (_agent("dsh", workspace_path),)
    cfg = _make_cfg(
        tmp_path,
        agents=agents,
        delegation=_delegation(default_agent="dsh"),
        base_dir=base_dir,
        projects_dir=projects_dir,
    )
    channel1 = MockChannel(initially_connected=True)
    daemon1 = CoreGatewayDaemon(cfg, channel=channel1, auth_token=TOKEN)
    with daemon1:
        channel1.simulate_incoming_message(
            "/task", operator_id="ou_owner", chat_type="p2p"
        )
        panel_id, _ = channel1.sent_raw_cards[0]
        panel_session = daemon1.storage.get_card_session(panel_id)
        assert panel_session is not None and panel_session.agent_id == "dsh"
    # 模拟网关重启：复用同一 SQLite，回复重启前的启动器面板
    channel2 = MockChannel(initially_connected=True)
    daemon2 = CoreGatewayDaemon(cfg, channel=channel2, auth_token=TOKEN)
    with daemon2:
        handled = channel2.simulate_reply_text(
            panel_id, "重启后继续父任务", operator_id="ou_owner"
        )
        assert handled is True
        tasks = daemon2.storage.list_agent_tasks(to_agent="dsh", limit=10)
        assert len(tasks) == 1
        first_task = tasks[0]
        assert first_task.status == "queued"
        assert first_task.instruction == "重启后继续父任务"
        assert first_task.workspace_path == str(workspace_path.resolve())
        # 让 Mock Worker 完成首个任务，生成任务卡会话
        client = _client(daemon2)
        worker = MockAgentWorker(client, "dsh", poll_wait_seconds=0.2)
        worker.start()
        try:
            assert _wait_until(
                lambda: (
                    (t := daemon2.storage.get_agent_task(first_task.task_id)) is not None
                    and t.status == "completed"
                )
            )
        finally:
            worker.stop()
        completed = daemon2.storage.get_agent_task(first_task.task_id)
        assert completed is not None and completed.card_message_id
        result_card_id = completed.card_message_id
        result_session = daemon2.storage.get_card_session(result_card_id)
        assert result_session is not None
        assert result_session.harness == "agent_delegation"
        assert result_session.agent_id == "dsh"
    # 再次重启后回复历史结果卡片，应创建新的根任务给同一 Agent
    channel3 = MockChannel(initially_connected=True)
    daemon3 = CoreGatewayDaemon(cfg, channel=channel3, auth_token=TOKEN)
    with daemon3:
        handled = channel3.simulate_reply_text(
            result_card_id, "重启后第二条续聊", operator_id="ou_owner"
        )
        assert handled is True
        all_tasks = daemon3.storage.list_agent_tasks(to_agent="dsh", limit=10)
        assert len(all_tasks) == 2
        second = [t for t in all_tasks if t.task_id != first_task.task_id][0]
        assert second.instruction == "重启后第二条续聊"
        assert second.status == "queued"
        assert second.metadata.get("card_message_id") == result_card_id


def test_antigravity_mcp_subprocess_uses_injected_identity(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """真实独立 Stdio MCP 子进程读取 AI_CONNECTOR_AGENT_ID=antigravity 并完成子任务委派。"""
    base_dir = tmp_path / "ws_base"
    projects_dir = tmp_path / "projects"
    workspace_path = _prepare_workspace(tmp_path, base_dir, projects_dir)
    agents = (
        _agent("antigravity", workspace_path),
        _agent(
            "dsh",
            workspace_path,
            delegators=("antigravity",),
        ),
    )
    cfg = _make_cfg(
        tmp_path,
        agents=agents,
        delegation=_delegation(
            default_agent="antigravity",
            pairs=(("antigravity", "dsh"),),
        ),
        base_dir=base_dir,
        projects_dir=projects_dir,
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    with daemon:
        assert daemon.ipc_port is not None
        client = _client(daemon)
        root = client.delegate_task(
            {
                "instruction": "父任务（模拟 Antigravity 执行中）",
                "to_agent": "antigravity",
                "operator_id": "ou_owner",
                "workspace_path": str(workspace_path),
            }
        )["task"]
        # 供独立 MCP 子进程读取本地 IPC 目标的最小配置
        mcp_cfg = tmp_path / "mcp_view_config.toml"
        text = render_example_config(base_dir=tmp_path)
        text = text.replace('ipc_mode = "auto"', 'ipc_mode = "tcp_loopback"')
        text = text.replace("tcp_port = 19780", f"tcp_port = {daemon.ipc_port}")
        mcp_cfg.write_text(text, encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AI_CONNECTOR_IPC_TOKEN"] = TOKEN
        env["AI_CONNECTOR_AGENT_ID"] = "antigravity"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ai_connector.mcp.server",
                "--config",
                str(mcp_cfg),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "delegate_task",
                    "arguments": {
                        "instruction": "真实 MCP 子进程委派子任务",
                        "to_agent": "dsh",
                        "parent_task_id": root["task_id"],
                        "workspace_path": str(workspace_path),
                        "client_request_id": "subprocess-step-1",
                    },
                },
            }
            proc.stdin.write(
                (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
            )
            proc.stdin.flush()
            line = proc.stdout.readline()
            assert line, "MCP 子进程意外退出"
            response = json.loads(line.decode("utf-8"))
            assert response["result"]["isError"] is False
            payload = json.loads(response["result"]["content"][0]["text"])
            child = payload["task"]
            assert child["from_agent"] == "antigravity"
            assert child["to_agent"] == "dsh"
            assert child["parent_task_id"] == root["task_id"]
            assert child["depth"] == 1
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def test_delegation_config_max_children_and_legacy_alias(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """新增 max_children_per_parent 向后兼容与校验；历史 DSH id 通过别名解析。"""
    cfg_path = tmp_path / "config.toml"
    example = render_example_config(base_dir=tmp_path)
    cfg_path.write_text(example, encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.delegation.max_children_per_parent == 8
    # 移除新键后仍可加载（旧配置兼容）
    cfg_path.write_text(
        "\n".join(
            line for line in example.splitlines() if "max_children_per_parent" not in line
        ),
        encoding="utf-8",
    )
    assert load_config(cfg_path).delegation.max_children_per_parent == 8
    for bad in ("0", "65"):
        cfg_path.write_text(
            example.replace(
                "max_children_per_parent = 8", f"max_children_per_parent = {bad}"
            ),
            encoding="utf-8",
        )
        with pytest.raises(ConfigValidationError):
            load_config(cfg_path)

    base_dir = tmp_path / "ws_base"
    projects_dir = tmp_path / "projects"
    workspace_path = _prepare_workspace(tmp_path, base_dir, projects_dir)
    legacy_agents = (_agent("deepseek-harness", workspace_path),)
    legacy_cfg = _make_cfg(
        tmp_path,
        agents=legacy_agents,
        delegation=_delegation(default_agent="deepseek-harness"),
        base_dir=base_dir,
        projects_dir=projects_dir,
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(legacy_cfg, channel=channel, auth_token=TOKEN)
    with daemon:
        client = _client(daemon)
        # 配置只声明旧 id 时，新默认 dsh 仍解析到该 Agent
        created = client.delegate_task(
            {
                "instruction": "别名解析测试",
                "agent_id": "dsh",
                "to_agent": "dsh",
                "operator_id": "ou_owner",
                "workspace_path": str(workspace_path),
            }
        )
        assert created["created"] is True
        assert created["task"]["to_agent"] == "deepseek-harness"
        assert created["task"]["from_agent"] == "deepseek-harness"
        listed = client.list_agents()
        assert listed["delegation"]["max_children_per_parent"] == 8
        # MCP 在未设置 AI_CONNECTOR_AGENT_ID 时不注入身份（旧配置兼容）
        snippet = build_mcp_server_snippet(repo_dir=None)
        assert "AI_CONNECTOR_AGENT_ID" not in snippet["mcpServers"]["ai-connector"]["env"]
        snippet_with_agent = build_mcp_server_snippet(
            repo_dir=None, agent_id="antigravity"
        )
        assert (
            snippet_with_agent["mcpServers"]["ai-connector"]["env"][
                "AI_CONNECTOR_AGENT_ID"
            ]
            == "antigravity"
        )


def test_setup_injects_agent_identity_rules_and_dsh_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """安装器为 Antigravity/DSH MCP 注入身份并写入委派规则，修改前先备份。"""
    from ai_connector.cli import main

    cfg_path = tmp_path / "cfg" / "config.toml"
    ag_hooks = tmp_path / "work" / ".agents" / "hooks.json"
    ag_mcp = ag_hooks.parent / "mcp_config.json"
    ag_rule = ag_hooks.parent / "rules" / "agent-delegation.md"
    sidecars = tmp_path / "sidecars"
    dsh_home = tmp_path / "dsh_home"
    dsh_assets = tmp_path / "dsh_assets"
    ag_mcp.parent.mkdir(parents=True)
    ag_rule.parent.mkdir(parents=True)
    original_mcp = {
        "mcpServers": {
            "other-tool": {"command": "node", "args": ["server.js"]},
            "ai-connector": {"command": "ai-conn-mcp", "args": [], "env": {"PYTHONUTF8": "1"}},
        }
    }
    ag_mcp.write_text(json.dumps(original_mcp, indent=2), encoding="utf-8")
    ag_rule.write_text("旧规则", encoding="utf-8")

    rc = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "antigravity",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--antigravity-hooks",
            str(ag_hooks),
            "--antigravity-sidecars-dir",
            str(sidecars),
            "--mcp-config",
            str(ag_mcp),
        ]
    )
    assert rc == 0
    capsys.readouterr()
    merged_mcp = json.loads(ag_mcp.read_text(encoding="utf-8"))
    assert "other-tool" in merged_mcp["mcpServers"]
    assert (
        merged_mcp["mcpServers"]["ai-connector"]["env"]["AI_CONNECTOR_AGENT_ID"]
        == "antigravity"
    )
    assert list(ag_mcp.parent.glob("mcp_config.json.bak.*"))
    assert ag_rule.read_text(encoding="utf-8") == build_antigravity_delegation_rule()
    assert list(ag_rule.parent.glob("agent-delegation.md.bak.*"))
    merged_hooks = json.loads(ag_hooks.read_text(encoding="utf-8"))
    assert merged_hooks["ai-connector"]["enabled"] is True

    rc_dsh = main(
        [
            "setup",
            "--config",
            str(cfg_path),
            "--target",
            "deepseek-harness",
            "--channel",
            "mock",
            "--write",
            "--non-interactive",
            "--dsh-home",
            str(dsh_home),
            "--dsh-assets-dir",
            str(dsh_assets),
        ]
    )
    assert rc_dsh == 0
    out = capsys.readouterr().out
    assert "DeepSeek Harness" in out
    patch_text = (
        dsh_home / "profiles" / "desktop" / "cordis.patch.yml"
    ).read_text(encoding="utf-8")
    assert 'AI_CONNECTOR_AGENT_ID: "dsh"' in patch_text
    assert 'agentId: "dsh"' in patch_text
    adapter_text = (dsh_assets / "agent-adapter.mjs").read_text(encoding="utf-8")
    assert "buildTaskContextBlock" in adapter_text
    assert "[AI-connector 任务上下文]" in adapter_text
    autostart_text = (dsh_assets / "gateway-autostart.mjs").read_text(encoding="utf-8")
    assert "ai-connector:agent-delegation" in autostart_text
    assert "delegate_task" in autostart_text
    assert "max_children_per_parent" in autostart_text
    # DSH 自定义 Agent id 时，MCP 注入同一身份
    from ai_connector.dsh_plugin import install_dsh_plugin
    from ai_connector.setup_doctor import _looks_like_antigravity_mcp_path

    custom = install_dsh_plugin(
        dsh_home=tmp_path / "dsh_home_custom",
        assets_dir=tmp_path / "dsh_assets_custom",
        dsh_agent_id="custom-dsh-agent",
    )
    custom_patch = Path(custom["cordis_patch_path"]).read_text(encoding="utf-8")
    assert 'AI_CONNECTOR_AGENT_ID: "custom-dsh-agent"' in custom_patch
    assert custom["mcp_agent_id"] == "custom-dsh-agent"
    assert _looks_like_antigravity_mcp_path(Path("/home/u/.gemini/config/mcp_config.json"))
    assert not _looks_like_antigravity_mcp_path(Path("/home/u/.cursor/mcp.json"))


def test_multiroot_gitfolder_antigravity_launch_and_dsh_routing_isolated(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """多根 gitFolder 项目在 Antigravity 可正常过白名单启动，且不破坏 DSH 远程工作区与续聊。"""
    from ai_connector.gateway.workspace_registry import path_to_folder_uri

    base_dir = tmp_path / "codex_projects"
    ai_connector_dir = base_dir / "AI-connector"
    dsh_native_dir = base_dir / "DshNative"
    outside_dsh_dir = tmp_path / "DSH"
    ai_connector_dir.mkdir(parents=True, exist_ok=True)
    dsh_native_dir.mkdir(parents=True, exist_ok=True)
    outside_dsh_dir.mkdir(parents=True, exist_ok=True)

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    (projects_dir / "pid-ai-conn.json").write_text(
        json.dumps(
            {
                "id": "pid-ai-conn",
                "name": "AI-connector",
                "projectResources": {
                    "resources": [
                        {"gitFolder": {"folderUri": path_to_folder_uri(ai_connector_dir)}},
                        {"folderUri": path_to_folder_uri(outside_dsh_dir)},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    agents = (
        _agent("antigravity", base_dir, launcher="agy"),
        _agent("dsh", base_dir, capabilities=("code.edit", "shell.exec")),
    )
    cfg = _make_cfg(
        tmp_path,
        agents=agents,
        delegation=_delegation(default_agent="dsh", max_children=2),
        base_dir=base_dir,
        projects_dir=projects_dir,
    )
    channel = MockChannel(initially_connected=True)
    launcher = _ControlledLauncher()
    daemon = CoreGatewayDaemon(
        cfg,
        channel=channel,
        auth_token=TOKEN,
        task_launcher=launcher,
    )
    with daemon:
        client = _client(daemon)
        worker = MockAgentWorker(client, "dsh", poll_wait_seconds=0.2)
        worker.start()
        try:
            daemon.agent_task_manager.register_agent(
                "dsh",
                metadata={
                    "workspace_registry": True,
                    "workspaces": [
                        {
                            "id": "ws-dsh-native",
                            "title": "DshNative",
                            "path": str(dsh_native_dir),
                        }
                    ],
                },
            )
            channel.simulate_incoming_message(
                "/task", operator_id="ou_owner", chat_type="p2p"
            )
            panel_id, panel_card = channel.sent_raw_cards[-1]

            # 1. DSH 默认选项下应同时保留原生工作区，并正确列出 ag:pid-ai-conn（路径在白名单内）
            select_project_dsh = _find_element(panel_card, "select_project")
            assert select_project_dsh is not None
            dsh_options = {
                opt["value"]: opt["text"]["content"]
                for opt in select_project_dsh["options"]
            }
            assert "agentws:dsh:ws-dsh-native" in dsh_options
            assert "ag:pid-ai-conn" in dsh_options

            # 2. 切到 Antigravity 并在 AI-connector 多根工作区发起远程任务，必须解析为 gitFolder 主目录并成功创建
            ack_ag = channel.simulate_launcher_action(
                "select_agent",
                message_id=panel_id,
                selected_option="antigravity",
                operator_id="ou_owner",
            )
            assert ack_ag.toast_type == "success"
            ack_proj = channel.simulate_launcher_action(
                "select_project",
                message_id=panel_id,
                selected_option="pid-ai-conn",
                operator_id="ou_owner",
            )
            assert ack_proj.toast_type == "success"
            ack_submit = channel.simulate_launcher_action(
                "submit_task",
                message_id=panel_id,
                form_value={"prompt": "这是一个测试对话"},
                operator_id="ou_owner",
            )
            assert ack_submit.toast_type == "success"
            assert _wait_until(lambda: len(launcher.requests) == 1)
            assert launcher.requests[0].workspace_path.resolve() == ai_connector_dir.resolve()
            launcher.handles[0].release(
                LaunchResult(ok=True, conversation_id="conv-ag-1", response_text="完成")
            )
            assert _wait_until(
                lambda: any(
                    t.status == "completed" and t.to_agent == "antigravity"
                    for t in daemon.storage.list_agent_tasks(to_agent="antigravity", limit=10)
                )
            )

            # 3. 切回 DSH 提交任务（分别验证原生工作区和 AI-connector 项目），DSH 远程功能完全正常
            channel.simulate_incoming_message(
                "/task", operator_id="ou_owner", chat_type="p2p"
            )
            dsh_panel_id, _ = channel.sent_raw_cards[-1]
            ack_dsh_submit = channel.simulate_launcher_action(
                "submit_task",
                message_id=dsh_panel_id,
                form_value={"prompt": "验证 DSH 原生工作区任务"},
                operator_id="ou_owner",
            )
            assert ack_dsh_submit.toast_type == "success"
            assert _wait_until(
                lambda: any(
                    t.status == "completed"
                    and "验证 DSH 原生工作区任务" in (t.instruction or "")
                    for t in daemon.storage.list_agent_tasks(to_agent="dsh", limit=10)
                )
            )

            # 4. DSH 在第二工作区路径上报 Hook 完成事件时，不会误匹配到 AI-connector 主路径
            _, card_msg_id = daemon.approval_engine.submit_event_with_receipt(
                {
                    "event_id": "dsh_evt_outside_ws_001",
                    "session_id": "dsh-sess-outside-1",
                    "source": "deepseek_harness_hook",
                    "event_type": "task_completed",
                    "state": "Done",
                    "severity": "info",
                    "voice_brief": "完成。",
                    "summary": "DSH 在独立目录完成。",
                    "metadata": {"cwd": str(outside_dsh_dir), "agent_id": "dsh"},
                }
            )
            assert card_msg_id
            card_session = daemon.storage.get_card_session(card_msg_id)
            assert card_session is not None
            assert Path(card_session.workspace_path).resolve() == outside_dsh_dir.resolve()
        finally:
            worker.stop()
