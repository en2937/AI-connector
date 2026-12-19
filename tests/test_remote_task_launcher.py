"""手机飞书主动发起远程任务、工作区/对话发现、新建工作区与持久化续聊全链路测试。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)
import pytest

from ai_connector.channels.base import ChannelHandlers
from ai_connector.channels.feishu import (
    FeishuChannel,
    build_launcher_card_json,
    build_new_workspace_card_json,
)
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import (
    ConfigValidationError,
    GatewayConfig,
    MobileConfig,
    RemoteLaunchConfig,
    ensure_config,
    load_config,
    render_example_config,
)
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.task_launcher import (
    AgentLauncher,
    AntigravityCLILauncher,
    LaunchRequest,
    LaunchResult,
    RunningProcessHandle,
    _parse_agy_json_output,
)
from ai_connector.gateway.workspace_registry import (
    WorkspaceRegistry,
    folder_uri_to_path,
    path_to_folder_uri,
    validate_workspace_name,
)


def _create_fake_conv_db(
    db_path: Path,
    rows: list[tuple[str, str, str, str, str, str, str, str]],
) -> None:
    """构造与 Antigravity conversation_summaries.db 兼容的只读测试库。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            preview TEXT NOT NULL DEFAULT '',
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time TEXT NOT NULL,
            workspace_uris TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            project_id TEXT NOT NULL DEFAULT '',
            agent_name TEXT NOT NULL DEFAULT '',
            parent_conversation_id TEXT NOT NULL DEFAULT ''
        )
        """
    )
    # 补充 app_data_dir 列以对齐真实表结构
    con.execute("ALTER TABLE conversation_summaries ADD COLUMN app_data_dir TEXT NOT NULL DEFAULT ''")
    for cid, title, preview, ts, uris, status, pid, app_dir in rows:
        con.execute(
            """
            INSERT INTO conversation_summaries (
                conversation_id, title, preview, last_modified_time,
                workspace_uris, status, project_id, parent_conversation_id, app_data_dir
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (cid, title, preview, ts, uris, status, pid, app_dir),
        )
    con.commit()
    con.close()


