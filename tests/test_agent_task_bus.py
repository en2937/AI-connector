"""多 Agent 注册中心、任务总线、Mock Worker 与持久化端到端测试。"""

from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import (
    AgentConfig,
    DelegationConfig,
    DelegationPair,
    ensure_config,
)
from ai_connector.gateway.agent_adapters import (
    AgentAdapterRegistry,
    AntigravityPushAdapter,
    MockPollingAdapter,
)
from ai_connector.gateway.agent_worker import MockAgentWorker
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.ipc_client import IPCClientError, LocalIPCClient
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.mcp.server import MCPStdioServer
from ai_connector.storage import DuplicateRecordError, SQLiteStorage

TOKEN = "agent-task-test-token"


def _agent(
    agent_id: str,
    roots: tuple[Path, ...],
    *,
    capabilities: tuple[str, ...] = (),
    delegators: tuple[str, ...] = (),
    enabled: bool = True,
) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        display_name=agent_id,
        enabled=enabled,
        capabilities=capabilities,
        workspace_roots=roots,
        allowed_delegators=delegators,
    )


def _delegation(
    *,
    default_agent: str = "a",
    pairs: tuple[tuple[str, str], ...] = (),
    max_depth: int = 1,
    timeout: int = 60,
    concurrent: int = 2,
    enabled: bool = True,
) -> DelegationConfig:
    return DelegationConfig(
        enabled=enabled,
        default_agent=default_agent,
        max_depth=max_depth,
        allowed_pairs=tuple(DelegationPair(src, dst) for src, dst in pairs),
        task_timeout_seconds=timeout,
        max_concurrent_tasks=concurrent,
    )


