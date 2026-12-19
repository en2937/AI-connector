"""面向 PyTorch / 科研训练脚本的极薄零依赖探针 SDK。

严格遵循 AGENTS.md 第 3.2 条与第 4.1 条铁律：
1. 本模块绝对零第三方依赖，仅使用 Python 3.11+ 标准库（`socket`、`http.client`、
   `json`、`os`、`tomllib`、`traceback` 等），绝不导入 `torch`、`ai_connector.gateway`、
   `ai_connector.channels` 或 `lark_oapi`，彻底规避实验室 Conda/PyTorch 环境冲突；
2. 任何时候本地网关未启动、端口不可达、鉴权失败或网络超时，一律静默降级，绝不中断用户训练进程；
3. 支持极简 2 行嵌入：
   - 方式 A：`import ai_connector as ac; ac.connect("exp1")` + `ac.report(epoch=1, loss=0.3, val_acc=0.92)`
   - 方式 B：`with ac.watch("exp1") as p: p.report(...)`（自动捕获 CUDA OOM / 未捕获异常堆栈）。
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import socket
import sys
import threading
import time
import tomllib
import traceback
import uuid
from pathlib import Path
from typing import Any

_WHITESPACE_RE = re.compile(r"\s+")
_IDENTIFIER_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_MAX_VOICE_BRIEF_CHARS = 40
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

_DEFAULT_BEST_MAX_METRICS = frozenset(
    {
        "val_acc",
        "acc",
        "accuracy",
        "val_accuracy",
        "val_f1",
        "f1",
        "auc",
        "val_auc",
        "score",
        "map",
        "bleu",
        "rouge",
    }
)
_OOM_PATTERN = re.compile(
    r"(?i)(?:cuda\s+out\s+of\s+memory|outofmemoryerror|hip\s+out\s+of\s+memory|cublas_status_alloc_failed)"
)
_NAN_LOSS_PATTERN = re.compile(
    r"(?i)(?:\bloss\b.*\b(?:nan|inf)\b|\b(?:nan|inf)\b.*\bloss\b)"
)


class _UnixHTTPConnection(http.client.HTTPConnection):
    """基于 POSIX Unix Domain Socket 的标准库 HTTPConnection。"""

    def __init__(self, socket_path: Path, timeout: float = 2.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise OSError("当前系统不支持 Unix Domain Socket")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _clamp_brief(text: str, limit: int = _MAX_VOICE_BRIEF_CHARS) -> str:
    """折叠空白并硬性截断为 <=40 字短文本摘要。"""
    max_len = max(1, min(limit, _MAX_VOICE_BRIEF_CHARS))
    cleaned = _WHITESPACE_RE.sub(" ", (text or "")).strip()
    if not cleaned:
        return "科研训练状态更新。"
    if len(cleaned) <= max_len:
        return cleaned
    if max_len == 1:
        return cleaned[:1]
    return cleaned[: max_len - 1] + "…"


def _sanitize_identifier(raw: Any, default: str = "train") -> str:
    """清洗并截断标识符，确保符合 `^[A-Za-z0-9._:-]+$` 且不超过 128 字符。"""
    text = str(raw).strip() if raw is not None else ""
    cleaned = _IDENTIFIER_SANITIZE_RE.sub("_", text).strip("_")
    if not cleaned:
        return default
    return cleaned[:128]


def _coerce_scalar(value: Any) -> tuple[float | int | None, str | None]:
    """无需导入 torch/numpy，以鸭子类型提取标量数值或 NaN/Inf 标签。"""
    if isinstance(value, bool) or value is None:
        return None, None

    raw = value
    # 兼容 torch.Tensor / numpy scalar 的 .item() 接口，绝不直接导入 torch
    item_fn = getattr(value, "item", None)
    if callable(item_fn):
        try:
            raw = item_fn()
        except Exception:
            return None, None

    if isinstance(raw, bool):
        return None, None
    if isinstance(raw, int):
        return raw, None
    if isinstance(raw, float):
        if math.isnan(raw):
            return None, "nan"
        if math.isinf(raw):
            return None, "inf" if raw > 0 else "-inf"
        return raw, None
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"nan", "+nan", "-nan"}:
            return None, "nan"
        if lowered in {"inf", "+inf", "infinity", "+infinity"}:
            return None, "inf"
        if lowered in {"-inf", "-infinity"}:
            return None, "-inf"
    return None, None


def _load_ipc_target(
    *,
    config_path: Path | str | None = None,
    host: str | None = None,
    port: int | None = None,
    unix_socket_path: Path | str | None = None,
    auth_token: str | None = None,
) -> dict[str, Any]:
    """仅用标准库解析本地网关 IPC 连接参数与 Bearer Token。"""
    target: Path
    if config_path is not None:
        target = Path(config_path).expanduser()
    else:
        env_cfg = os.environ.get("AI_CONNECTOR_CONFIG", "").strip()
        target = (
            Path(env_cfg).expanduser()
            if env_cfg
            else (Path.home() / ".ai-connector" / "config.toml")
        )

    ipc_mode = "auto"
    cfg_host = "127.0.0.1"
    cfg_port = 19780
    cfg_unix = Path.home() / ".ai-connector" / "gateway.sock"
    token_path = Path.home() / ".ai-connector" / "gateway.token"
    token_env = "AI_CONNECTOR_IPC_TOKEN"

    if target.is_file():
        data = tomllib.loads(target.read_bytes().decode("utf-8"))
        gw = data.get("gateway") or {}
        if isinstance(gw, dict):
            ipc_mode = str(gw.get("ipc_mode", ipc_mode))
            cfg_host = str(gw.get("tcp_host", cfg_host))
            cfg_port = int(gw.get("tcp_port", cfg_port))
            cfg_unix = Path(str(gw.get("unix_socket_path", cfg_unix))).expanduser()
            token_path = Path(str(gw.get("auth_token_path", token_path))).expanduser()
            token_env = str(gw.get("auth_token_env", token_env))

    eff_host = host.strip() if isinstance(host, str) and host.strip() else cfg_host
    if eff_host not in _ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"拒绝连接非回环地址: {eff_host!r}")
    eff_port = int(port) if port is not None else cfg_port

    token = auth_token.strip() if isinstance(auth_token, str) and auth_token.strip() else ""
    if not token:
        token = os.environ.get("AI_CONNECTOR_IPC_TOKEN", "").strip()
    if not token and token_env:
        token = os.environ.get(token_env, "").strip()
    if not token and token_path.is_file():
        token = token_path.read_text(encoding="utf-8").strip()

    unix_supported = os.name == "posix" and hasattr(socket, "AF_UNIX")
    eff_unix: Path | None = None
    if unix_socket_path is not None:
        eff_unix = Path(unix_socket_path).expanduser()
    elif host is None and port is None:
        if ipc_mode == "unix_socket" or (
            ipc_mode == "auto" and unix_supported and cfg_unix.exists()
        ):
            eff_unix = cfg_unix

    return {
        "host": eff_host,
        "port": eff_port,
        "unix_socket": eff_unix,
        "token": token,
        "token_path": token_path,
        "token_env": token_env,
        "explicit_token": bool(auth_token and auth_token.strip()),
    }


def _collect_env_metadata(experiment_name: str) -> dict[str, Any]:
    """仅采集宿主机与科研作业基础标识（不读取敏感密钥环境变量）。"""
    meta: dict[str, Any] = {
        "host": socket.gethostname(),
        "experiment_name": experiment_name,
    }
    for env_key, field_name in (
        ("SLURM_JOB_ID", "slurm_job_id"),
        ("SLURM_JOB_NAME", "slurm_job_name"),
        ("CUDA_VISIBLE_DEVICES", "cuda_visible_devices"),
    ):
        val = str(os.environ.get(env_key, "")).strip()
        if val:
            meta[field_name] = val
    return meta


class ResearchProbe:
    """轻量零依赖 PyTorch / 科研训练进程探针。"""

    def __init__(
        self,
        name: str = "train",
        *,
        session_id: str | None = None,
        config_path: Path | str | None = None,
        host: str | None = None,
        port: int | None = None,
        unix_socket_path: Path | str | None = None,
        auth_token: str | None = None,
        timeout: float = 1.5,
        best_metric: str | None = None,
        best_mode: str = "max",
        min_report_interval_sec: float = 0.0,
        emit_start_event: bool = True,
        quiet: bool = True,
    ) -> None:
        if best_mode not in {"max", "min"}:
            raise ValueError(f"best_mode 仅支持 'max' 或 'min'，实际为: {best_mode!r}")
        self._name = (name or "").strip() or "train"
        self._session_id = _sanitize_identifier(
            session_id or f"sdk_{uuid.uuid4().hex[:12]}",
            default="sdk_train",
        )
        self._config_path = config_path
        self._host = host
        self._port = port
        self._unix_socket_path = unix_socket_path
        self._auth_token = auth_token
        self._timeout = max(0.1, float(timeout))
        self._best_metric = best_metric.strip() if isinstance(best_metric, str) and best_metric.strip() else None
        self._best_mode = best_mode
        self._min_report_interval_sec = max(0.0, float(min_report_interval_sec))
        self._emit_start_event = bool(emit_start_event)
        self._quiet = bool(quiet)

        self._lock = threading.RLock()
        self._started = False
        self._warned_ipc = False
        self._ipc_errors = 0
        self._emitted_events: list[str] = []
        self._best_metrics: dict[str, float] = {}
        self._last_progress_ts: float | None = None
        self._prev_excepthook: Any = None
        self._excepthook_installed = False

    @property
    def session_id(self) -> str:
        """返回当前探针会话标识。"""
        return self._session_id

    @property
    def experiment_name(self) -> str:
        """返回实验名称。"""
        return self._name

    @property
    def ipc_errors(self) -> int:
        """返回静默降级累计的 IPC 错误次数。"""
        with self._lock:
            return self._ipc_errors

    @property
    def emitted_events(self) -> list[str]:
        """返回已成功送达网关的事件类型列表副本。"""
        with self._lock:
            return list(self._emitted_events)

    @property
    def best_metrics(self) -> dict[str, float]:
        """返回当前已记录的最佳指标字典副本。"""
        with self._lock:
            return dict(self._best_metrics)

    def _post_event(
        self,
        *,
        event_type: str,
        state: str,
        severity: str,
        voice_brief: str,
        summary: str | None = None,
        metrics: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """向本地网关 `/v1/events` 发送事件帧；任何错误一律静默降级返回 False。"""
        base_meta = _collect_env_metadata(self._name)
        if metadata:
            base_meta.update(metadata)

        frame: dict[str, Any] = {
            "protocol_version": "1.0",
            "event_id": f"sdk_{uuid.uuid4().hex[:14]}",
            "session_id": self._session_id,
            "source": "pytorch_sdk",
            "event_type": event_type,
            "state": state,
            "severity": severity,
            "voice_brief": _clamp_brief(voice_brief),
            "metrics": metrics or {},
            "metadata": base_meta,
        }
        if isinstance(summary, str) and summary.strip():
            frame["summary"] = summary.strip()[:500]

        try:
            ipc = _load_ipc_target(
                config_path=self._config_path,
                host=self._host,
                port=self._port,
                unix_socket_path=self._unix_socket_path,
                auth_token=self._auth_token,
            )
            # allow_nan=False 保证绝对输出标准 RFC 8259 JSON
            body_bytes = json.dumps(frame, ensure_ascii=False, allow_nan=False).encode("utf-8")
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            }
            if ipc["token"]:
                headers["Authorization"] = f"Bearer {ipc['token']}"

            unix_sock: Path | None = ipc["unix_socket"]
            if unix_sock is not None:
                conn: http.client.HTTPConnection = _UnixHTTPConnection(
                    unix_sock, timeout=self._timeout
                )
            else:
                conn = http.client.HTTPConnection(
                    ipc["host"], ipc["port"], timeout=self._timeout
                )
            try:
                conn.request("POST", "/v1/events", body=body_bytes, headers=headers)
                resp = conn.getresponse()
                resp.read()
            finally:
                conn.close()

            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")

            with self._lock:
                self._emitted_events.append(event_type)
            return True
        except Exception as exc:
            should_warn = False
            with self._lock:
                self._ipc_errors += 1
                if not self._warned_ipc and not self._quiet:
                    self._warned_ipc = True
                    should_warn = True
            if should_warn:
                try:
                    sys.stderr.write(
                        f"[ai-connector sdk] 网关未连接，已静默降级仅本地运行: {exc}\n"
                    )
                    sys.stderr.flush()
                except OSError:
                    pass
            return False

    def start(self, summary: str | None = None) -> bool:
        """幂等上报实验会话启动事件。"""
        with self._lock:
            if self._started:
                return True
            self._started = True
        return self._post_event(
            event_type="session_started",
            state="Running",
            severity="info",
            voice_brief=f"实验 {self._name} 已启动。",
            summary=summary or f"PyTorch 科研探针已接入实验 {self._name}。",
        )

    def _is_tracked_best_key(self, key: str) -> bool:
        if self._best_metric is not None:
            return key == self._best_metric
        return key.lower() in _DEFAULT_BEST_MAX_METRICS

    def report(
        self,
        metrics: dict[str, Any] | None = None,
        *,
        epoch: int | None = None,
        step: int | None = None,
        state: str = "Running",
        voice_brief: str | None = None,
        summary: str | None = None,
        is_best: bool = False,
        **kwargs: Any,
    ) -> bool:
        """汇报训练进度、Epoch/Step 与数值指标，自动检测 Loss NaN 与最优指标突破。"""
        raw_items: dict[str, Any] = {}
        if isinstance(metrics, dict):
            raw_items.update(metrics)
        raw_items.update(kwargs)

        clean_metrics: dict[str, float | int] = {}
        if epoch is not None and not isinstance(epoch, bool):
            clean_metrics["epoch"] = int(epoch)
        if step is not None and not isinstance(step, bool):
            clean_metrics["step"] = int(step)

        nan_metrics: dict[str, str] = {}
        for k, v in raw_items.items():
            key_str = str(k)
            num_val, non_finite = _coerce_scalar(v)
            if non_finite is not None:
                nan_metrics[key_str] = non_finite
            elif num_val is not None:
                clean_metrics[key_str] = num_val

        # 1. 优先识别 Loss NaN / Inf（立即上报，不节流）
        if nan_metrics:
            nan_desc = ", ".join(f"{k}={v}" for k, v in nan_metrics.items())
            loc_parts = []
            if "epoch" in clean_metrics:
                loc_parts.append(f"epoch={clean_metrics['epoch']}")
            if "step" in clean_metrics:
                loc_parts.append(f"step={clean_metrics['step']}")
            loc_prefix = (" ".join(loc_parts) + " ") if loc_parts else ""
            return self._post_event(
                event_type="loss_nan",
                state="Error",
                severity="critical",
                voice_brief=voice_brief or f"实验 {self._name} 检测到 Loss NaN 异常。",
                summary=summary or f"{loc_prefix}检测到非有限训练指标: {nan_desc}",
                metrics=clean_metrics,
                metadata={"nan_metrics": nan_metrics},
            )

        # 2. 检查最佳指标突破
        best_hit: tuple[str, float] | None = None
        with self._lock:
            for key_str, num_val in clean_metrics.items():
                if key_str in {"epoch", "step"} or not self._is_tracked_best_key(key_str):
                    continue
                fval = float(num_val)
                prev = self._best_metrics.get(key_str)
                if prev is None:
                    self._best_metrics[key_str] = fval
                    if is_best and best_hit is None:
                        best_hit = (key_str, fval)
                else:
                    improved = fval > prev if self._best_mode == "max" else fval < prev
                    if improved:
                        self._best_metrics[key_str] = fval
                        if best_hit is None:
                            best_hit = (key_str, fval)
                    elif is_best and best_hit is None:
                        best_hit = (key_str, fval)

        if best_hit is not None or is_best:
            if best_hit is not None:
                m_key, m_val = best_hit
                trend_word = "创新高" if self._best_mode == "max" else "创新低"
                default_brief = f"实验 {self._name} {m_key} {trend_word} {m_val:.4g}。"
            else:
                default_brief = f"实验 {self._name} 指标刷新最优记录。"
            metrics_desc = ", ".join(f"{k}={v}" for k, v in clean_metrics.items())
            return self._post_event(
                event_type="metric_high",
                state="Running",
                severity="info",
                voice_brief=voice_brief or default_brief,
                summary=summary or f"指标刷新最优记录：{metrics_desc}",
                metrics=clean_metrics,
            )

        # 3. 常规进度节流检查
        now_ts = time.monotonic()
        with self._lock:
            if (
                self._min_report_interval_sec > 0.0
                and self._last_progress_ts is not None
                and (now_ts - self._last_progress_ts) < self._min_report_interval_sec
            ):
                return False
            self._last_progress_ts = now_ts

        metrics_desc = ", ".join(f"{k}={v}" for k, v in clean_metrics.items())
        default_prog_brief = f"实验 {self._name} 训练进行中。"
        if "epoch" in clean_metrics:
            default_prog_brief = f"实验 {self._name} 第 {clean_metrics['epoch']} 轮运行中。"
        return self._post_event(
            event_type="progress_update",
            state=state,
            severity="info",
            voice_brief=voice_brief or default_prog_brief,
            summary=summary or (metrics_desc if metrics_desc else f"实验 {self._name} 进度更新。"),
            metrics=clean_metrics,
        )

    def report_exception(
        self,
        exc: BaseException,
        *,
        tb_text: str | None = None,
    ) -> bool:
        """捕获训练异常并自动识别 CUDA OOM / Loss NaN，截取末尾堆栈上报 /v1/events。"""
        if isinstance(tb_text, str) and tb_text.strip():
            full_tb = tb_text.strip()
        else:
            full_tb = "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            ).strip()

        tb_lines = full_tb.splitlines() if full_tb else [f"{type(exc).__name__}: {exc}"]
        tail_tb = "\n".join(tb_lines[-30:])[-4000:]
        exc_desc = f"{type(exc).__name__}: {exc}".strip()
        combined = f"{exc_desc}\n{tail_tb}"

        if _OOM_PATTERN.search(combined):
            event_type = "gpu_oom"
            severity = "critical"
            brief = f"实验 {self._name} 触发 GPU 显存溢出。"
        elif _NAN_LOSS_PATTERN.search(combined):
            event_type = "loss_nan"
            severity = "critical"
            brief = f"实验 {self._name} 触发 Loss NaN 异常。"
        else:
            event_type = "agent_error"
            severity = "error"
            brief = f"实验 {self._name} 异常终止：{type(exc).__name__}"

        summary_tail = tail_tb[-380:] if tail_tb else exc_desc
        return self._post_event(
            event_type=event_type,
            state="Error",
            severity=severity,
            voice_brief=brief,
            summary=f"{exc_desc}\n{summary_tail}"[:500],
            metadata={
                "exception_type": type(exc).__name__,
                "traceback_tail": tail_tb,
            },
        )

    def finish(
        self,
        summary: str | None = None,
        *,
        metrics: dict[str, Any] | None = None,
        voice_brief: str | None = None,
    ) -> bool:
        """上报实验正常完成事件。"""
        clean_metrics: dict[str, float | int] = {}
        if isinstance(metrics, dict):
            for k, v in metrics.items():
                num_val, _ = _coerce_scalar(v)
                if num_val is not None:
                    clean_metrics[str(k)] = num_val
        return self._post_event(
            event_type="task_completed",
            state="Done",
            severity="info",
            voice_brief=voice_brief or f"实验 {self._name} 已完成。",
            summary=summary or f"实验 {self._name} 训练正常完成。",
            metrics=clean_metrics,
        )

    def install_excepthook(self) -> None:
        """安装进程级未捕获异常钩子，崩溃时自动上报末尾堆栈后再调用原钩子。"""
        with self._lock:
            if self._excepthook_installed:
                return
            self._prev_excepthook = sys.excepthook
            probe_ref = self

            def _hook(exc_type: type[BaseException], exc_value: BaseException, exc_tb: Any) -> None:
                try:
                    if issubclass(exc_type, KeyboardInterrupt):
                        probe_ref._post_event(
                            event_type="process_exited",
                            state="Error",
                            severity="warning",
                            voice_brief=f"实验 {probe_ref._name} 已被用户中断。",
                            summary="训练进程收到 KeyboardInterrupt 中止。",
                        )
                    else:
                        tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
                        probe_ref.report_exception(exc_value, tb_text=tb_str)
                except Exception:
                    pass
                prev = probe_ref._prev_excepthook
                if callable(prev):
                    prev(exc_type, exc_value, exc_tb)

            sys.excepthook = _hook
            self._excepthook_installed = True

    def uninstall_excepthook(self) -> None:
        """还原先前保存的 `sys.excepthook`。"""
        with self._lock:
            if not self._excepthook_installed:
                return
            if self._prev_excepthook is not None:
                sys.excepthook = self._prev_excepthook
            self._prev_excepthook = None
            self._excepthook_installed = False

    def __enter__(self) -> ResearchProbe:
        global _DEFAULT_PROBE
        with _DEFAULT_LOCK:
            _DEFAULT_PROBE = self
        if self._emit_start_event:
            self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        try:
            if exc_val is None:
                self.finish()
            elif isinstance(exc_val, KeyboardInterrupt):
                self._post_event(
                    event_type="process_exited",
                    state="Error",
                    severity="warning",
                    voice_brief=f"实验 {self._name} 已被用户中断。",
                    summary="训练进程收到 KeyboardInterrupt 中止。",
                )
            elif isinstance(exc_val, BaseException):
                tb_str = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
                self.report_exception(exc_val, tb_text=tb_str)
        except Exception:
            pass
        # 绝不吞掉用户的训练异常
        return False


_DEFAULT_LOCK = threading.RLock()
_DEFAULT_PROBE: ResearchProbe | None = None


def connect(
    name: str = "train",
    *,
    install_excepthook: bool = False,
    emit_start_event: bool = True,
    **kwargs: Any,
) -> ResearchProbe:
    """初始化并绑定全局默认科研探针（极简 2 行接入第 1 行）。"""
    global _DEFAULT_PROBE
    probe = ResearchProbe(
        name=name,
        emit_start_event=emit_start_event,
        **kwargs,
    )
    with _DEFAULT_LOCK:
        _DEFAULT_PROBE = probe
    if install_excepthook:
        probe.install_excepthook()
    if emit_start_event:
        probe.start()
    return probe


def report(
    metrics: dict[str, Any] | None = None,
    *,
    epoch: int | None = None,
    step: int | None = None,
    state: str = "Running",
    voice_brief: str | None = None,
    summary: str | None = None,
    is_best: bool = False,
    **kwargs: Any,
) -> bool:
    """向当前默认探针汇报训练进度与指标（极简 2 行接入第 2 行）。"""
    global _DEFAULT_PROBE
    with _DEFAULT_LOCK:
        probe = _DEFAULT_PROBE
        if probe is None:
            probe = ResearchProbe(name="train", emit_start_event=False)
            _DEFAULT_PROBE = probe
    return probe.report(
        metrics,
        epoch=epoch,
        step=step,
        state=state,
        voice_brief=voice_brief,
        summary=summary,
        is_best=is_best,
        **kwargs,
    )


def watch(name: str = "train", **kwargs: Any) -> ResearchProbe:
    """返回一个可直接用于 `with watch("exp"):` 的科研探针上下文管理器。"""
    return ResearchProbe(name=name, **kwargs)


def get_default_probe() -> ResearchProbe | None:
    """获取当前绑定的默认探针实例（若尚未初始化返回 None）。"""
    with _DEFAULT_LOCK:
        return _DEFAULT_PROBE


def reset_default_probe() -> None:
    """清理当前默认探针并还原其挂载的全局异常钩子（主要供测试隔离使用）。"""
    global _DEFAULT_PROBE
    with _DEFAULT_LOCK:
        if _DEFAULT_PROBE is not None:
            _DEFAULT_PROBE.uninstall_excepthook()
            _DEFAULT_PROBE = None


__all__ = [
    "ResearchProbe",
    "connect",
    "report",
    "watch",
    "get_default_probe",
    "reset_default_probe",
]
