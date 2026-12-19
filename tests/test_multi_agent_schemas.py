"""多 Agent 跨语言 JSON Schema 契约（AgentDescriptor / DelegationRequest / TaskRecord / TaskEvent）测试。"""

from __future__ import annotations

import copy

import pytest
from jsonschema import ValidationError

from ai_connector.protocol import (
    AGENT_TASK_STATUS_TO_STATE,
    AgentState,
    AgentTaskEventType,
    AgentTaskStatus,
    SourceKind,
    load_schema,
)

VALID_HASH = "sha256:" + ("b" * 64)


def _agent_descriptor() -> dict:
    return {
        "protocol_version": "1.0",
        "agent_id": "deepseek-harness",
        "display_name": "DeepSeek Harness",
        "enabled": True,
        "capabilities": ["code.edit", "shell.exec"],
        "workspace_roots": ["/workspace/ai"],
        "allowed_delegators": ["claude-code"],
        "remote_launch": {
            "enabled": False,
            "launcher": "auto",
            "binary": "",
            "args": [],
            "default_mode": "default",
            "task_timeout_seconds": 1800,
            "max_concurrent_tasks": 1,
        },
    }


def test_codex_descriptor_and_registration(make_validator) -> None:
    """验证新启动方式与本地登记合同，同时拒绝隐藏字段和非法线程标识。"""
    descriptor = _agent_descriptor()
    descriptor["agent_id"] = "codex"
    descriptor["remote_launch"]["launcher"] = "codex_app_server"
    make_validator("agent_descriptor.schema.json").validate(descriptor)
    registration = make_validator("codex_thread_registration.schema.json")
    body = {"thread_id": "01a281ef-15c5-71a3-9046-9f236bead6aa",
            "workspace_path": "D:/isolated-workspace", "operator_id": "ou_operator_001"}
    registration.validate(body)
    for invalid in ({**body, "thread_id": "../../another-thread"}, {**body, "agent_id": "codex"}):
        with pytest.raises(ValidationError):
            registration.validate(invalid)


def _delegation_request(**overrides) -> dict:
    payload = {
        "protocol_version": "1.0",
        "task_id": "task-002",
        "parent_task_id": "task-001",
        "root_task_id": "task-001",
        "from_agent": "claude-code",
        "to_agent": "deepseek-harness",
        "operator_id": "ou_operator_001",
        "workspace_path": "/workspace/ai",
        "depth": 1,
        "instruction": "运行单元测试并汇报结果",
        "timeout_seconds": 300,
        "created_at": "2026-12-15T10:00:00Z",
    }
    payload.update(overrides)
    return payload


def _task_record(**overrides) -> dict:
    payload = {
        "protocol_version": "1.0",
        "task_id": "task-001",
        "parent_task_id": None,
        "root_task_id": "task-001",
        "from_agent": "claude-code",
        "to_agent": "deepseek-harness",
        "operator_id": "ou_operator_001",
        "workspace_path": "/workspace/ai",
        "status": "running",
        "state": "Running",
        "depth": 0,
        "created_at": "2026-12-15T10:00:00Z",
        "updated_at": "2026-12-15T10:00:05Z",
        "started_at": "2026-12-15T10:00:01Z",
    }
    payload.update(overrides)
    return payload


def _task_event(**overrides) -> dict:
    payload = {
        "protocol_version": "1.0",
        "event_id": "evt-001",
        "event_type": "task_progress",
        "task_id": "task-001",
        "parent_task_id": None,
        "root_task_id": "task-001",
        "from_agent": "claude-code",
        "to_agent": "deepseek-harness",
        "operator_id": "ou_operator_001",
        "workspace_path": "/workspace/ai",
        "status": "running",
        "state": "Running",
        "depth": 0,
        "timestamp": "2026-12-15T10:00:05Z",
        "source": "agent_delegation",
        "severity": "info",
        "voice_brief": "任务正在执行单元测试。",
    }
    payload.update(overrides)
    return payload