def _make_daemon(
    tmp_path: Path,
    tmp_config_path: Path,
    *,
    agents: tuple[AgentConfig, ...],
    delegation: DelegationConfig,
    operators: tuple[str, ...] = ("ou_op",),
) -> tuple[MockChannel, CoreGatewayDaemon]:
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "agent_state.db",
            auth_token_path=tmp_path / "gateway.token",
            sweep_interval_seconds=0.05,
        ),
        agents=agents,
        delegation=delegation,
        remote_launch=replace(
            cfg.remote_launch,
            enabled=True,
            allowed_operator_ids=operators,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    return channel, daemon


def _client(daemon: CoreGatewayDaemon, *, token: str = TOKEN) -> LocalIPCClient:
    assert daemon.ipc_port is not None
    return LocalIPCClient(
        host="127.0.0.1",
        port=daemon.ipc_port,
        auth_token=token,
        timeout=20.0,
    )


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _root_task_payload(
    ws: Path, *, instruction: str = "运行单元测试", **extra
) -> dict:
    payload = {
        "instruction": instruction,
        "operator_id": "ou_op",
        "workspace_path": str(ws),
        "session_id": "sess-agent-test",
    }
    payload.update(extra)
    return payload


def test_agent_registry_sync_list_heartbeat_and_auth(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """声明式注册表同步、心跳、描述符 Schema 与回环 Token 鉴权。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (_agent("a", (ws,), capabilities=("code.edit",)),)
    channel, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(default_agent="a"),
    )
    del channel
    with daemon:
        client = _client(daemon)
        listed = client.list_agents()
        assert [item["agent_id"] for item in listed["agents"]] == ["a"]
        descriptor_validator = make_validator("agent_descriptor.schema.json")
        for descriptor in listed["agents"]:
            descriptor_validator.validate(descriptor)
        assert listed["delegation"]["enabled"] is True
        assert listed["delegation"]["default_agent"] == "a"
        assert listed["runtime"]["a"]["status"] == "registered"

        registered = client.register_agent({"agent_id": "a", "metadata": {"pid": 1}})
        assert registered["runtime"]["status"] == "online"
        assert registered["runtime"]["last_heartbeat_at"] is not None
        heartbeat = client.heartbeat_agent({"agent_id": "a"})
        assert heartbeat["agent"]["agent_id"] == "a"

        # 未声明 Agent 一律拒绝
        with pytest.raises(IPCClientError) as unknown_exc:
            client.register_agent({"agent_id": "ghost"})
        assert "未在 [[agents]] 中声明" in str(unknown_exc.value)

        # 无鉴权/错误 Token 不能调用任务总线接口
        bad = _client(daemon, token="wrong-token")
        with pytest.raises(IPCClientError):
            bad.list_agents()


def test_mock_worker_end_to_end_root_task_events_and_card_labels(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """Mock worker 拉取→确认→事件回传任务闭环，验证幂等事件、审计与 Agent 标签卡片。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (_agent("mock-agent", (ws,), capabilities=("code.edit",)),)
    channel, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(default_agent="mock-agent"),
    )
    task_validator = make_validator("agent_task_record.schema.json")
    event_validator = make_validator("agent_task_event.schema.json")
    with daemon:
        client = _client(daemon)
        created = client.delegate_task(
            _root_task_payload(ws, instruction="完成端到端测试")
        )
        task = created["task"]
        assert created["created"] is True
        task_validator.validate(task)
        assert task["from_agent"] == "operator"
        assert task["to_agent"] == "mock-agent"
        assert task["status"] == "queued"
        assert task["state"] == "Running"

        # task_created 卡片必须带 [from → to] 标签，且不破坏既有事件卡片结构
        assert channel.sent_event_cards
        created_card = channel.sent_event_cards[-1].payload.card_payload
        fields = dict(created_card.detail_fields)
        assert fields["Agent 路由"] == "[operator → mock-agent]"
        assert "[operator → mock-agent]" in created_card.subtitle

        worker = MockAgentWorker(client, "mock-agent", poll_wait_seconds=0.2)
        worker.start()
        try:
            waited = client.wait_task(task["task_id"], wait_seconds=10, timeout=15)
        finally:
            worker.stop()
        assert waited["terminal"] is True
        final_task = waited["task"]
        task_validator.validate(final_task)
        assert final_task["status"] == "completed"
        assert final_task["state"] == "Done"
        assert final_task["finished_at"] is not None
        assert final_task["result_summary"]
        assert final_task["card_message_id"]

        # 事件幂等且按 agent_id 审计
        events = waited["events"]
        assert [e["event_type"] for e in events] == [
            "task_created",
            "task_started",
            "task_completed",
        ]
        for evt in events:
            event_validator.validate(evt)
        assert events[-1]["agent_id"] == "mock-agent"
        audit = daemon.storage.list_agent_task_events(agent_id="mock-agent")
        assert {e.event_type for e in audit} == {"task_started", "task_completed"}

        # 完成卡片带 Agent 路由标签，任务卡片映射写入 feishu_card_sessions
        completed_cards = [
            rec for rec in channel.sent_event_cards
            if rec.payload.card_payload.voice_brief.startswith("Mock worker 已完成")
        ]
        assert completed_cards
        completed_card = completed_cards[-1].payload.card_payload
        assert dict(completed_card.detail_fields)["Agent 路由"] == "[operator → mock-agent]"
        assert dict(completed_card.detail_fields)["Agent"] == "[mock-agent]"
        session = daemon.storage.get_card_session(final_task["card_message_id"])
        assert session is not None
        assert session.agent_id == "mock-agent"
        assert session.harness == "agent_delegation"


def test_long_poll_pull_wakes_on_new_task_and_cancel_flow(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """验证长轮询拉取、取消权限边界与取消事件落盘。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (
        _agent("a", (ws,)),
        _agent("b", (ws,)),
    )
    _, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(default_agent="a"),
    )
    task_validator = make_validator("agent_task_record.schema.json")
    with daemon:
        client = _client(daemon)
        box: dict = {}

        def _pull() -> None:
            box["res"] = client.pull_tasks("a", wait_seconds=5.0, max_tasks=1)

        t = threading.Thread(target=_pull)
        t.start()
        time.sleep(0.2)
        created = client.delegate_task(_root_task_payload(ws))
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert len(box["res"]["tasks"]) == 1
        task = box["res"]["tasks"][0]
        task_validator.validate(task)
        assert task["status"] == "running"

        # 非参与者 Agent 与未授权操作者均不能取消
        with pytest.raises(IPCClientError):
            client.cancel_task(task["task_id"], agent_id="b")
        wrong_op = client.delegate_task(_root_task_payload(ws))
        with pytest.raises(IPCClientError):
            client.cancel_task(wrong_op["task"]["task_id"], operator_id="ou_not_allowed")
        # 清理该排队任务，避免影响下方“已取消任务不再被拉取”的断言
        client.cancel_task(wrong_op["task"]["task_id"], operator_id="ou_op")

        cancelled = client.cancel_task(task["task_id"], operator_id="ou_op", reason="测试取消")
        task_validator.validate(cancelled["task"])
        assert cancelled["cancelled"] is True
        assert cancelled["task"]["status"] == "cancelled"
        assert cancelled["task"]["state"] == "Error"
        assert cancelled["task"]["finished_at"] is not None
        again = client.cancel_task(task["task_id"], operator_id="ou_op")
        assert again["cancelled"] is False
        assert again["already_terminal"] is True
        events = daemon.storage.list_agent_task_events(task_id=task["task_id"])
        assert events[-1].event_type == "task_cancelled"
        assert events[-1].status == "cancelled"
        # 已取消任务不再被拉取
        assert client.pull_tasks("a", wait_seconds=0.0)["tasks"] == []


def test_inflight_pull_exits_when_gateway_stops(tmp_path, tmp_config_path, monkeypatch):
    _, daemon = _make_daemon(
        tmp_path, tmp_config_path, agents=(_agent("a", (tmp_path,)),),
        delegation=_delegation(default_agent="a"),
    )
    entered = threading.Event()
    results = []
    original = daemon.storage.claim_next_agent_task

    def observe_claim(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(daemon.storage, "claim_next_agent_task", observe_claim)
    with daemon:
        def pull():
            try:
                results.append(_client(daemon).pull_tasks("a", wait_seconds=30))
            except Exception as exc:
                results.append(exc)

        thread = threading.Thread(target=pull, daemon=True)
        thread.start()
        assert entered.wait(5)
        daemon.stop()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert len(results) == 1
        assert isinstance(results[0], IPCClientError)
        assert "gateway_stopping" in str(results[0]) or "Gateway is stopping" in str(results[0])


def test_parent_child_routing_depth_cycle_and_workspace_blocks(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """父子任务继承、深度上限、环路检测、工作区越界与未授权方向阻断。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (
        _agent("a", (ws,), delegators=("b",)),
        _agent("b", (ws,), delegators=("a",)),
        _agent("c", (ws,), delegators=("b",)),
    )
    channels, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(
            default_agent="a",
            pairs=(("a", "b"), ("b", "a"), ("b", "c")),
            max_depth=2,
            concurrent=3,
        ),
    )
    del channels
    task_validator = make_validator("agent_task_record.schema.json")
    with daemon:
        client = _client(daemon)
        root = client.delegate_task(_root_task_payload(ws))["task"]
        assert client.pull_tasks("a", wait_seconds=0.0)["tasks"][0]["task_id"] == root["task_id"]

        child = client.delegate_task(
            {
                "agent_id": "a",
                "parent_task_id": root["task_id"],
                "to_agent": "b",
                "instruction": "子任务",
                "workspace_path": str(ws),
            }
        )["task"]
        task_validator.validate(child)
        assert child["depth"] == 1
        assert child["parent_task_id"] == root["task_id"]
        assert child["root_task_id"] == root["task_id"]
        assert child["operator_id"] == "ou_op"
        assert child["from_agent"] == "a"
        assert child["to_agent"] == "b"

        # 深度上限：b 再向 c 委派（depth=2）超过 max_depth? max_depth=2 允许，但 c->? 测试 depth=2 通过后再下一层
        grandchild = client.delegate_task(
            {
                "agent_id": "b",
                "parent_task_id": child["task_id"],
                "to_agent": "c",
                "instruction": "孙任务",
            }
        )["task"]
        assert grandchild["depth"] == 2
        assert grandchild["workspace_path"] == str(ws.resolve())

        # b 向 a 委派形成 A -> B -> A 环路，必须阻断
        with pytest.raises(IPCClientError) as cycle_exc:
            client.delegate_task(
                {
                    "agent_id": "b",
                    "parent_task_id": child["task_id"],
                    "to_agent": "a",
                    "instruction": "环路测试",
                }
            )
        assert "环路" in str(cycle_exc.value)

        # 未授权方向：a 直接向 c 委派不在 allowed_pairs
        with pytest.raises(IPCClientError) as direction_exc:
            client.delegate_task(
                {
                    "agent_id": "a",
                    "parent_task_id": root["task_id"],
                    "to_agent": "c",
                    "instruction": "越权方向",
                }
            )
        assert "未授权的委派方向" in str(direction_exc.value)

        # 工作区越界（路径穿越/根目录外）必须阻断
        with pytest.raises(IPCClientError) as ws_exc:
            client.delegate_task(
                _root_task_payload(tmp_path, instruction="越界工作区")
            )
        assert "workspace" in str(ws_exc.value).lower() or "工作区" in str(ws_exc.value)

        # 根任务操作者不在白名单
        with pytest.raises(IPCClientError) as op_exc:
            client.delegate_task(
                _root_task_payload(ws, operator_id="ou_other")
            )
        assert "白名单" in str(op_exc.value)

        # 非父任务执行者不能创建子任务
        with pytest.raises(IPCClientError):
            client.delegate_task(
                {
                    "agent_id": "b",
                    "parent_task_id": root["task_id"],
                    "to_agent": "b",
                    "instruction": "伪造父任务执行者",
                }
            )


def test_depth_exceeded_and_duplicate_event_idempotency(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """max_depth=1 时孙任务被拒绝；重复 event_id 幂等且终态后追加新事件被拒绝。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (
        _agent("a", (ws,), delegators=("b",)),
        _agent("b", (ws,), delegators=("a",)),
    )
    _, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(
            default_agent="a",
            pairs=(("a", "b"), ("b", "a")),
            max_depth=1,
            concurrent=3,
        ),
    )
    event_validator = make_validator("agent_task_event.schema.json")
    with daemon:
        client = _client(daemon)
        root = client.delegate_task(_root_task_payload(ws))["task"]
        client.pull_tasks("a", wait_seconds=0.0)
        child = client.delegate_task(
            {
                "agent_id": "a",
                "parent_task_id": root["task_id"],
                "to_agent": "b",
                "instruction": "深度 1 子任务",
            }
        )["task"]
        with pytest.raises(IPCClientError) as depth_exc:
            client.delegate_task(
                {
                    "agent_id": "b",
                    "parent_task_id": child["task_id"],
                    "to_agent": "a",
                    "instruction": "超深度孙任务",
                }
            )
        assert "深度" in str(depth_exc.value)

        # 重复事件（同 task/to_agent）幂等
        client.pull_tasks("b", wait_seconds=0.0)
        event_frame = {
            "event_id": "evt_dup_progress",
            "event_type": "task_progress",
            "agent_id": "b",
            "severity": "info",
            "voice_brief": "子任务执行中。",
            "summary": "进度更新",
        }
        first = client.submit_task_event(child["task_id"], event_frame)
        second = client.submit_task_event(child["task_id"], event_frame)
        assert first["duplicate"] is False
        assert second["duplicate"] is True
        event_validator.validate(first["event"])
        assert first["event"]["event_id"] == "evt_dup_progress"
        events = daemon.storage.list_agent_task_events(task_id=child["task_id"])
        assert sum(1 for e in events if e.event_id == "evt_dup_progress") == 1

        completed_frame = {
            "event_id": "evt_complete_once",
            "event_type": "task_completed",
            "agent_id": "b",
            "severity": "info",
            "voice_brief": "子任务完成。",
            "summary": "完成",
            "result_summary": "子任务结果",
        }
        done = client.submit_task_event(child["task_id"], completed_frame)
        assert done["task"]["status"] == "completed"
        assert done["task"]["result_summary"] == "子任务结果"
        # 已终结后重放同一 event_id 仍幂等；但新事件必须拒绝
        replay = client.submit_task_event(child["task_id"], completed_frame)
        assert replay["duplicate"] is True
        with pytest.raises(IPCClientError):
            client.submit_task_event(
                child["task_id"],
                {"event_id": "evt_after_terminal", "event_type": "task_progress", "agent_id": "b"},
            )


def test_concurrency_limit_and_timeout_fail_closed(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """并发上限只允许领取一个任务；超时任务转为 timeout/Error 并投影事件。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (_agent("a", (ws,)),)
    _, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(
            default_agent="a", max_depth=1, timeout=60, concurrent=1
        ),
    )
    task_validator = make_validator("agent_task_record.schema.json")
    with daemon:
        client = _client(daemon)
        t1 = client.delegate_task(_root_task_payload(ws, instruction="任务1"))["task"]
        t2 = client.delegate_task(_root_task_payload(ws, instruction="任务2"))["task"]
        pulled = client.pull_tasks("a", wait_seconds=0.0, max_tasks=2)["tasks"]
        assert len(pulled) == 1
        assert pulled[0]["task_id"] == t1["task_id"]
        assert client.pull_tasks("a", wait_seconds=0.0, max_tasks=1)["tasks"] == []

        done = client.submit_task_event(
            t1["task_id"],
            {
                "event_id": "evt_finish_t1",
                "event_type": "task_completed",
                "agent_id": "a",
                "voice_brief": "任务一完成。",
            },
        )
        assert done["task"]["status"] == "completed"
        pulled2 = client.pull_tasks("a", wait_seconds=0.0, max_tasks=1)["tasks"]
        assert [t["task_id"] for t in pulled2] == [t2["task_id"]]

        # 第二任务超时 1 秒，后台扫描必须转 timeout/Error
        short = client.delegate_task(
            _root_task_payload(ws, instruction="短超时任务", timeout_seconds=1)
        )["task"]
        waited = client.wait_task(short["task_id"], wait_seconds=5.0, timeout=10.0)
        task_validator.validate(waited["task"])
        assert waited["task"]["status"] == "timeout"
        assert waited["task"]["state"] == "Error"
        assert waited["task"]["error"]["code"] == "task_timeout_fail_closed"
        assert waited["task"]["error"]["fail_closed"] is True
        timeout_evts = [
            e for e in waited["events"] if e["event_type"] == "task_timeout"
        ]
        assert timeout_evts and timeout_evts[0]["agent_id"] == "gateway"


def test_restart_recovery_keeps_tasks_events_and_queued_work(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """网关重启后任务、事件、运行中/排队状态保持并可继续领取执行。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (_agent("a", (ws,)),)
    delegation = _delegation(default_agent="a", timeout=60, concurrent=2)
    task_validator = make_validator("agent_task_record.schema.json")
    _, daemon1 = _make_daemon(
        tmp_path, tmp_config_path, agents=agents, delegation=delegation
    )
    with daemon1:
        client = _client(daemon1)
        running = client.delegate_task(_root_task_payload(ws, instruction="运行中"))["task"]
        queued = client.delegate_task(_root_task_payload(ws, instruction="排队中"))["task"]
        client.pull_tasks("a", wait_seconds=0.0)
        client.submit_task_event(
            running["task_id"],
            {
                "event_id": "evt_restart_progress",
                "event_type": "task_progress",
                "agent_id": "a",
                "voice_brief": "重启前进度。",
            },
        )

    channel2, daemon2 = _make_daemon(
        tmp_path, tmp_config_path, agents=agents, delegation=delegation
    )
    del channel2
    with daemon2:
        client2 = _client(daemon2)
        persisted = client2.get_task(queued["task_id"])
        task_validator.validate(persisted["task"])
        assert persisted["task"]["status"] == "queued"
        old_running = client2.get_task(running["task_id"])
        assert old_running["task"]["status"] == "running"
        assert any(e["event_id"] == "evt_restart_progress" for e in old_running["events"])
        # 排队任务重启后可领取，运行中任务事件仍可继续回传
        pulled = client2.pull_tasks("a", wait_seconds=0.0)["tasks"]
        assert [t["task_id"] for t in pulled] == [queued["task_id"]]
        finish = client2.submit_task_event(
            running["task_id"],
            {
                "event_id": "evt_restart_complete",
                "event_type": "task_completed",
                "agent_id": "a",
                "voice_brief": "恢复后完成。",
            },
        )
        assert finish["task"]["status"] == "completed"


def test_delegation_disabled_and_agent_cannot_approve_l3(
    tmp_path: Path, tmp_config_path: Path, make_validator
) -> None:
    """delegation.enabled=false 时任务总线 Fail-Closed；Agent 身份不得提交 L3 审批决策。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (_agent("a", (ws,)),)
    disabled_delegation = _delegation(default_agent="a", enabled=False)
    _, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=disabled_delegation,
    )
    with daemon:
        client = _client(daemon)
        with pytest.raises(IPCClientError) as disabled_exc:
            client.delegate_task(_root_task_payload(ws))
        assert "尚未开启" in str(disabled_exc.value)

    # 使用独立数据库验证 L3 Agent 来源审批只能由人类决策
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "approval_state.db",
            auth_token_path=tmp_path / "gateway.token",
            sweep_interval_seconds=0.05,
        ),
        agents=agents,
        delegation=_delegation(default_agent="a"),
        remote_launch=replace(cfg.remote_launch, enabled=True, allowed_operator_ids=("ou_op",)),
    )
    channel = MockChannel(initially_connected=True)
    daemon2 = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    with daemon2:
        client2 = _client(daemon2)
        session_id = "sess-agent-l3"
        tool_input = {"command": "rm -rf checkpoints/tmp"}
        plan_hash = compute_approval_plan_hash(
            session_id=session_id,
            tool_name="Bash",
            tool_input=tool_input,
            cwd=str(ws),
        )
        pending = client2.request_approval(
            {
                "protocol_version": "1.0",
                "frame_type": "approval_request",
                "request_id": "apr-agent-l3",
                "session_id": session_id,
                "source": "mcp_server",
                "timestamp": "2026-12-15T10:00:00Z",
                "tool_name": "Bash",
                "tool_input": tool_input,
                "plan_hash": plan_hash,
                "risk_level": "L3",
                "timeout_seconds": 30,
                "fail_closed": True,
                "context": {"cwd": str(ws), "agent_id": "a"},
            },
            wait=False,
        )
        assert pending["status"] == "pending"
        with pytest.raises(IPCClientError) as agent_approve_exc:
            client2.submit_decision(
                "apr-agent-l3",
                {
                    "behavior": "allow",
                    "plan_hash": plan_hash,
                    "agent_id": "a",
                    "decided_by": "human_mobile",
                },
            )
        assert "agent_cannot_approve" in str(agent_approve_exc.value)
        stored = daemon2.storage.get_approval("apr-agent-l3")
        assert stored is not None and stored.request.status == "pending"
        # 人类（无 agent_id）可以正常批准
        decision = client2.submit_decision(
            "apr-agent-l3",
            {
                "behavior": "allow",
                "plan_hash": plan_hash,
                "decided_by": "human_cli",
            },
        )
        assert decision["behavior"] == "allow"


