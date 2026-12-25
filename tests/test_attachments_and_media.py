"""附件安全拦截、飞书图片/文件上传及 Stop 自动附带产物端到端测试。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from ai_connector.channels.feishu import FeishuChannel, build_feishu_card_json
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import AgentConfig, SemanticConfig, ensure_config
from ai_connector.gateway import attachment_guard
from ai_connector.gateway.agent_registry import AgentRegistry
from ai_connector.gateway.attachment_guard import validate_attachments
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.info_generator import DualLayerInfoGenerator
from ai_connector.ipc_client import LocalIPCClient
from ai_connector.protocol import AgentState

HOOK_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "ai_connector"
    / "hooks"
    / "antigravity_hook.py"
)


class _FakeImageAPI:
    def __init__(self) -> None:
        self.requests: list[tuple[str | None, int]] = []

    def create(self, req):
        body = req.request_body
        raw_bytes = body.image.read()
        self.requests.append((body.image_type, len(raw_bytes)))
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(image_key="img_v3_test_key_001"),
        )


class _FakeFileAPI:
    def __init__(self) -> None:
        self.requests: list[tuple[str | None, str | None, int]] = []

    def create(self, req):
        body = req.request_body
        raw_bytes = body.file.read()
        self.requests.append((body.file_type, body.file_name, len(raw_bytes)))
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(file_key="file_v2_test_key_001"),
        )


class _FakeMessageAPI:
    def __init__(self) -> None:
        self.created: list[dict] = []

    def create(self, req):
        body = req.request_body
        self.created.append(
            {
                "msg_type": body.msg_type,
                "content": json.loads(body.content),
            }
        )
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(message_id=f"om_msg_{len(self.created)}"),
        )


class _FakeLarkMediaClient:
    def __init__(self) -> None:
        self.image_api = _FakeImageAPI()
        self.file_api = _FakeFileAPI()
        self.message_api = _FakeMessageAPI()
        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                image=self.image_api,
                file=self.file_api,
                message=self.message_api,
            )
        )


def test_attachment_guard_security_and_limits(monkeypatch, tmp_path: Path) -> None:
    """验证敏感文件黑名单、越界路径、blind 模式、空文件与体积上限拦截。"""
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()

    ok_png = ws / "loss.png"
    ok_png.write_bytes(b"\x89PNG\r\n\x1a\n1234")
    ok_pdf = ws / "paper.pdf"
    ok_pdf.write_bytes(b"%PDF-1.4\ncontent")
    empty_txt = ws / "empty.txt"
    empty_txt.write_bytes(b"")
    big_png = ws / "huge.png"
    big_png.write_bytes(b"0" * 2048)

    # 各类敏感文件与凭据
    sensitive_files = [
        ws / ".env",
        ws / ".env.local",
        ws / "config.toml",
        ws / "gateway.token",
        ws / "state.db",
        ws / "secret.pem",
        ws / "private.key",
        ws / "id_rsa",
    ]
    for p in sensitive_files:
        p.write_text("SECRET=123", encoding="utf-8")

    ssh_dir = ws / ".ssh"
    ssh_dir.mkdir()
    ssh_cfg = ssh_dir / "known_hosts"
    ssh_cfg.write_text("host", encoding="utf-8")

    outside_txt = outside / "leak.txt"
    outside_txt.write_text("outside data", encoding="utf-8")

    # 1. blind 模式全部拦截
    blind_res = validate_attachments(
        [str(ok_png), str(ok_pdf)],
        privacy_mode="blind",
        allowed_roots=[ws],
    )
    assert not blind_res.accepted
    assert {r.reason_code for r in blind_res.rejected} == {"blind_mode_blocked"}

    # 2. strict 模式放行合法图片与文档，拦截全部敏感/越界/空文件
    res = validate_attachments(
        [
            str(ok_png),
            str(ok_pdf),
            str(empty_txt),
            str(outside_txt),
            str(ssh_cfg),
            *[str(p) for p in sensitive_files],
        ],
        privacy_mode="strict",
        allowed_roots=[ws],
        max_items=5,
    )
    assert [a.display_name for a in res.accepted] == ["loss.png", "paper.pdf"]
    assert [a.kind for a in res.accepted] == ["image", "file"]

    rejected_map = {r.display_name: r.reason_code for r in res.rejected}
    assert rejected_map["empty.txt"] == "empty_file"
    assert rejected_map["leak.txt"] == "outside_allowed_root"
    assert rejected_map["known_hosts"] == "sensitive_file_blocked"
    for p in sensitive_files:
        assert rejected_map[p.name] == "sensitive_file_blocked"

    # 3. 图片与文件体积上限校验
    monkeypatch.setattr(attachment_guard, "MAX_IMAGE_BYTES", 1024)
    monkeypatch.setattr(attachment_guard, "MAX_FILE_BYTES", 1024)
    big_txt = ws / "huge.txt"
    big_txt.write_bytes(b"a" * 2048)
    size_res = validate_attachments(
        [str(big_png), str(big_txt)],
        privacy_mode="strict",
        allowed_roots=[ws],
    )
    assert not size_res.accepted
    assert {r.reason_code for r in size_res.rejected} == {
        "image_too_large",
        "file_too_large",
    }


def test_feishu_media_upload_send_and_card_img_component(tmp_path: Path) -> None:
    """验证 FeishuChannel 图片/文件上传参数及 Card JSON 2.0 img 内嵌组件渲染。"""
    img_path = tmp_path / "acc_plot.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\nplot-data")
    doc_path = tmp_path / "summary.pdf"
    doc_path.write_bytes(b"%PDF-1.4\nreport")

    fake_client = _FakeLarkMediaClient()
    channel = FeishuChannel(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="oc_group_1",
        api_client=fake_client,
    )
    channel._connected = True

    res_img = channel.send_image(img_path)
    assert res_img.ok is True
    assert fake_client.image_api.requests == [("message", len(b"\x89PNG\r\n\x1a\nplot-data"))]
    assert fake_client.message_api.created[0] == {
        "msg_type": "image",
        "content": {"image_key": "img_v3_test_key_001"},
    }

    res_file = channel.send_file(doc_path)
    assert res_file.ok is True
    assert fake_client.file_api.requests == [("stream", "summary.pdf", len(b"%PDF-1.4\nreport"))]
    assert fake_client.message_api.created[1] == {
        "msg_type": "file",
        "content": {"file_key": "file_v2_test_key_001"},
    }

    gen = DualLayerInfoGenerator(SemanticConfig())
    dual = gen.generate_for_event(
        event_id="evt_img_1",
        session_id="sess_1",
        source="antigravity_hook",
        event_type="task_completed",
        state=AgentState.DONE,
        severity="info",
        voice_brief="实验完成，已附带曲线图。",
        summary="验证集准确率 96.2%。",
    )
    dual_with_media = replace(
        dual,
        card_payload=replace(
            dual.card_payload,
            embedded_images=(("img_v3_test_key_001", "准确率曲线"),),
            attachment_notes=("🖼️ 已附带图片：acc_plot.png", "📎 附带文件：summary.pdf"),
        ),
    )
    card_json = build_feishu_card_json(dual_with_media, interactive=False)
    elements = card_json["body"]["elements"]
    img_elems = [el for el in elements if el.get("tag") == "img"]
    assert len(img_elems) == 1
    assert img_elems[0]["img_key"] == "img_v3_test_key_001"
    assert img_elems[0]["preview"] is True
    assert img_elems[0]["alt"]["content"] == "准确率曲线"


def test_ipc_artifacts_endpoint_and_stop_auto_attachments_e2e(
    tmp_config_path: Path, tmp_path: Path, monkeypatch
) -> None:
    """端到端验证 /v1/artifacts 主动发送与 Stop --wait-followup 自动附带回复产物闭环。"""
    ws = tmp_path / "project"
    ws.mkdir()
    monkeypatch.chdir(ws)
    plot_png = ws / "chart.png"
    plot_png.write_bytes(b"\x89PNG\r\n\x1a\nchart")
    report_txt = ws / "hello.txt"
    report_txt.write_text("你好，实验结果如下", encoding="utf-8")
    env_file = ws / ".env"
    env_file.write_text("SECRET=should_never_leak", encoding="utf-8")
    code_py = ws / "app.py"
    code_py.write_text("print('hi')\n", encoding="utf-8")

    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            sweep_interval_seconds=0.1,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="art-e2e-token")

    with daemon:
        assert daemon.ipc_port is not None
        raw_cfg = tmp_config_path.read_text(encoding="utf-8")
        raw_cfg = raw_cfg.replace('ipc_mode = "auto"', 'ipc_mode = "tcp_loopback"')
        raw_cfg = re.sub(r"tcp_port\s*=\s*\d+", f"tcp_port = {daemon.ipc_port}", raw_cfg)
        tmp_config_path.write_text(raw_cfg, encoding="utf-8")

        # 1. 直接通过 IPC 客户端调用 /v1/artifacts
        ipc = LocalIPCClient(
            host="127.0.0.1",
            port=daemon.ipc_port,
            auth_token=daemon.auth_token,
            timeout=10.0,
        )
        art_res = ipc.send_artifacts(
            {
                "session_id": "sess-e2e",
                "cwd": str(ws),
                "attachments": [str(plot_png), str(report_txt), str(env_file)],
            }
        )
        assert art_res["ok"] is True
        assert {item["name"] for item in art_res["sent"]} == {"chart.png", "hello.txt"}
        assert len(art_res["rejected"]) == 1
        assert art_res["rejected"][0]["reason_code"] == "sensitive_file_blocked"
        assert len(channel.sent_images) == 1
        assert len(channel.sent_files) == 1

        # 2. Stop --wait-followup 自动提取回复里的图片与文档（忽略源码行号链接与 .env）
        transcript_file = tmp_path / "transcript.jsonl"
        reply_content = (
            "已完成图表生成，请查看：\n"
            f"![训练曲线]({plot_png.resolve().as_uri()})\n"
            f"- 报告：[hello.txt]({report_txt.resolve().as_uri()})\n"
            f"- 代码：[app.py]({code_py.resolve().as_uri()}#L1-L2)\n"
            f"- 环境：[env]({env_file.resolve().as_uri()})\n\n"
            "---\n\n"
            "📋 **任务摘要**\n"
            "已完成训练曲线绘制与文本报告生成，结果图与报告文件已同步附带发送至飞书，请查看确认是否继续下一轮。"
        )
        transcript_file.write_text(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "content": reply_content,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        stop_payload = json.dumps(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-auto-attach",
                "workspacePaths": [str(ws)],
                "cwd": str(ws),
                "transcriptPath": str(transcript_file),
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            },
            ensure_ascii=False,
        )

        box: dict = {}
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AI_CONNECTOR_IPC_TOKEN"] = daemon.auth_token

        def _run_stop() -> None:
            box["proc"] = subprocess.run(
                [
                    sys.executable,
                    str(HOOK_SCRIPT),
                    "--event",
                    "Stop",
                    "--config",
                    str(tmp_config_path),
                    "--timeout",
                    "10",
                    "--wait-followup",
                ],
                input=stop_payload.encode("utf-8"),
                capture_output=True,
                env=env,
                timeout=15,
            )

        t = threading.Thread(target=_run_stop)
        t.start()
        deadline = time.monotonic() + 5.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(channel.sent_approval_cards) == 1
        card = channel.sent_approval_cards[0]
        card_payload = card.payload.card_payload
        assert card_payload.interaction_kind == "task_followup"
        assert len(card_payload.embedded_images) == 1
        assert card_payload.embedded_images[0][1] == "训练曲线"
        assert any("hello.txt" in note for note in card_payload.attachment_notes)
        # hello.txt 应紧随卡片以文件消息发出，app.py 和 .env 绝不发出
        assert len(channel.sent_files) == 2
        assert channel.sent_files[-1]["display_name"] == "hello.txt"

        # 确认仍可正常回复该带图卡片继续下一轮任务
        channel.simulate_reply_text(card.message_id, "导出 PDF 版本")
        t.join(timeout=6.0)
        assert box["proc"].returncode == 0
        out = json.loads(box["proc"].stdout.decode("utf-8"))
        assert out["decision"] == "continue"
        assert "导出 PDF 版本" in out["reason"]


def test_attachment_guard_empty_roots_and_credentials(tmp_path: Path) -> None:
    report = tmp_path / "report.txt"
    report.write_text("ok", encoding="utf-8")
    for roots in (None, [], [""], ["."], [report], [tmp_path / "missing"], ["bad\0path"]):
        audit = validate_attachments([report], privacy_mode="strict", allowed_roots=roots)
        assert not audit.accepted
        assert audit.rejected[0].reason_code == "outside_allowed_root"
    for name in (
        ".dsh/.credentials.yaml", "credentials.yml", ".credentials.json", "auth.json",
        ".codex/auth.json", ".claude/settings.json", ".gemini/config/config.json",
        ".gemini/CONFIG/sidecars/example.json",
    ):
        audit = validate_attachments([tmp_path / name], privacy_mode="strict", allowed_roots=[tmp_path])
        assert audit.rejected[0].reason_code == "sensitive_file_blocked"


def test_gateway_limits_attachment_roots(tmp_config_path: Path, tmp_path: Path) -> None:
    """网关以启用的工作区为上限，允许 Hook 的 Brain 产物。"""
    ws = tmp_path / "project"
    other = tmp_path / "other"
    app = tmp_path / ".gemini" / "antigravity"
    brain = app / "brain" / "conversation"
    for folder in (ws, other, brain):
        folder.mkdir(parents=True)
        (folder / "plot.png").write_bytes(b"plot")
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(cfg.gateway, ipc_mode="tcp_loopback", tcp_port=0),
        agents=(
            AgentConfig("antigravity", "AG", workspace_roots=(ws,)),
            AgentConfig("dsh", "DSH", workspace_roots=(other,)),
            AgentConfig("disabled", "Disabled", enabled=False, workspace_roots=(tmp_path,)),
        ),
        remote_launch=replace(cfg.remote_launch, desktop_app_data_dir=app),
    )
    channel = MockChannel(initially_connected=True)
    with CoreGatewayDaemon(cfg, channel=channel) as daemon:
        ipc = LocalIPCClient(host="127.0.0.1", port=daemon.ipc_port, auth_token=daemon.auth_token)
        for directory, fields in (
            (ws, {}), (ws, {"allowed_roots": [str(tmp_path)]}),
            (ws, {"agent_id": "unknown", "cwd": str(ws)}),
            (ws, {"agent_id": "disabled", "cwd": str(ws)}),
            (other, {"agent_id": "antigravity", "cwd": str(other)}),
            (other, {"agent_id": "antigravity", "allowed_roots": [str(ws), str(other)]}),
            (brain, {"source": "mcp_server", "cwd": str(brain)}),
        ):
            result = ipc.send_artifacts({"attachments": [str(directory / "plot.png")], **fields})
            assert not result["sent"]
            assert result["rejected"][0]["reason_code"] == "outside_allowed_root"
        details = {"agent_id": "antigravity", "allowed_roots": [str(other)]}
        attachments = [str(other / "plot.png")]
        ipc.send_event({
            "source": "mcp_server", "agent_id": "antigravity", "metadata": details,
            "attachments": attachments, "voice_brief": "附件边界检查",
        })
        pending = ipc.request_approval({
            "source": "antigravity_hook", "tool_name": "Bash",
            "tool_input": {"command": "python train.py"},
            "context": {**details, "attachments": attachments},
        }, wait=False)
        assert pending["status"] == "pending"
        assert not channel.sent_event_cards[-1].payload.card_payload.embedded_images
        assert not channel.sent_approval_cards[-1].payload.card_payload.embedded_images
        assert not channel.sent_images
        for directory, source in ((ws, "mcp_server"), (brain, "antigravity_hook")):
            result = ipc.send_artifacts({
                "attachments": ["plot.png"], "cwd": str(directory),
                "source": source, "agent_id": "antigravity",
            })
            assert [item["name"] for item in result["sent"]] == ["plot.png"]
        assert len(channel.sent_images) == 2


def test_gateway_remote_and_default_workspace(tmp_config_path: Path, tmp_path: Path, monkeypatch) -> None:
    """未配置 Agent 时，远程基目录和启动目录不能由请求覆盖。"""
    local = tmp_path / "local"
    remote = tmp_path / "remote"
    local.mkdir()
    remote.mkdir()
    monkeypatch.chdir(local)
    cfg, _ = ensure_config(tmp_config_path)
    for enabled, allowed, blocked in ((False, local, remote), (True, remote, local)):
        config = replace(
            cfg, remote_launch=replace(cfg.remote_launch, enabled=enabled, workspace_base_dir=remote),
        )
        registry = AgentRegistry(config)
        assert registry.attachment_roots("", "mcp_server") == [allowed]
        assert blocked not in registry.attachment_roots("antigravity", "mcp_server")
