"""飞书 lark-oapi WebSocket 长连接与交互卡片适配器单元测试。"""

from __future__ import annotations

import json
import time
import urllib.request
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import lark_oapi as lark
import pytest
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from ai_connector.channels.base import ChannelHandlers
from ai_connector.channels.feishu import FeishuChannel, build_feishu_card_json
from ai_connector.config import ApprovalConfig, GatewayConfig, MobileConfig, SemanticConfig, ensure_config
from ai_connector.gateway.approval_engine import ApprovalEngine
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.info_generator import DualLayerInfoGenerator
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.gateway.sanitizer import PRIVACY_MODE_BLIND, PRIVACY_MODE_STRICT
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.protocol import AgentState
from ai_connector.storage import SQLiteStorage


class _FakeMessageAPI:
    def __init__(self) -> None:
        self.created_requests: list = []
        self.patched_requests: list = []

    def create(self, req):
        self.created_requests.append(req)
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(message_id="om_feishu_card_001"),
        )

    def patch(self, req):
        self.patched_requests.append(req)
        return SimpleNamespace(success=lambda: True, code=0, msg="ok")


class _FakeLarkClient:
    def __init__(self) -> None:
        self.message_api = _FakeMessageAPI()
        self.im = SimpleNamespace(v1=SimpleNamespace(message=self.message_api))


def _make_card_trigger(
    *,
    approval_id: str,
    plan_hash: str,
    action: str,
    open_message_id: str = "om_feishu_card_001",
    operator_open_id: str = "ou_researcher_01",
    selected_option: str | None = None,
) -> P2CardActionTrigger:
    val = {
        "approval_id": approval_id,
        "plan_hash": plan_hash,
        "action": action,
    }
    if selected_option is not None:
        val["selected_option"] = selected_option

    return P2CardActionTrigger(
        {
            "event": {
                "operator": {"open_id": operator_open_id},
                "action": {"tag": "button", "value": val},
                "context": {
                    "open_message_id": open_message_id,
                    "open_chat_id": "oc_lab_group",
                },
            }
        }
    )