def _write_project_json(projects_dir: Path, pid: str, name: str, folder_path: Path) -> None:
    projects_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "id": pid,
        "name": name,
        "projectResources": {
            "resources": [{"folderUri": path_to_folder_uri(folder_path)}]
        },
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
    }
    (projects_dir / f"{pid}.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


class _FakeHandle(RunningProcessHandle):
    def __init__(self, result: LaunchResult, delay: float = 0.0) -> None:
        self._result = result
        self._delay = delay
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def wait(self) -> LaunchResult:
        if self._delay > 0:
            if self._cancelled.wait(timeout=self._delay):
                return LaunchResult(
                    ok=False,
                    conversation_id=self._result.conversation_id,
                    response_text="",
                    error="用户已手动中止任务",
                    cancelled=True,
                )
        return self._result


class _FakeLauncher(AgentLauncher):
    def __init__(self, *, delay: float = 0.0) -> None:
        self.requests: list[LaunchRequest] = []
        self._delay = delay
        self._counter = 0

    def start(self, request: LaunchRequest) -> RunningProcessHandle:
        self.requests.append(request)
        self._counter += 1
        conv_id = request.conversation_id or f"conv-created-{self._counter:03d}"
        resp_text = (
            f"详细执行过程：已完成指令「{request.prompt}」。\n\n---\n\n"
            f"📋 **任务摘要**\n已完成第 {self._counter} 轮任务（工作区 {request.project_name}），全部步骤执行成功。"
        )
        return _FakeHandle(
            LaunchResult(ok=True, conversation_id=conv_id, response_text=resp_text),
            delay=self._delay,
        )


def test_remote_launch_config_defaults_and_validation(tmp_config_path: Path) -> None:
    """验证 [remote_launch] 默认关闭、字段解析及非法配置拦截。"""
    base = render_example_config(base_dir=tmp_config_path.parent)
    tmp_config_path.write_text(base, encoding="utf-8")
    cfg = load_config(tmp_config_path)
    assert cfg.remote_launch.enabled is False
    assert cfg.remote_launch.allowed_operator_ids == ()
    assert cfg.remote_launch.default_mode == "default"
    assert cfg.remote_launch.max_concurrent_tasks == 2

    for bad_line in (
        'default_mode = "yolo"',
        "task_timeout_seconds = 5",
        "max_concurrent_tasks = 99",
        'launcher = "unknown"',
    ):
        bad_cfg = base.replace('default_mode = "default"', bad_line) if "default_mode" in bad_line else (
            base.replace("task_timeout_seconds = 1800", bad_line) if "task_timeout_seconds" in bad_line else (
                base.replace("max_concurrent_tasks = 2", bad_line) if "max_concurrent_tasks" in bad_line else (
                    base.replace('launcher = "agy"', bad_line)
                )
            )
        )
        tmp_config_path.write_text(bad_cfg, encoding="utf-8")
        with pytest.raises(ConfigValidationError):
            load_config(tmp_config_path)


@pytest.mark.parametrize("db_suffix", ["", "#%20"])
def test_workspace_registry_discovery_and_safe_creation(tmp_path: Path, db_suffix: str) -> None:
    """验证 Windows/中文 URI 编解码、对话聚合去重及新建工作区路径穿越防护。"""
    base_dir = tmp_path / "codex_projects"
    ws_a = base_dir / "项目Alpha"
    ws_b = base_dir / "ProjectBeta"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)

    uri_a = path_to_folder_uri(ws_a)
    parsed_a = folder_uri_to_path(uri_a)
    assert parsed_a is not None
    assert parsed_a.resolve() == ws_a.resolve()

    projects_dir = tmp_path / "projects"
    _write_project_json(projects_dir, "pid-a", "项目Alpha", ws_a)
    _write_project_json(projects_dir, "pid-b", "ProjectBeta", ws_b)
    # 写入虚拟无目录项目应被忽略
    (projects_dir / "default-cli-project.json").write_text(
        json.dumps({"id": "default-cli-project", "name": "CLI Project", "projectResources": {}}),
        encoding="utf-8",
    )

    db_cli = tmp_path / f"cli{db_suffix}.db"
    db_app = tmp_path / f"app{db_suffix}.db"
    _create_fake_conv_db(
        db_cli,
        [
            ("cid-1", "CLI 对话一", "", "2026-12-14T10:00:00Z", json.dumps([uri_a]), "IDLE", "pid-a", "antigravity-cli"),
            ("cid-2", "", "无标题预览文本", "2026-12-14T08:00:00Z", json.dumps([uri_a]), "IDLE", "pid-a", "antigravity-cli"),
        ],
    )
    _create_fake_conv_db(
        db_app,
        [
            # 同一 cid-1 以更新时间较新或标题为准去重
            ("cid-1", "App 更新标题", "", "2026-12-14T11:00:00Z", json.dumps([uri_a]), "IDLE", "pid-a", "antigravity"),
            ("cid-b1", "Beta 对话", "", "2026-12-14T12:00:00Z", "[]", "IDLE", "pid-b", "antigravity"),
        ],
    )

    reg = WorkspaceRegistry(
        workspace_base_dir=base_dir,
        projects_dir=projects_dir,
        conversation_db_paths=(db_cli, db_app, tmp_path / "missing.db"),
    )

    projects = reg.list_projects()
    assert [p.project_id for p in projects] == ["pid-b", "pid-a"]

    convs_a = reg.list_conversations("pid-a", workspace_path=ws_a)
    assert [c.conversation_id for c in convs_a] == ["cid-1", "cid-2"]
    assert convs_a[0].title == "App 更新标题"
    assert convs_a[1].title == "无标题预览文本"

    # 非法名称全部拒绝
    for bad_name in ("", "   ", "../evil", "a/b", r"a\b", ".hidden", "foo.", "CON", "a:b", "x" * 65):
        with pytest.raises(ValueError):
            validate_workspace_name(bad_name)
        with pytest.raises(ValueError):
            reg.create_workspace(bad_name)

    # 合法新建工作区
    created = reg.create_workspace("新科研实验_2026")
    assert created.workspace_path is not None
    assert created.workspace_path.is_dir()
    assert created.workspace_path.parent == base_dir.resolve()
    assert created.source_file.is_file()
    saved_json = json.loads(created.source_file.read_text(encoding="utf-8"))
    assert saved_json["name"] == "新科研实验_2026"
    assert saved_json["id"] == created.project_id

    # 重名拒绝
    with pytest.raises(ValueError):
        reg.create_workspace("新科研实验_2026")


