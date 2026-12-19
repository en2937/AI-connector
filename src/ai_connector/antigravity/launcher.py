"""Antigravity CLI and desktop desktop-process execution adapters."""

from __future__ import annotations
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ai_connector.antigravity.desktop_bridge import (
    AntigravityDesktopClient,
    DesktopBridgeRegistry,
    DesktopEndpoint,
    inspect_desktop_transcript_state,
    read_desktop_latest_reply,
)
from ai_connector.gateway.launch_types import (
    AgentLauncher,
    LaunchRequest,
    LaunchResult,
    RunningProcessHandle,
)


def _detect_windows_proxy_env(env: dict[str, str]) -> None:
    """在 Windows 开启系统代理且未显式设环境变量时，注入代理变量供 agy 联网刷新凭据。"""
    if os.name != "nt":
        return
    if any(k in env and env[k].strip() for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")):
        return
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return

    if not enabled or not isinstance(server, str) or not server.strip():
        return

    raw = server.strip()
    http_proxy: str | None = None
    https_proxy: str | None = None
    if "=" in raw:
        for part in raw.split(";"):
            if "=" not in part:
                continue
            scheme, addr = part.split("=", 1)
            scheme = scheme.strip().lower()
            addr = addr.strip()
            if not addr:
                continue
            url = addr if "://" in addr else f"http://{addr}"
            if scheme == "http":
                http_proxy = url
            elif scheme == "https":
                https_proxy = url
    else:
        url = raw if "://" in raw else f"http://{raw}"
        http_proxy = url
        https_proxy = url

    if http_proxy:
        env.setdefault("HTTP_PROXY", http_proxy)
    if https_proxy:
        env.setdefault("HTTPS_PROXY", https_proxy)


def _parse_agy_json_output(
    stdout_text: str,
    *,
    fallback_conversation_id: str | None,
) -> tuple[str | None, str, str | None]:
    """解析 `agy --output-format json` 标准输出，返回 (conversation_id, response, status)。"""
    raw = (stdout_text or "").strip()
    if not raw:
        return fallback_conversation_id, "", None

    parsed: dict[str, Any] | None = None
    try:
        candidate = json.loads(raw)
        if isinstance(candidate, dict):
            parsed = candidate
    except json.JSONDecodeError:
        for line in reversed(raw.splitlines()):
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                candidate = json.loads(stripped)
                if isinstance(candidate, dict):
                    parsed = candidate
                    break
            except json.JSONDecodeError:
                continue

    if parsed is None:
        return fallback_conversation_id, raw, None

    conv_id = (
        parsed.get("conversation_id")
        or parsed.get("conversationId")
        or parsed.get("session_id")
        or parsed.get("sessionId")
        or fallback_conversation_id
    )
    conv_str = str(conv_id).strip() if isinstance(conv_id, str) and conv_id.strip() else fallback_conversation_id
    resp_val = (
        parsed.get("response")
        or parsed.get("result")
        or parsed.get("text")
        or parsed.get("output")
        or ""
    )
    status_val = parsed.get("status")
    status_str = str(status_val).strip() if status_val is not None else None
    return conv_str, str(resp_val), status_str


class _AntigravityProcessHandle(RunningProcessHandle):
    """封装 `agy` 子进程的等待、超时强杀与手动中止逻辑。"""

    def __init__(
        self,
        proc: subprocess.Popen[str],
        *,
        request: LaunchRequest,
    ) -> None:
        self._proc = proc
        self._request = request
        self._lock = threading.Lock()
        self._cancelled = False

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            proc = self._proc
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def wait(self) -> LaunchResult:
        timed_out = False
        try:
            stdout_text, stderr_text = self._proc.communicate(
                timeout=float(self._request.timeout_seconds)
            )
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                self._proc.kill()
            except OSError:
                pass
            stdout_text, stderr_text = self._proc.communicate()

        with self._lock:
            cancelled = self._cancelled

        conv_id, response_text, status_str = _parse_agy_json_output(
            stdout_text,
            fallback_conversation_id=self._request.conversation_id,
        )
        rc = self._proc.returncode

        if cancelled:
            return LaunchResult(
                ok=False,
                conversation_id=conv_id,
                response_text=response_text,
                error="用户已手动中止任务",
                exit_code=rc,
                cancelled=True,
            )
        if timed_out:
            return LaunchResult(
                ok=False,
                conversation_id=conv_id,
                response_text=response_text,
                error=f"任务执行超过 {self._request.timeout_seconds} 秒超时中止",
                exit_code=rc,
                timed_out=True,
            )

        status_failed = bool(status_str and status_str.upper() not in {"SUCCESS", "OK"})
        if rc != 0 or status_failed:
            err_msg = (stderr_text or "").strip() or (
                f"agy 退出码={rc}" + (f", status={status_str}" if status_str else "")
            )
            return LaunchResult(
                ok=False,
                conversation_id=conv_id,
                response_text=response_text,
                error=err_msg[:500],
                exit_code=rc,
            )

        return LaunchResult(
            ok=True,
            conversation_id=conv_id,
            response_text=response_text,
            exit_code=rc,
        )


class AntigravityCLILauncher(AgentLauncher):
    """通过本机 `agy` CLI 非交互模式启动新对话或续聊既有对话。"""

    def __init__(self, agy_binary: str = "agy") -> None:
        self._agy_binary = agy_binary

    def build_command(self, request: LaunchRequest) -> list[str]:
        """构建 `agy` CLI 命令行参数（严禁附加危险免审批开关）。"""
        cmd: list[str] = [self._agy_binary]
        if request.conversation_id:
            cmd.extend(["--conversation", request.conversation_id])
        else:
            cmd.extend(["--project", request.project_id])
        cmd.extend(["-p", request.prompt, "--output-format", "json"])
        if request.mode and request.mode != "default":
            cmd.extend(["--mode", request.mode])
        return cmd

    def start(self, request: LaunchRequest) -> RunningProcessHandle:
        cmd = self.build_command(request)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["AI_CONNECTOR_REMOTE_LAUNCHED"] = "1"
        # 多 Agent 任务：下游 Antigravity 进程内的 MCP / 规则可据此识别父任务身份
        if request.agent_id:
            env["AI_CONNECTOR_AGENT_ID"] = request.agent_id
        if request.agent_task_id:
            env["AI_CONNECTOR_TASK_ID"] = request.agent_task_id
        if request.operator_id:
            env["AI_CONNECTOR_OPERATOR_ID"] = request.operator_id
        _detect_windows_proxy_env(env)

        proc = subprocess.Popen(
            cmd,
            cwd=str(request.workspace_path),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return _AntigravityProcessHandle(proc, request=request)


class _AntigravityDesktopTaskHandle(RunningProcessHandle):
    """轮询桌面端 Antigravity 原生对话状态并在完成时采集最新回复。"""

    def __init__(
        self,
        *,
        client: AntigravityDesktopClient,
        endpoint: DesktopEndpoint,
        bridge_registry: DesktopBridgeRegistry,
        request: LaunchRequest,
        conversation_id: str,
        app_data_dir: Path,
        before_reply: str,
        before_size: int,
        before_update_time: str,
        poll_interval_seconds: float,
        hook_notified_checker: Callable[[str, float], bool] | None = None,
        hook_inflight_checker: Callable[[str, float], bool] | None = None,
        pending_approval_checker: Callable[[str], bool] | None = None,
    ) -> None:
        self._client = client
        self._endpoint = endpoint
        self._bridge_registry = bridge_registry
        self._request = request
        self._conversation_id = conversation_id
        self._app_data_dir = app_data_dir
        self._before_reply = before_reply
        self._before_size = before_size
        self._before_update_time = before_update_time
        self._poll_interval = max(0.1, float(poll_interval_seconds))
        self._hook_notified_checker = hook_notified_checker
        self._hook_inflight_checker = hook_inflight_checker
        self._pending_approval_checker = pending_approval_checker
        self._cancel_event = threading.Event()
        self._started_monotonic = time.monotonic()

    @property
    def initial_conversation_id(self) -> str | None:
        return self._conversation_id

    def cancel(self) -> None:
        self._cancel_event.set()

    def _current_endpoint(self) -> DesktopEndpoint:
        latest = self._bridge_registry.get_active_endpoint()
        return latest if latest is not None else self._endpoint

    def _is_hook_notified(self) -> bool:
        if self._hook_notified_checker is None:
            return False
        try:
            return bool(
                self._hook_notified_checker(self._conversation_id, self._started_monotonic)
            )
        except Exception:
            return False

    def _is_hook_inflight(self) -> bool:
        if self._hook_inflight_checker is None:
            return False
        try:
            return bool(
                self._hook_inflight_checker(self._conversation_id, self._started_monotonic)
            )
        except Exception:
            return False

    def _has_pending_approval(self) -> bool:
        if self._pending_approval_checker is None:
            return False
        try:
            return bool(self._pending_approval_checker(self._conversation_id))
        except Exception:
            return False

    def _has_active_subagents(self) -> bool:
        """检查当前父对话是否存在仍在运行的子代理，避免等待子代理时误判完成。"""
        try:
            resp = self._client.list_conversations(
                self._current_endpoint(),
                parent_conversation_id=self._conversation_id,
                page_size=20,
                timeout=3.0,
            )
        except Exception:
            return False
        convs = resp.get("conversations") if isinstance(resp, dict) else None
        if not isinstance(convs, list):
            return False
        for item in convs:
            if not isinstance(item, dict):
                continue
            st = item.get("state")
            if not isinstance(st, dict):
                continue
            rs = str(st.get("runState") or "").strip()
            if rs in {"RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"}:
                return True
        return False

    def wait(self) -> LaunchResult:
        timeout = float(self._request.timeout_seconds)
        deadline = self._started_monotonic + timeout
        saw_running = False
        saw_active_subagent = False
        idle_streak = 0
        consecutive_errors = 0
        last_error: str | None = None

        while True:
            if self._cancel_event.is_set():
                return LaunchResult(
                    ok=False,
                    conversation_id=self._conversation_id,
                    response_text="",
                    error="已停止飞书侧等待（如需中断桌面端生成请在 Antigravity 窗口手动停止）",
                    cancelled=True,
                )

            now = time.monotonic()
            if now >= deadline:
                latest_reply, _ = read_desktop_latest_reply(
                    self._app_data_dir, self._conversation_id
                )
                return LaunchResult(
                    ok=False,
                    conversation_id=self._conversation_id,
                    response_text=latest_reply,
                    error=f"等待桌面端对话完成超过 {self._request.timeout_seconds} 秒超时",
                    timed_out=True,
                )

            if self._is_hook_notified():
                latest_reply, _ = read_desktop_latest_reply(
                    self._app_data_dir, self._conversation_id
                )
                return LaunchResult(
                    ok=True,
                    conversation_id=self._conversation_id,
                    response_text=latest_reply,
                    hook_already_notified=True,
                )

            try:
                conv = self._client.get_conversation(
                    self._current_endpoint(), self._conversation_id
                )
                consecutive_errors = 0
                last_error = None
            except Exception as exc:
                consecutive_errors += 1
                last_error = str(exc)
                if consecutive_errors >= 5:
                    return LaunchResult(
                        ok=False,
                        conversation_id=self._conversation_id,
                        response_text="",
                        error=f"轮询桌面端对话状态连续失败：{last_error[:300]}",
                    )
                if self._cancel_event.wait(self._poll_interval):
                    continue
                continue

            state = conv.get("state") if isinstance(conv.get("state"), dict) else {}
            run_state = str(state.get("runState") or "").strip()
            update_time = str(state.get("updateTime") or "").strip()

            if run_state in {"RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"}:
                saw_running = True
                idle_streak = 0
            elif run_state == "RUN_STATE_IDLE":
                if self._has_pending_approval():
                    saw_running = True
                    idle_streak = 0
                    remaining = max(0.05, deadline - time.monotonic())
                    self._cancel_event.wait(min(self._poll_interval, remaining))
                    continue
                if self._has_active_subagents():
                    saw_running = True
                    saw_active_subagent = True
                    idle_streak = 0
                    remaining = max(0.05, deadline - time.monotonic())
                    self._cancel_event.wait(min(self._poll_interval, remaining))
                    continue

                tx = inspect_desktop_transcript_state(
                    self._app_data_dir, self._conversation_id
                )
                latest_reply = str(tx["latest_reply"])
                cur_size = int(tx["file_size"])
                if tx["has_pending_tool_call"] or tx["last_entry_type"] == "SYSTEM_MESSAGE":
                    saw_running = True
                    idle_streak = 0
                    remaining = max(0.05, deadline - time.monotonic())
                    self._cancel_event.wait(min(self._poll_interval, remaining))
                    continue

                if saw_active_subagent and idle_streak < 2:
                    idle_streak += 1
                    remaining = max(0.05, deadline - time.monotonic())
                    self._cancel_event.wait(min(self._poll_interval, remaining))
                    continue

                has_new_output = bool(
                    latest_reply
                    and (cur_size > self._before_size or latest_reply != self._before_reply)
                )
                elapsed = time.monotonic() - self._started_monotonic
                done = (
                    saw_running
                    or (has_new_output and idle_streak >= 1)
                    or (
                        elapsed >= 10.0
                        and idle_streak >= 3
                        and (update_time != self._before_update_time or has_new_output)
                    )
                )
                if done:
                    # 留极短缓冲观察 Stop Hook 是否并发完成了推送，避免双重推卡
                    grace = min(0.8, self._poll_interval)
                    if not self._is_hook_notified() and grace > 0:
                        self._cancel_event.wait(grace)
                    inflight_deadline = min(deadline, time.monotonic() + 5.0)
                    while (
                        not self._cancel_event.is_set()
                        and not self._is_hook_notified()
                        and self._is_hook_inflight()
                        and time.monotonic() < inflight_deadline
                    ):
                        self._cancel_event.wait(0.1)
                    notified = self._is_hook_notified()
                    if not self._cancel_event.is_set():
                        final_reply, _ = read_desktop_latest_reply(
                            self._app_data_dir, self._conversation_id
                        )
                        text_out = final_reply or latest_reply or str(state.get("summary") or "").strip()
                        return LaunchResult(
                            ok=True,
                            conversation_id=self._conversation_id,
                            response_text=text_out,
                            hook_already_notified=notified,
                        )
                idle_streak += 1

            remaining = max(0.05, deadline - time.monotonic())
            self._cancel_event.wait(min(self._poll_interval, remaining))


class AntigravityDesktopLauncher(AgentLauncher):
    """通过本地注册的 Antigravity 桌面端端点打开原生新对话或续聊已有对话。"""

    def __init__(
        self,
        *,
        bridge_registry: DesktopBridgeRegistry,
        desktop_client: AntigravityDesktopClient | None = None,
        default_model: str = "",
        default_app_data_dir: Path | None = None,
        poll_interval_seconds: float = 1.5,
        hook_notified_checker: Callable[[str, float], bool] | None = None,
        hook_inflight_checker: Callable[[str, float], bool] | None = None,
        pending_approval_checker: Callable[[str], bool] | None = None,
    ) -> None:
        self._bridge_registry = bridge_registry
        self._client = desktop_client or AntigravityDesktopClient()
        self._default_model = (default_model or "").strip()
        self._default_app_data_dir = (
            default_app_data_dir.expanduser()
            if default_app_data_dir is not None
            else Path("~/.gemini/antigravity").expanduser()
        )
        self._poll_interval_seconds = float(poll_interval_seconds)
        self._hook_notified_checker = hook_notified_checker
        self._hook_inflight_checker = hook_inflight_checker
        self._pending_approval_checker = pending_approval_checker

    def set_hook_notified_checker(
        self, checker: Callable[[str, float], bool] | None
    ) -> None:
        self._hook_notified_checker = checker

    def set_hook_inflight_checker(
        self, checker: Callable[[str, float], bool] | None
    ) -> None:
        self._hook_inflight_checker = checker

    def set_pending_approval_checker(
        self, checker: Callable[[str], bool] | None
    ) -> None:
        self._pending_approval_checker = checker

    @staticmethod
    def _effective_prompt(request: LaunchRequest) -> str:
        prompt = request.prompt.strip()
        if request.mode == "plan" and not prompt.lstrip().startswith("/plan"):
            return f"/plan {prompt}"
        return prompt

    def start(self, request: LaunchRequest) -> RunningProcessHandle:
        endpoint = self._bridge_registry.get_active_endpoint()
        if endpoint is None:
            raise RuntimeError(
                "尚未检测到在线的 Antigravity 桌面端会话。"
                "请先打开桌面端 Antigravity 并在 Automations 面板启用 AI-connector Desktop Bridge"
                "（或在任意桌面端对话运行 ai-conn desktop-bridge --register-once 后重试）"
            )

        effective_prompt = self._effective_prompt(request)
        app_data_dir = endpoint.app_data_dir or self._default_app_data_dir
        model = self._default_model or None

        if request.conversation_id:
            conv_id = request.conversation_id.strip()
            before_reply, before_size = read_desktop_latest_reply(app_data_dir, conv_id)
            before_update_time = ""
            try:
                conv_obj = self._client.get_conversation(endpoint, conv_id)
                before_update_time = str(
                    (conv_obj.get("state") or {}).get("updateTime") or ""
                ).strip()
            except Exception:
                pass
            self._client.send_message_as_user(
                endpoint,
                conversation_id=conv_id,
                prompt=effective_prompt,
                model=model,
            )
        else:
            resp = self._client.create_conversation(
                endpoint,
                project_id=request.project_id,
                prompt=effective_prompt,
                model=model,
                tags=("ai-connector-remote",),
            )
            conv_obj = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else resp
            conv_id = str(conv_obj.get("id") or "").strip() if isinstance(conv_obj, dict) else ""
            if not conv_id:
                raise RuntimeError("桌面端 CreateConversation 未返回有效的 conversation.id")
            before_reply = ""
            before_size = 0
            before_update_time = str(
                ((conv_obj.get("state") or {}) if isinstance(conv_obj, dict) else {}).get("updateTime")
                or ""
            ).strip()

        return _AntigravityDesktopTaskHandle(
            client=self._client,
            endpoint=endpoint,
            bridge_registry=self._bridge_registry,
            request=request,
            conversation_id=conv_id,
            app_data_dir=app_data_dir,
            before_reply=before_reply,
            before_size=before_size,
            before_update_time=before_update_time,
            poll_interval_seconds=self._poll_interval_seconds,
            hook_notified_checker=self._hook_notified_checker,
            hook_inflight_checker=self._hook_inflight_checker,
            pending_approval_checker=self._pending_approval_checker,
        )


class HybridAgentLauncher(AgentLauncher):
    """混合启动器（auto 模式）：桌面端桥接在线时优先原生开窗，离线回退 agy CLI。"""

    def __init__(
        self,
        *,
        desktop_launcher: AntigravityDesktopLauncher,
        cli_launcher: AntigravityCLILauncher,
        bridge_registry: DesktopBridgeRegistry,
    ) -> None:
        self._desktop_launcher = desktop_launcher
        self._cli_launcher = cli_launcher
        self._bridge_registry = bridge_registry

    def start(self, request: LaunchRequest) -> RunningProcessHandle:
        endpoint = self._bridge_registry.get_active_endpoint()
        if endpoint is not None:
            return self._desktop_launcher.start(request)
        return self._cli_launcher.start(request)
