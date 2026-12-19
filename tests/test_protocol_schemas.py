"""语言无关 JSON Schema 协议契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from ai_connector.protocol import STATE_PROFILES, AgentState, SourceKind, load_schema

VALID_HASH = "sha256:" + ("a" * 64)


def test_all_schemas_are_valid_draft_2020_12(protocol_root: Path) -> None:
    """全部 Schema 文件必须本身符合 JSON Schema Draft 2020-12 规范。"""
    schema_files = sorted((protocol_root / "schemas").glob("*.schema.json"))
    assert len(schema_files) == 15
    for path in schema_files:
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)


def test_codex_question_wait_frames(make_validator) -> None:
    """同轮问答不得由请求者提供答案、指定操作者或夹带审批动作。"""
    thread = "9a54a9b1-b551-4c4c-a763-0bcb3e4293c3"
    wait = make_validator("codex_question_wait.schema.json")
    request = {"thread_id": thread, "workspace_path": "D:/work", "question": "选择运算"}
    wait.validate(request)
    for invalid in ({"thread_id": "bad"}, {"question": "  "}, {"question": "a" * 351},
                    {"operator_id": "other"}, {"answers": ["相乘"]}):
        assert not wait.is_valid({**request, **invalid})
    reply = make_validator("codex_question_answer.schema.json")
    response = {"thread_id": thread, "turn_id": thread, "answers": ["相乘", "8"]}
    reply.validate(response)
    for invalid in ({"turn_id": None}, {"answers": []}, {"answers": [" "]}, {"answers": ["a"] * 9},
                    {"answers": ["a" * 501]}, {"behavior": "allow"}):
        assert not reply.is_valid({**response, **invalid})


def test_load_schema_helper() -> None:
    """protocol.load_schema 应能按简称或完整文件名加载 Schema。"""
    s1 = load_schema("common")
    s2 = load_schema("common.schema.json")
    assert s1 == s2
    assert s1["$id"].endswith("common.schema.json")


def test_state_profiles_conform_to_schema(make_validator) -> None:
    """Python 层 4 种统一状态机映射表必须全部通过 state_machine Schema 校验。"""
    validator = make_validator("state_machine.schema.json")
    assert set(STATE_PROFILES.keys()) == {
        AgentState.RUNNING,
        AgentState.DONE,
        AgentState.NEED_APPROVAL,
        AgentState.ERROR,
    }
    for profile in STATE_PROFILES.values():
        validator.validate(profile.to_dict())


def test_state_profile_code_mismatch_rejected(make_validator) -> None:
    """state 与 state_code 不匹配时必须被 Schema 拒绝。"""
    validator = make_validator("state_machine.schema.json")
    bad = STATE_PROFILES[AgentState.RUNNING].to_dict()
    bad["state_code"] = 3
    with pytest.raises(ValidationError):
        validator.validate(bad)


def test_ipc_approval_request_valid_and_invariants(make_validator) -> None:
    """验证审批请求帧正向用例与安全约束拒绝用例。"""
    validator = make_validator("ipc_approval_request.schema.json")
    frame_validator = make_validator("ipc_frame.schema.json")

    valid_req = {
        "protocol_version": "1.0",
        "frame_type": "approval_request",
        "request_id": "req-001",
        "session_id": "sess-001",
        "source": "claude_code_hook",
        "timestamp": "2026-12-14T11:10:00Z",
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf checkpoints/tmp"},
        "plan_hash": VALID_HASH,
        "risk_level": "L3",
        "timeout_seconds": 300,
        "fail_closed": True,
        "voice_brief": "实验目录待清理，是否允许执行删除命令？",
        "context": {
            "cwd": "/workspace/exp",
            "host": "gpu-node-01",
            "options": ["允许执行", "仅清理日志"],
        },
    }
    validator.validate(valid_req)
    frame_validator.validate(valid_req)

    # 1. 严禁关闭 fail_closed
    bad_fail_closed = dict(valid_req, fail_closed=False)
    with pytest.raises(ValidationError):
        validator.validate(bad_fail_closed)

    # 2. voice_brief 超过 40 字必须被拒
    bad_brief = dict(valid_req, voice_brief="一" * 41)
    with pytest.raises(ValidationError):
        validator.validate(bad_brief)

    # 3. 非法 plan_hash 必须被拒
    bad_hash = dict(valid_req, plan_hash="md5:12345")
    with pytest.raises(ValidationError):
        validator.validate(bad_hash)

    # 4. 禁止注入未定义顶层字段
    bad_extra = dict(valid_req, unexpected_field="x")
    with pytest.raises(ValidationError):
        validator.validate(bad_extra)


def test_ipc_approval_decision_valid_and_fail_closed_invariants(make_validator) -> None:
    """验证审批决策响应帧正向用例与 Fail-Closed 不变量约束。"""
    validator = make_validator("ipc_approval_decision.schema.json")
    frame_validator = make_validator("ipc_frame.schema.json")

    valid_allow = {
        "protocol_version": "1.0",
        "frame_type": "approval_decision",
        "request_id": "req-001",
        "session_id": "sess-001",
        "plan_hash": VALID_HASH,
        "behavior": "allow",
        "reason_code": "human_approved",
        "decided_by": "human_mobile",
        "timestamp": "2026-12-14T11:11:00Z",
        "fail_closed_triggered": False,
        "selected_option": "允许执行",
    }
    validator.validate(valid_allow)
    frame_validator.validate(valid_allow)

    valid_timeout = {
        "protocol_version": "1.0",
        "frame_type": "approval_decision",
        "request_id": "req-002",
        "session_id": "sess-001",
        "plan_hash": VALID_HASH,
        "behavior": "deny",
        "reason_code": "timeout_fail_closed",
        "decided_by": "timeout_guard",
        "timestamp": "2026-12-14T11:15:00Z",
        "fail_closed_triggered": True,
    }
    validator.validate(valid_timeout)

    # 不变量 1：fail_closed_triggered=True 时绝不允许 behavior="allow"
    bad_fc_allow = dict(valid_timeout, behavior="allow")
    with pytest.raises(ValidationError):
        validator.validate(bad_fc_allow)

    # 不变量 2：timeout_fail_closed 原因码绝不允许 behavior="allow"
    bad_reason_allow = dict(
        valid_allow,
        reason_code="timeout_fail_closed",
        fail_closed_triggered=False,
    )
    with pytest.raises(ValidationError):
        validator.validate(bad_reason_allow)

    # 不变量 3：human_approved 不能同时声称 fail_closed_triggered=True
    bad_approved_fc = dict(valid_allow, fail_closed_triggered=True)
    with pytest.raises(ValidationError):
        validator.validate(bad_approved_fc)


def test_ipc_event_notification_schema(make_validator) -> None:
    """验证事件通知帧正反用例。"""
    validator = make_validator("ipc_event_notification.schema.json")
    frame_validator = make_validator("ipc_frame.schema.json")

    valid_evt = {
        "protocol_version": "1.0",
        "frame_type": "event_notification",
        "event_id": "evt-001",
        "session_id": "sess-001",
        "source": "cli_probe",
        "event_type": "gpu_oom",
        "state": "Error",
        "severity": "critical",
        "timestamp": "2026-12-14T11:12:00+08:00",
        "voice_brief": "A100 实验三显存溢出，建议降批次续跑。",
        "metrics": {"gpu_mem_mb": 81920, "epoch": 12},
    }
    validator.validate(valid_evt)
    frame_validator.validate(valid_evt)

    for length in (1, 40):
        validator.validate(dict(valid_evt, voice_brief="字" * length))
    for length in (0, 41):
        with pytest.raises(ValidationError):
            validator.validate(dict(valid_evt, voice_brief="字" * length))

    bad_state = dict(valid_evt, state="Pending")
    with pytest.raises(ValidationError):
        validator.validate(bad_state)


def test_ble_gatt_four_commands_schema(make_validator) -> None:
    """验证 Phase 2 预留 BLE GATT 4 指令帧正反用例。"""
    validator = make_validator("ble_gatt_commands.schema.json")

    set_status = {
        "protocol_version": "1.0",
        "command": "SET_STATUS",
        "direction": "downlink",
        "state": "NeedApproval",
        "state_code": 2,
        "color_rgb": [245, 158, 11],
        "breath_mode": "fast_blink",
        "haptic_pattern": "rhythmic_long",
        "duration_ms": 0,
    }
    key_event = {
        "protocol_version": "1.0",
        "command": "KEY_EVENT",
        "direction": "uplink",
        "event": "tap",
        "press_duration_ms": 120,
        "seq": 1,
        "request_id": "req-001",
    }
    audio_stream = {
        "protocol_version": "1.0",
        "command": "AUDIO_STREAM",
        "direction": "uplink",
        "stream_id": "str-001",
        "codec": "opus",
        "sample_rate_hz": 16000,
        "chunk_index": 0,
        "is_final": False,
        "payload_b64": "AQIDBA==",
    }
    audio_final_empty = {
        "protocol_version": "1.0",
        "command": "AUDIO_STREAM",
        "direction": "uplink",
        "stream_id": "str-001",
        "codec": "adpcm",
        "sample_rate_hz": 8000,
        "chunk_index": 5,
        "is_final": True,
        "payload_b64": "",
    }
    battery_info = {
        "protocol_version": "1.0",
        "command": "BATTERY_INFO",
        "direction": "uplink",
        "battery_percent": 87,
        "voltage_mv": 4050,
        "charging": False,
        "rssi_dbm": -58,
        "firmware_version": "0.1.0-nrf52",
    }

    for frame in (set_status, key_event, audio_stream, audio_final_empty, battery_info):
        validator.validate(frame)

    # 非末包空负载必须被拒
    bad_audio = dict(audio_stream, payload_b64="")
    with pytest.raises(ValidationError):
        validator.validate(bad_audio)

    # SET_STATUS 状态码失配必须被拒
    bad_status = dict(set_status, state_code=0)
    with pytest.raises(ValidationError):
        validator.validate(bad_status)


def test_deepseek_harness_hook_source_kind_in_schemas(make_validator) -> None:
    """验证 deepseek_harness_hook 已冻结在 common.schema.json 并通过审批与事件帧校验。"""
    assert SourceKind.DEEPSEEK_HARNESS_HOOK.value == "deepseek_harness_hook"
    common = load_schema("common")
    assert "deepseek_harness_hook" in common["$defs"]["source_kind"]["enum"]

    req_validator = make_validator("ipc_approval_request.schema.json")
    evt_validator = make_validator("ipc_event_notification.schema.json")

    req_validator.validate(
        {
            "protocol_version": "1.0",
            "frame_type": "approval_request",
            "request_id": "dsh-req-001",
            "session_id": "dsh-sess-001",
            "source": "deepseek_harness_hook",
            "timestamp": "2026-12-15T10:00:00Z",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf tmp"},
            "plan_hash": VALID_HASH,
            "risk_level": "L3",
            "timeout_seconds": 300,
            "fail_closed": True,
        }
    )
    evt_validator.validate(
        {
            "protocol_version": "1.0",
            "frame_type": "event_notification",
            "event_id": "dsh-evt-001",
            "session_id": "dsh-sess-001",
            "source": "deepseek_harness_hook",
            "event_type": "task_completed",
            "state": "Done",
            "severity": "info",
            "timestamp": "2026-12-15T10:01:00Z",
            "voice_brief": "DeepSeek Harness 任务已完成。",
        }
    )