def test_agy_command_builder_and_json_parser(tmp_path: Path) -> None:
    """验证 agy 参数组装（严禁免审批开关）及阶段0实测 JSON 结构解析。"""
    launcher = AntigravityCLILauncher(agy_binary="agy")
    cmd_new = launcher.build_command(
        LaunchRequest(
            task_id="rt-1",
            project_id="pid-1",
            project_name="AI-connector",
            workspace_path=tmp_path,
            prompt="跑测试",
            conversation_id=None,
            mode="default",
        )
    )
    assert cmd_new == ["agy", "--project", "pid-1", "-p", "跑测试", "--output-format", "json"]
    assert "--dangerously-skip-permissions" not in cmd_new

    cmd_resume = launcher.build_command(
        LaunchRequest(
            task_id="rt-2",
            project_id="pid-1",
            project_name="AI-connector",
            workspace_path=tmp_path,
            prompt="继续",
            conversation_id="cid-xyz",
            mode="plan",
        )
    )
    assert cmd_resume == [
        "agy",
        "--conversation",
        "cid-xyz",
        "-p",
        "继续",
        "--output-format",
        "json",
        "--mode",
        "plan",
    ]

    sample_stdout = json.dumps(
        {
            "conversation_id": "217afa48-eafb-4dd3-9606-4c058e425627",
            "status": "SUCCESS",
            "response": "OK\n",
            "num_turns": 1,
        }
    )
    cid, resp, status = _parse_agy_json_output(sample_stdout, fallback_conversation_id=None)
    assert cid == "217afa48-eafb-4dd3-9606-4c058e425627"
    assert resp == "OK\n"
    assert status == "SUCCESS"


