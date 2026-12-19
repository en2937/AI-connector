"""轻量科研实验进程探针（`ai-conn run -- <command>`）。

严格遵循 AGENTS.md 第 3.2 条与第 4.1 条铁律：
1. 本模块仅使用 Python 3.11+ 标准库及轻量配置/IPC/协议模块，
   严禁导入 `ai_connector.gateway`、`ai_connector.channels` 或 `lark_oapi`；
2. 非侵入容错：本地网关未启动或 IPC 通信异常时仅降级提示，绝不阻塞或中断被监控实验；
3. 自动实时识别 GPU OOM、Loss NaN、SLURM 状态异常与指标突破，并在异常退出时附带末尾日志摘要。
"""

from __future__ import annotations

import io
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence, TextIO

from ai_connector.config import ConfigError, load_config
from ai_connector.ipc_client import IPCClientError, LocalIPCClient
from ai_connector.protocol import (
    MAX_VOICE_BRIEF_CHARS,
    PROTOCOL_VERSION,
    AgentState,
    SourceKind,
)

_WHITESPACE_RE = re.compile(r"\s+")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[mGKHF]")

_INTERPRETER_NAMES = frozenset(
    {
        "python",
        "python3",
        "python.exe",
        "python3.exe",
        "py",
        "py.exe",
        "uv",
        "uv.exe",
        "torchrun",
        "accelerate",
        "bash",
        "sh",
        "pwsh",
        "powershell",
        "powershell.exe",
    }
)

# 指标键值匹配：如 loss=0.123、val_acc: 0.945、lr=1e-4、acc=92.5%
_METRIC_KV_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9_/-]{0,31})\s*[:=]\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(%?)(?=\s|$|[,;!?.。，；)\]}])"
)

# 科研训练关键日志模式
_GPU_OOM_DIRECT_RE = re.compile(
    r"(?i)(?:cuda\s+out\s+of\s+memory|torch\.cuda\.outofmemoryerror|cuda\s+error:\s*out\s+of\s+memory|hip\s+out\s+of\s+memory)"
)
_OUT_OF_MEMORY_RE = re.compile(r"(?i)\bout\s+of\s+memory\b")
_CUDA_CTX_RE = re.compile(r"(?i)\b(?:cuda|torch|cublas|cudnn)\b")

_LOSS_NAN_RE = re.compile(
    r"(?i)(?:\bloss\b\s*[:=]\s*(?:nan|[+-]?inf)\b|\bnan\s+loss\b|\bloss\s+is\s+(?:nan|inf)\b|detected\s+nan\s+in\s+.*loss)"
)

_SLURM_ERROR_RE = re.compile(
    r"(?i)(?:slurmstepd:\s*error:|due\s+to\s+time\s+limit|due\s+to\s+preemption|\bjob\s+\d+\s+cancelled\b)"
)

_METRIC_HIGH_RE = re.compile(
    r"(?i)(?:\bnew\s+best\b|\bbest\s+(?:val|acc|accuracy|f1|auc|score|checkpoint|model)\b|\bsaving\s+best\b)"
)

# 探针本地轻量脱敏正则（不跨层导入 gateway.sanitizer，保持进程边界隔离）
_LOCAL_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|cli_[A-Za-z0-9]{8,})\b"
)
_LOCAL_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_LOCAL_KV_SECRET_RE = re.compile(
    r"(?i)(\b[A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET_KEY|APP_SECRET|CLIENT_SECRET|PRIVATE_KEY|AUTH_TOKEN|ACCESS_TOKEN|PASSWORD|PASSWD|SECRET|TOKEN)\b\s*[:=]\s*)(['\"]?)([^\s'\",;}{]+)\2"
)
_LOCAL_WIN_HOME_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\/\s\"']+", re.IGNORECASE)
_LOCAL_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s\"']+")


