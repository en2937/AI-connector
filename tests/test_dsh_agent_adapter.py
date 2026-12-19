"""DeepSeek Harness 原生 Agent adapter 生成器与任务执行闭环测试。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import (
    AgentConfig,
    DelegationConfig,
    ensure_config,
)
from ai_connector.dsh_plugin import (
    build_agent_adapter_mjs,
    build_cordis_managed_block,
    build_gateway_autostart_mjs,
    install_dsh_plugin,
    inspect_dsh_integration,
)
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.ipc_client import LocalIPCClient

TOKEN = "dsh-adapter-test-token"
AGENT_ID = "deepseek-harness"


def _node_bin() -> str:
    node_bin = shutil.which("node")
    assert node_bin is not None, "测试环境必须可用 node 才能验证 DSH adapter 闭环"
    return node_bin


def _make_daemon(
    tmp_path: Path, tmp_config_path: Path, workspace: Path
) -> tuple[MockChannel, CoreGatewayDaemon]:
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
            db_path=tmp_path / "adapter_state.db",
            auth_token_path=tmp_path / "gateway.token",
            sweep_interval_seconds=0.05,
        ),
        agents=(agent,),
        delegation=delegation,
        remote_launch=replace(
            cfg.remote_launch,
            enabled=True,
            allowed_operator_ids=("ou_op",),
        ),
    )
    (tmp_path / "gateway.token").write_text(TOKEN, encoding="utf-8")
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token=TOKEN)
    return channel, daemon


def _write_node_gateway_config(path: Path, port: int, token_path: Path) -> None:
    path.write_text(
        "\n".join(
            [
                "[gateway]",
                'ipc_mode = "tcp_loopback"',
                'tcp_host = "127.0.0.1"',
                f"tcp_port = {port}",
                f'auth_token_path = "{token_path.as_posix()}"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def _write_adapter_assets(
    assets_dir: Path, node_config: Path, *, agent_id: str = AGENT_ID
) -> None:
    assets_dir.mkdir(parents=True, exist_ok=True)
    (assets_dir / "gateway-autostart.mjs").write_text(
        build_gateway_autostart_mjs(config_path=node_config, channel="mock"),
        encoding="utf-8",
    )
    (assets_dir / "agent-adapter.mjs").write_text(
        build_agent_adapter_mjs(config_path=node_config, agent_id=agent_id),
        encoding="utf-8",
    )


def _harness_env(
    *,
    assets_dir: Path,
    node_config: Path,
    scenario: str,
    fake_session_file: Path,
    result_file: Path,
    load_native: bool = False,
    adapter_config: dict | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "ADAPTER_DIR": str(assets_dir),
            "CONFIG_PATH": str(node_config),
            "SCENARIO": scenario,
            "FAKE_SESSION_FILE": str(fake_session_file),
            "RESULT_FILE": str(result_file),
            "LOAD_NATIVE_PLUGIN": "1" if load_native else "0",
            "AGENT_ID": AGENT_ID,
            "PYTHONUTF8": "1",
        }
    )
    if adapter_config:
        env["ADAPTER_CONFIG_JSON"] = json.dumps(adapter_config, ensure_ascii=False)
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return env


def _harness_script() -> Path:
    return Path(__file__).resolve().parent / "helpers" / "dsh_adapter_harness.mjs"


def _create_root_task(client: LocalIPCClient, workspace: Path, instruction: str) -> dict:
    created = client.delegate_task(
        {
            "instruction": instruction,
            "operator_id": "ou_op",
            "workspace_path": str(workspace),
            "session_id": "sess-dsh-adapter",
        }
    )
    return created["task"]


def test_adapter_generator_assets_patch_and_backup(tmp_path: Path) -> None:
    """安装器必须生成 adapter 资产、挂载托管条目、零密钥且修改前先做时间戳备份。"""
    dsh_home = tmp_path / "dsh_home"
    assets_dir = tmp_path / "assets"
    cfg_path = tmp_path / "config.toml"

    first = install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        config_path=cfg_path,
        channel="mock",
        dsh_agent_id="research-agent",
    )
    adapter_path = Path(first["agent_adapter_mjs_path"])
    source_path = Path(first["autostart_mjs_path"])
    assert adapter_path.is_file()
    patch_text = Path(first["cordis_patch_path"]).read_text(encoding="utf-8")
    assert "id: ai-connector-agent-adapter" in patch_text
    assert adapter_path.resolve().as_posix() in patch_text
    assert 'agentId: "research-agent"' in patch_text
    assert "@deepseek-ai/dsh-hooks-claude-code" not in patch_text

    adapter_text = adapter_path.read_text(encoding="utf-8")
    source_text = source_path.read_text(encoding="utf-8")
    assert "deepseek_harness_hook" in adapter_text
    assert "TASK_SESSION_ID_PREFIX" in adapter_text
    assert "isAdapterOwnedSession" in source_text
    assert "suppress_card_projection" in adapter_text
    for content in (adapter_text, source_text, patch_text):
        assert "AI_CONNECTOR_FEISHU_APP_SECRET" not in content

    # 修改心跳参数时只有 adapter 与 patch 需要备份。
    second = install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        config_path=cfg_path,
        channel="mock",
        dsh_agent_id="research-agent",
        agent_adapter_heartbeat_seconds=15,
    )
    assert len(second["backups"]) == 2
    assert Path(second["agent_adapter_backup_path"]).read_text(encoding="utf-8") == adapter_text
    assert Path(second["patch_backup_path"]).read_text(encoding="utf-8") == patch_text

    node_bin = _node_bin()
    for script in (adapter_path, source_path):
        proc = subprocess.run(
            [node_bin, "--check", str(script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    inspection = inspect_dsh_integration(dsh_home, profile="desktop", assets_dir=assets_dir)
    assert inspection["status"] == "ok"
    assert "ai-connector-agent-adapter" in inspection["mounted_plugins"]
    assert inspection["missing_plugins"] == []


def test_adapter_generator_rejects_invalid_agent_id_and_supports_disable() -> None:
    with pytest.raises(ValueError):
        build_agent_adapter_mjs(agent_id="bad agent id")
    block = build_cordis_managed_block(
        autostart_mjs_path=Path("/tmp/gateway-autostart.mjs"),
        hooks_json_path=Path("/tmp/hooks.json"),
        include_agent_adapter=False,
        channel="mock",
    )
    assert "ai-connector-agent-adapter" not in block
    assert "ai-connector-gateway" in block


def test_inspect_old_install_without_adapter_remains_ok(tmp_path: Path) -> None:
    """旧版仅挂载网关与 MCP 的配置仍判定 ok，并提示缺少可选 adapter。"""
    dsh_home = tmp_path / "dsh_home"
    assets_dir = tmp_path / "assets"
    install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        channel="mock",
        include_agent_adapter=False,
    )
    package = json.loads((assets_dir / "package.json").read_text(encoding="utf-8"))
    assert "./agent-adapter" not in package["exports"]
    assert not (assets_dir / "agent-adapter.mjs").exists()
    inspection = inspect_dsh_integration(dsh_home, profile="desktop", assets_dir=assets_dir)
    assert inspection["status"] == "ok"
    assert "ai-connector-agent-adapter" in inspection["missing_plugins"]
    assert "ai-connector-gateway" in inspection["mounted_plugins"]
    assert "ai-connector-mcp" in inspection["mounted_plugins"]


def test_adapter_mock_gateway_success_with_dedupe_and_source(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """真实网关（MockChannel）+ Node adapter：拉取、会话、prompt、事件回传与单卡去重。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        task = _create_root_task(client, ws, "请执行 adapter 测试任务")
        task_id = task["task_id"]
        result_file = tmp_path / "result.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="success",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            load_native=True,
        )
        proc = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["outcome"] == "ok"

        waited = client.wait_task(task_id, wait_seconds=5, timeout=10)
        assert waited["terminal"] is True
        final_task = waited["task"]
        assert final_task["status"] == "completed"
        assert final_task["state"] == "Done"

        mapping = json.loads(
            (assets_dir / "task-sessions.json").read_text(encoding="utf-8")
        )
        entry = mapping["tasks"][task_id]
        assert entry["session_id"].startswith("aiconn-task-")
        assert entry["status"] == "completed"

        event_types = [e["event_type"] for e in waited["events"]]
        assert "task_started" in event_types
        assert "task_completed" in event_types
        task_events = daemon.storage.list_agent_task_events(task_id=task_id)
        executed_events = [e for e in task_events if e.agent_id == AGENT_ID]
        assert executed_events
        for event_rec in executed_events:
            assert event_rec.metadata.get("suppress_card_projection") is True

        session_id = entry["session_id"]
        event_log = daemon.storage.list_events(session_id=session_id, limit=50)
        sources = {rec.source for rec in event_log}
        assert sources == {"deepseek_harness_hook"}
        logged_types = [rec.event_type for rec in event_log]
        assert "session_started" in logged_types
        assert "task_completed" in logged_types
        # 原生 DSH 完成监听必须跳过 adapter 管理的会话，不能产生第二张完成卡
        assert logged_types.count("task_completed") == 1
        completion_cards = [
            rec
            for rec in channel.sent_event_cards
            if rec.payload.card_payload.source == "deepseek_harness_hook"
            and rec.payload.card_payload.voice_brief
            and "完成" in rec.payload.card_payload.voice_brief
        ]
        assert len(completion_cards) == 1
        # 中间态事件只落盘审计，不推卡
        progress_cards = [
            rec
            for rec in channel.sent_event_cards
            if rec.payload.card_payload.source == "deepseek_harness_hook"
            and "开始" in rec.payload.card_payload.voice_brief
        ]
        assert progress_cards == []


