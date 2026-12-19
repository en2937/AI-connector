"""2 行 PyTorch 科研探针 SDK (`ai_connector.sdk`) 单元测试与零依赖隔离验证。"""

from __future__ import annotations

import ast
import re
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

import ai_connector as ac
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import ensure_config
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.protocol import MAX_VOICE_BRIEF_CHARS, PROTOCOL_VERSION
from ai_connector.sdk import reset_default_probe

REPO_ROOT = Path(__file__).resolve().parents[1]
SDK_FILE = REPO_ROOT / "src" / "ai_connector" / "sdk.py"


class _FakeTensor:
    """模拟 PyTorch 标量 Tensor，验证鸭子类型 .item() 提取且无需导入 torch。"""

    def __init__(self, val: float) -> None:
        self._val = val

    def item(self) -> float:
        return self._val


def _start_gateway(tmp_config_path: Path):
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
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="sdk-test-token")
    return cfg, channel, daemon


def _bind_config_port(cfg_path: Path, port: int) -> None:
    text = cfg_path.read_text(encoding="utf-8")
    text = text.replace('ipc_mode = "auto"', 'ipc_mode = "tcp_loopback"')
    text = re.sub(r"tcp_port\s*=\s*\d+", f"tcp_port = {port}", text)
    cfg_path.write_text(text, encoding="utf-8")


