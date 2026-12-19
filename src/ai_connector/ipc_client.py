"""本地 IPC 极轻客户端（仅供接入层进程通过 IPC 边界与 Core Gateway 通信）。

严格遵循 AGENTS.md 第 3.2 条与第 4.2 条铁律：
1. 本模块仅使用 Python 标准库（及轻量配置/协议常量），严禁导入 `ai_connector.gateway`、
   `ai_connector.channels` 或 `lark_oapi`，确保 Claude Code Hook / MCP / 探针极速冷启动；
2. 严禁与网关共享任何内存状态对象，所有交互均通过 Unix Domain Socket 或 `127.0.0.1` HTTP/JSON 完成；
3. 当网关未启动、鉴权失败或通信超时时，提供 `build_fail_closed_decision` 兜底拒绝放行。
"""

from __future__ import annotations

import http.client
import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode

from ai_connector.config import AppConfig, GatewayConfig, load_config
from ai_connector.protocol import PROTOCOL_VERSION, DecisionReasonCode


class IPCClientError(Exception):
    """本地 IPC 客户端基础异常。"""


class IPCAuthError(IPCClientError):
    """本地 IPC Bearer Token 鉴权失败 (401) 时抛出。"""


class IPCConnectionError(IPCClientError):
    """无法连接到 Core Gateway 或请求超时时抛出。"""


class _UnixHTTPConnection(http.client.HTTPConnection):
    """基于 Unix Domain Socket 的标准库 HTTPConnection 适配。"""

    def __init__(self, socket_path: Path, timeout: float = 30.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise IPCConnectionError("当前平台不支持 Unix Domain Socket")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def build_fail_closed_decision(
    *,
    request_id: str,
    session_id: str,
    plan_hash: str,
    reason_code: str = DecisionReasonCode.GATEWAY_ERROR_FAIL_CLOSED.value,
    instruction: str | None = None,
) -> dict[str, Any]:
    """当接入层无法触达网关时，按 Fail-Closed 底线构造标准 deny 决策帧。"""
    frame: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "frame_type": "approval_decision",
        "request_id": request_id,
        "session_id": session_id,
        "plan_hash": plan_hash,
        "behavior": "deny",
        "reason_code": reason_code,
        "decided_by": "fail_closed_guard",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "fail_closed_triggered": True,
    }
    if instruction:
        frame["instruction"] = instruction[:500]
    return frame


def _resolve_client_token(gateway: GatewayConfig, explicit_token: str | None) -> str:
    if explicit_token is not None and explicit_token.strip():
        return explicit_token.strip()
    env_val = os.environ.get(gateway.auth_token_env, "").strip()
    if env_val:
        return env_val
    token_path = gateway.auth_token_path.expanduser()
    if token_path.is_file():
        return token_path.read_text(encoding="utf-8").strip()
    return ""


