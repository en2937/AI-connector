"""双层信息生成器（<=40 字短文本摘要 + 4 色卡片详情载荷）单元测试。"""

from __future__ import annotations

from ai_connector.config import ApprovalConfig, SemanticConfig
from ai_connector.gateway.info_generator import (
    STATE_TO_CARD_TEMPLATE,
    DualLayerInfoGenerator,
    clamp_voice_brief,
)
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.protocol import MAX_VOICE_BRIEF_CHARS, AgentState
from ai_connector.storage import DecisionRecord


def test_clamp_voice_brief_boundaries() -> None:
    """voice_brief 必须去除换行并在任何输入下严格满足 1 <= len <= 40。"""
    assert clamp_voice_brief("") != ""
    assert len(clamp_voice_brief("一" * 100)) == MAX_VOICE_BRIEF_CHARS
    assert clamp_voice_brief("一" * 100).endswith("…")
    multiline = "第一行\n\t  第二行   第三行"
    cleaned = clamp_voice_brief(multiline)
    assert "\n" not in cleaned and "\t" not in cleaned
    assert len(cleaned) <= 40


def test_generate_for_approval_dual_layer_and_long_command_truncation() -> None:
    """审批生成应产出 <=40 字短文本摘要，并在详情中安全截断超长命令。"""
    gen = DualLayerInfoGenerator(SemanticConfig())
    assessment = RiskEngine(ApprovalConfig()).evaluate(
        tool_name="Bash",
        tool_input={"command": "rm -rf checkpoints/exp01"},
    )
    long_cmd = "python train.py --args " + ("x" * 4000)

    dual = gen.generate_for_approval(
        approval_id="apr-001",
        session_id="sess-gpu-01",
        source="claude_code_hook",
        tool_name="Bash",
        tool_input={"command": long_cmd},
        plan_hash="sha256:" + ("a" * 64),
        assessment=assessment,
        timeout_seconds=300,
        context={
            "host": "a100-node-02",
            "cwd": "/lab/project",
            "job_id": "slurm-8812",
            "options": ["允许执行", "改用梯度检查点"],
        },
        existing_voice_brief="A100 实验三触发高危命令确认，需要您尽快决定是否继续运行当前任务。" * 2,
    )

    assert dual.state == AgentState.NEED_APPROVAL
    assert dual.card_payload.header_template == STATE_TO_CARD_TEMPLATE[AgentState.NEED_APPROVAL] == "orange"
    assert 1 <= len(dual.voice_brief) <= 40
    assert len(dual.card_payload.command_or_summary) <= 1500
    assert "内容过长已截断" in dual.card_payload.command_or_summary
    assert dual.card_payload.options == ("允许执行", "改用梯度检查点")
    field_keys = dict(dual.card_payload.detail_fields)
    assert field_keys["宿主机"] == "a100-node-02"
    assert field_keys["SLURM Job"] == "slurm-8812"


def test_generate_for_event_four_colors_and_decision_refresh() -> None:
    """4 种状态事件颜色映射及审批终态刷新载荷验证。"""
    gen = DualLayerInfoGenerator(SemanticConfig())
    expected_colors = {
        AgentState.RUNNING: "blue",
        AgentState.DONE: "green",
        AgentState.NEED_APPROVAL: "orange",
        AgentState.ERROR: "red",
    }
    for state, color in expected_colors.items():
        evt_payload = gen.generate_for_event(
            event_id=f"evt-{state.value}",
            session_id="sess-1",
            source="cli_probe",
            event_type="gpu_oom" if state == AgentState.ERROR else "progress_update",
            state=state,
            severity="error" if state == AgentState.ERROR else "info",
            summary="A" * 2000,
            metrics={"loss": 0.123},
        )
        assert evt_payload.card_payload.header_template == color
        assert 1 <= len(evt_payload.voice_brief) <= 40

    assessment = RiskEngine(ApprovalConfig()).evaluate(
        tool_name="Bash", tool_input={"command": "git push origin main"}
    )
    orig = gen.generate_for_approval(
        approval_id="apr-002",
        session_id="sess-1",
        source="claude_code_hook",
        tool_name="Bash",
        tool_input={"command": "git push origin main"},
        plan_hash="sha256:" + ("b" * 64),
        assessment=assessment,
        timeout_seconds=300,
    )

    allow_dec = DecisionRecord(
        decision_id="dec-1",
        request_id="apr-002",
        session_id="sess-1",
        plan_hash="sha256:" + ("b" * 64),
        behavior="allow",
        reason_code="human_approved",
        decided_by="human_mobile",
        instruction=None,
        selected_option=None,
        fail_closed_triggered=False,
        decided_at="2026-12-14T11:30:00Z",
    )
    refreshed_ok = gen.generate_for_decision(orig, allow_dec)
    assert refreshed_ok.state == AgentState.DONE
    assert refreshed_ok.card_payload.header_template == "green"
    assert refreshed_ok.card_payload.options == ()

    timeout_dec = DecisionRecord(
        decision_id="dec-2",
        request_id="apr-002",
        session_id="sess-1",
        plan_hash="sha256:" + ("b" * 64),
        behavior="deny",
        reason_code="timeout_fail_closed",
        decided_by="timeout_guard",
        instruction="超时拒绝",
        selected_option=None,
        fail_closed_triggered=True,
        decided_at="2026-12-14T11:35:00Z",
    )
    refreshed_err = gen.generate_for_decision(orig, timeout_dec)
    assert refreshed_err.state == AgentState.ERROR
    assert refreshed_err.card_payload.header_template == "red"
    assert 1 <= len(refreshed_err.voice_brief) <= 40
    assert "timeout_fail_closed" in (refreshed_err.card_payload.status_note or "")