def _sanitize_text_local(text: str) -> str:
    """在离开探针进程前对日志与命令做本地轻量脱敏，抹除常见密钥与本机用户名路径。"""
    cleaned = _LOCAL_BEARER_RE.sub("Bearer [REDACTED_TOKEN]", text or "")
    cleaned = _LOCAL_SECRET_TOKEN_RE.sub("[REDACTED_SECRET]", cleaned)
    cleaned = _LOCAL_KV_SECRET_RE.sub(r"\1\2[REDACTED_SECRET]\2", cleaned)
    cleaned = _LOCAL_WIN_HOME_RE.sub("~", cleaned)
    cleaned = _LOCAL_POSIX_HOME_RE.sub("~", cleaned)
    return cleaned


def _sanitize_tail_lines(lines: Sequence[str], *, max_lines: int = 50) -> list[str]:
    """截取末尾最多 max_lines 行非空/原始日志并执行本地轻量脱敏。"""
    limit = max(1, min(int(max_lines), 200))
    return [_sanitize_text_local(str(line)) for line in list(lines)[-limit:]]


def _clamp_brief(text: str, limit: int = MAX_VOICE_BRIEF_CHARS) -> str:
    """折叠空白并硬性截断为 <=40 字短文本摘要。"""
    max_len = max(1, min(limit, MAX_VOICE_BRIEF_CHARS))
    cleaned = _WHITESPACE_RE.sub(" ", (text or "")).strip()
    if not cleaned:
        cleaned = "实验状态更新。"
    if len(cleaned) <= max_len:
        return cleaned
    if max_len == 1:
        return cleaned[:1]
    return cleaned[: max_len - 1] + "…"


def _basename_cross_platform(token: str) -> str:
    """兼容 Windows 与 POSIX 路径分隔符提取文件名。"""
    normalized = token.replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1]


def infer_experiment_name(
    command: Sequence[str],
    explicit_name: str | None = None,
) -> str:
    """从显式命名或命令行参数中提取友好的实验标识名称。"""
    if isinstance(explicit_name, str) and explicit_name.strip():
        return explicit_name.strip()
    if not command:
        return "experiment"

    first_name = _basename_cross_platform(str(command[0])).lower()
    if first_name in _INTERPRETER_NAMES:
        skip_next = False
        for idx, raw_arg in enumerate(command[1:], start=1):
            arg = str(raw_arg).strip()
            if not arg:
                continue
            if skip_next:
                skip_next = False
                if not arg.startswith("-"):
                    return _basename_cross_platform(arg) or "experiment"
                continue
            if first_name in {"uv", "uv.exe"} and idx == 1 and arg == "run":
                continue
            if arg == "-m":
                skip_next = True
                continue
            if arg == "-c":
                return first_name.removesuffix(".exe")
            if arg.startswith("-"):
                continue
            candidate = _basename_cross_platform(arg)
            if candidate:
                return candidate

    fallback = _basename_cross_platform(str(command[0]))
    return fallback or "experiment"


def extract_metrics_from_line(line: str) -> dict[str, float]:
    """从单行日志中提取有限数值型的科研指标键值对（如 loss、val_acc）。"""
    cleaned = _ANSI_ESCAPE_RE.sub("", line or "")
    metrics: dict[str, float] = {}
    for match in _METRIC_KV_RE.finditer(cleaned):
        key = match.group(1)
        raw_num = match.group(2)
        try:
            value = float(raw_num)
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        metrics[key] = value
        if len(metrics) >= 10:
            break
    return metrics