def _make_reply_event(parent_id: str, text: str) -> P2ImMessageReceiveV1:
    return P2ImMessageReceiveV1(
        {
            "event": {
                "sender": {"sender_id": {"open_id": "ou_researcher_01"}},
                "message": {
                    "message_id": "om_reply_999",
                    "parent_id": parent_id,
                    "chat_id": "oc_lab_group",
                    "message_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                },
            }
        }
    )


def test_build_feishu_card_json_four_colors_and_actions() -> None:
    """验证 Card JSON 2.0 四色状态顶栏、按钮 callback 载荷及终态只读渲染。"""
    gen = DualLayerInfoGenerator(SemanticConfig())
    assessment = RiskEngine(ApprovalConfig()).evaluate(
        tool_name="Bash", tool_input={"command": "rm -rf ckpts"}
    )
    plan_hash = "sha256:" + ("c" * 64)
    approval_dual = gen.generate_for_approval(
        approval_id="apr-card-1",
        session_id="sess-1",
        source="claude_code_hook",
        tool_name="Bash",
        tool_input={"command": "rm -rf ckpts"},
        plan_hash=plan_hash,
        assessment=assessment,
        timeout_seconds=300,
        context={"options": ["仅清理 temp 目录"]},
    )

    interactive_card = build_feishu_card_json(approval_dual, interactive=True)
    assert interactive_card["schema"] == "2.0"
    assert interactive_card["header"]["template"] == "orange"
    body_str = json.dumps(interactive_card["body"], ensure_ascii=False)
    assert "btn_approve" in body_str
    assert "btn_deny" in body_str
    assert "btn_opt_0" in body_str
    assert plan_hash in body_str

    # 非交互态（终结/刷新）不应保留按钮
    static_card = build_feishu_card_json(approval_dual, interactive=False)
    static_str = json.dumps(static_card["body"], ensure_ascii=False)
    assert "btn_approve" not in static_str

    for state, color in [
        (AgentState.RUNNING, "blue"),
        (AgentState.DONE, "green"),
        (AgentState.NEED_APPROVAL, "orange"),
        (AgentState.ERROR, "red"),
    ]:
        evt_dual = gen.generate_for_event(
            event_id=f"e-{state.value}",
            session_id="sess-1",
            source="cli_probe",
            event_type="progress_update",
            state=state,
            severity="info",
            voice_brief="状态同步测试",
        )
        evt_card = build_feishu_card_json(evt_dual, interactive=False)
        assert evt_card["header"]["template"] == color


@pytest.mark.parametrize(("action", "color"), [("allow", "green"), ("deny", "red")])
def test_feishu_card_action_subsecond_ack_and_inline_refresh(
    tmp_db_path: Path, action: str, color: str,
) -> None:
    """验证 lark-oapi 按钮回调在 3 秒内秒回 P2CardActionTriggerResponse 并原地刷新卡片。"""
    fake_api = _FakeLarkClient()
    channel = FeishuChannel(
        app_id="cli_test_app",
        app_secret="test_secret",
        receive_id="oc_lab_group",
        api_client=fake_api,
    )
    storage = SQLiteStorage(tmp_db_path)
    storage.initialize()
    engine = ApprovalEngine(
        storage=storage,
        risk_engine=RiskEngine(ApprovalConfig()),
        info_generator=DualLayerInfoGenerator(SemanticConfig()),
        approval_config=ApprovalConfig(),
        channel=channel,
    )
    channel._handlers = ChannelHandlers(
        on_card_action=engine.handle_channel_card_action,
        on_reply_text=engine.handle_channel_reply_text,
        on_disconnect=engine.on_channel_disconnected,
    )
    channel._connected = True

    try:
        pending = engine.submit_approval_request(
            {
                "request_id": "apr-fs-1",
                "session_id": "sess-fs",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"},
                "context": {"options": ["拒绝写入并改为只读检查" + "🔧" * 60]},
            },
            wait=False,
        )
        assert pending["status"] == "pending"
        rendered = json.loads(fake_api.message_api.created_requests[0].request_body.content)
        option = next(x for x in rendered["body"]["elements"] if x.get("element_id") == "btn_opt_0")
        assert option["text"]["content"].startswith("✅ 批准执行预案 1：")
        assert len(option["text"]["content"].encode("utf-16-le")) // 2 <= 50
        assert "点击预案 = 批准原操作" in json.dumps(rendered, ensure_ascii=False)
        assert option["behaviors"][0]["value"]["action"] == "allow"
        assert len(fake_api.message_api.created_requests) == 1
        sent_req = fake_api.message_api.created_requests[0]
        assert sent_req.request_body.msg_type == "interactive"

        # 1. 人工按钮回调必须远小于飞书 3 秒超时限制。
        trigger = _make_card_trigger(
            approval_id="apr-fs-1",
            plan_hash=pending["plan_hash"],
            action=action,
        )
        t_start = time.monotonic()
        resp = channel.handle_card_action_trigger(trigger)
        elapsed = time.monotonic() - t_start

        assert elapsed < 0.5
        assert isinstance(resp, P2CardActionTriggerResponse)
        marshaled = json.loads(lark.JSON.marshal(resp))
        assert marshaled["toast"]["type"] == ("success" if action == "allow" else "info")
        assert marshaled["card"]["type"] == "raw"
        assert marshaled["card"]["data"]["header"]["template"] == color
        assert "btn_approve" not in json.dumps(marshaled["card"]["data"]["body"])

        # 2. 再次提交请求，测试按钮携带篡改 PlanHash 触发 Fail-Closed
        pending2 = engine.submit_approval_request(
            {
                "request_id": "apr-fs-2",
                "session_id": "sess-fs",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "rm -rf logs"},
            },
            wait=False,
        )
        bad_trigger = _make_card_trigger(
            approval_id="apr-fs-2",
            plan_hash="sha256:" + ("9" * 64),
            action="allow",
        )
        resp2 = channel.handle_card_action_trigger(bad_trigger)
        m2 = json.loads(lark.JSON.marshal(resp2))
        assert m2["toast"]["type"] == "error"
        assert m2["card"]["data"]["header"]["template"] == "red"
        stored2 = storage.get_approval("apr-fs-2")
        assert stored2 is not None
        assert stored2.decision is not None
        assert stored2.decision.behavior == "deny"
        assert stored2.decision.reason_code == "plan_hash_mismatch_fail_closed"
    finally:
        storage.close()


