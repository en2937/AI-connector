"""科研实验探针 `probe.py` 与 `ai-conn run` CLI 端到端测试。"""

from __future__ import annotations

import ast
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.cli import main
from ai_connector.config import ensure_config
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.protocol import MAX_VOICE_BRIEF_CHARS, PROTOCOL_VERSION
from ai_connector.probe import (
    LogPatternDetector,
    extract_metrics_from_line,
    infer_experiment_name,
    run_monitored_command,
)
from ai_connector.storage import SQLiteStorage


def _start_daemon_and_bind_config(tmp_config_path: Path):
    """启动随机端口 CoreGatewayDaemon 并将其真实端口写回配置文件供 CLI 读取。"""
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
    daemon = CoreGatewayDaemon(cfg, channel=channel)
    return cfg, channel, daemon


def _patch_config_port(config_path: Path, port: int) -> None:
    raw = config_path.read_text(encoding="utf-8")
    assert "tcp_port = 19780" in raw
    config_path.write_text(
        raw.replace("tcp_port = 19780", f"tcp_port = {port}", 1),
        encoding="utf-8",
    )


def test_probe_module_process_isolation() -> None:
    """进程隔离底线：导入 ai_connector.probe 绝不加载 gateway/channels/lark_oapi。"""
    code = (
        "import sys, ai_connector.probe; "
        "forbidden = [m for m in sys.modules if "
        "m.startswith('ai_connector.gateway') or "
        "m.startswith('ai_connector.channels') or "
        "m.startswith('lark_oapi')]; "
        "assert not forbidden, f'forbidden imports: {forbidden}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_log_pattern_detector_oom_nan_slurm_and_metric() -> None:
    """单元测试：精确识别 OOM/NaN/SLURM/最优指标、去重、节流与 <=40 字约束。"""
    now = [100.0]
    detector = LogPatternDetector(
        min_metric_interval_sec=10.0,
        experiment_name="resnet50_train.py",
        clock=lambda: now[0],
    )

    assert infer_experiment_name(["python", "-u", "scripts/train.py", "--epochs", "10"]) == "train.py"
    assert infer_experiment_name(["uv", "run", "src/eval.py"], explicit_name="ablation_a") == "ablation_a"

    # 1. GPU OOM 检测与重复行去重
    evts1 = detector.feed_line("RuntimeError: CUDA out of memory. Tried to allocate 2.00 GiB")
    assert len(evts1) == 1
    assert evts1[0]["event_type"] == "gpu_oom"
    assert evts1[0]["state"] == "Error"
    assert evts1[0]["severity"] == "critical"
    assert 1 <= len(evts1[0]["voice_brief"]) <= MAX_VOICE_BRIEF_CHARS

    # 同一次运行中再次出现 OOM 不重复触发
    assert detector.feed_line("torch.cuda.OutOfMemoryError: CUDA out of memory.") == []

    # 2. Loss NaN 检测与去重
    evts2 = detector.feed_line("Epoch 3 Step 120 | loss=nan, lr=1e-4")
    assert len(evts2) == 1
    assert evts2[0]["event_type"] == "loss_nan"
    assert evts2[0]["state"] == "Error"
    assert evts2[0]["severity"] == "critical"
    assert 1 <= len(evts2[0]["voice_brief"]) <= MAX_VOICE_BRIEF_CHARS
    assert detector.feed_line("loss: NaN detected") == []

    # 3. 指标突破检测、指标提取与节流窗口
    parsed = extract_metrics_from_line("New best val_acc=0.952, f1=0.941, lr=3e-4")
    assert parsed["val_acc"] == 0.952
    assert parsed["f1"] == 0.941
    assert parsed["lr"] == 3e-4

    evts3 = detector.feed_line("New best val_acc=0.952!")
    assert len(evts3) == 1
    assert evts3[0]["event_type"] == "metric_high"
    assert evts3[0]["state"] == "Running"
    assert evts3[0]["metrics"]["val_acc"] == 0.952
    assert 1 <= len(evts3[0]["voice_brief"]) <= MAX_VOICE_BRIEF_CHARS

    # 10 秒节流窗口内不重复触发
    now[0] = 105.0
    assert detector.feed_line("New best val_acc=0.960!") == []

    # 超出节流窗口后允许再次触发
    now[0] = 111.0
    evts4 = detector.feed_line("Saving best model checkpoint acc=96.5%")
    assert len(evts4) == 1
    assert evts4[0]["event_type"] == "metric_high"
    assert evts4[0]["metrics"]["acc"] == 96.5

    # 4. SLURM 状态异常检测与优先级判定
    evts5 = detector.feed_line("slurmstepd: error: *** JOB 123456 CANCELLED DUE TO TIME LIMIT ***")
    assert len(evts5) == 1
    assert evts5[0]["event_type"] == "slurm_state_changed"
    assert evts5[0]["state"] == "Error"
    assert evts5[0]["severity"] == "warning"
    assert detector.detected_fatal_reason == "gpu_oom"


def test_cli_run_end_to_end_success_with_gateway(
    capsys, tmp_config_path: Path, make_validator
) -> None:
    """端到端：正常实验退出码 0、stdout 透传、事件落盘与协议 Schema 校验。"""
    event_validator = make_validator("ipc_event_notification.schema.json")
    cfg, channel, daemon = _start_daemon_and_bind_config(tmp_config_path)

    with daemon:
        assert daemon.ipc_port is not None
        _patch_config_port(tmp_config_path, daemon.ipc_port)

        script = "print('epoch=1 loss=0.45'); print('training finished cleanly')"
        rc = main(
            [
                "run",
                "--config",
                str(tmp_config_path),
                "--session-id",
                "exp-ok",
                "--name",
                "toy_train",
                "--",
                sys.executable,
                "-c",
                script,
            ]
        )
        assert rc == 0

    captured = capsys.readouterr()
    assert "epoch=1 loss=0.45" in captured.out
    assert "training finished cleanly" in captured.out

    with SQLiteStorage(cfg.gateway.db_path) as storage:
        events = storage.list_events(session_id="exp-ok", limit=20)

    event_types = [e.event_type for e in events]
    assert "session_started" in event_types
    assert "task_completed" in event_types

    by_type = {e.event_type: e for e in events}
    assert by_type["session_started"].state == "Running"
    assert by_type["task_completed"].state == "Done"
    assert by_type["task_completed"].metrics["exit_code"] == 0

    for evt in events:
        assert 1 <= len(evt.voice_brief) <= MAX_VOICE_BRIEF_CHARS
        frame = {
            "protocol_version": PROTOCOL_VERSION,
            "frame_type": "event_notification",
            "event_id": evt.event_id,
            "session_id": evt.session_id,
            "source": evt.source,
            "event_type": evt.event_type,
            "state": evt.state,
            "severity": evt.severity,
            "timestamp": evt.created_at,
            "voice_brief": evt.voice_brief,
            "metrics": evt.metrics,
            "metadata": evt.metadata,
        }
        if evt.summary is not None:
            frame["summary"] = evt.summary
        event_validator.validate(frame)

    assert len(channel.sent_event_cards) >= 2


def test_cli_run_end_to_end_cuda_oom_and_tail_logs(
    capsys, tmp_config_path: Path
) -> None:
    """端到端：CUDA OOM 实时捕获与非零退出附带末尾日志摘要。"""
    cfg, _, daemon = _start_daemon_and_bind_config(tmp_config_path)

    with daemon:
        assert daemon.ipc_port is not None
        _patch_config_port(tmp_config_path, daemon.ipc_port)

        script = (
            "import sys; "
            "print('step=1 loss=0.82'); "
            "print('step=2 loss=0.79'); "
            "print('RuntimeError: CUDA out of memory. Tried to allocate 4.00 GiB', file=sys.stderr); "
            "sys.exit(1)"
        )
        rc = main(
            [
                "run",
                "--config",
                str(tmp_config_path),
                "--session-id",
                "exp-oom",
                "--tail-lines",
                "10",
                "--",
                sys.executable,
                "-c",
                script,
            ]
        )
        assert rc == 1

    captured = capsys.readouterr()
    assert "step=1 loss=0.82" in captured.out
    assert "CUDA out of memory" in captured.err

    with SQLiteStorage(cfg.gateway.db_path) as storage:
        events = storage.list_events(session_id="exp-oom", limit=20)

    by_type = {e.event_type: e for e in events}
    assert "gpu_oom" in by_type
    assert by_type["gpu_oom"].state == "Error"
    assert by_type["gpu_oom"].severity == "critical"

    assert "process_exited" in by_type
    exited = by_type["process_exited"]
    assert exited.state == "Error"
    assert exited.metrics["exit_code"] == 1
    assert exited.summary is not None
    assert "CUDA out of memory" in exited.summary
    assert "step=2 loss=0.79" in exited.metadata.get("tail_log", "")


def test_cli_run_end_to_end_loss_nan_and_best_metric(
    capsys, tmp_config_path: Path
) -> None:
    """端到端：同时识别 metric_high（含指标提取）、loss_nan 与非零退出码 2。"""
    cfg, _, daemon = _start_daemon_and_bind_config(tmp_config_path)

    with daemon:
        assert daemon.ipc_port is not None
        _patch_config_port(tmp_config_path, daemon.ipc_port)

        script = (
            "import sys; "
            "print('Epoch 10: New best val_acc=0.938'); "
            "print('Step 20: loss=nan'); "
            "sys.exit(2)"
        )
        rc = main(
            [
                "run",
                "--config",
                str(tmp_config_path),
                "--session-id",
                "exp-nan",
                "--",
                sys.executable,
                "-c",
                script,
            ]
        )
        assert rc == 2

    capsys.readouterr()
    with SQLiteStorage(cfg.gateway.db_path) as storage:
        events = storage.list_events(session_id="exp-nan", limit=20)

    by_type = {e.event_type: e for e in events}
    assert "metric_high" in by_type
    assert by_type["metric_high"].metrics["val_acc"] == 0.938
    assert by_type["metric_high"].state == "Running"

    assert "loss_nan" in by_type
    assert by_type["loss_nan"].state == "Error"
    assert by_type["loss_nan"].severity == "critical"

    assert "process_exited" in by_type
    assert by_type["process_exited"].metrics["exit_code"] == 2


def test_cli_run_gateway_unreachable_graceful_degradation(
    capsys, tmp_config_path: Path
) -> None:
    """容错底线：网关未启动时探针平滑降级，绝不阻塞或中断实验命令。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    ensure_config(tmp_config_path)
    _patch_config_port(tmp_config_path, unused_port)

    rc = main(
        [
            "run",
            "--config",
            str(tmp_config_path),
            "--",
            sys.executable,
            "-c",
            "print('hello without gateway')",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "hello without gateway" in captured.out
    assert "网关未连接" in captured.err


def test_cli_run_slurm_env_and_edge_cases(
    monkeypatch, capsys, tmp_config_path: Path
) -> None:
    """边界验证：SLURM 环境变量采集、空命令返回 2、不存在命令返回 127。"""
    # 1. 空命令返回 2
    rc_empty = main(["run", "--"])
    assert rc_empty == 2
    assert "请提供待监控的实验命令" in capsys.readouterr().err

    # 2. SLURM 环境变量元数据采集 + 不存在命令返回 127
    cfg, _, daemon = _start_daemon_and_bind_config(tmp_config_path)
    monkeypatch.setenv("SLURM_JOB_ID", "987654")
    monkeypatch.setenv("SLURM_JOB_NAME", "ablation_v2")

    with daemon:
        assert daemon.ipc_port is not None
        _patch_config_port(tmp_config_path, daemon.ipc_port)

        rc_ok = main(
            [
                "run",
                "--config",
                str(tmp_config_path),
                "--session-id",
                "exp-slurm",
                "--",
                sys.executable,
                "-c",
                "print('slurm task ok')",
            ]
        )
        assert rc_ok == 0

        res_missing = run_monitored_command(
            ["definitely_nonexistent_binary_ai_conn_xyz"],
            config_path=tmp_config_path,
            session_id="exp-missing-bin",
            quiet_probe=True,
        )
        assert res_missing.exit_code == 127

    capsys.readouterr()
    with SQLiteStorage(cfg.gateway.db_path) as storage:
        slurm_events = storage.list_events(session_id="exp-slurm", limit=10)
        missing_events = storage.list_events(session_id="exp-missing-bin", limit=10)

    assert slurm_events
    assert slurm_events[0].metadata.get("slurm_job_id") == "987654"
    assert slurm_events[0].metadata.get("slurm_job_name") == "ablation_v2"

    assert any(e.event_type == "process_exited" and e.state == "Error" for e in missing_events)


def test_probe_ast_has_no_forbidden_cross_layer_imports() -> None:
    """AST 静态检查：probe.py 不得导入 gateway、channels 或 lark_oapi。"""
    probe_path = Path(__file__).resolve().parents[1] / "src" / "ai_connector" / "probe.py"
    tree = ast.parse(probe_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("ai_connector.gateway")
                assert not alias.name.startswith("ai_connector.channels")
                assert not alias.name.startswith("lark_oapi")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("ai_connector.gateway")
            assert not node.module.startswith("ai_connector.channels")
            assert not node.module.startswith("lark_oapi")


def test_probe_auto_diagnose_disabled_by_default(
    tmp_config_path: Path,
) -> None:
    """默认关闭 auto_diagnose 时，崩溃只上报事件、不触发审批诊断且 diagnosis 为 None。"""
    _, channel, daemon = _start_daemon_and_bind_config(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _patch_config_port(tmp_config_path, daemon.ipc_port)

        res = run_monitored_command(
            [
                sys.executable,
                "-c",
                "import sys; print('RuntimeError: CUDA out of memory', file=sys.stderr); sys.exit(1)",
            ],
            config_path=tmp_config_path,
            session_id="exp-diag-off",
            quiet_probe=True,
        )
        assert res.exit_code == 1
        assert res.diagnosis is None
        assert channel.sent_approval_cards == []


def test_probe_auto_diagnose_oom_approved_with_options_and_plan_hash(
    capsys, tmp_config_path: Path
) -> None:
    """开启 --auto-diagnose 后，CUDA OOM 崩溃应脱敏末尾日志、生成 2 个预案与 PlanHash 并等待审批。"""
    cfg, channel, daemon = _start_daemon_and_bind_config(tmp_config_path)

    with daemon:
        assert daemon.ipc_port is not None
        _patch_config_port(tmp_config_path, daemon.ipc_port)

        # 输出超过 50 行并在末尾混入疑似密钥，验证 50 行裁剪与脱敏
        script = (
            "import sys; "
            "print('EARLY_OLD_LINE_SHOULD_BE_DROPPED'); "
            "[print(f'step={i} loss=0.5') for i in range(60)]; "
            "print('API_KEY=sk-proj-secret1234567890abcdef'); "
            "print('RuntimeError: CUDA out of memory. Tried to allocate 4.00 GiB', file=sys.stderr); "
            "sys.exit(3)"
        )

        box: dict = {}

        def _run_cli() -> None:
            box["result"] = run_monitored_command(
                [sys.executable, "-c", script],
                config_path=tmp_config_path,
                session_id="exp-diag-oom",
                experiment_name="vit_pretrain",
                auto_diagnose=True,
                diagnose_timeout=10,
            )

        t = threading.Thread(target=_run_cli)
        t.start()

        deadline = time.monotonic() + 5.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(channel.sent_approval_cards) == 1
        card = channel.sent_approval_cards[0]
        assert card.approval_id is not None
        assert card.plan_hash is not None
        assert 1 <= len(card.payload.voice_brief) <= MAX_VOICE_BRIEF_CHARS
        assert len(card.payload.card_payload.options) == 2
        assert "sk-proj-secret1234567890abcdef" not in card.payload.card_payload.command_or_summary

        selected = card.payload.card_payload.options[0]
        channel.simulate_button_click(
            card.approval_id,
            action="allow",
            selected_option=selected,
            instruction="保持 lr=1e-4 并续跑",
        )
        t.join(timeout=6.0)
        capsys.readouterr()

        res = box["result"]
        assert res.exit_code == 3
        assert res.diagnosis is not None
        assert res.diagnosis["approved"] is True
        assert res.diagnosis["selected_option"] == selected
        assert res.diagnosis["instruction"] == "保持 lr=1e-4 并续跑"
        assert res.diagnosis["fatal_reason"] == "gpu_oom"
        assert len(res.diagnosis["options"]) == 2
        assert "EARLY_OLD_LINE_SHOULD_BE_DROPPED" not in res.diagnosis["sanitized_tail_log"]
        assert "sk-proj-secret1234567890abcdef" not in res.diagnosis["sanitized_tail_log"]

        stored = daemon.storage.get_approval(res.diagnosis["approval_request_id"])
        assert stored is not None
        expected_hash = compute_approval_plan_hash(
            tool_name="probe_crash_recovery",
            tool_input=stored.request.tool_input,
            session_id="exp-diag-oom",
            cwd=stored.request.context.get("cwd"),
            options=stored.request.context.get("options"),
        )
        assert stored.request.plan_hash == expected_hash
        assert res.diagnosis["plan_hash"] == expected_hash


def test_probe_auto_diagnose_loss_nan_deny_and_timeout_fail_closed(
    capsys, tmp_config_path: Path
) -> None:
    """配置开启 auto_diagnose 时，Loss NaN 被拒批与超时均严格 Fail-Closed 且不自动重试。"""
    _, channel, daemon = _start_daemon_and_bind_config(tmp_config_path)

    with daemon:
        assert daemon.ipc_port is not None
        _patch_config_port(tmp_config_path, daemon.ipc_port)
        raw_cfg = tmp_config_path.read_text(encoding="utf-8")
        tmp_config_path.write_text(
            raw_cfg.replace("auto_diagnose = false", "auto_diagnose = true", 1),
            encoding="utf-8",
        )

        # 1. Loss NaN 触发诊断 -> 远程回复纠偏拒绝
        box_nan: dict = {}

        def _run_nan() -> None:
            box_nan["result"] = run_monitored_command(
                [
                    sys.executable,
                    "-c",
                    "print('Epoch 5 | loss=nan'); import sys; sys.exit(2)",
                ],
                config_path=tmp_config_path,
                session_id="exp-diag-nan",
                diagnose_timeout=10,
            )

        t1 = threading.Thread(target=_run_nan)
        t1.start()
        deadline = time.monotonic() + 5.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        card1 = channel.sent_approval_cards[0]
        channel.simulate_reply_text(card1.message_id, "改用 fp32 重新检查数据归一化")
        t1.join(timeout=6.0)

        res_nan = box_nan["result"]
        assert res_nan.exit_code == 2
        assert res_nan.diagnosis is not None
        assert res_nan.diagnosis["fatal_reason"] == "loss_nan"
        assert res_nan.diagnosis["approved"] is False
        assert res_nan.diagnosis["reason_code"] == "human_denied"
        assert res_nan.diagnosis["instruction"] == "改用 fp32 重新检查数据归一化"

        # 2. 非零退出码且无人响应超时 -> Fail-Closed
        res_to = run_monitored_command(
            [sys.executable, "-c", "import sys; print('boom'); sys.exit(4)"],
            config_path=tmp_config_path,
            session_id="exp-diag-timeout",
            diagnose_timeout=1,
            quiet_probe=True,
        )
        assert res_to.exit_code == 4
        assert res_to.diagnosis is not None
        assert res_to.diagnosis["approved"] is False
        assert res_to.diagnosis["fail_closed_triggered"] is True
        assert res_to.diagnosis["reason_code"] == "timeout_fail_closed"

    capsys.readouterr()


def test_cli_run_auto_diagnose_gateway_offline_fail_closed(
    capsys, tmp_config_path: Path
) -> None:
    """CLI 开启 --auto-diagnose 但网关离线时，探针返回原退出码并按 Fail-Closed 安全中止。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    ensure_config(tmp_config_path)
    _patch_config_port(tmp_config_path, unused_port)

    rc = main(
        [
            "run",
            "--config",
            str(tmp_config_path),
            "--auto-diagnose",
            "--diagnose-timeout",
            "1",
            "--",
            sys.executable,
            "-c",
            "import sys; print('crash'); sys.exit(5)",
        ]
    )
    assert rc == 5
    captured = capsys.readouterr()
    assert "Fail-Closed" in captured.err