def test_remote_task_auth_fail_closed_and_full_lifecycle_with_restart_resume(
    tmp_path: Path,
) -> None:
    """端到端测试：白名单 Fail-Closed、/task 级联切换、提交执行、新建工作区、中止与重启后回复续聊。"""
    base_dir = tmp_path / "codex_projects"
    ws_1 = base_dir / "LabA"
    ws_2 = base_dir / "LabB"
    ws_1.mkdir(parents=True)
    ws_2.mkdir(parents=True)

    projects_dir = tmp_path / "projects"
    _write_project_json(projects_dir, "pid-1", "LabA", ws_1)
    _write_project_json(projects_dir, "pid-2", "LabB", ws_2)

    db_conv = tmp_path / "convs.db"
    _create_fake_conv_db(
        db_conv,
        [
            ("cid-lab-a1", "LabA 训练调优", "", "2026-12-14T10:00:00Z", "[]", "IDLE", "pid-1", "antigravity"),
            ("cid-lab-b1", "LabB 论文绘图", "", "2026-12-14T11:00:00Z", "[]", "IDLE", "pid-2", "antigravity"),
        ],
    )

    cfg_path = tmp_path / "config.toml"
    base_cfg, _ = ensure_config(cfg_path)

    def _build_cfg(enabled: bool, allowed_ops: tuple[str, ...]) -> object:
        return replace(
            base_cfg,
            gateway=GatewayConfig(
                ipc_mode="tcp_loopback",
                tcp_host="127.0.0.1",
                tcp_port=0,
                db_path=tmp_path / "gateway.db",
                auth_token_path=tmp_path / "gateway.token",
            ),
            mobile=MobileConfig(provider="mock", privacy_mode="strict"),
            remote_launch=RemoteLaunchConfig(
                enabled=enabled,
                allowed_operator_ids=allowed_ops,
                workspace_base_dir=base_dir,
                projects_dir=projects_dir,
                conversation_db_paths=(db_conv,),
                default_mode="default",
                task_timeout_seconds=120,
                max_concurrent_tasks=2,
            ),
        )

    # 1. Fail-Closed：enabled=False 或不在白名单均拒绝
    ch_disabled = MockChannel(initially_connected=True)
    launcher_disabled = _FakeLauncher()
    with CoreGatewayDaemon(
        _build_cfg(False, ("ou_owner",)),
        channel=ch_disabled,
        auth_token="tok-1",
        task_launcher=launcher_disabled,
    ):
        ch_disabled.simulate_incoming_message("/task", operator_id="ou_owner", chat_type="p2p")
        assert ch_disabled.sent_raw_cards == []
        assert len(ch_disabled.sent_text_messages) == 1
        assert "拒绝访问" in ch_disabled.sent_text_messages[0]
        assert launcher_disabled.requests == []

    # 2. 启用后：非白名单群聊静默拒绝，白名单用户走通级联、提交、完成卡片及重启后回复续聊
    ch1 = MockChannel(initially_connected=True)
    launcher1 = _FakeLauncher()
    cfg_enabled = _build_cfg(True, ("ou_owner",))

    with CoreGatewayDaemon(
        cfg_enabled,
        channel=ch1,
        auth_token="tok-2",
        task_launcher=launcher1,
    ) as daemon1:
        # 非白名单群聊静默忽略
        ch1.simulate_incoming_message("/task", operator_id="ou_stranger", chat_type="group")
        assert ch1.sent_raw_cards == []
        assert ch1.sent_text_messages == []

        # 白名单用户发送 /task -> 收到启动器卡片
        ch1.simulate_incoming_message("/task", operator_id="ou_owner", chat_type="p2p")
        assert len(ch1.sent_raw_cards) == 1
        launcher_msg_id, launcher_card = ch1.sent_raw_cards[0]
        assert launcher_card["header"]["template"] == "blue"
        assert "发起远程任务" in launcher_card["header"]["title"]["content"]

        # 级联切换工作区至 pid-1 -> 刷新出 LabA 的对话选项
        ack_proj = ch1.simulate_launcher_action(
            "select_project",
            message_id=launcher_msg_id,
            selected_option="pid-1",
            operator_id="ou_owner",
        )
        assert ack_proj.toast_type == "success"
        assert ack_proj.refreshed_raw_card is not None
        assert "cid-lab-a1" in json.dumps(ack_proj.refreshed_raw_card, ensure_ascii=False)

        # 选择历史对话 cid-lab-a1 并提交任务
        ch1.simulate_launcher_action(
            "select_conversation",
            message_id=launcher_msg_id,
            selected_option="cid-lab-a1",
            operator_id="ou_owner",
        )
        ack_submit = ch1.simulate_launcher_action(
            "submit_task",
            message_id=launcher_msg_id,
            form_value={"prompt": "运行第一轮消融实验"},
            operator_id="ou_owner",
        )
        assert ack_submit.toast_type == "success"
        assert ack_submit.refreshed_raw_card is not None
        assert "远程任务运行中" in ack_submit.refreshed_raw_card["header"]["title"]["content"]

        deadline = time.monotonic() + 5.0
        while len(ch1.sent_raw_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(ch1.sent_raw_cards) == 2
        result_msg_id, result_card = ch1.sent_raw_cards[1]
        assert result_card["header"]["template"] == "green"
        result_str = json.dumps(result_card, ensure_ascii=False)
        assert "已完成第 1 轮任务（工作区 LabA）" in result_str
        assert "详细执行过程" not in result_str

        assert len(launcher1.requests) == 1
        assert launcher1.requests[0].conversation_id == "cid-lab-a1"
        assert launcher1.requests[0].project_id == "pid-1"

        # 验证新建工作区并直接启动首条任务
        ch1.simulate_incoming_message("/task", operator_id="ou_owner", chat_type="p2p")
        ws_panel_msg_id, _ = ch1.sent_raw_cards[2]
        ack_open_ws = ch1.simulate_launcher_action(
            "open_new_workspace",
            message_id=ws_panel_msg_id,
            operator_id="ou_owner",
        )
        assert ack_open_ws.refreshed_raw_card is not None
        assert "新建工作区" in ack_open_ws.refreshed_raw_card["header"]["title"]["content"]

        ack_create_ws = ch1.simulate_launcher_action(
            "create_workspace",
            message_id=ws_panel_msg_id,
            form_value={"workspace_name": "PaperBench2026", "initial_prompt": "初始化项目结构"},
            operator_id="ou_owner",
        )
        assert ack_create_ws.toast_type == "success"
        assert (base_dir / "PaperBench2026").is_dir()

        deadline = time.monotonic() + 5.0
        while len(ch1.sent_raw_cards) < 4 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert daemon1.remote_task_manager.active_task_count() == 0

    # 3. 模拟网关重启（新 Daemon 实例复用同一 SQLite）-> 直接回复历史绿色结果卡片续聊
    ch2 = MockChannel(initially_connected=True)
    launcher2 = _FakeLauncher()
    with CoreGatewayDaemon(
        cfg_enabled,
        channel=ch2,
        auth_token="tok-3",
        task_launcher=launcher2,
    ):
        handled = ch2.simulate_reply_text(
            result_msg_id,
            "继续分析验证集误差分布",
            operator_id="ou_owner",
        )
        assert handled is True

        deadline = time.monotonic() + 5.0
        while len(ch2.sent_raw_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(launcher2.requests) == 1
        assert launcher2.requests[0].conversation_id == "cid-lab-a1"
        assert launcher2.requests[0].prompt == "继续分析验证集误差分布"
        assert ch2.sent_raw_cards[1][1]["header"]["template"] == "green"


def test_remote_task_cancel_and_feishu_adapter_cascade_callback(tmp_path: Path) -> None:
    """验证运行中任务中止及 FeishuChannel 下 select_static / form_value / 顶层消息路由。"""
    base_dir = tmp_path / "codex_projects"
    ws_1 = base_dir / "DemoWS"
    ws_1.mkdir(parents=True)
    projects_dir = tmp_path / "projects"
    _write_project_json(projects_dir, "pid-demo", "DemoWS", ws_1)

    class _FakeMsgAPI:
        def __init__(self) -> None:
            self.created: list = []
            self.patched: list = []
            self._seq = 0

        def create(self, req):
            self._seq += 1
            self.created.append(req)
            return SimpleNamespace(
                success=lambda: True,
                code=0,
                msg="ok",
                data=SimpleNamespace(message_id=f"om_raw_{self._seq}"),
            )

        def patch(self, req):
            self.patched.append(req)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    fake_api = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_FakeMsgAPI()))
    )
    feishu = FeishuChannel(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="oc_group",
        api_client=fake_api,
    )
    cfg_path = tmp_path / "cfg.toml"
    base_cfg, _ = ensure_config(cfg_path)
    cfg = replace(
        base_cfg,
        gateway=GatewayConfig(
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "gw.db",
            auth_token_path=tmp_path / "gw.token",
        ),
        mobile=MobileConfig(provider="mock", privacy_mode="strict"),
        remote_launch=RemoteLaunchConfig(
            enabled=True,
            allowed_operator_ids=("ou_feishu_user",),
            workspace_base_dir=base_dir,
            projects_dir=projects_dir,
            conversation_db_paths=(),
        ),
    )

    slow_launcher = _FakeLauncher(delay=5.0)
    daemon = CoreGatewayDaemon(
        cfg,
        channel=feishu,
        auth_token="tok-fs",
        task_launcher=slow_launcher,
    )
    feishu._handlers = ChannelHandlers(
        on_card_action=daemon.approval_engine.handle_channel_card_action,
        on_reply_text=daemon._route_reply_text,
        on_disconnect=daemon.approval_engine.on_channel_disconnected,
        on_incoming_message=daemon.remote_task_manager.handle_incoming_message,
        on_launcher_action=daemon.remote_task_manager.handle_launcher_action,
    )
    feishu._connected = True
    daemon.storage.initialize()

    try:
        # 1. 飞书群 @机器人 /task 顶层消息
        feishu.handle_message_receive(
            P2ImMessageReceiveV1(
                {
                    "event": {
                        "sender": {"sender_id": {"open_id": "ou_feishu_user"}},
                        "message": {
                            "message_id": "om_in_1",
                            "chat_id": "oc_group",
                            "chat_type": "group",
                            "message_type": "text",
                            "content": json.dumps({"text": "@_user_1 /task"}, ensure_ascii=False),
                        },
                    }
                }
            )
        )
        assert len(fake_api.im.v1.message.created) == 1
        panel_msg_id = "om_raw_1"

        # 2. 飞书 select_static 回调 (option + kind="remote_launcher")
        trig_mode = P2CardActionTrigger(
            {
                "event": {
                    "operator": {"open_id": "ou_feishu_user"},
                    "action": {
                        "tag": "select_static",
                        "option": "plan",
                        "value": {"kind": "remote_launcher", "action": "select_mode"},
                    },
                    "context": {"open_message_id": panel_msg_id},
                }
            }
        )
        resp_mode = feishu.handle_card_action_trigger(trig_mode)
        assert isinstance(resp_mode, P2CardActionTriggerResponse)
        marshaled_mode = json.loads(lark.JSON.marshal(resp_mode))
        assert marshaled_mode["toast"]["type"] == "success"
        assert marshaled_mode["card"]["type"] == "raw"

        # 3. 飞书表单提交启动长耗时任务并随即点击中止
        trig_submit = P2CardActionTrigger(
            {
                "event": {
                    "operator": {"open_id": "ou_feishu_user"},
                    "action": {
                        "tag": "button",
                        "value": {"kind": "remote_launcher", "action": "submit_task"},
                        "form_value": {"prompt": "执行慢任务测试"},
                    },
                    "context": {"open_message_id": panel_msg_id},
                }
            }
        )
        resp_submit = feishu.handle_card_action_trigger(trig_submit)
        marshaled_submit = json.loads(lark.JSON.marshal(resp_submit))
        assert marshaled_submit["toast"]["type"] == "success"
        running_card = marshaled_submit["card"]["data"]
        assert "btn_cancel_task" in json.dumps(running_card, ensure_ascii=False)

        running_tasks = daemon.storage.list_remote_tasks(status="running")
        assert len(running_tasks) == 1
        tid = running_tasks[0].task_id

        trig_cancel = P2CardActionTrigger(
            {
                "event": {
                    "operator": {"open_id": "ou_feishu_user"},
                    "action": {
                        "tag": "button",
                        "value": {
                            "kind": "remote_launcher",
                            "action": "cancel_task",
                            "task_id": tid,
                        },
                    },
                    "context": {"open_message_id": panel_msg_id},
                }
            }
        )
        resp_cancel = feishu.handle_card_action_trigger(trig_cancel)
        assert json.loads(lark.JSON.marshal(resp_cancel))["toast"]["type"] == "info"

        deadline = time.monotonic() + 4.0
        while daemon.remote_task_manager.active_task_count() > 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        final_task = daemon.storage.get_remote_task(tid)
        assert final_task is not None
        assert final_task.status == "cancelled"
    finally:
        daemon.remote_task_manager.shutdown()
        daemon.storage.close()