class LogPatternDetector:
    """科研实验日志实时模式检测器（纯逻辑、线程安全外调）。"""

    def __init__(
        self,
        min_metric_interval_sec: float = 10.0,
        *,
        experiment_name: str = "experiment",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._min_metric_interval_sec = max(0.0, float(min_metric_interval_sec))
        self._experiment_name = experiment_name.strip() or "experiment"
        self._clock = clock if clock is not None else time.monotonic

        self._seen_gpu_oom = False
        self._seen_loss_nan = False
        self._seen_slurm_error = False
        self._last_metric_ts: float | None = None

    @property
    def detected_fatal_reason(self) -> str | None:
        """返回已识别出的高优先级异常原因标识（供退出摘要使用）。"""
        if self._seen_gpu_oom:
            return "gpu_oom"
        if self._seen_loss_nan:
            return "loss_nan"
        if self._seen_slurm_error:
            return "slurm_state_changed"
        return None

    def feed_line(self, line: str) -> list[dict[str, Any]]:
        """分析单行日志，返回触发的标准化事件字典列表。"""
        cleaned = _ANSI_ESCAPE_RE.sub("", line or "").strip()
        if not cleaned:
            return []

        events: list[dict[str, Any]] = []
        parsed_metrics = extract_metrics_from_line(cleaned)

        is_gpu_oom = bool(_GPU_OOM_DIRECT_RE.search(cleaned)) or (
            bool(_OUT_OF_MEMORY_RE.search(cleaned)) and bool(_CUDA_CTX_RE.search(cleaned))
        )
        if is_gpu_oom and not self._seen_gpu_oom:
            self._seen_gpu_oom = True
            events.append(
                {
                    "event_type": "gpu_oom",
                    "state": AgentState.ERROR.value,
                    "severity": "critical",
                    "voice_brief": _clamp_brief(
                        f"实验 {self._experiment_name} 触发 GPU 显存溢出。"
                    ),
                    "summary": cleaned[:500],
                    "metrics": parsed_metrics,
                }
            )

        if _LOSS_NAN_RE.search(cleaned) and not self._seen_loss_nan:
            self._seen_loss_nan = True
            events.append(
                {
                    "event_type": "loss_nan",
                    "state": AgentState.ERROR.value,
                    "severity": "critical",
                    "voice_brief": _clamp_brief(
                        f"实验 {self._experiment_name} 检测到 Loss NaN 异常。"
                    ),
                    "summary": cleaned[:500],
                    "metrics": parsed_metrics,
                }
            )

        if _SLURM_ERROR_RE.search(cleaned) and not self._seen_slurm_error:
            self._seen_slurm_error = True
            events.append(
                {
                    "event_type": "slurm_state_changed",
                    "state": AgentState.ERROR.value,
                    "severity": "warning",
                    "voice_brief": _clamp_brief(
                        f"SLURM 作业 {self._experiment_name} 状态异常变更。"
                    ),
                    "summary": cleaned[:500],
                    "metrics": parsed_metrics,
                }
            )

        if _METRIC_HIGH_RE.search(cleaned):
            now_ts = self._clock()
            if (
                self._last_metric_ts is None
                or (now_ts - self._last_metric_ts) >= self._min_metric_interval_sec
            ):
                self._last_metric_ts = now_ts
                events.append(
                    {
                        "event_type": "metric_high",
                        "state": AgentState.RUNNING.value,
                        "severity": "info",
                        "voice_brief": _clamp_brief(
                            f"实验 {self._experiment_name} 指标刷新最优记录。"
                        ),
                        "summary": cleaned[:500],
                        "metrics": parsed_metrics,
                    }
                )

        return events


@dataclass(frozen=True)
class ProbeRunResult:
    """`ai-conn run` 单次实验执行与事件上报结果。"""

    exit_code: int
    session_id: str
    experiment_name: str
    duration_seconds: float
    tail_lines: list[str]
    emitted_events: list[str]
    ipc_errors: int
    diagnosis: dict[str, Any] | None = None


def _collect_environment_metadata(
    command: Sequence[str],
    experiment_name: str,
    env_override: dict[str, str] | None = None,
) -> dict[str, Any]:
    """仅采集宿主机与科研调度标识（绝不读取任何敏感凭据或无关环境变量）。"""
    env_src = env_override if env_override is not None else os.environ
    meta: dict[str, Any] = {
        "host": socket.gethostname(),
        "experiment_name": experiment_name,
        "command_preview": " ".join(str(part) for part in command)[:300],
    }
    for key, field_name in (
        ("SLURM_JOB_ID", "slurm_job_id"),
        ("SLURM_JOB_NAME", "slurm_job_name"),
        ("CUDA_VISIBLE_DEVICES", "cuda_visible_devices"),
    ):
        val = str(env_src.get(key, "")).strip()
        if val:
            meta[field_name] = val
    return meta


def _resolve_ipc_client(
    ipc_client: LocalIPCClient | None,
    config_path: Path | None,
) -> LocalIPCClient:
    if ipc_client is not None:
        return ipc_client
    try:
        return LocalIPCClient.from_config(config_path=config_path, timeout=2.0)
    except (FileNotFoundError, ConfigError, OSError, ValueError):
        return LocalIPCClient(timeout=2.0)


def _resolve_probe_diagnosis_settings(
    *,
    config_path: Path | None,
    auto_diagnose: bool | None,
    diagnose_timeout: int | None,
) -> tuple[bool, int]:
    """结合显式参数与 config.toml [probe] 节解析自动诊断开关与审批超时秒数。"""
    cfg_auto = False
    cfg_timeout = 300
    if auto_diagnose is None or diagnose_timeout is None:
        try:
            cfg = load_config(config_path)
            cfg_auto = cfg.probe.auto_diagnose
            cfg_timeout = cfg.probe.diagnose_timeout_seconds
        except (FileNotFoundError, ConfigError, OSError, ValueError):
            pass

    eff_auto = bool(auto_diagnose) if auto_diagnose is not None else cfg_auto
    eff_timeout = (
        max(1, int(diagnose_timeout))
        if diagnose_timeout is not None
        else max(1, int(cfg_timeout))
    )
    return eff_auto, eff_timeout


def _trigger_crash_diagnosis(
    *,
    client: LocalIPCClient,
    session_id: str,
    experiment_name: str,
    exit_code: int,
    fatal_reason: str | None,
    tail_snapshot: Sequence[str],
    command_preview: str,
    cwd: Path | str | None,
    host: str,
    timeout_seconds: int,
    quiet_probe: bool,
) -> tuple[dict[str, Any], bool]:
    """收集末尾 50 行脱敏日志并发起网关诊断与 L3 修复预案审批（Fail-Closed）。"""
    sanitized_lines = _sanitize_tail_lines(tail_snapshot, max_lines=50)
    safe_cwd = _sanitize_text_local(str(cwd or os.getcwd()))
    payload: dict[str, Any] = {
        "session_id": session_id,
        "source": SourceKind.CLI_PROBE.value,
        "experiment_name": experiment_name,
        "exit_code": exit_code,
        "fatal_reason": fatal_reason,
        "tail_lines": sanitized_lines,
        "command_preview": _sanitize_text_local(command_preview),
        "cwd": safe_cwd,
        "host": host,
        "timeout_seconds": timeout_seconds,
    }
    try:
        resp = client.request_crash_diagnosis(
            payload,
            submit_approval=True,
            wait=True,
            timeout=float(timeout_seconds) + 5.0,
        )
    except (IPCClientError, OSError, ValueError) as exc:
        if not quiet_probe:
            sys.stderr.write(
                f"[ai-conn probe] 崩溃自动诊断失败，按 Fail-Closed 安全中止（不自动重试）: {exc}\n"
            )
            sys.stderr.flush()
        return (
            {
                "approved": False,
                "fail_closed_triggered": True,
                "reason_code": "gateway_error_fail_closed",
                "selected_option": None,
                "instruction": None,
                "options": [],
                "plan_hash": None,
                "error": str(exc),
            },
            True,
        )

    decision = resp.get("decision") if isinstance(resp.get("decision"), dict) else {}
    options = list(resp.get("options") or [])
    approved = (
        decision.get("behavior") == "allow"
        and not bool(decision.get("fail_closed_triggered", False))
    )
    selected_option = decision.get("selected_option")
    instruction = decision.get("instruction")
    recommended_option = (
        selected_option
        if isinstance(selected_option, str) and selected_option.strip()
        else (options[0] if approved and options else None)
    )

    result: dict[str, Any] = {
        "diagnosis_id": resp.get("diagnosis_id"),
        "approval_request_id": resp.get("approval_request_id"),
        "fatal_reason": resp.get("fatal_reason"),
        "voice_brief": resp.get("voice_brief"),
        "options": options,
        "plan_hash": resp.get("plan_hash"),
        "sanitized_tail_log": resp.get("sanitized_tail_log"),
        "approved": approved,
        "fail_closed_triggered": bool(decision.get("fail_closed_triggered", False)),
        "reason_code": decision.get("reason_code"),
        "selected_option": selected_option,
        "recommended_option": recommended_option,
        "instruction": instruction,
        "decision": decision,
    }
    if not quiet_probe:
        if approved:
            plan_label = recommended_option or "人工已确认继续"
            inst_note = f"（指令：{instruction}）" if instruction else ""
            sys.stderr.write(
                f"[ai-conn probe] 诊断审批已批准，选定预案：{plan_label}{inst_note}\n"
            )
        else:
            reason_code = decision.get("reason_code") or "fail_closed"
            inst_note = f"（纠偏说明：{instruction}）" if instruction else ""
            sys.stderr.write(
                f"[ai-conn probe] 诊断审批未批准 ({reason_code})，严格 Fail-Closed 结束不重试{inst_note}\n"
            )
        sys.stderr.flush()
    return result, False


def _format_duration(seconds: float) -> str:
    if seconds < 60.0:
        return f"{seconds:.1f}秒"
    mins, secs = divmod(int(round(seconds)), 60)
    if mins < 60:
        return f"{mins}分{secs}秒"
    hours, rem_mins = divmod(mins, 60)
    return f"{hours}小时{rem_mins}分"


def _write_stream_line(
    raw_line: bytes,
    decoded_line: str,
    target_stream: TextIO,
    write_lock: threading.Lock,
) -> None:
    """实时透传单行输出，兼顾真实终端字节流与 pytest capsys 文本捕获。"""
    with write_lock:
        if isinstance(target_stream, io.TextIOWrapper) and hasattr(target_stream, "buffer"):
            target_stream.buffer.write(raw_line)
            target_stream.buffer.flush()
        else:
            target_stream.write(decoded_line)
            target_stream.flush()


def run_monitored_command(
    command: Sequence[str],
    *,
    ipc_client: LocalIPCClient | None = None,
    config_path: Path | None = None,
    session_id: str | None = None,
    experiment_name: str | None = None,
    tail_lines: int = 50,
    emit_start_event: bool = True,
    min_metric_interval_sec: float = 10.0,
    quiet_probe: bool = False,
    auto_diagnose: bool | None = None,
    diagnose_timeout: int | None = None,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
) -> ProbeRunResult:
    """运行外部实验命令，实时透传输出流并向 Core Gateway 异步上报科研监控事件。"""
    cmd_list = [str(part) for part in command]
    if not cmd_list:
        raise ValueError("待监控的实验命令不能为空")

    clamped_tail = max(1, min(int(tail_lines), 200))
    exp_name = infer_experiment_name(cmd_list, explicit_name=experiment_name)
    effective_session = (
        session_id.strip()
        if isinstance(session_id, str) and session_id.strip()
        else f"probe_{uuid.uuid4().hex[:12]}"
    )

    client = _resolve_ipc_client(ipc_client, config_path)
    effective_auto_diagnose, effective_diagnose_timeout = _resolve_probe_diagnosis_settings(
        config_path=config_path,
        auto_diagnose=auto_diagnose,
        diagnose_timeout=diagnose_timeout,
    )
    base_metadata = _collect_environment_metadata(cmd_list, exp_name, env_override=env)
    detector = LogPatternDetector(
        min_metric_interval_sec=min_metric_interval_sec,
        experiment_name=exp_name,
    )

    state_lock = threading.Lock()
    stream_lock = threading.Lock()
    tail_buffer: deque[str] = deque(maxlen=clamped_tail)
    emitted_events: list[str] = []
    ipc_errors = 0
    warned_ipc_failure = False

    def _emit_event(
        *,
        event_type: str,
        state: str,
        severity: str,
        voice_brief: str,
        summary: str | None = None,
        metrics: dict[str, Any] | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> None:
        nonlocal ipc_errors, warned_ipc_failure
        meta = dict(base_metadata)
        if extra_metadata:
            meta.update(extra_metadata)

        frame: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "event_id": f"prb_{uuid.uuid4().hex[:14]}",
            "session_id": effective_session,
            "source": SourceKind.CLI_PROBE.value,
            "event_type": event_type,
            "state": state,
            "severity": severity,
            "voice_brief": _clamp_brief(voice_brief),
            "metrics": metrics or {},
            "metadata": meta,
        }
        if isinstance(summary, str) and summary.strip():
            frame["summary"] = summary.strip()[:500]

        try:
            client.send_event(frame, timeout=2.0)
            with state_lock:
                emitted_events.append(event_type)
        except (IPCClientError, OSError, ValueError) as exc:
            should_warn = False
            with state_lock:
                ipc_errors += 1
                if not warned_ipc_failure and not quiet_probe:
                    warned_ipc_failure = True
                    should_warn = True
            if should_warn:
                with stream_lock:
                    sys.stderr.write(
                        f"[ai-conn probe] 网关未连接，已降级仅保留本地输出: {exc}\n"
                    )
                    sys.stderr.flush()

    start_monotonic = time.monotonic()
    if emit_start_event:
        _emit_event(
            event_type="session_started",
            state=AgentState.RUNNING.value,
            severity="info",
            voice_brief=f"实验 {exp_name} 已启动。",
            summary=f"开始监控命令: {base_metadata['command_preview']}"[:500],
        )

    try:
        proc = subprocess.Popen(
            cmd_list,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
        )
    except FileNotFoundError as exc:
        duration = max(0.0, time.monotonic() - start_monotonic)
        err_msg = f"无法启动命令 {cmd_list[0]!r}: {exc}"
        with stream_lock:
            sys.stderr.write(f"[ai-conn probe] {err_msg}\n")
            sys.stderr.flush()
        _emit_event(
            event_type="process_exited",
            state=AgentState.ERROR.value,
            severity="error",
            voice_brief=f"实验 {exp_name} 启动失败。",
            summary=err_msg[:500],
            metrics={"exit_code": 127, "duration_seconds": round(duration, 2)},
        )
        return ProbeRunResult(
            exit_code=127,
            session_id=effective_session,
            experiment_name=exp_name,
            duration_seconds=duration,
            tail_lines=[],
            emitted_events=list(emitted_events),
            ipc_errors=ipc_errors,
        )

    def _consume_pipe(pipe: Any, target_stream: TextIO) -> None:
        if pipe is None:
            return
        try:
            for raw_line in iter(pipe.readline, b""):
                decoded = raw_line.decode("utf-8", errors="replace")
                _write_stream_line(raw_line, decoded, target_stream, stream_lock)
                stripped_line = decoded.rstrip("\r\n")
                with state_lock:
                    tail_buffer.append(stripped_line)
                    triggered = detector.feed_line(stripped_line)
                for evt in triggered:
                    _emit_event(
                        event_type=evt["event_type"],
                        state=evt["state"],
                        severity=evt["severity"],
                        voice_brief=evt["voice_brief"],
                        summary=evt.get("summary"),
                        metrics=evt.get("metrics"),
                    )
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    t_out = threading.Thread(
        target=_consume_pipe,
        args=(proc.stdout, sys.stdout),
        name="ai-conn-probe-stdout",
        daemon=True,
    )
    t_err = threading.Thread(
        target=_consume_pipe,
        args=(proc.stderr, sys.stderr),
        name="ai-conn-probe-stderr",
        daemon=True,
    )
    t_out.start()
    t_err.start()

    interrupted = False
    try:
        exit_code = proc.wait()
    except KeyboardInterrupt:
        interrupted = True
        exit_code = 130
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)

    duration = max(0.0, time.monotonic() - start_monotonic)
    with state_lock:
        tail_snapshot = list(tail_buffer)
        fatal_reason = detector.detected_fatal_reason

    if interrupted:
        _emit_event(
            event_type="process_exited",
            state=AgentState.ERROR.value,
            severity="warning",
            voice_brief=f"实验 {exp_name} 已被用户手动中断。",
            summary=f"收到 KeyboardInterrupt (SIGINT)，进程已中止（exit_code={exit_code}）。",
            metrics={"exit_code": exit_code, "duration_seconds": round(duration, 2)},
            extra_metadata={
                "tail_log": "\n".join(tail_snapshot)[-4000:],
            },
        )
    elif exit_code == 0:
        dur_label = _format_duration(duration)
        _emit_event(
            event_type="task_completed",
            state=AgentState.DONE.value,
            severity="info",
            voice_brief=f"实验 {exp_name} 运行完成，耗时 {dur_label}。",
            summary=f"实验 {exp_name} 正常退出 (exit_code=0，耗时 {dur_label})。",
            metrics={"exit_code": 0, "duration_seconds": round(duration, 2)},
        )
    else:
        tail_joined = "\n".join(tail_snapshot)
        reason_prefix = f"[{fatal_reason}] " if fatal_reason else ""
        tail_excerpt = tail_joined[-380:] if tail_joined else "(无输出日志)"
        summary_text = (
            f"{reason_prefix}实验 {exp_name} 异常退出 (exit_code={exit_code})。"
            f" 末尾日志：\n{tail_excerpt}"
        )[:500]
        if fatal_reason == "gpu_oom":
            brief = f"实验 {exp_name} 因显存溢出退出。"
        elif fatal_reason == "loss_nan":
            brief = f"实验 {exp_name} 因 Loss NaN 退出。"
        else:
            brief = f"实验 {exp_name} 异常退出 (码 {exit_code})。"

        _emit_event(
            event_type="process_exited",
            state=AgentState.ERROR.value,
            severity="error",
            voice_brief=brief,
            summary=summary_text,
            metrics={"exit_code": exit_code, "duration_seconds": round(duration, 2)},
            extra_metadata={
                "fatal_reason": fatal_reason,
                "tail_log": tail_joined[-4000:],
            },
        )

    diagnosis_result: dict[str, Any] | None = None
    if (
        effective_auto_diagnose
        and not interrupted
        and (exit_code != 0 or fatal_reason in {"gpu_oom", "loss_nan"})
    ):
        diag_res, diag_ipc_err = _trigger_crash_diagnosis(
            client=client,
            session_id=effective_session,
            experiment_name=exp_name,
            exit_code=exit_code,
            fatal_reason=fatal_reason,
            tail_snapshot=tail_snapshot,
            command_preview=base_metadata["command_preview"],
            cwd=cwd,
            host=str(base_metadata.get("host") or socket.gethostname()),
            timeout_seconds=effective_diagnose_timeout,
            quiet_probe=quiet_probe,
        )
        diagnosis_result = diag_res
        if diag_ipc_err:
            with state_lock:
                ipc_errors += 1

    with state_lock:
        final_events = list(emitted_events)
        final_ipc_errors = ipc_errors

    return ProbeRunResult(
        exit_code=exit_code,
        session_id=effective_session,
        experiment_name=exp_name,
        duration_seconds=duration,
        tail_lines=tail_snapshot,
        emitted_events=final_events,
        ipc_errors=final_ipc_errors,
        diagnosis=diagnosis_result,
    )