def test_common_agent_defs_and_source_kind_frozen() -> None:
    """公共类型定义应完整冻结，source_kind 追加 agent_delegation 且不破坏旧值。"""
    common = load_schema("common")
    defs = common["$defs"]
    for key in (
        "agent_id",
        "task_id",
        "workspace_path",
        "agent_capability",
        "agent_task_status",
        "task_error",
    ):
        assert key in defs
    assert "agent_delegation" in defs["source_kind"]["enum"]
    assert "claude_code_hook" in defs["source_kind"]["enum"]
    assert SourceKind.AGENT_DELEGATION.value == "agent_delegation"
    assert set(defs["agent_task_status"]["enum"]) == {s.value for s in AgentTaskStatus}
    assert {e.value for e in AgentTaskEventType} <= {
        "task_created",
        "task_started",
        "task_progress",
        "task_waiting_approval",
        "task_completed",
        "task_failed",
        "task_cancelled",
        "task_timeout",
    }


def test_agent_descriptor_valid_and_invalid(make_validator) -> None:
    """AgentDescriptor 正向用例与边界违规拒绝用例。"""
    validator = make_validator("agent_descriptor.schema.json")
    valid = _agent_descriptor()
    validator.validate(valid)

    # 可省略可选字段；空数组表示 Fail-Closed 默认
    minimal = {
        "protocol_version": "1.0",
        "agent_id": "claude-code",
        "display_name": "Claude Code",
        "enabled": False,
        "capabilities": [],
        "workspace_roots": [],
        "allowed_delegators": [],
    }
    validator.validate(minimal)

    invalid_cases = []
    bad = copy.deepcopy(valid)
    del bad["display_name"]
    invalid_cases.append(bad)
    invalid_cases.append(dict(valid, agent_id="bad agent id"))
    invalid_cases.append(dict(valid, enabled="yes"))
    invalid_cases.append(dict(valid, capabilities=["Code.Edit"]))
    invalid_cases.append(dict(valid, capabilities=["code.edit", "code.edit"]))
    invalid_cases.append(dict(valid, workspace_roots=[123]))
    invalid_cases.append(dict(valid, allowed_delegators=["bad id"]))
    invalid_cases.append(dict(valid, token="plain-text"))
    bad_remote = copy.deepcopy(valid)
    bad_remote["remote_launch"]["api_key"] = "sk-xxx"
    invalid_cases.append(bad_remote)
    bad_launcher = copy.deepcopy(valid)
    bad_launcher["remote_launch"]["launcher"] = "bogus"
    invalid_cases.append(bad_launcher)
    for case in invalid_cases:
        with pytest.raises(ValidationError):
            validator.validate(case)


def test_delegation_request_valid_and_invariants(make_validator) -> None:
    """DelegationRequest / TaskEnvelope 正反用例与深度-父任务不变量。"""
    validator = make_validator("delegation_request.schema.json")
    child = _delegation_request()
    validator.validate(child)

    root = _delegation_request(
        task_id="task-001",
        parent_task_id=None,
        root_task_id="task-001",
        from_agent="operator",
        depth=0,
        required_capabilities=["shell.exec"],
        context={"note": "根任务"},
    )
    validator.validate(root)

    invalid_cases = []
    # depth=0 必须 parent_task_id=null
    invalid_cases.append(dict(root, parent_task_id="task-000"))
    # depth>=1 必须提供 parent_task_id
    invalid_cases.append(dict(child, parent_task_id=None))
    invalid_cases.append(dict(child, depth=-1))
    invalid_cases.append(dict(child, depth=9))
    invalid_cases.append(dict(child, timeout_seconds=0))
    invalid_cases.append(dict(child, instruction=""))
    invalid_cases.append(dict(child, operator_id=""))
    invalid_cases.append(dict(child, from_agent="bad agent"))
    invalid_cases.append(dict(child, root_task_id="bad id"))
    invalid_cases.append(dict(child, created_at="2026-12-15 10:00:00"))
    invalid_cases.append(dict(child, required_capabilities=["Code.Edit"]))
    invalid_cases.append(dict(child, token="plain-text"))
    for case in invalid_cases:
        with pytest.raises(ValidationError):
            validator.validate(case)