class LocalIPCClient:
    """面向 Hook / MCP / CLI / PyTorch 探针的本地 IPC HTTP/JSON 客户端。"""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 19780,
        auth_token: str = "",
        unix_socket_path: Path | None = None,
        auto_unix_socket_path: Path | None = None,
        token_resolver: Callable[[], str] | None = None,
        timeout: float = 310.0,
    ) -> None:
        self._host = host
        self._port = port
        self._auth_token = auth_token
        self._unix_socket_path = unix_socket_path
        self._auto_unix_socket_path = auto_unix_socket_path
        self._token_resolver = token_resolver
        self._timeout = timeout

    @classmethod
    def from_config(
        cls,
        config: AppConfig | None = None,
        *,
        config_path: Path | str | None = None,
        auth_token: str | None = None,
        timeout: float | None = None,
    ) -> LocalIPCClient:
        """从 AppConfig 或配置文件路径构建 IPC 客户端。"""
        cfg = config if config is not None else load_config(config_path)
        gw = cfg.gateway
        if auth_token is not None and auth_token.strip():
            token = auth_token.strip()
            token_resolver: Callable[[], str] | None = None
        else:
            # 绑定延迟解析函数，避免长驻进程在 gateway.token 尚未生成或轮换后一直持有旧值
            token_resolver = lambda: _resolve_client_token(gw, None)
            token = token_resolver()

        unix_supported = os.name == "posix" and hasattr(socket, "AF_UNIX")
        unix_socket_path: Path | None = None
        auto_unix_socket_path: Path | None = None
        if gw.ipc_mode == "unix_socket":
            unix_socket_path = gw.unix_socket_path
        elif gw.ipc_mode == "auto" and unix_supported:
            # auto 模式下延迟探测 socket 文件，兼容先起客户端后起网关的场景
            auto_unix_socket_path = gw.unix_socket_path

        effective_timeout = (
            timeout
            if timeout is not None
            else float(cfg.approval.default_timeout_seconds + 15)
        )
        return cls(
            host=gw.tcp_host,
            port=gw.tcp_port,
            auth_token=token,
            unix_socket_path=unix_socket_path,
            auto_unix_socket_path=auto_unix_socket_path,
            token_resolver=token_resolver,
            timeout=effective_timeout,
        )

    def _open_connection(self, timeout: float | None = None) -> http.client.HTTPConnection:
        eff_timeout = timeout if timeout is not None else self._timeout
        if self._unix_socket_path is not None:
            return _UnixHTTPConnection(self._unix_socket_path, timeout=eff_timeout)
        if self._auto_unix_socket_path is not None and self._auto_unix_socket_path.exists():
            return _UnixHTTPConnection(self._auto_unix_socket_path, timeout=eff_timeout)
        return http.client.HTTPConnection(self._host, self._port, timeout=eff_timeout)

    def _send_once(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        *,
        token: str,
        authenticated: bool,
        timeout: float | None,
    ) -> tuple[int, Any]:
        """执行单次本地 IPC HTTP/JSON 请求并返回状态码与解析后的载荷。"""
        headers: dict[str, str] = {"Accept": "application/json"}
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if authenticated and token:
            headers["Authorization"] = f"Bearer {token}"

        conn = self._open_connection(timeout=timeout)
        try:
            conn.request(method, path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            resp_bytes = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise IPCConnectionError(f"本地 IPC 通信失败 ({path}): {exc}") from exc
        finally:
            conn.close()

        try:
            parsed = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IPCClientError(f"本地 IPC 返回非法 JSON: {exc}") from exc

        return resp.status, parsed

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        authenticated: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if authenticated and not self._auth_token and self._token_resolver is not None:
            self._auth_token = self._token_resolver()

        used_token = self._auth_token
        status, parsed = self._send_once(
            method,
            path,
            body,
            token=used_token,
            authenticated=authenticated,
            timeout=timeout,
        )

        # 若返回 401 且本地配置可动态解析到新 Token，则刷新缓存并自动重试一次
        if status == 401 and authenticated and self._token_resolver is not None:
            refreshed = self._token_resolver()
            if refreshed and refreshed != used_token:
                self._auth_token = refreshed
                status, parsed = self._send_once(
                    method,
                    path,
                    body,
                    token=refreshed,
                    authenticated=authenticated,
                    timeout=timeout,
                )

        if status == 401:
            err_msg = (
                parsed.get("error", "unauthorized")
                if isinstance(parsed, dict)
                else "unauthorized"
            )
            raise IPCAuthError(err_msg)
        if status >= 400:
            if isinstance(parsed, dict):
                err_detail = parsed.get("error", parsed)
                err_code = parsed.get("code")
                if isinstance(err_code, str) and err_code:
                    err_detail = f"{err_code}: {err_detail}"
            else:
                err_detail = parsed
            raise IPCClientError(f"IPC 请求失败 status={status}: {err_detail}")
        if not isinstance(parsed, dict):
            raise IPCClientError("IPC 响应必须为 JSON 对象")
        return parsed

    def healthz(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """无鉴权探活检查。"""
        return self._request("GET", "/healthz", authenticated=False, timeout=timeout)

    def get_status(self, *, timeout: float = 5.0) -> dict[str, Any]:
        """查询网关当前运行状态。"""
        return self._request("GET", "/v1/status", timeout=timeout)

    def request_approval(
        self,
        request_frame: dict[str, Any],
        *,
        wait: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """提交工具审批请求并（默认）阻塞等待最终决策帧。"""
        query = urlencode({"wait": "true" if wait else "false"})
        return self._request(
            "POST",
            f"/v1/approvals?{query}",
            body=request_frame,
            timeout=timeout,
        )

    def get_approval(self, request_id: str, *, timeout: float = 5.0) -> dict[str, Any]:
        """查询指定审批请求状态与决策。"""
        return self._request("GET", f"/v1/approvals/{request_id}", timeout=timeout)

    def submit_decision(
        self,
        request_id: str,
        decision_payload: dict[str, Any],
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """提交手动审批决策（供本地 CLI / 测试使用）。"""
        return self._request(
            "POST",
            f"/v1/approvals/{request_id}/decision",
            body=decision_payload,
            timeout=timeout,
        )

    def send_event(
        self, event_frame: dict[str, Any], *, timeout: float = 5.0
    ) -> dict[str, Any]:
        """上报状态或实验监控事件。"""
        return self._request("POST", "/v1/events", body=event_frame, timeout=timeout)

    def send_artifacts(
        self, payload: dict[str, Any], *, timeout: float = 30.0
    ) -> dict[str, Any]:
        """向网关请求安全审计并推送本地图片/文件结果到移动通道。"""
        return self._request("POST", "/v1/artifacts", body=payload, timeout=timeout)

    def request_crash_diagnosis(
        self,
        payload: dict[str, Any],
        *,
        submit_approval: bool = True,
        wait: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """请求网关对探针崩溃日志执行脱敏诊断、生成修复预案并发起 L3 审批。"""
        query = urlencode(
            {
                "submit_approval": "true" if submit_approval else "false",
                "wait": "true" if wait else "false",
            }
        )
        return self._request(
            "POST",
            f"/v1/diagnose?{query}",
            body=payload,
            timeout=timeout,
        )

    def list_sessions(self, *, timeout: float = 5.0) -> list[dict[str, Any]]:
        """列出当前持久化会话列表。"""
        resp = self._request("GET", "/v1/sessions", timeout=timeout)
        sessions = resp.get("sessions", [])
        return sessions if isinstance(sessions, list) else []

    def register_desktop_bridge(
        self, payload: dict[str, Any], *, timeout: float = 1.5
    ) -> dict[str, Any]:
        """向网关注册本地 Antigravity 桌面端端点（仅携带本地回环地址与运行时 CSRF）。"""
        return self._request(
            "POST",
            "/v1/desktop-bridge/register",
            body=payload,
            timeout=timeout,
        )

    def get_desktop_bridge_status(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """查询当前桌面端桥接在线状态。"""
        return self._request("GET", "/v1/desktop-bridge/status", timeout=timeout)

    # ===== 多 Agent 注册中心与任务总线 =====

    def register_agent(
        self, payload: dict[str, Any], *, timeout: float = 5.0
    ) -> dict[str, Any]:
        """向网关注册 Agent 并刷新在线状态。"""
        return self._request("POST", "/v1/agents/register", body=payload, timeout=timeout)

    def heartbeat_agent(
        self, payload: dict[str, Any], *, timeout: float = 5.0
    ) -> dict[str, Any]:
        """向网关发送 Agent 心跳。"""
        return self._request("POST", "/v1/agents/heartbeat", body=payload, timeout=timeout)

    def list_agents(self, *, timeout: float = 5.0) -> dict[str, Any]:
        """查询已声明的 Agent 描述符与运行心跳。"""
        return self._request("GET", "/v1/agents", timeout=timeout)

    def delegate_task(
        self, payload: dict[str, Any], *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """请求网关创建根任务或子任务。"""
        return self._request("POST", "/v1/tasks/delegate", body=payload, timeout=timeout)

    def wait_codex_answer(self, thread_id: str, workspace_path: str, question: str) -> dict[str, Any]:
        """等待当前轮次的人工回答，拒绝不完整、错线程或非问答响应。"""
        import uuid

        result = self._request("POST", "/v1/codex/questions/wait", body={
            "thread_id": thread_id, "workspace_path": workspace_path, "question": question,
        })
        answers, turn = result.get("answers"), result.get("turn_id")
        if (set(result) != {"thread_id", "turn_id", "answers"} or result["thread_id"] != thread_id
                or not isinstance(turn, str) or str(uuid.UUID(turn)) != turn
                or not isinstance(answers, list) or not 1 <= len(answers) <= 8
                or not all(isinstance(a, str) and a.strip() and len(a) <= 500 for a in answers)):
            raise IPCClientError("无效的 Codex 同轮回答")
        return result

    def register_codex_thread(
        self, thread_id: str, workspace_path: str, operator_id: str, *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """请求网关核对本地 Codex 桌面线程并生成结果卡。"""
        return self._request("POST", "/v1/codex/threads/register", body={
            "thread_id": thread_id, "workspace_path": workspace_path, "operator_id": operator_id,
        }, timeout=timeout)

    def pull_tasks(
        self,
        agent_id: str,
        *,
        wait_seconds: float = 0.0,
        max_tasks: int = 1,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """长轮询拉取当前 Agent 可执行的 queued 任务。"""
        effective_timeout = (
            timeout if timeout is not None else max(5.0, float(wait_seconds) + 5.0)
        )
        return self._request(
            "POST",
            "/v1/tasks/pull",
            body={
                "agent_id": agent_id,
                "wait_seconds": wait_seconds,
                "max_tasks": max_tasks,
            },
            timeout=effective_timeout,
        )

    def ack_task(
        self, task_id: str, agent_id: str, *, timeout: float = 5.0
    ) -> dict[str, Any]:
        """确认已接收指定任务。"""
        safe_id = quote(task_id, safe="._:-")
        return self._request(
            "POST",
            f"/v1/tasks/{safe_id}/ack",
            body={"agent_id": agent_id},
            timeout=timeout,
        )

    def submit_task_event(
        self,
        task_id: str,
        event_frame: dict[str, Any],
        *,
        agent_id: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """幂等回传任务生命周期事件。"""
        safe_id = quote(task_id, safe="._:-")
        payload = dict(event_frame)
        if agent_id is not None:
            payload.setdefault("agent_id", agent_id)
        return self._request(
            "POST",
            f"/v1/tasks/{safe_id}/events",
            body=payload,
            timeout=timeout,
        )

    def cancel_task(
        self,
        task_id: str,
        *,
        agent_id: str | None = None,
        operator_id: str | None = None,
        reason: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """取消指定任务（Agent 参与者或白名单操作者）。"""
        safe_id = quote(task_id, safe="._:-")
        payload: dict[str, Any] = {}
        if agent_id is not None:
            payload["agent_id"] = agent_id
        if operator_id is not None:
            payload["operator_id"] = operator_id
        if reason is not None:
            payload["reason"] = reason
        return self._request(
            "POST",
            f"/v1/tasks/{safe_id}/cancel",
            body=payload,
            timeout=timeout,
        )

    def get_task(
        self,
        task_id: str,
        *,
        agent_id: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """查询任务状态与事件流水。"""
        safe_id = quote(task_id, safe="._:-")
        path = f"/v1/tasks/{safe_id}"
        if agent_id:
            path = f"{path}?{urlencode({'agent_id': agent_id})}"
        return self._request("GET", path, timeout=timeout)

    def wait_task(
        self,
        task_id: str,
        *,
        wait_seconds: float = 25.0,
        agent_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """长轮询等待任务进入终态。"""
        safe_id = quote(task_id, safe="._:-")
        effective_timeout = (
            timeout if timeout is not None else max(5.0, float(wait_seconds) + 5.0)
        )
        payload: dict[str, Any] = {"wait_seconds": wait_seconds}
        if agent_id:
            payload["agent_id"] = agent_id
        return self._request(
            "POST",
            f"/v1/tasks/{safe_id}/wait",
            body=payload,
            timeout=effective_timeout,
        )