def test_feishu_reply_text_denies_with_instruction_and_patches_card(tmp_db_path: Path) -> None:
    """验证回复飞书卡片文本时自动清洗 @ 占位符、记录拒绝指令并调用 PatchMessage 刷新卡片。"""
    fake_api = _FakeLarkClient()
    channel = FeishuChannel(
        app_id="cli_test_app",
        app_secret="test_secret",
        receive_id="oc_lab_group",
        api_client=fake_api,
    )
    storage = SQLiteStorage(tmp_db_path)
    storage.initialize()
    engine = ApprovalEngine(
        storage=storage,
        risk_engine=RiskEngine(ApprovalConfig()),
        info_generator=DualLayerInfoGenerator(SemanticConfig()),
        approval_config=ApprovalConfig(),
        channel=channel,
    )
    channel._handlers = ChannelHandlers(
        on_card_action=engine.handle_channel_card_action,
        on_reply_text=engine.handle_channel_reply_text,
        on_disconnect=engine.on_channel_disconnected,
    )
    channel._connected = True

    try:
        plan_hash = compute_approval_plan_hash(
            session_id="sess-reply-fs",
            tool_name="Bash",
            tool_input={"command": "scancel 9981"},
        )
        pending = engine.submit_approval_request(
            {
                "request_id": "apr-fs-reply",
                "session_id": "sess-reply-fs",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "scancel 9981"},
                "plan_hash": plan_hash,
            },
            wait=False,
        )
        msg_id = pending["card_message_id"]
        assert msg_id == "om_feishu_card_001"

        reply_evt = _make_reply_event(msg_id, "@_user_1 别取消作业，改用降低学习率续跑")
        channel.handle_message_receive(reply_evt)

        stored = storage.get_approval("apr-fs-reply")
        assert stored is not None
        assert stored.decision is not None
        assert stored.decision.behavior == "deny"
        assert stored.decision.reason_code == "human_denied"
        assert stored.decision.instruction == "别取消作业，改用降低学习率续跑"

        assert len(fake_api.message_api.patched_requests) == 1
        patch_req = fake_api.message_api.patched_requests[0]
        assert patch_req.message_id == msg_id
        patched_card = json.loads(patch_req.request_body.content)
        assert patched_card["header"]["template"] == "red"
    finally:
        storage.close()