def _collect_card_constraints(node: object, inputs: list[dict], element_ids: list[str]) -> None:
    if isinstance(node, dict):
        if "element_id" in node:
            element_ids.append(str(node["element_id"]))
        if node.get("tag") == "input":
            inputs.append(node)
        for val in node.values():
            _collect_card_constraints(val, inputs, element_ids)
    elif isinstance(node, list):
        for item in node:
            _collect_card_constraints(item, inputs, element_ids)


def test_launcher_and_new_workspace_cards_structure() -> None:
    """校验 Card JSON 2.0 结构合法性（select_static 在 form 外、input.max_length<=1000 且 element_id<=20）。"""
    card = build_launcher_card_json(
        panel_id="pnl_test",
        projects=[("p1", "Proj1")],
        selected_project_id="p1",
        conversations=[("c1", "Conv1")],
        selected_conversation_id="__NEW__",
        selected_mode="default",
        prefill_prompt="x" * 1500,
    )
    elements = card["body"]["elements"]
    tags = [e["tag"] for e in elements]
    assert "select_static" in tags
    assert "form" in tags
    # 确保回调型 select_static 在顶层而非被吞进 form
    form_elem = next(e for e in elements if e["tag"] == "form")
    form_child_tags = [c["tag"] for c in form_elem["elements"]]
    assert "select_static" not in form_child_tags

    ws_card = build_new_workspace_card_json(panel_id="pnl_test", base_dir_display="~/codex_projects")
    assert ws_card["schema"] == "2.0"
    assert "workspace_name" in json.dumps(ws_card, ensure_ascii=False)

    for target_card in (card, ws_card):
        inputs: list[dict] = []
        element_ids: list[str] = []
        _collect_card_constraints(target_card, inputs, element_ids)
        assert inputs
        for inp in inputs:
            ml = inp.get("max_length")
            assert isinstance(ml, int) and 1 <= ml <= 1000
            if "default_value" in inp:
                assert len(inp["default_value"]) <= 1000
        for eid in element_ids:
            assert 1 <= len(eid) <= 20