def test_agent_task_record_status_state_mapping_and_errors(make_validator) -> None:
    """AgentTaskRecord 正反用例：status/state 固定映射、错误与时间戳约束。"""
    validator = make_validator("agent_task_record.schema.json")
    running = _task_record()
    validator.validate(running)

    # 每个生命周期状态均应映射到统一的 4 态状态机
    expected_state = {
        AgentTaskStatus.QUEUED: AgentState.RUNNING,
        AgentTaskStatus.RUNNING: AgentState.RUNNING,
        AgentTaskStatus.WAITING_APPROVAL: AgentState.NEED_APPROVAL,
        AgentTaskStatus.COMPLETED: AgentState.DONE,
        AgentTaskStatus.FAILED: AgentState.ERROR,
        AgentTaskStatus.CANCELLED: AgentState.ERROR,
        AgentTaskStatus.TIMEOUT: AgentState.ERROR,
    }
    assert expected_state == AGENT_TASK_STATUS_TO_STATE
    for status, state in expected_state.items():
        payload = _task_record(status=status.value, state=state.value)
        if status in {AgentTaskStatus.COMPLETED, AgentTaskStatus.FAILED, AgentTaskStatus.CANCELLED, AgentTaskStatus.TIMEOUT}:
            payload["finished_at"] = "2026-12-15T10:05:00Z"
        if status is AgentTaskStatus.WAITING_APPROVAL:
            payload["approval_request_id"] = "req-001"
        if status in {AgentTaskStatus.FAILED, AgentTaskStatus.TIMEOUT}:
            payload["error"] = {
                "code": "timeout_fail_closed",
                "message": "任务超时已安全中止",
                "fail_closed": True,
            }
        validator.validate(payload)

    invalid_cases = []
    invalid_cases.append(_task_record(state="Done"))
    invalid_cases.append(_task_record(status="waiting_approval", state="NeedApproval"))
    invalid_cases.append(
        _task_record(
            status="failed",
            state="Error",
            finished_at="2026-12-15T10:05:00Z",
        )
    )
    invalid_cases.append(
        _task_record(
            status="failed",
            state="Error",
            error={"code": "Timeout", "message": "x"},
            finished_at="2026-12-15T10:05:00Z",
        )
    )
    invalid_cases.append(
        _task_record(
            status="completed",
            state="Done",
            finished_at="2026-12-15T10:05:00Z",
            error={"code": "timeout_fail_closed", "message": "不应同时带错误"},
        )
    )
    invalid_cases.append(_task_record(depth=0, parent_task_id="task-000"))
    invalid_cases.append(_task_record(depth=1, parent_task_id=None))
    invalid_cases.append(_task_record(status="done"))
    invalid_cases.append(_task_record(unknown_field="x"))
    invalid_cases.append(_task_record(parent_task_id=123))
    for case in invalid_cases:
        with pytest.raises(ValidationError):
            validator.validate(case)