def test_adapter_creates_dsh_workspace_and_attaches_session(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """任务携带工作区名称时，adapter 创建同名 DSH 工作区并用 workspaceId 挂载会话。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        created = client.delegate_task(
            {
                "instruction": "请验证 DSH 工作区分组",
                "operator_id": "ou_op",
                "workspace_path": str(ws),
                "metadata": {"workspace_name": "AI-connector"},
            }
        )
        task_id = created["task"]["task_id"]
        result_file = tmp_path / "result.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="success",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            load_native=False,
            # 等待至少一次后续心跳，验证工作区快照已上报网关
            extra_env={"POST_SCENARIO_WAIT_MS": "1400"},
        )
        proc = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["outcome"] == "ok"

        workspaces = result["workspaces"]
        created_ws = next(
            item for item in workspaces if Path(item["path"]).resolve() == ws.resolve()
        )
        assert created_ws["title"] == "AI-connector"
        mapping = json.loads(
            (assets_dir / "task-sessions.json").read_text(encoding="utf-8")
        )
        entry = mapping["tasks"][task_id]
        assert entry["workspace_id"] == created_ws["id"]
        # 会话必须挂到该工作区，而不是成为未分组会话
        assert entry["session_id"] in created_ws["sessionIds"]
        create_call = result["create_calls"][0]
        assert create_call["workspaceId"] == created_ws["id"]
        assert create_call["cwd"] is None

        # 心跳 metadata 中上报的工作区快照可被网关 /task 卡片读取
        deadline = time.monotonic() + 3.0
        reported: list = []
        while time.monotonic() < deadline:
            agent_record = daemon.storage.get_agent(AGENT_ID)
            raw = agent_record.metadata.get("workspaces") if agent_record else None
            if isinstance(raw, list) and raw:
                reported = raw
                break
            time.sleep(0.05)
        assert any(
            Path(item["path"]).resolve() == ws.resolve() for item in reported
        )


def test_adapter_reuses_selected_dsh_workspace(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """任务显式给出既有的 DSH workspace_id 时，adapter 复用该工作区且不改标题。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        created = client.delegate_task(
            {
                "instruction": "请在既有 DSH 工作区中执行",
                "operator_id": "ou_op",
                "workspace_path": str(ws),
                "metadata": {
                    "dsh": {
                        "workspace_id": "ws-existing",
                        "workspace_title": "AI-connector",
                    }
                },
            }
        )
        task_id = created["task"]["task_id"]
        result_file = tmp_path / "result.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="success",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            load_native=False,
            extra_env={
                "FAKE_WORKSPACES_JSON": json.dumps(
                    [{"id": "ws-existing", "title": "Existing", "path": str(ws)}]
                )
            },
        )
        proc = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["outcome"] == "ok"
        workspaces = result["workspaces"]
        assert len(workspaces) == 1
        assert workspaces[0]["id"] == "ws-existing"
        assert workspaces[0]["title"] == "Existing"
        mapping = json.loads(
            (assets_dir / "task-sessions.json").read_text(encoding="utf-8")
        )
        entry = mapping["tasks"][task_id]
        assert entry["workspace_id"] == "ws-existing"
        assert entry["session_id"] in workspaces[0]["sessionIds"]
        assert result["create_calls"][0]["workspaceId"] == "ws-existing"