def test_feishu_zero_width_post_message_and_chat_id_routing(
    tmp_path: Path, capsys
) -> None:
    """验证带零宽字符的 /task、post 富文本消息及按来源 chat_id 原路回复。"""
    base_dir = tmp_path / "codex_projects"
    ws_1 = base_dir / "DemoWS"
    ws_1.mkdir(parents=True)
    projects_dir = tmp_path / "projects"
    _write_project_json(projects_dir, "pid-demo", "DemoWS", ws_1)

    class _RecordingMsgAPI:
        def __init__(self) -> None:
            self.created: list = []
            self._seq = 0

        def create(self, req):
            self._seq += 1
            self.created.append(req)
            return SimpleNamespace(
                success=lambda: True,
                code=0,
                msg="ok",
                data=SimpleNamespace(message_id=f"om_route_{self._seq}"),
            )

    fake_api = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_RecordingMsgAPI()))
    )
    feishu = FeishuChannel(
        app_id="cli_test",
        app_secret="sec_test",
        receive_id="oc_default_group",
        receive_id_type="chat_id",
        api_client=fake_api,
    )
    cfg_path = tmp_path / "cfg.toml"
    base_cfg, _ = ensure_config(cfg_path)
    cfg = replace(
        base_cfg,
        gateway=GatewayConfig(
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "gw.db",
            auth_token_path=tmp_path / "gw.token",
        ),
        mobile=MobileConfig(provider="mock", privacy_mode="strict"),
        remote_launch=RemoteLaunchConfig(
            enabled=True,
            allowed_operator_ids=("ou_feishu_user",),
            workspace_base_dir=base_dir,
            projects_dir=projects_dir,
            conversation_db_paths=(),
        ),
    )

    daemon = CoreGatewayDaemon(
        cfg,
        channel=feishu,
        auth_token="tok-route",
        task_launcher=_FakeLauncher(),
    )
    feishu._handlers = ChannelHandlers(
        on_card_action=daemon.approval_engine.handle_channel_card_action,
        on_reply_text=daemon._route_reply_text,
        on_disconnect=daemon.approval_engine.on_channel_disconnected,
        on_incoming_message=daemon.remote_task_manager.handle_incoming_message,
        on_launcher_action=daemon.remote_task_manager.handle_launcher_action,
    )
    feishu._connected = True
    daemon.storage.initialize()

    try:
        # 1. 带零宽字符与不间断空格的群聊 @机器人 /task
        feishu.handle_message_receive(
            P2ImMessageReceiveV1(
                {
                    "event": {
                        "sender": {"sender_id": {"open_id": "ou_feishu_user"}},
                        "message": {
                            "message_id": "om_zw_1",
                            "chat_id": "oc_default_group",
                            "chat_type": "group",
                            "message_type": "text",
                            "content": json.dumps(
                                {"text": "@_user_1\u00a0\u200b/task"},
                                ensure_ascii=False,
                            ),
                        },
                    }
                }
            )
        )
        assert len(fake_api.im.v1.message.created) == 1
        req1 = fake_api.im.v1.message.created[0]
        assert req1.request_body.receive_id == "oc_default_group"

        # 2. 单聊场景发送 post 富文本 /task -> 必须原路回发到单聊 chat_id
        feishu.handle_message_receive(
            P2ImMessageReceiveV1(
                {
                    "event": {
                        "sender": {"sender_id": {"open_id": "ou_feishu_user"}},
                        "message": {
                            "message_id": "om_post_1",
                            "chat_id": "oc_p2p_chat_888",
                            "chat_type": "p2p",
                            "message_type": "post",
                            "content": json.dumps(
                                {
                                    "title": "",
                                    "content": [
                                        [{"tag": "text", "text": "\u200b/task\u00a0帮我跑单测"}]
                                    ],
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                }
            )
        )
        assert len(fake_api.im.v1.message.created) == 2
        req2 = fake_api.im.v1.message.created[1]
        assert req2.receive_id_type == "chat_id"
        assert req2.request_body.receive_id == "oc_p2p_chat_888"
        assert "帮我跑单测" in req2.request_body.content

        err_out = capsys.readouterr().err
        assert "[FeishuChannel] 收到消息" in err_out
    finally:
        daemon.remote_task_manager.shutdown()
        daemon.storage.close()


def test_remote_task_send_raw_card_failure_logs_and_sends_fallback_text(
    tmp_path: Path, capsys
) -> None:
    """发卡失败时必须向 stderr 输出错误日志并原路回发文本提示，禁止静默吞错。"""
    base_dir = tmp_path / "codex_projects"
    ws_1 = base_dir / "DemoWS"
    ws_1.mkdir(parents=True)
    projects_dir = tmp_path / "projects"
    _write_project_json(projects_dir, "pid-demo", "DemoWS", ws_1)

    class _CardFailChannel(MockChannel):
        def send_raw_card(self, card_dict, *, receive_id=None, receive_id_type=None):
            del card_dict, receive_id, receive_id_type
            from ai_connector.channels.base import ChannelDelivery

            return ChannelDelivery(ok=False, error="feishu send failed code=230099 msg=invalid max_length")

    cfg_path = tmp_path / "cfg_fail.toml"
    base_cfg, _ = ensure_config(cfg_path)
    cfg = replace(
        base_cfg,
        gateway=GatewayConfig(
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=tmp_path / "gw_fail.db",
            auth_token_path=tmp_path / "gw_fail.token",
        ),
        mobile=MobileConfig(provider="mock", privacy_mode="strict"),
        remote_launch=RemoteLaunchConfig(
            enabled=True,
            allowed_operator_ids=("ou_owner",),
            workspace_base_dir=base_dir,
            projects_dir=projects_dir,
            conversation_db_paths=(),
        ),
    )

    ch = _CardFailChannel(initially_connected=True)
    with CoreGatewayDaemon(
        cfg,
        channel=ch,
        auth_token="tok-fail",
        task_launcher=_FakeLauncher(),
    ):
        ch.simulate_incoming_message(
            "/task",
            operator_id="ou_owner",
            chat_type="p2p",
            chat_id="oc_p2p_direct_1",
        )
        assert ch.sent_raw_cards == []
        assert len(ch.sent_text_messages) == 1
        assert "弹出远程任务面板失败" in ch.sent_text_messages[0]
        assert "230099" in ch.sent_text_messages[0]
        assert ch.sent_text_targets == [("oc_p2p_direct_1", "chat_id")]

        err_out = capsys.readouterr().err
        assert "[RemoteTaskManager] 发送远程任务启动面板失败" in err_out


def test_workspace_registry_resolves_gitfolder_and_multiroot_projects(
    tmp_path: Path,
) -> None:
    """支持 gitFolder/folder 嵌套结构及多根工作区回退，不误把次级目录当主路径。"""
    base_dir = tmp_path / "codex_projects"
    ws_primary = base_dir / "AI-connector"
    ws_secondary = tmp_path / "DSH"
    ws_folder_nested = base_dir / "NestedFolder"
    ws_missing = base_dir / "MissingDir"
    ws_fallback_only = base_dir / "FallbackOnly"
    ws_primary.mkdir(parents=True)
    ws_secondary.mkdir(parents=True)
    ws_folder_nested.mkdir(parents=True)

    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True)

    # 1. 多根工作区：首项为 gitFolder.folderUri，次项为普通 folderUri
    (projects_dir / "pid-multi.json").write_text(
        json.dumps(
            {
                "id": "pid-multi",
                "name": "AI-connector",
                "projectResources": {
                    "resources": [
                        {"gitFolder": {"folderUri": path_to_folder_uri(ws_primary)}},
                        {"folderUri": path_to_folder_uri(ws_secondary)},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    # 2. folder.folderUri 嵌套结构
    (projects_dir / "pid-folder.json").write_text(
        json.dumps(
            {
                "id": "pid-folder",
                "name": "NestedFolder",
                "projectResources": {
                    "resources": [
                        {"folder": {"folderUri": path_to_folder_uri(ws_folder_nested)}}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    # 3. 多根项目首项目录已不存在时，应优先选取后续仍存在的目录
    (projects_dir / "pid-skip-missing.json").write_text(
        json.dumps(
            {
                "id": "pid-skip-missing",
                "name": "SkipMissing",
                "projectResources": {
                    "resources": [
                        {"gitFolder": {"folderUri": path_to_folder_uri(ws_missing)}},
                        {"folderUri": path_to_folder_uri(ws_secondary)},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    # 4. 全部目录均不存在时回退为首个合法 URI 路径，且 projectResources=null 不抛异常
    (projects_dir / "pid-fallback.json").write_text(
        json.dumps(
            {
                "id": "pid-fallback",
                "name": "FallbackOnly",
                "projectResources": {
                    "resources": [
                        {"gitFolder": {"folderUri": path_to_folder_uri(ws_fallback_only)}}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (projects_dir / "pid-null.json").write_text(
        json.dumps({"id": "pid-null", "name": "NullResources", "projectResources": None}),
        encoding="utf-8",
    )

    reg = WorkspaceRegistry(
        workspace_base_dir=base_dir,
        projects_dir=projects_dir,
        conversation_db_paths=(),
    )

    proj_multi = reg.get_project("pid-multi")
    assert proj_multi is not None
    assert proj_multi.workspace_path is not None
    assert proj_multi.workspace_path.resolve() == ws_primary.resolve()

    proj_folder = reg.get_project("pid-folder")
    assert proj_folder is not None
    assert proj_folder.workspace_path is not None
    assert proj_folder.workspace_path.resolve() == ws_folder_nested.resolve()

    proj_skip = reg.get_project("pid-skip-missing")
    assert proj_skip is not None
    assert proj_skip.workspace_path is not None
    assert proj_skip.workspace_path.resolve() == ws_secondary.resolve()

    proj_fallback = reg.get_project("pid-fallback")
    assert proj_fallback is not None
    assert proj_fallback.workspace_path is not None
    assert proj_fallback.workspace_path.resolve() == ws_fallback_only.resolve(strict=False)

    assert reg.find_project_by_path(ws_primary) is not None
    assert reg.find_project_by_path(ws_primary).project_id == "pid-multi"