def test_sdk_uses_only_stdlib_and_runtime_isolation() -> None:
    """sdk.py 必须绝对零第三方依赖，且导入 ai_connector 不得加载 torch/gateway/channels/lark_oapi。"""
    tree = ast.parse(SDK_FILE.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module.split(".")[0])

    for mod in imported:
        assert mod in sys.stdlib_module_names, f"SDK 违规导入非标准库模块: {mod}"
        assert mod not in {"ai_connector", "torch", "lark_oapi"}

    code = (
        "import sys, ai_connector, ai_connector.sdk; "
        "forbidden = [m for m in sys.modules if "
        "m == 'torch' or m.startswith('torch.') or "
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


def test_sdk_two_line_connect_and_report_best_metric_and_nan(
    tmp_config_path: Path, make_validator
) -> None:
    """验证 2 行嵌入 connect + report：进度上报、Tensor 鸭子类型、metric_high 与 Loss NaN。"""
    event_validator = make_validator("ipc_event_notification.schema.json")
    _, channel, daemon = _start_gateway(tmp_config_path)

    try:
        with daemon:
            assert daemon.ipc_port is not None
            _bind_config_port(tmp_config_path, daemon.ipc_port)

            probe = ac.connect(
                "resnet50",
                session_id="sdk-exp-1",
                config_path=tmp_config_path,
                auth_token=daemon.auth_token,
            )
            assert ac.report(epoch=1, loss=_FakeTensor(0.42), val_acc=_FakeTensor(0.88))
            assert ac.report(epoch=2, loss=0.31, val_acc=0.93)
            assert ac.report(epoch=3, loss=float("nan"), val_acc=0.91)
            assert ac.report(epoch=4, loss=float("inf"))

            assert probe.ipc_errors == 0
            assert probe.best_metrics["val_acc"] == 0.93

            events = daemon.storage.list_events(session_id="sdk-exp-1", limit=20)
            event_types = [e.event_type for e in events]
            assert "session_started" in event_types
            assert "progress_update" in event_types
            assert "metric_high" in event_types
            assert event_types.count("loss_nan") == 2

            for evt in events:
                assert evt.source == "pytorch_sdk"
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

            nan_evts = [e for e in events if e.event_type == "loss_nan"]
            assert nan_evts[0].state == "Error"
            assert nan_evts[0].severity == "critical"
            assert nan_evts[0].metadata["nan_metrics"]["loss"] in {"nan", "inf"}
            assert len(channel.sent_event_cards) >= 5
    finally:
        reset_default_probe()


def test_sdk_watch_context_manager_success_and_cuda_oom_and_generic_error(
    tmp_config_path: Path,
) -> None:
    """验证 watch 上下文管理器正常结束及自动捕获 CUDA OOM / 普通异常堆栈上报。"""
    _, _, daemon = _start_gateway(tmp_config_path)

    try:
        with daemon:
            assert daemon.ipc_port is not None
            _bind_config_port(tmp_config_path, daemon.ipc_port)

            # 1. 正常完成
            with ac.watch(
                "clean_run",
                session_id="sdk-watch-ok",
                config_path=tmp_config_path,
                auth_token=daemon.auth_token,
            ) as p:
                p.report(epoch=1, loss=0.25)

            ok_events = daemon.storage.list_events(session_id="sdk-watch-ok", limit=10)
            assert [e.event_type for e in ok_events] == [
                "task_completed",
                "progress_update",
                "session_started",
            ]
            assert ok_events[0].state == "Done"

            # 2. CUDA out of memory 异常捕获并继续向上抛出
            with pytest.raises(RuntimeError, match="CUDA out of memory"):
                with ac.watch(
                    "oom_run",
                    session_id="sdk-watch-oom",
                    config_path=tmp_config_path,
                    auth_token=daemon.auth_token,
                ):
                    raise RuntimeError("CUDA out of memory. Tried to allocate 8.00 GiB")

            oom_events = daemon.storage.list_events(session_id="sdk-watch-oom", limit=10)
            assert [e.event_type for e in oom_events] == ["gpu_oom", "session_started"]
            assert oom_events[0].state == "Error"
            assert oom_events[0].severity == "critical"
            assert "CUDA out of memory" in oom_events[0].metadata["traceback_tail"]

            # 3. 普通未捕获异常上报 agent_error
            with pytest.raises(ValueError, match="bad shape"):
                with ac.watch(
                    "err_run",
                    session_id="sdk-watch-err",
                    config_path=tmp_config_path,
                    auth_token=daemon.auth_token,
                ):
                    raise ValueError("bad shape in dataloader")

            err_events = daemon.storage.list_events(session_id="sdk-watch-err", limit=10)
            assert [e.event_type for e in err_events] == ["agent_error", "session_started"]
            assert err_events[0].metadata["exception_type"] == "ValueError"
    finally:
        reset_default_probe()


def test_sdk_excepthook_and_gateway_offline_silent_degradation(
    tmp_config_path: Path,
) -> None:
    """验证 install_excepthook 链式捕获及网关离线时 SDK 静默降级绝不中断训练。"""
    _, _, daemon = _start_gateway(tmp_config_path)
    original_hook = sys.excepthook
    chained_calls: list[str] = []

    try:
        with daemon:
            assert daemon.ipc_port is not None
            _bind_config_port(tmp_config_path, daemon.ipc_port)

            def _fake_prev_hook(exc_type, exc_val, exc_tb) -> None:
                chained_calls.append(f"{exc_type.__name__}:{exc_val}")

            sys.excepthook = _fake_prev_hook
            probe = ac.connect(
                "hook_exp",
                session_id="sdk-excepthook",
                config_path=tmp_config_path,
                auth_token=daemon.auth_token,
                install_excepthook=True,
            )
            try:
                raise RuntimeError("torch.cuda.OutOfMemoryError: out of memory")
            except RuntimeError as exc:
                sys.excepthook(type(exc), exc, exc.__traceback__)

            assert len(chained_calls) == 1
            assert "RuntimeError" in chained_calls[0]
            events = daemon.storage.list_events(session_id="sdk-excepthook", limit=10)
            assert any(e.event_type == "gpu_oom" for e in events)
            probe.uninstall_excepthook()
    finally:
        sys.excepthook = original_hook
        reset_default_probe()

    # 网关离线：全接口静默返回 False 且不抛任何异常
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    ensure_config(tmp_config_path)
    _bind_config_port(tmp_config_path, closed_port)

    try:
        offline_probe = ac.connect(
            "offline_exp",
            config_path=tmp_config_path,
            timeout=0.3,
        )
        assert ac.report(epoch=1, loss=0.5, val_acc=0.8) is False
        assert ac.report(epoch=2, loss=float("nan")) is False
        assert offline_probe.finish() is False
        assert offline_probe.ipc_errors >= 3
    finally:
        reset_default_probe()