def test_adapter_mock_gateway_error_path(tmp_path: Path, tmp_config_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        task = _create_root_task(client, ws, "触发错误路径")
        task_id = task["task_id"]
        result_file = tmp_path / "result.json"
        proc = subprocess.run(
            [node_bin, str(_harness_script())],
            env=_harness_env(
                assets_dir=assets_dir,
                node_config=node_config,
                scenario="error",
                fake_session_file=tmp_path / "fake-sessions.json",
                result_file=result_file,
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        waited = client.wait_task(task_id, wait_seconds=5, timeout=10)
        final_task = waited["task"]
        assert final_task["status"] == "failed"
        assert final_task["state"] == "Error"
        assert final_task["error"]["fail_closed"] is True
        mapping = json.loads(
            (assets_dir / "task-sessions.json").read_text(encoding="utf-8")
        )
        session_id = mapping["tasks"][task_id]["session_id"]
        event_log = daemon.storage.list_events(session_id=session_id, limit=50)
        assert any(rec.event_type == "agent_error" for rec in event_log)
        assert all(rec.source == "deepseek_harness_hook" for rec in event_log)


def test_adapter_mock_gateway_restart_resumes_running_task(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        task = _create_root_task(client, ws, "重启后续跑任务")
        task_id = task["task_id"]

        result1 = tmp_path / "result1.json"
        proc1 = subprocess.run(
            [node_bin, str(_harness_script())],
            env=_harness_env(
                assets_dir=assets_dir,
                node_config=node_config,
                scenario="restart1",
                fake_session_file=tmp_path / "fake-sessions.json",
                result_file=result1,
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc1.returncode == 0, f"stdout={proc1.stdout}\nstderr={proc1.stderr}"
        mid = client.wait_task(task_id, wait_seconds=0.2, timeout=5)
        assert mid["task"]["status"] == "running"
        mapping_mid = json.loads(
            (assets_dir / "task-sessions.json").read_text(encoding="utf-8")
        )
        session_id = mapping_mid["tasks"][task_id]["session_id"]
        assert mapping_mid["tasks"][task_id]["status"] == "active"

        result2 = tmp_path / "result2.json"
        proc2 = subprocess.run(
            [node_bin, str(_harness_script())],
            env=_harness_env(
                assets_dir=assets_dir,
                node_config=node_config,
                scenario="restart2",
                fake_session_file=tmp_path / "fake-sessions.json",
                result_file=result2,
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc2.returncode == 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}"
        waited = client.wait_task(task_id, wait_seconds=5, timeout=10)
        assert waited["task"]["status"] == "completed"
        mapping = json.loads(
            (assets_dir / "task-sessions.json").read_text(encoding="utf-8")
        )
        assert mapping["tasks"][task_id]["session_id"] == session_id
        assert mapping["tasks"][task_id]["status"] == "completed"


def test_adapter_mock_gateway_cancel_stops_session_and_no_completion_card(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        task = _create_root_task(client, ws, "长时间运行后取消")
        task_id = task["task_id"]
        result_file = tmp_path / "result.json"
        proc = subprocess.Popen(
            [node_bin, str(_harness_script())],
            env=_harness_env(
                assets_dir=assets_dir,
                node_config=node_config,
                scenario="cancel",
                fake_session_file=tmp_path / "fake-sessions.json",
                result_file=result_file,
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            deadline = time.monotonic() + 10
            started = False
            while time.monotonic() < deadline:
                snap = client.get_task(task_id, agent_id=AGENT_ID)
                if any(evt["event_type"] == "task_started" for evt in snap["events"]):
                    started = True
                    break
                time.sleep(0.05)
            assert started, "adapter 未在超时前启动任务"
            client.cancel_task(task_id, operator_id="ou_op", reason="测试取消")
            stdout, stderr = proc.communicate(timeout=20)
            assert proc.returncode == 0, f"stdout={stdout}\nstderr={stderr}"
        finally:
            if proc.poll() is None:
                proc.kill()
        snap = client.get_task(task_id)
        assert snap["task"]["status"] == "cancelled"
        mapping = json.loads(
            (assets_dir / "task-sessions.json").read_text(encoding="utf-8")
        )
        entry = mapping["tasks"][task_id]
        assert entry["status"] == "cancelled"
        session_id = entry["session_id"]
        event_log = daemon.storage.list_events(session_id=session_id, limit=50)
        assert not any(rec.event_type == "task_completed" for rec in event_log)
        task_event_types = [e.event_type for e in daemon.storage.list_agent_task_events(task_id=task_id)]
        assert "task_completed" not in task_event_types


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_sent_dsh_approval(
    daemon: CoreGatewayDaemon, channel: MockChannel, *, tool_name: str, timeout: float = 10.0
):
    """等待飞书/模拟通道已发出 DSH 来源的审批卡片，返回对应存储记录。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for rec in list(channel.sent_approval_cards):
            if not rec.approval_id:
                continue
            stored = daemon.storage.get_approval(rec.approval_id)
            if (
                stored is not None
                and stored.request.source == "deepseek_harness_hook"
                and stored.request.tool_name == tool_name
            ):
                return stored
        time.sleep(0.05)
    raise AssertionError(f"未等到 DSH 审批卡片: {tool_name}")


def _run_interactive_harness(
    proc: subprocess.Popen[str],
    *,
    daemon: CoreGatewayDaemon,
    channel: MockChannel,
    client: LocalIPCClient,
    tool_name: str,
    decision_body: dict | None,
    result_file: Path,
    timeout: float = 40.0,
) -> dict:
    """等待挂起卡片并按需提交人类决策，随后收集 harness 结果。"""
    if decision_body is not None:
        pending = _wait_for_sent_dsh_approval(daemon, channel, tool_name=tool_name)
        payload = dict(decision_body)
        payload.setdefault("plan_hash", pending.request.plan_hash)
        client.submit_decision(pending.request.request_id, payload)
    stdout, stderr = proc.communicate(timeout=timeout)
    assert proc.returncode == 0, f"stdout={stdout}\nstderr={stderr}"
    return json.loads(result_file.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("case", "decision_body", "expected"),
    [
        (
            "allow",
            {
                "behavior": "allow",
                "reason_code": "human_approved",
                "decided_by": "human_mobile",
            },
            "allowed-once",
        ),
        (
            "deny",
            {
                "behavior": "deny",
                "reason_code": "human_denied",
                "decided_by": "human_mobile",
            },
            "rejected",
        ),
    ],
)
def test_adapter_approval_bridge_allow_and_deny(
    tmp_path: Path,
    tmp_config_path: Path,
    case: str,
    decision_body: dict,
    expected: str,
) -> None:
    """DSH approval/request → 网关审批卡 → 人类允许/拒绝 → allowed-once/rejected。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        result_file = tmp_path / f"result-{case}.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="approval",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            extra_env={"WORKSPACE": str(ws)},
        )
        proc = subprocess.Popen(
            [node_bin, str(_harness_script())],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            result = _run_interactive_harness(
                proc,
                daemon=daemon,
                channel=channel,
                client=client,
                tool_name="bash",
                decision_body=decision_body,
                result_file=result_file,
            )
        finally:
            if proc.poll() is None:
                proc.kill()
        assert result["outcome"] == "ok", result.get("error")
        assert result["interaction_result"] == expected


def test_adapter_approval_bridge_timeout_and_gateway_disconnect_fail_closed(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """审批超时与网关断连都必须 Fail-Closed 返回 rejected，绝不放行。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    node_bin = _node_bin()
    # 1) 超时：无人审批，网关超时后返回 deny/fail_closed，adapter 回传 rejected。
    timeout_root = tmp_path / "timeout"
    timeout_root.mkdir(parents=True, exist_ok=True)
    channel, daemon = _make_daemon(timeout_root, tmp_config_path, ws)
    with daemon:
        assert daemon.ipc_port is not None
        node_config = timeout_root / "node_config.toml"
        _write_node_gateway_config(
            node_config, daemon.ipc_port, timeout_root / "gateway.token"
        )
        assets_dir = timeout_root / "assets"
        _write_adapter_assets(assets_dir, node_config)
        result_file = timeout_root / "result.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="approval",
            fake_session_file=timeout_root / "fake-sessions.json",
            result_file=result_file,
            adapter_config={"approvalTimeoutSeconds": 1},
            extra_env={"WORKSPACE": str(ws)},
        )
        proc_result = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc_result.returncode == 0, f"stdout={proc_result.stdout}\nstderr={proc_result.stderr}"
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["interaction_result"] == "rejected"

    # 2) 断连：网关端口不可达，adapter 必须直接 Fail-Closed 返回 rejected。
    offline_root = tmp_path / "offline"
    offline_root.mkdir()
    node_config2 = offline_root / "node_config.toml"
    token_path = offline_root / "gateway.token"
    token_path.write_text(TOKEN, encoding="utf-8")
    _write_node_gateway_config(node_config2, _free_port(), token_path)
    assets_dir2 = offline_root / "assets"
    _write_adapter_assets(assets_dir2, node_config2)
    result_file2 = offline_root / "result.json"
    env2 = _harness_env(
        assets_dir=assets_dir2,
        node_config=node_config2,
        scenario="approval",
        fake_session_file=offline_root / "fake-sessions.json",
        result_file=result_file2,
        adapter_config={"approvalTimeoutSeconds": 5},
        extra_env={"WORKSPACE": str(ws)},
    )
    proc2 = subprocess.run(
        [node_bin, str(_harness_script())],
        env=env2,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=40,
        check=False,
    )
    assert proc2.returncode == 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}"
    result2 = json.loads(result_file2.read_text(encoding="utf-8"))
    assert result2["interaction_result"] == "rejected"


def test_adapter_approval_bridge_channel_disconnect_fail_closed(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """审批卡片等待期间飞书通道断连，引擎 Fail-Closed 唤醒等待并返回 rejected。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        result_file = tmp_path / "result.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="approval",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            extra_env={"WORKSPACE": str(ws)},
        )
        proc = subprocess.Popen(
            [node_bin, str(_harness_script())],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            _wait_for_sent_dsh_approval(daemon, channel, tool_name="bash")
            channel.simulate_disconnect()
            stdout, stderr = proc.communicate(timeout=30)
            assert proc.returncode == 0, f"stdout={stdout}\nstderr={stderr}"
            result = json.loads(result_file.read_text(encoding="utf-8"))
        finally:
            if proc.poll() is None:
                proc.kill()
        assert result["outcome"] == "ok", result.get("error")
        assert result["interaction_result"] == "rejected"


def test_adapter_delegated_task_sets_ask_policy_only_when_configured(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """delegatedApprovalPolicy=ask 时委派任务显式设置为 ask；默认 inherit 不改策略。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        task = _create_root_task(client, ws, "请执行策略测试任务")
        result_file = tmp_path / "result.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="delegated_policy",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            adapter_config={"delegatedApprovalPolicy": "ask"},
            extra_env={"WORKSPACE": str(ws)},
        )
        proc = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert any(
            call["policy"] == "ask" and call["agentId"].startswith("aiconn-task-")
            for call in result["approval_policy_calls"]
        )
        waited = client.wait_task(task["task_id"], wait_seconds=5, timeout=10)
        assert waited["task"]["status"] == "completed"


@pytest.mark.parametrize("mode", ["single", "multi"])
def test_adapter_question_bridge_structured_answers(
    tmp_path: Path, tmp_config_path: Path, mode: str
) -> None:
    """DSH ask_user_question 结构化回传 AskUserQuestionAnswer（选项+自定义/多题）。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        result_file = tmp_path / f"result-{mode}.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="question",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            extra_env={"WORKSPACE": str(ws), "QUESTION_MODE": mode},
            adapter_config={"questionTimeoutSeconds": 30},
        )
        proc = subprocess.Popen(
            [node_bin, str(_harness_script())],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        if mode == "single":
            decision = {
                "behavior": "allow",
                "reason_code": "human_approved",
                "decided_by": "human_mobile",
                "selected_option": "方案B",
                "instruction": "补充说明",
            }
        else:
            decision = {
                "behavior": "allow",
                "reason_code": "human_approved",
                "decided_by": "human_mobile",
                "instruction": json.dumps(
                    {
                        "answers": [
                            {"id": "q1", "selected": ["准确率", "召回率"]},
                            {"id": "q2", "selected": ["是"], "custom": "现在运行"},
                        ]
                    },
                    ensure_ascii=False,
                ),
            }
        try:
            result = _run_interactive_harness(
                proc,
                daemon=daemon,
                channel=channel,
                client=client,
                tool_name="ask_user_question",
                decision_body=decision,
                result_file=result_file,
            )
        finally:
            if proc.poll() is None:
                proc.kill()
        assert result["outcome"] == "ok", result.get("error")
        if mode == "single":
            assert result["interaction_result"] == {
                "answers": [
                    {"id": "q1", "selected": ["方案B"], "custom": "补充说明"}
                ]
            }
        else:
            assert result["interaction_result"] == {
                "answers": [
                    {"id": "q1", "selected": ["准确率", "召回率"]},
                    {"id": "q2", "selected": ["是"], "custom": "现在运行"},
                ]
            }


def test_adapter_question_bridge_falls_back_to_local_on_offline_or_timeout(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """网关离线或超时必须回退本地 DSH 交互，不能阻塞 question 调用。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    node_bin = _node_bin()
    local_sentinel = {"answers": [{"id": "__local__", "selected": ["local-fallback"]}]}

    # 1) 网关离线：立即回退本地。
    offline = tmp_path / "offline"
    offline.mkdir()
    token_path = offline / "gateway.token"
    token_path.write_text(TOKEN, encoding="utf-8")
    node_config = offline / "node_config.toml"
    _write_node_gateway_config(node_config, _free_port(), token_path)
    assets_dir = offline / "assets"
    _write_adapter_assets(assets_dir, node_config)
    result_file = offline / "result.json"
    env = _harness_env(
        assets_dir=assets_dir,
        node_config=node_config,
        scenario="question",
        fake_session_file=offline / "fake-sessions.json",
        result_file=result_file,
        extra_env={"WORKSPACE": str(ws), "QUESTION_MODE": "single"},
        adapter_config={"questionTimeoutSeconds": 1},
    )
    proc = subprocess.run(
        [node_bin, str(_harness_script())],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=40,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert result["interaction_result"] == local_sentinel

    # 2) 网关在线但超时：引擎 fail-closed 拒绝后回退本地。
    timeout_root2 = tmp_path / "timeout-question"
    timeout_root2.mkdir()
    channel, daemon = _make_daemon(timeout_root2, tmp_config_path, ws)
    with daemon:
        assert daemon.ipc_port is not None
        node_config2 = timeout_root2 / "node_config.toml"
        _write_node_gateway_config(
            node_config2, daemon.ipc_port, timeout_root2 / "gateway.token"
        )
        assets_dir2 = timeout_root2 / "assets"
        _write_adapter_assets(assets_dir2, node_config2)
        result_file2 = timeout_root2 / "result.json"
        env2 = _harness_env(
            assets_dir=assets_dir2,
            node_config=node_config2,
            scenario="question",
            fake_session_file=timeout_root2 / "fake-sessions.json",
            result_file=result_file2,
            extra_env={"WORKSPACE": str(ws), "QUESTION_MODE": "single"},
            adapter_config={"questionTimeoutSeconds": 1},
        )
        proc2 = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env2,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc2.returncode == 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}"
        result2 = json.loads(result_file2.read_text(encoding="utf-8"))
        assert result2["interaction_result"] == local_sentinel


def test_adapter_question_continued_delivers_late_answer_via_user_questions(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """timed 问题前台窗口结束后，迟到远程回答经 userQuestions.answer 回传。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        result_file = tmp_path / "result.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="question",
            fake_session_file=tmp_path / "fake-sessions.json",
            result_file=result_file,
            extra_env={
                "WORKSPACE": str(ws),
                "QUESTION_MODE": "timed",
                "QUESTION_ABORT_AFTER_MS": "300",
            },
            adapter_config={
                "questionTimeoutSeconds": 2,
                "continuedQuestions": True,
                "continuedQuestionTimeoutSeconds": 30,
            },
        )
        proc = subprocess.Popen(
            [node_bin, str(_harness_script())],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            pending = _wait_for_sent_dsh_approval(
                daemon, channel, tool_name="ask_user_question"
            )
            # 等待 harness 在 300ms 后中止前台 waterfall，再模拟用户稍后点击选项。
            time.sleep(0.6)
            client.submit_decision(
                pending.request.request_id,
                {
                    "behavior": "allow",
                    "reason_code": "human_approved",
                    "decided_by": "human_mobile",
                    "plan_hash": pending.request.plan_hash,
                    "selected_option": "确认",
                },
            )
            stdout, stderr = proc.communicate(timeout=40)
            assert proc.returncode == 0, f"stdout={stdout}\nstderr={stderr}"
            result = json.loads(result_file.read_text(encoding="utf-8"))
        finally:
            if proc.poll() is None:
                proc.kill()
        assert result["outcome"] == "ok", result.get("error")
        assert result["continued_answers"], result
        delivered = result["continued_answers"][0]
        assert delivered["callId"] == "call-q1"
        assert delivered["answer"] == {
            "answers": [{"id": "q1", "selected": ["确认"]}]
        }


def test_adapter_continues_existing_human_session(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """飞书续聊任务通过 metadata.dsh.session_id 恢复既有 DSH 会话。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        # 1) 既有会话续跑：任务 metadata.dsh.session_id 指向已存在的普通会话。
        existing_session_id = "dsh-human-existing-001"
        fake_sessions_file = tmp_path / "fake-sessions.json"
        fake_sessions_file.write_text(
            json.dumps(
                {
                    existing_session_id: {
                        "id": existing_session_id,
                        "cwd": str(ws),
                        "events": [
                            {"seq": 0, "type": "user/message", "data": {"text": "旧指令"}},
                            {
                                "seq": 1,
                                "type": "assistant/message",
                                "data": {
                                    "message": {
                                        "role": "assistant",
                                        "content": [{"type": "text", "text": "旧回复"}],
                                    }
                                },
                            },
                            {
                                "seq": 2,
                                "type": "turn/end",
                                "data": {"reason": {"kind": "completed"}},
                            },
                        ],
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        created = client.delegate_task(
            {
                "instruction": "继续既有会话并执行第二步",
                "operator_id": "ou_op",
                "workspace_path": str(ws),
                "session_id": existing_session_id,
                "metadata": {"dsh": {"session_id": existing_session_id}},
            }
        )
        task_id = created["task"]["task_id"]
        result_file = tmp_path / "result-continue.json"
        env = _harness_env(
            assets_dir=assets_dir,
            node_config=node_config,
            scenario="continue_existing",
            fake_session_file=fake_sessions_file,
            result_file=result_file,
            extra_env={"WORKSPACE": str(ws)},
        )
        proc = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["outcome"] == "ok", result.get("error")
        assert result["session_ids"] == [existing_session_id]
        mapping = result["mapping"]["tasks"][task_id]
        assert mapping["session_id"] == existing_session_id
        assert mapping["status"] == "completed"
        waited = client.wait_task(task_id, wait_seconds=5, timeout=10)
        assert waited["task"]["status"] == "completed"


def test_adapter_completion_attachments_are_audited(
    tmp_path: Path, tmp_config_path: Path
) -> None:
    """完成回复中的附件经工作区边界过滤后由网关审计并推送（敏感/越界被拦截）。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    channel, daemon = _make_daemon(tmp_path, tmp_config_path, ws)
    node_bin = _node_bin()
    with daemon:
        assert daemon.ipc_port is not None
        node_config = tmp_path / "node_config.toml"
        _write_node_gateway_config(node_config, daemon.ipc_port, tmp_path / "gateway.token")
        assets_dir = tmp_path / "assets"
        _write_adapter_assets(assets_dir, node_config)
        client = LocalIPCClient(
            host="127.0.0.1", port=daemon.ipc_port, auth_token=TOKEN, timeout=20.0
        )
        # artifacts/ 下的图片/文档外发，凭据文件与越界路径由网关安全审计拦截。
        artifacts = ws / "artifacts"
        artifacts.mkdir()
        (artifacts / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nchart-data")
        (artifacts / "report.md").write_text("# 实验报告\n", encoding="utf-8")
        (artifacts / "credentials.json").write_text(
            '{"token":"should_never_leak"}', encoding="utf-8"
        )
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside", encoding="utf-8")
        (ws / ".env").write_text("SECRET=should_never_leak", encoding="utf-8")
        task2 = _create_root_task(client, ws, "请生成图表并附带文档")
        result_file2 = tmp_path / "result-attach.json"
        assets_dir2 = tmp_path / "assets-attach"
        _write_adapter_assets(assets_dir2, node_config)
        env2 = _harness_env(
            assets_dir=assets_dir2,
            node_config=node_config,
            scenario="attachments",
            fake_session_file=tmp_path / "fake-sessions-attach.json",
            result_file=result_file2,
            extra_env={"WORKSPACE": str(ws)},
        )
        proc2 = subprocess.run(
            [node_bin, str(_harness_script())],
            env=env2,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert proc2.returncode == 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}"
        waited2 = client.wait_task(task2["task_id"], wait_seconds=5, timeout=10)
        assert waited2["task"]["status"] == "completed"
        uploaded_paths = {Path(item["path"]).name for item in channel.uploaded_images}
        sent_file_names = {item["display_name"] for item in channel.sent_files}
        assert "chart.png" in uploaded_paths
        assert "report.md" in sent_file_names
        assert "credentials.json" not in sent_file_names
        assert ".env" not in sent_file_names
        assert "secret.txt" not in sent_file_names