def test_feishu_ask_question_and_task_followup_cards_and_reply_routing(
    tmp_db_path: Path,
) -> None:
    """验证 ask_question 与 task_followup 飞书卡片结构及回复文本路由为 allow + 原地刷新。"""
    fake_api = _FakeLarkClient()
    channel = FeishuChannel(
        app_id="cli_test_app",
        app_secret="test_secret",
        receive_id="oc_lab_group",
        api_client=fake_api,
    )
    storage = SQLiteStorage(tmp_db_path)
    storage.initialize()
    engine = ApprovalEngine(
        storage=storage,
        risk_engine=RiskEngine(ApprovalConfig()),
        info_generator=DualLayerInfoGenerator(SemanticConfig()),
        approval_config=ApprovalConfig(),
        channel=channel,
    )
    channel._handlers = ChannelHandlers(
        on_card_action=engine.handle_channel_card_action,
        on_reply_text=engine.handle_channel_reply_text,
        on_disconnect=engine.on_channel_disconnected,
    )
    channel._connected = True

    try:
        # 1. ask_question 带选项卡片：不出现泛泛批准/拒绝按钮，直接呈现选项按钮
        q_hash = compute_approval_plan_hash(
            session_id="sess-q",
            tool_name="ask_question",
            tool_input={"questions": [{"question": "选择数据集划分"}]},
            options=["拒绝", "9:0.5:0.5"],
        )
        pending_q = engine.submit_approval_request(
            {
                "request_id": "agq-fs-1",
                "session_id": "sess-q",
                "source": "antigravity_hook",
                "tool_name": "ask_question",
                "tool_input": {"questions": [{"question": "选择数据集划分"}]},
                "plan_hash": q_hash,
                "context": {
                    "interaction_kind": "ask_question",
                    "command_preview": "问题：选择数据集划分",
                    "options": ["拒绝", "9:0.5:0.5"],
                },
            },
            wait=False,
        )
        assert pending_q["card_message_id"] == "om_feishu_card_001"
        q_card = json.loads(fake_api.message_api.created_requests[0].request_body.content)
        q_body_str = json.dumps(q_card["body"], ensure_ascii=False)
        assert q_card["header"]["template"] == "orange"
        assert "btn_opt_0" in q_body_str
        assert "btn_opt_1" in q_body_str
        assert "btn_approve" not in q_body_str
        assert "btn_deny" not in q_body_str

        channel.handle_card_action_trigger(_make_card_trigger(
            approval_id="agq-fs-1", plan_hash=q_hash, action="allow", selected_option="拒绝"
        ))
        assert storage.get_approval("agq-fs-1").decision.selected_option == "拒绝"

        # 2. task_followup 完成反馈卡片：绿色顶栏 + 结束本轮按钮，直接回复触发 allow 刷新为蓝色运行中
        f_hash = compute_approval_plan_hash(
            session_id="sess-f",
            tool_name="task_completion_followup",
            tool_input={"termination_reason": "NO_TOOL_CALL"},
        )
        pending_f = engine.submit_approval_request(
            {
                "request_id": "agf-fs-1",
                "session_id": "sess-f",
                "source": "antigravity_hook",
                "tool_name": "task_completion_followup",
                "tool_input": {"termination_reason": "NO_TOOL_CALL"},
                "plan_hash": f_hash,
                "context": {
                    "interaction_kind": "task_followup",
                    "task_state": "Done",
                    "command_preview": "全部测试通过，已输出报告。",
                },
            },
            wait=False,
        )
        f_card = json.loads(fake_api.message_api.created_requests[1].request_body.content)
        f_body_str = json.dumps(f_card["body"], ensure_ascii=False)
        assert f_card["header"]["template"] == "green"
        assert "btn_finish_turn" in f_body_str
        assert "知道了，结束本轮" in f_body_str

        channel.handle_message_receive(
            _make_reply_event(pending_f["card_message_id"], "下一步把文档也更新一下")
        )
        stored_f = storage.get_approval("agf-fs-1")
        assert stored_f is not None
        assert stored_f.decision is not None
        assert stored_f.decision.behavior == "allow"
        assert stored_f.decision.reason_code == "human_approved"
        assert stored_f.decision.instruction == "下一步把文档也更新一下"

        patched_f = json.loads(
            fake_api.message_api.patched_requests[-1].request_body.content
        )
        assert patched_f["header"]["template"] == "blue"
    finally:
        storage.close()