def test_mcp_new_tools_with_agent_env_and_legacy_compat(
    tmp_path: Path, tmp_config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP 读取 AI_CONNECTOR_AGENT_ID 写入调用者身份，并支持新任务工具。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    agents = (_agent("a", (ws,), capabilities=("code.edit",)),)
    _, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(default_agent="a"),
    )
    with daemon:
        client = _client(daemon)
        server = MCPStdioServer(
            client,
            in_stream=io.BytesIO(),
            out_stream=io.BytesIO(),
        )
        monkeypatch.setenv("AI_CONNECTOR_AGENT_ID", "a")

        def _call(req_id: int, name: str, arguments: dict) -> dict:
            resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
            )
            assert resp is not None
            assert "result" in resp
            assert resp["result"]["isError"] is False
            return json.loads(resp["result"]["content"][0]["text"])

        agents_res = _call(1, "list_agents", {})
        assert [item["agent_id"] for item in agents_res["agents"]] == ["a"]

        delegated = _call(
            2,
            "delegate_task",
            {
                "instruction": "MCP 委派任务",
                "workspace_path": str(ws),
                "operator_id": "ou_op",
            },
        )
        task = delegated["task"]
        assert task["from_agent"] == "a"
        assert task["to_agent"] == "a"
        status = _call(3, "get_task_status", {"task_id": task["task_id"]})
        assert status["task"]["task_id"] == task["task_id"]

        worker = MockAgentWorker(client, "a", poll_wait_seconds=0.2)
        worker.start()
        try:
            waited = _call(
                4,
                "wait_task",
                {"task_id": task["task_id"], "wait_seconds": 10},
            )
        finally:
            worker.stop()
        assert waited["terminal"] is True
        assert waited["task"]["status"] == "completed"

        to_cancel = _call(
            5,
            "delegate_task",
            {
                "instruction": "MCP 取消任务",
                "workspace_path": str(ws),
                "operator_id": "ou_op",
            },
        )["task"]
        cancelled = _call(
            6,
            "cancel_task",
            {"task_id": to_cancel["task_id"], "reason": "MCP 取消"},
        )
        assert cancelled["cancelled"] is True
        assert cancelled["task"]["status"] == "cancelled"

        # 未设置 AI_CONNECTOR_AGENT_ID 时旧工具仍保持兼容（不注入 agent_id）
        monkeypatch.delenv("AI_CONNECTOR_AGENT_ID", raising=False)
        notify_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "notify_progress",
                    "arguments": {
                        "session_id": "sess-legacy-agent",
                        "state": "Running",
                        "event_type": "progress_update",
                        "voice_brief": "旧工具兼容性验证。",
                    },
                },
            }
        )
        assert notify_resp is not None
        assert notify_resp["result"]["isError"] is False
        evts = daemon.storage.list_events(session_id="sess-legacy-agent")
        assert len(evts) == 1
        assert "agent_id" not in evts[0].metadata