def test_agent_task_event_lifecycle_invariants(make_validator) -> None:
    """AgentTaskEvent 事件类型与状态/审批/错误关联不变量。"""
    validator = make_validator("agent_task_event.schema.json")
    progress = _task_event()
    validator.validate(progress)

    waiting = _task_event(
        event_type="task_waiting_approval",
        status="waiting_approval",
        state="NeedApproval",
        approval_request_id="req-001",
        severity="warning",
        voice_brief="等待人类审批 L3 操作。",
    )
    validator.validate(waiting)

    completed = _task_event(
        event_type="task_completed",
        status="completed",
        state="Done",
        severity="info",
        summary="任务已完成",
    )
    validator.validate(completed)

    failed = _task_event(
        event_type="task_failed",
        status="failed",
        state="Error",
        severity="error",
        error={"code": "policy_denied", "message": "未授权的委派方向"},
    )
    validator.validate(failed)

    timeout = _task_event(
        event_type="task_timeout",
        status="timeout",
        state="Error",
        severity="critical",
        error={"code": "timeout_fail_closed", "message": "任务超时", "fail_closed": True},
    )
    validator.validate(timeout)

    invalid_cases = []
    # waiting_approval 必须关联既有审批请求
    invalid_cases.append(dict(waiting, approval_request_id=None))
    # task_failed / task_timeout 必须携带错误信息
    bad_failed = dict(failed)
    del bad_failed["error"]
    invalid_cases.append(bad_failed)
    invalid_cases.append(dict(timeout, error={"code": "Timeout", "message": "x"}))
    # event_type 与 status/state 必须一致
    invalid_cases.append(dict(completed, status="running", state="Running"))
    invalid_cases.append(dict(failed, error={"code": "policy_denied", "message": "x"}, state="Running"))
    # 深度父子不变量
    invalid_cases.append(dict(progress, depth=1, parent_task_id=None))
    # 统一字段约束
    invalid_cases.append(dict(progress, source="bogus"))
    invalid_cases.append(dict(progress, severity="fatal"))
    invalid_cases.append(dict(progress, voice_brief="一" * 41))
    invalid_cases.append(dict(progress, event_type="task_unknown"))
    invalid_cases.append(dict(progress, timestamp="2026-12-15 10:00:00"))
    invalid_cases.append(dict(progress, unknown_field="x"))
    for case in invalid_cases:
        with pytest.raises(ValidationError):
            validator.validate(case)


def test_existing_event_and_approval_frames_accept_optional_task_fields(make_validator) -> None:
    """既有 Event / Approval 帧仍合法，并可携带可选多 Agent 任务关联字段。"""
    event_validator = make_validator("ipc_event_notification.schema.json")
    frame_validator = make_validator("ipc_frame.schema.json")
    approval_validator = make_validator("ipc_approval_request.schema.json")

    event = {
        "protocol_version": "1.0",
        "frame_type": "event_notification",
        "event_id": "evt-task-001",
        "session_id": "sess-task-001",
        "source": "agent_delegation",
        "event_type": "task_completed",
        "state": "Done",
        "severity": "info",
        "timestamp": "2026-12-15T10:05:00Z",
        "voice_brief": "委派任务已完成。",
        "task_id": "task-001",
        "parent_task_id": None,
        "root_task_id": "task-001",
        "from_agent": "claude-code",
        "to_agent": "deepseek-harness",
        "operator_id": "ou_operator_001",
        "workspace_path": "/workspace/ai",
        "depth": 0,
        "task_status": "completed",
    }
    event_validator.validate(event)
    frame_validator.validate(event)

    approval = {
        "protocol_version": "1.0",
        "frame_type": "approval_request",
        "request_id": "req-task-001",
        "session_id": "sess-task-001",
        "source": "agent_delegation",
        "timestamp": "2026-12-15T10:01:00Z",
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf checkpoints/tmp"},
        "plan_hash": VALID_HASH,
        "risk_level": "L3",
        "timeout_seconds": 300,
        "fail_closed": True,
        "voice_brief": "委派任务请求清理目录，请审批。",
        "context": {
            "cwd": "/workspace/ai",
            "task_id": "task-001",
            "parent_task_id": None,
            "root_task_id": "task-001",
            "from_agent": "claude-code",
            "to_agent": "deepseek-harness",
            "operator_id": "ou_operator_001",
            "depth": 0,
        },
    }
    approval_validator.validate(approval)

    # 旧事件不带任务字段仍合法（向后兼容）
    legacy_event = dict(event)
    for key in (
        "task_id",
        "parent_task_id",
        "root_task_id",
        "from_agent",
        "to_agent",
        "operator_id",
        "workspace_path",
        "depth",
        "task_status",
    ):
        legacy_event.pop(key)
    legacy_event["source"] = "claude_code_hook"
    event_validator.validate(legacy_event)

    # 审批请求仍强制 fail_closed=true，L3 不能关闭 Fail-Closed
    with pytest.raises(ValidationError):
        approval_validator.validate(dict(approval, fail_closed=False))