def test_feishu_card_detail_url_and_privacy_modes() -> None:
    """审批卡按配置展示只读详情，异常与任务结果保留脱敏摘要。"""
    risk = RiskEngine(ApprovalConfig()).evaluate(
        tool_name="Bash", tool_input={"command": "rm -rf /home/alice/secret_ckpts"}
    )
    plan_hash = "sha256:" + ("a" * 64)

    gen_no_url = DualLayerInfoGenerator(SemanticConfig(), privacy_mode=PRIVACY_MODE_STRICT)
    card_no_url = build_feishu_card_json(
        gen_no_url.generate_for_approval(
            approval_id="apr-no-url",
            session_id="sess-1",
            source="claude_code_hook",
            tool_name="Bash",
            tool_input={"command": "rm -rf /tmp/x"},
            plan_hash=plan_hash,
            assessment=risk,
            timeout_seconds=300,
        )
    )
    card_no_url_text = json.dumps(card_no_url, ensure_ascii=False)
    assert "/ui/approvals/" not in card_no_url_text
    assert "/ui/voice" not in card_no_url_text

    gen_blind = DualLayerInfoGenerator(
        SemanticConfig(),
        privacy_mode=PRIVACY_MODE_BLIND,
        detail_web_base_url="https://lab-node.tailnet.ts.net/",
    )
    apr_payload = gen_blind.generate_for_approval(
        approval_id="apr-link-1",
        session_id="sess-secret",
        source="claude_code_hook",
        tool_name="Bash",
        tool_input={"command": "rm -rf /home/alice/secret_ckpts"},
        plan_hash=plan_hash,
        assessment=risk,
        timeout_seconds=300,
    )
    apr_card_text = json.dumps(build_feishu_card_json(apr_payload), ensure_ascii=False)
    assert "https://lab-node.tailnet.ts.net/ui/approvals/apr-link-1" in apr_card_text
    assert "/ui/voice" not in apr_card_text
    assert "vt=" not in apr_card_text
    assert "secret_ckpts" not in apr_card_text
    assert "alice" not in apr_card_text

    for source, event_type, state in (
        ("cli_probe", "gpu_oom", AgentState.ERROR),
        ("deepseek_harness_hook", "task_completed", AgentState.DONE),
    ):
        evt_payload = gen_blind.generate_for_event(
            event_id=f"evt-{event_type}",
            session_id="sess-secret",
            source=source,
            event_type=event_type,
            state=state,
            severity="error" if state is AgentState.ERROR else "info",
            summary="Confidential result in /home/alice/secret_ckpts",
        )
        evt_card_text = json.dumps(
            build_feishu_card_json(evt_payload, interactive=False), ensure_ascii=False
        )
        assert evt_payload.voice_brief in evt_card_text
        assert "/ui/voice" not in evt_card_text
        assert "vt=" not in evt_card_text
        assert "secret_ckpts" not in evt_card_text