def test_mcp_existing_tools_inject_agent_id_into_events_artifacts_and_approvals(
    tmp_path: Path, tmp_config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """设置 AI_CONNECTOR_AGENT_ID 后，既有 MCP 工具把 agent_id 写入事件/附件/审批上下文。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    report = ws / "report.txt"
    report.write_text("val_acc=0.9\n", encoding="utf-8")
    agents = (_agent("a", (ws,), capabilities=("code.edit",)),)
    channel, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=agents,
        delegation=_delegation(default_agent="a"),
    )
    with daemon:
        client = _client(daemon)
        monkeypatch.chdir(ws)
        server = MCPStdioServer(
            client,
            in_stream=io.BytesIO(),
            out_stream=io.BytesIO(),
        )
        monkeypatch.setenv("AI_CONNECTOR_AGENT_ID", "a")

        notify_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "notify_progress",
                    "arguments": {
                        "session_id": "sess-agent-notify",
                        "state": "Running",
                        "event_type": "progress_update",
                        "voice_brief": "带 Agent 身份的事件。",
                    },
                },
            }
        )
        assert notify_resp is not None and notify_resp["result"]["isError"] is False
        notify_evts = daemon.storage.list_events(session_id="sess-agent-notify")
        assert notify_evts[0].metadata["agent_id"] == "a"

        artifact_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "send_artifact",
                    "arguments": {
                        "session_id": "sess-agent-artifact",
                        "cwd": str(ws),
                        "paths": [str(report)],
                        "caption": "测试报告",
                    },
                },
            }
        )
        assert artifact_resp is not None and artifact_resp["result"]["isError"] is False
        artifact_evts = daemon.storage.list_events(session_id="sess-agent-artifact")
        assert artifact_evts and artifact_evts[0].metadata["agent_id"] == "a"

        decision_box: dict = {}

        def _ask_human() -> None:
            decision_box["resp"] = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "request_remote_decision",
                        "arguments": {
                            "session_id": "sess-agent-approval",
                            "action_summary": "Agent 请求人类确认操作",
                            "voice_brief": "请确认本次操作。",
                            "timeout_seconds": 10,
                            "cwd": str(ws),
                        },
                    },
                }
            )

        worker_thread = threading.Thread(target=_ask_human)
        worker_thread.start()
        assert _wait_until(lambda: bool(channel.sent_approval_cards), timeout=4.0)
        card = channel.sent_approval_cards[-1]
        assert card.approval_id is not None
        stored = daemon.storage.get_approval(card.approval_id)
        assert stored is not None
        assert stored.request.context["agent_id"] == "a"
        card_fields = dict(card.payload.card_payload.detail_fields)
        assert card_fields["Agent"] == "[a]"
        # 即使来自 Agent 上下文，也只能由模拟人类按钮批准
        channel.simulate_button_click(card.approval_id, action="allow")
        worker_thread.join(timeout=8.0)
        assert not worker_thread.is_alive()
        assert decision_box["resp"] is not None
        decision_data = json.loads(
            decision_box["resp"]["result"]["content"][0]["text"]
        )
        assert decision_data["behavior"] == "allow"


def test_sqlite_agent_migration_columns_unique_and_card_session_fields(
    tmp_db_path: Path, tmp_path: Path
) -> None:
    """旧库幂等迁移、任务表关键列/索引/唯一约束与卡片会话 agent_id/channel_account。"""
    conn = sqlite3.connect(str(tmp_db_path))
    conn.execute(
        """
        CREATE TABLE feishu_card_sessions (
            message_id TEXT PRIMARY KEY,
            card_kind TEXT NOT NULL,
            project_id TEXT,
            project_name TEXT,
            workspace_path TEXT,
            conversation_id TEXT,
            conversation_title TEXT,
            mode TEXT NOT NULL DEFAULT 'default',
            task_id TEXT,
            operator_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO feishu_card_sessions (
            message_id, card_kind, workspace_path, mode, task_id,
            operator_id, created_at, updated_at
        ) VALUES ('om_old', 'task_result', '/ws', 'default', 't0',
                  'ou_op', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z')
        """
    )
    conn.commit()
    conn.close()

    with SQLiteStorage(tmp_db_path) as storage:
        storage.initialize()
        legacy = storage.get_card_session("om_old")
        assert legacy is not None
        assert legacy.harness == "antigravity"
        assert legacy.agent_id is None
        assert legacy.channel_account is None
        saved = storage.upsert_card_session(
            {
                "message_id": "om_new",
                "card_kind": "task_result",
                "workspace_path": "/ws",
                "task_id": "t1",
                "operator_id": "ou_op",
                "agent_id": "a",
                "channel_account": "chat_1",
                "harness": "agent_delegation",
            }
        )
        assert saved.agent_id == "a"
        assert saved.channel_account == "chat_1"
        storage.initialize()
        assert storage.get_card_session("om_new").agent_id == "a"

        task_columns = {
            row["name"]
            for row in storage._conn.execute("PRAGMA table_info(agent_tasks)").fetchall()
        }
        for required in (
            "task_id",
            "parent_task_id",
            "root_task_id",
            "from_agent",
            "to_agent",
            "operator_id",
            "workspace_path",
            "status",
            "depth",
            "session_id",
            "card_message_id",
        ):
            assert required in task_columns
        indexes = {
            row["name"]
            for row in storage._conn.execute("PRAGMA index_list(agent_tasks)").fetchall()
        }
        assert "idx_agent_tasks_queue" in indexes
        assert "idx_agent_tasks_root" in indexes
        # 同一 from_agent 下 client_request_id 唯一
        base_task = {
            "task_id": "task_unique_1",
            "parent_task_id": None,
            "root_task_id": "task_unique_1",
            "from_agent": "operator",
            "to_agent": "a",
            "operator_id": "ou_op",
            "workspace_path": str(tmp_path),
            "depth": 0,
            "timeout_seconds": 30,
            "session_id": "sess",
            "client_request_id": "req-1",
        }
        storage.create_agent_task(base_task)
        with pytest.raises(DuplicateRecordError):
            storage.create_agent_task({**base_task, "task_id": "task_unique_2", "root_task_id": "task_unique_2"})


def test_worker_adapter_protocol_and_registry_extension(tmp_path: Path) -> None:
    """Adapter 抽象包装 Mock 与 Antigravity 推送桥，并预留第三个 Agent 注册入口。"""
    client = LocalIPCClient(host="127.0.0.1", port=1, auth_token="x", timeout=0.5)
    worker = MockAgentWorker(client, "mock-agent")
    mock_adapter = MockPollingAdapter(worker)
    assert mock_adapter.transport == "polling"
    assert mock_adapter.describe()["protocol"] == "local_loopback_ipc_long_poll"

    push_adapter = AntigravityPushAdapter(remote_task_manager=None)
    assert push_adapter.transport == "push"
    assert push_adapter.describe()["existing_push_bridge"] is True

    registry = AgentAdapterRegistry()
    registry.register_factory("mock_polling", lambda **kw: MockPollingAdapter(MockAgentWorker(**kw)))
    registry.register_factory("antigravity_push", AntigravityPushAdapter)
    created = registry.create(
        "mock_polling",
        ipc_client=client,
        agent_id="third-agent",
    )
    assert created.agent_id == "third-agent"
    assert registry.get("third-agent") is created
    assert "mock_polling" in registry.list_factory_kinds()
    # 未注册类型 Fail-Closed
    with pytest.raises(ValueError):
        registry.create("unknown-adapter")


def test_suppress_card_metadata_keeps_audit_and_prevents_duplicate_push(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """接入层声明 suppress_card/suppress_card_projection 时只落盘审计、不重复推卡。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(
        tmp_path,
        tmp_config_path,
        agents=(_agent("a", (ws,)),),
        delegation=_delegation(default_agent="a"),
    )
    with daemon:
        client = _client(daemon)
        quiet = client.send_event(
            {
                "event_id": "evt_quiet_001",
                "session_id": "sess_quiet",
                "source": "deepseek_harness_hook",
                "event_type": "session_started",
                "state": "Running",
                "severity": "info",
                "voice_brief": "静默会话开始。",
                "summary": "中间态事件只落盘",
                "metadata": {"suppress_card": True},
            }
        )
        assert quiet["event_id"] == "evt_quiet_001"
        assert channel.sent_event_cards == []
        loud = client.send_event(
            {
                "event_id": "evt_loud_001",
                "session_id": "sess_quiet",
                "source": "deepseek_harness_hook",
                "event_type": "task_completed",
                "state": "Done",
                "severity": "info",
                "voice_brief": "任务完成。",
                "summary": "终态事件正常推卡",
            }
        )
        assert loud["event_id"] == "evt_loud_001"
        assert len(channel.sent_event_cards) == 1
        records = daemon.storage.list_events(session_id="sess_quiet", limit=10)
        assert {r.event_id for r in records} == {"evt_quiet_001", "evt_loud_001"}

        created = client.delegate_task(_root_task_payload(ws))
        task_id = created["task"]["task_id"]
        cards_before = len(channel.sent_event_cards)
        client.ack_task(task_id, "a")
        client.submit_task_event(
            task_id,
            {
                "event_id": "evt_task_start_suppressed",
                "event_type": "task_started",
                "agent_id": "a",
                "severity": "info",
                "voice_brief": "任务开始。",
                "summary": "任务开始",
                "metadata": {"suppress_card_projection": True},
            },
        )
        assert len(channel.sent_event_cards) == cards_before
        client.submit_task_event(
            task_id,
            {
                "event_id": "evt_task_done_suppressed",
                "event_type": "task_completed",
                "agent_id": "a",
                "severity": "info",
                "voice_brief": "任务完成。",
                "summary": "任务完成",
                "result_summary": "任务完成",
                "metadata": {"suppress_card_projection": True},
            },
        )
        assert len(channel.sent_event_cards) == cards_before
        final_task = client.get_task(task_id)["task"]
        assert final_task["status"] == "completed"
        task_events = daemon.storage.list_agent_task_events(task_id=task_id)
        assert [e.event_type for e in task_events] == [
            "task_created",
            "task_started",
            "task_completed",
        ]