@pytest.mark.parametrize(
    ("behavior", "tampered", "result", "reason", "color"),
    [
        ("allow", False, "allow", "human_approved", "green"),
        ("deny", False, "deny", "human_denied", "red"),
        ("allow", True, "deny", "plan_hash_mismatch_fail_closed", "red"),
    ],
)
def test_feishu_card_refreshed_inline_after_ipc_decision(
    tmp_config_path: Path, monkeypatch: pytest.MonkeyPatch, make_validator,
    behavior: str, tampered: bool, result: str, reason: str, color: str,
) -> None:
    """验证本机 IPC 决策返回既有帧，飞书通过 PatchMessage 原地刷新。"""
    fake_api = _FakeLarkClient()
    channel = FeishuChannel(
        app_id="cli_test_app",
        app_secret="test_secret",
        receive_id="oc_lab_group",
        api_client=fake_api,
    )
    cfg, _ = ensure_config(tmp_config_path)
    base_dir = tmp_config_path.parent
    cfg = replace(
        cfg,
        gateway=GatewayConfig(
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=base_dir / "feishu.db",
            auth_token_path=base_dir / "feishu.token",
        ),
        mobile=MobileConfig(
            provider="feishu",
            privacy_mode=PRIVACY_MODE_STRICT,
            detail_web_base_url="https://lab.tailnet.ts.net",
        ),
    )
    def _start_offline(handlers: ChannelHandlers) -> None:
        channel._handlers = handlers
        channel._connected = True

    monkeypatch.setattr(channel, "start", _start_offline)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="fs-test-bearer")
    with daemon:
        assert daemon.ipc_port is not None
        pending = daemon.approval_engine.submit_approval_request(
            {
                "request_id": "apr-fs-ipc-sync",
                "session_id": "sess-fs-ipc",
                "source": "claude_code_hook",
                "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"},
            },
            wait=False,
        )
        assert len(fake_api.message_api.created_requests) == 1
        sent_card = json.loads(fake_api.message_api.created_requests[0].request_body.content)
        sent_text = json.dumps(sent_card, ensure_ascii=False)
        detail_url = "https://lab.tailnet.ts.net/ui/approvals/apr-fs-ipc-sync"
        assert detail_url in sent_text
        assert "/ui/voice" not in sent_text
        assert "vt=" not in sent_text
        assert daemon.auth_token not in sent_text

        plan_hash = "sha256:" + ("9" * 64) if tampered else pending["plan_hash"]
        req = urllib.request.Request(
            f"http://127.0.0.1:{daemon.ipc_port}/v1/approvals/apr-fs-ipc-sync/decision",
            data=json.dumps(
                {
                    "plan_hash": plan_hash,
                    "behavior": behavior,
                    "instruction": "请保留实验检查点",
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {daemon.auth_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            decision = json.load(resp)
        make_validator("ipc_approval_decision.schema.json").validate(decision)
        assert decision["behavior"] == result
        assert decision["reason_code"] == reason
        assert decision["fail_closed_triggered"] is tampered
        if not tampered:
            assert decision["instruction"] == "请保留实验检查点"

        assert len(fake_api.message_api.patched_requests) == 1
        patch = fake_api.message_api.patched_requests[0]
        assert patch.message_id == pending["card_message_id"]
        patched_card = json.loads(patch.request_body.content)
        assert patched_card["header"]["template"] == color
        patched_text = json.dumps(patched_card["body"], ensure_ascii=False)
        assert detail_url in patched_text
        assert "btn_approve" not in patched_text
        assert "/ui/voice" not in patched_text
        assert "vt=" not in patched_text


def test_feishu_cards_distinguish_antigravity_and_deepseek_harness_sources() -> None:
    """同一群聊内 Antigravity 与 DeepSeek Harness 卡片头部与详情区必须一眼可区分。"""
    gen = DualLayerInfoGenerator(SemanticConfig())
    assessment = RiskEngine(ApprovalConfig()).evaluate(
        tool_name="Bash", tool_input={"command": "rm -rf tmp_out"}
    )
    plan_hash = "sha256:" + ("d" * 64)

    ag_dual = gen.generate_for_approval(
        approval_id="apr-ag-1",
        session_id="sess-ag",
        source="antigravity_hook",
        tool_name="Bash",
        tool_input={"command": "rm -rf tmp_out"},
        plan_hash=plan_hash,
        assessment=assessment,
        timeout_seconds=300,
    )
    dsh_dual = gen.generate_for_approval(
        approval_id="apr-dsh-1",
        session_id="sess-dsh",
        source="deepseek_harness_hook",
        tool_name="Bash",
        tool_input={"command": "rm -rf tmp_out"},
        plan_hash=plan_hash,
        assessment=assessment,
        timeout_seconds=300,
    )

    assert len(ag_dual.voice_brief) <= 40
    assert len(dsh_dual.voice_brief) <= 40

    ag_card = build_feishu_card_json(ag_dual, interactive=True)
    dsh_card = build_feishu_card_json(dsh_dual, interactive=True)
    assert "[Antigravity]" in ag_card["header"]["subtitle"]["content"]
    assert "[DeepSeek Harness]" in dsh_card["header"]["subtitle"]["content"]
    assert "Antigravity" in json.dumps(ag_card["body"], ensure_ascii=False)
    assert "DeepSeek Harness" in json.dumps(dsh_card["body"], ensure_ascii=False)

    dsh_evt = gen.generate_for_event(
        event_id="evt-dsh-1",
        session_id="sess-dsh",
        source="deepseek_harness_hook",
        event_type="task_completed",
        state=AgentState.DONE,
        severity="info",
        voice_brief="DeepSeek Harness 任务已完成。",
        summary="已完成单元测试回归。",
    )
    dsh_evt_card = build_feishu_card_json(dsh_evt, interactive=False)
    assert "[DeepSeek Harness]" in dsh_evt_card["header"]["subtitle"]["content"]
    assert "DeepSeek Harness" in json.dumps(dsh_evt_card["body"], ensure_ascii=False)
