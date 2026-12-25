"""本地 IPC HTTP/JSON 服务端与传输边界抽象。

严格遵守 AGENTS.md 第 3.2 条进程隔离规范：
- Windows 环境使用 `127.0.0.1` 本地回环 + Bearer Token 鉴权；
- POSIX 环境预留并支持 Unix Domain Socket（默认 `0o600` 权限）；
- 严禁绑定非回环公网网卡。
"""

from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import socket
import socketserver
import threading
from abc import ABC, abstractmethod
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from ai_connector.config import GatewayConfig
from ai_connector.gateway.agent_registry import AgentPolicyError
from ai_connector.gateway.agent_task_manager import AgentTaskError, AgentTaskManager
from ai_connector.gateway.approval_engine import ApprovalEngine, EventIngressStoppingError
from ai_connector.antigravity.desktop_bridge import DesktopBridgeRegistry
from ai_connector.protocol import PROTOCOL_VERSION
from ai_connector.storage import ApprovalNotFoundError, DuplicateRecordError, SQLiteStorage

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB


def resolve_or_create_ipc_token(
    gateway_config: GatewayConfig,
    *,
    explicit_token: str | None = None,
) -> str:
    """按优先级解析或生成本地 IPC Bearer Token。

    优先级：显式参数 > 环境变量 `gateway_config.auth_token_env` > Token 文件（不存在时自动生成）。
    """
    if explicit_token is not None and explicit_token.strip():
        return explicit_token.strip()

    env_val = os.environ.get(gateway_config.auth_token_env, "").strip()
    if env_val:
        return env_val

    token_path = gateway_config.auth_token_path.expanduser()
    if token_path.is_file():
        stored = token_path.read_text(encoding="utf-8").strip()
        if stored:
            return stored

    token_path.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_hex(32)
    token_path.write_text(generated, encoding="utf-8")
    if os.name == "posix":
        try:
            os.chmod(token_path.parent, 0o700)
            os.chmod(token_path, 0o600)
        except OSError:
            pass
    return generated


class _GatewayHTTPRequestHandler(BaseHTTPRequestHandler):
    """处理本地 IPC HTTP/JSON 请求的标准库请求处理器。"""

    protocol_version = "HTTP/1.1"

    def address_string(self) -> str:
        """兼容 TCP `(host, port)` 与 Unix Domain Socket 空客户端地址。"""
        if isinstance(self.client_address, tuple) and self.client_address:
            return str(self.client_address[0])
        return "unix-local"

    def log_message(self, format: str, *args: Any) -> None:
        # 避免常规请求日志污染测试输出或 Hook 标准流
        del format, args

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status_code: int, html_body: str) -> None:
        body = html_body.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _is_authorized(self) -> bool:
        expected_token: str = self.server.auth_token  # type: ignore[attr-defined]
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return False
        provided = auth_header[7:].strip()
        return hmac.compare_digest(provided, expected_token)

    def _header_agent_id(self) -> str | None:
        raw = self.headers.get("X-AI-Connector-Agent-Id", "").strip()
        return raw or None

    def _resolve_caller_agent(self, body: dict[str, Any]) -> str | None:
        """解析调用者 Agent 标识：请求体 agent_id 优先，并与 Header 冲突时 Fail-Closed。"""
        raw_body = body.get("agent_id")
        body_agent = raw_body.strip() if isinstance(raw_body, str) and raw_body.strip() else None
        header_agent = self._header_agent_id()
        if body_agent and header_agent and body_agent != header_agent:
            raise ValueError("请求体 agent_id 与 X-AI-Connector-Agent-Id 不一致")
        return body_agent or header_agent

    def _task_manager(self) -> AgentTaskManager | None:
        return getattr(self.server, "agent_task_manager", None)

    def _send_agent_error(self, exc: Exception) -> None:
        code = getattr(exc, "code", "invalid_request")
        status = getattr(exc, "http_status", 400)
        self._send_json(status, {"error": str(exc), "code": code})

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_len = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
            return None
        if content_len < 0 or content_len > _MAX_BODY_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": "payload too large"},
            )
            return None
        raw_bytes = self.rfile.read(content_len) if content_len > 0 else b"{}"
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
            return None
        if not isinstance(data, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "request body must be a JSON object"},
            )
            return None
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {"status": "ok", "protocol_version": PROTOCOL_VERSION},
            )
            return

        if not self._is_authorized():
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return

        engine: ApprovalEngine = self.server.approval_engine  # type: ignore[attr-defined]
        storage: SQLiteStorage = self.server.storage  # type: ignore[attr-defined]
        status_fn: Callable[[], dict[str, Any]] = self.server.status_provider  # type: ignore[attr-defined]

        if path == "/v1/status":
            self._send_json(HTTPStatus.OK, status_fn())
            return

        if path == "/v1/desktop-bridge/status":
            bridge_reg: DesktopBridgeRegistry | None = getattr(
                self.server, "desktop_bridge_registry", None
            )
            summary = (
                bridge_reg.get_status_summary()
                if bridge_reg is not None
                else {
                    "connected": False,
                    "source": None,
                    "harness": None,
                    "ls_address": None,
                    "supports_send_as_user": False,
                    "registered_at": None,
                }
            )
            self._send_json(HTTPStatus.OK, summary)
            return

        if path == "/v1/sessions":
            sessions = storage.list_sessions()
            self._send_json(
                HTTPStatus.OK,
                {
                    "sessions": [
                        {
                            "session_id": s.session_id,
                            "source": s.source,
                            "current_state": s.current_state,
                            "last_voice_brief": s.last_voice_brief,
                            "created_at": s.created_at,
                            "updated_at": s.updated_at,
                        }
                        for s in sessions
                    ]
                },
            )
            return

        if path == "/v1/agents":
            task_manager = self._task_manager()
            if task_manager is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": "agent task bus not enabled"}
                )
                return
            try:
                self._send_json(HTTPStatus.OK, task_manager.list_agents())
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if path.startswith("/v1/tasks/"):
            task_manager = self._task_manager()
            if task_manager is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": "agent task bus not enabled"}
                )
                return
            task_id = path[len("/v1/tasks/") :].strip("/")
            if not task_id or "/" in task_id:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            caller_agent = (qs.get("agent_id") or [""])[0].strip() or self._header_agent_id()
            try:
                if caller_agent:
                    # 显式携带 agent_id 时必须为任务参与者，避免跨 Agent 窥探
                    task_manager.registry.require_agent(caller_agent)
                    task_rec = storage.get_agent_task(task_id)
                    if task_rec is None:
                        raise AgentTaskError(
                            "task_not_found", f"任务不存在: {task_id!r}", http_status=404
                        )
                    if caller_agent not in {task_rec.from_agent, task_rec.to_agent}:
                        raise AgentTaskError(
                            "unauthorized_task_access",
                            f"Agent {caller_agent!r} 无权查询任务 {task_id!r}",
                            http_status=403,
                        )
                self._send_json(HTTPStatus.OK, task_manager.get_task(task_id))
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if path.startswith("/ui/approvals/"):
            req_id = path[len("/ui/approvals/") :].strip("/")
            if not req_id or "/" in req_id:
                self._send_html(
                    HTTPStatus.NOT_FOUND,
                    "<!doctype html><html><meta charset='utf-8'><body><h1>404 未找到</h1></body></html>",
                )
                return
            item = storage.get_approval(req_id)
            if item is None:
                self._send_html(
                    HTTPStatus.NOT_FOUND,
                    f"<!doctype html><html><meta charset='utf-8'><body><h1>404 审批单不存在</h1><p>{html.escape(req_id)}</p></body></html>",
                )
                return

            req = item.request
            dec = item.decision
            tool_input_pretty = json.dumps(req.tool_input, ensure_ascii=False, indent=2)
            context_pretty = json.dumps(req.context, ensure_ascii=False, indent=2)
            decision_html = (
                "<p>暂无决策（仍处于挂起等待或尚未处理）</p>"
                if dec is None
                else (
                    f"<ul>"
                    f"<li><strong>最终动作</strong>: {html.escape(dec.behavior)}</li>"
                    f"<li><strong>原因码</strong>: {html.escape(dec.reason_code)}</li>"
                    f"<li><strong>决策来源</strong>: {html.escape(dec.decided_by)}</li>"
                    f"<li><strong>决策时间</strong>: {html.escape(dec.decided_at)}</li>"
                    f"<li><strong>附加指令</strong>: {html.escape(dec.instruction or '无')}</li>"
                    f"</ul>"
                )
            )
            page = (
                "<!doctype html>"
                "<html lang='zh-CN'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                f"<title>AI-connector 本机审批详情 - {html.escape(req.request_id)}</title>"
                "<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:860px;margin:24px auto;padding:0 16px;color:#111827;background:#f9fafb;}"
                ".card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:18px;margin-bottom:16px;}"
                "pre{background:#111827;color:#f3f4f6;padding:12px;border-radius:8px;overflow:auto;font-size:13px;}"
                "h1{font-size:20px;margin:0 0 8px;}h2{font-size:16px;margin:0 0 10px;}</style></head><body>"
                "<div class='card'>"
                f"<h1>AI-connector 本机只读详情页（Local-First）</h1>"
                f"<p><strong>审批单 ID</strong>: <code>{html.escape(req.request_id)}</code> · "
                f"<strong>状态</strong>: {html.escape(req.status)} · "
                f"<strong>风险等级</strong>: {html.escape(req.risk_level)}</p>"
                f"<p><strong>摘要</strong>: {html.escape(req.voice_brief or '')}</p>"
                f"<p><strong>工具名</strong>: <code>{html.escape(req.tool_name)}</code> · "
                f"<strong>来源</strong>: {html.escape(req.source)} · "
                f"<strong>会话</strong>: <code>{html.escape(req.session_id)}</code></p>"
                f"<p><strong>PlanHash</strong>: <code>{html.escape(req.plan_hash)}</code></p>"
                "</div>"
                "<div class='card'><h2>完整工具参数（仅本机/私人隧道可见）</h2>"
                f"<pre>{html.escape(tool_input_pretty)}</pre></div>"
                "<div class='card'><h2>上下文（Context）</h2>"
                f"<pre>{html.escape(context_pretty)}</pre></div>"
                f"<div class='card'><h2>审批回执</h2>{decision_html}</div>"
                "</body></html>"
            )
            self._send_html(HTTPStatus.OK, page)
            return

        if path.startswith("/v1/approvals/"):
            req_id = path[len("/v1/approvals/") :].strip("/")
            if not req_id or "/" in req_id:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            item = storage.get_approval(req_id)
            if item is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "approval not found"})
                return
            resp: dict[str, Any] = {
                "request": {
                    "request_id": item.request.request_id,
                    "session_id": item.request.session_id,
                    "source": item.request.source,
                    "tool_name": item.request.tool_name,
                    "tool_input": item.request.tool_input,
                    "plan_hash": item.request.plan_hash,
                    "risk_level": item.request.risk_level,
                    "status": item.request.status,
                    "voice_brief": item.request.voice_brief,
                    "timeout_seconds": item.request.timeout_seconds,
                    "fail_closed": item.request.fail_closed,
                    "created_at": item.request.created_at,
                    "expires_at": item.request.expires_at,
                    "decided_at": item.request.decided_at,
                },
                "decision": (
                    engine.decision_record_to_ipc_frame(item.decision)
                    if item.decision is not None
                    else None
                ),
            }
            self._send_json(HTTPStatus.OK, resp)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if not self._is_authorized():
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return

        body = self._read_json_body()
        if body is None:
            return

        engine: ApprovalEngine = self.server.approval_engine  # type: ignore[attr-defined]
        storage: SQLiteStorage = self.server.storage  # type: ignore[attr-defined]
        task_manager = self._task_manager()

        if path == "/v1/codex/questions/wait":
            handler = task_manager.codex_question_wait_handler if task_manager else None
            if handler is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Codex 桌面问答未启用"})
                return
            try:
                if self._resolve_caller_agent(body):
                    raise AgentTaskError("operator_required", "仅允许本地 Codex 等待回答", http_status=403)
                self._send_json(HTTPStatus.OK, handler(body))
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if path == "/v1/codex/turns/hint":
            handler = task_manager.codex_turn_hint_handler if task_manager else None
            if handler is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Codex 终态核对未启用"})
                return
            try:
                if self._resolve_caller_agent(body):
                    raise AgentTaskError("operator_required", "需要本地 Codex 桌面 Hook", http_status=403)
                handler(body)
                self._send_json(HTTPStatus.ACCEPTED, {"accepted": True})
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if task_manager is not None and path == "/v1/codex/threads/register":
            try:
                if self._resolve_caller_agent(body):
                    raise AgentTaskError("operator_required", "Codex 线程登记需由本地操作者发起", http_status=403)
                self._send_json(HTTPStatus.OK, task_manager.register_codex_thread(body))
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if task_manager is not None and path in {
            "/v1/agents/register",
            "/v1/agents/heartbeat",
        }:
            try:
                caller = self._resolve_caller_agent(body)
                metadata = body.get("metadata")
                if path == "/v1/agents/register":
                    result = task_manager.register_agent(
                        caller,
                        metadata=metadata if isinstance(metadata, dict) else None,
                    )
                else:
                    result = task_manager.heartbeat_agent(
                        caller,
                        metadata=metadata if isinstance(metadata, dict) else None,
                    )
                self._send_json(HTTPStatus.OK, result)
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if task_manager is not None and path == "/v1/tasks/delegate":
            try:
                payload = dict(body)
                caller = self._resolve_caller_agent(payload)
                if caller and not payload.get("agent_id"):
                    payload["agent_id"] = caller
                result = task_manager.delegate_task(payload)
                self._send_json(HTTPStatus.OK, result)
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if task_manager is not None and path == "/v1/tasks/pull":
            try:
                payload = dict(body)
                caller = self._resolve_caller_agent(payload)
                if caller:
                    payload["agent_id"] = caller
                result = task_manager.pull_tasks(
                    payload.get("agent_id"),
                    wait_seconds=payload.get("wait_seconds", 0.0),
                    max_tasks=payload.get("max_tasks", 1),
                )
                self._send_json(HTTPStatus.OK, result)
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if task_manager is not None and path.startswith("/v1/tasks/"):
            rest = path[len("/v1/tasks/") :].strip("/")
            parts = rest.split("/")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            task_id, action = parts
            try:
                if action == "ack":
                    caller = self._resolve_caller_agent(body)
                    result = task_manager.ack_task(task_id, caller)
                elif action == "events":
                    caller = self._resolve_caller_agent(body)
                    result = task_manager.record_event(task_id, body, agent_id=caller)
                elif action == "cancel":
                    caller = self._resolve_caller_agent(body)
                    result = task_manager.cancel_task(
                        task_id,
                        agent_id=caller,
                        operator_id=body.get("operator_id"),
                        reason=body.get("reason")
                        if isinstance(body.get("reason"), str)
                        else None,
                    )
                elif action == "wait":
                    caller = self._resolve_caller_agent(body)
                    if caller:
                        task_manager.registry.require_agent(caller)
                        task_rec = storage.get_agent_task(task_id)
                        if task_rec is None:
                            raise AgentTaskError(
                                "task_not_found",
                                f"任务不存在: {task_id!r}",
                                http_status=404,
                            )
                        if caller not in {task_rec.from_agent, task_rec.to_agent}:
                            raise AgentTaskError(
                                "unauthorized_task_access",
                                f"Agent {caller!r} 无权等待任务 {task_id!r}",
                                http_status=403,
                            )
                    result = task_manager.wait_task(
                        task_id,
                        wait_seconds=body.get("wait_seconds", 25.0),
                    )
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                self._send_json(HTTPStatus.OK, result)
            except (AgentPolicyError, AgentTaskError, ValueError) as exc:
                self._send_agent_error(exc)
            return

        if path in {"/v1/approvals", "/v1/events", "/v1/artifacts"}:
            try:
                caller = self._resolve_caller_agent(body)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if caller:
                body["agent_id"] = caller

        if path == "/v1/approvals":
            request_id = body.get("request_id") or body.get("approval_id")
            if body.get("source") == "codex_app_server" or str(request_id).startswith("apr_codex_"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "仅接受原生 Codex 连接发起的审批"})
                return
            qs = parse_qs(parsed.query)
            wait_str = qs.get("wait", ["true"])[0].lower()
            wait = wait_str not in {"false", "0", "no"}
            try:
                result = engine.submit_approval_request(body, wait=wait)
            except DuplicateRecordError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        if path.startswith("/v1/approvals/") and path.endswith("/decision"):
            middle = path[len("/v1/approvals/") : -len("/decision")].strip("/")
            if not middle or "/" in middle:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            # L3 只能由人类审批：Agent 身份（请求体或 Header）一律拒绝提交决策
            try:
                caller_agent = self._resolve_caller_agent(body)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if caller_agent:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "error": "agent_cannot_approve: Agent 不得代替人类批准 L3",
                        "code": "agent_cannot_approve",
                    },
                )
                return
            try:
                behavior = str(body.get("behavior", ""))
                reason_code = str(
                    body.get(
                        "reason_code",
                        "human_approved" if behavior == "allow" else "human_denied",
                    )
                )
                decided_by = str(body.get("decided_by", "human_cli"))
                stored_approval = storage.get_approval(middle)
                if stored_approval is not None:
                    ctx = (
                        stored_approval.request.context
                        if isinstance(stored_approval.request.context, dict)
                        else {}
                    )
                    has_agent_origin = bool(ctx.get("agent_id")) or (
                        stored_approval.request.source == "agent_delegation"
                    )
                    if has_agent_origin and not decided_by.startswith("human_"):
                        self._send_json(
                            HTTPStatus.FORBIDDEN,
                            {
                                "error": "agent_cannot_approve: Agent 来源审批仅允许人类决策来源",
                                "code": "agent_cannot_approve",
                            },
                        )
                        return
                plan_hash = str(body.get("plan_hash", ""))
                res = engine.resolve_decision(
                    middle,
                    plan_hash=plan_hash,
                    behavior=behavior,
                    reason_code=reason_code,
                    decided_by=decided_by,
                    instruction=body.get("instruction"),
                    selected_option=body.get("selected_option"),
                    fail_closed_triggered=bool(body.get("fail_closed_triggered", False)),
                )
            except ApprovalNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            engine._try_refresh_card(res.card_message_id, res.refreshed_payload)
            self._send_json(
                HTTPStatus.OK,
                engine.decision_record_to_ipc_frame(res.decision),
            )
            return

        if path == "/v1/events":
            if body.get("source") == "codex_hook" or str(body.get("event_id")).startswith("evt_codex_turn_"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Codex 桌面终态需要由网关核对"})
                return
            try:
                evt = engine.submit_ipc_event(body)
            except EventIngressStoppingError:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "gateway_stopping"})
                return
            except DuplicateRecordError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "event_id": evt.event_id,
                    "session_id": evt.session_id,
                    "state": evt.state,
                    "voice_brief": evt.voice_brief,
                    "created_at": evt.created_at,
                },
            )
            return

        if path == "/v1/artifacts":
            try:
                result = engine.send_artifacts(body)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        if path == "/v1/diagnose":
            qs = parse_qs(parsed.query)
            submit_str = qs.get("submit_approval", ["true"])[0].lower()
            wait_str = qs.get("wait", ["true"])[0].lower()
            submit_approval = submit_str not in {"false", "0", "no"}
            wait = wait_str not in {"false", "0", "no"}
            try:
                result = engine.diagnose_and_request_approval(
                    body,
                    submit_approval=submit_approval,
                    wait=wait,
                )
            except DuplicateRecordError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        if path == "/v1/desktop-bridge/register":
            bridge_reg: DesktopBridgeRegistry | None = getattr(
                self.server, "desktop_bridge_registry", None
            )
            if bridge_reg is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": "desktop bridge not enabled"}
                )
                return
            try:
                summary = bridge_reg.register(body)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, summary)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})


class BaseLocalIPCServer(ABC):
    """本地 IPC 服务端传输抽象基类（TCP Loopback / Unix Domain Socket）。"""

    @property
    @abstractmethod
    def transport_kind(self) -> str:
        """返回传输类型标识。"""

    @property
    @abstractmethod
    def address_str(self) -> str:
        """返回可连接地址描述字符串。"""

    @abstractmethod
    def start_background(self) -> None:
        """在后台守护线程中启动 HTTP/JSON 服务监听。"""

    @abstractmethod
    def shutdown(self) -> None:
        """停止服务监听并释放套接字资源。"""


class _ThreadingLoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    request_queue_size = 128

    def server_bind(self) -> None:
        # Windows 必须在绑定前声明独占，禁止其他监听者复用同一端口。
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        auth_token: str,
        approval_engine: ApprovalEngine,
        storage: SQLiteStorage,
        status_provider: Callable[[], dict[str, Any]],
        desktop_bridge_registry: DesktopBridgeRegistry | None = None,
        agent_task_manager: AgentTaskManager | None = None,
    ) -> None:
        self.auth_token = auth_token
        self.approval_engine = approval_engine
        self.storage = storage
        self.status_provider = status_provider
        self.desktop_bridge_registry = desktop_bridge_registry
        self.agent_task_manager = agent_task_manager
        super().__init__(server_address, _GatewayHTTPRequestHandler)


class LoopbackHTTPIPCServer(BaseLocalIPCServer):
    """基于本地回环地址（127.0.0.1 / ::1 / localhost）的 IPC 服务端。"""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        auth_token: str,
        approval_engine: ApprovalEngine,
        storage: SQLiteStorage,
        status_provider: Callable[[], dict[str, Any]],
        desktop_bridge_registry: DesktopBridgeRegistry | None = None,
        agent_task_manager: AgentTaskManager | None = None,
    ) -> None:
        if host not in _ALLOWED_LOOPBACK_HOSTS:
            raise ValueError(f"安全铁律拒绝绑定非回环地址: {host!r}")
        self._host = host
        self._httpd = _ThreadingLoopbackHTTPServer(
            (host, port),
            auth_token=auth_token,
            approval_engine=approval_engine,
            storage=storage,
            status_provider=status_provider,
            desktop_bridge_registry=desktop_bridge_registry,
            agent_task_manager=agent_task_manager,
        )
        self._thread: threading.Thread | None = None

    @property
    def transport_kind(self) -> str:
        return "tcp_loopback"

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def address_str(self) -> str:
        return f"http://{self._host}:{self.port}"

    def start_background(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="ai-connector-ipc-http",
            daemon=True,
        )
        self._thread.start()

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


if hasattr(socket, "AF_UNIX") and hasattr(socketserver, "UnixStreamServer"):

    class _ThreadingUnixHTTPServer(
        socketserver.ThreadingMixIn, socketserver.UnixStreamServer
    ):
        daemon_threads = True

        def __init__(
            self,
            socket_path: str,
            *,
            auth_token: str,
            approval_engine: ApprovalEngine,
            storage: SQLiteStorage,
            status_provider: Callable[[], dict[str, Any]],
            desktop_bridge_registry: DesktopBridgeRegistry | None = None,
            agent_task_manager: AgentTaskManager | None = None,
        ) -> None:
            self.auth_token = auth_token
            self.approval_engine = approval_engine
            self.storage = storage
            self.status_provider = status_provider
            self.desktop_bridge_registry = desktop_bridge_registry
            self.agent_task_manager = agent_task_manager
            super().__init__(socket_path, _GatewayHTTPRequestHandler)

    class UnixSocketHTTPIPCServer(BaseLocalIPCServer):
        """POSIX 环境下的 Unix Domain Socket HTTP/JSON 服务端。"""

        def __init__(
            self,
            socket_path: Path,
            *,
            auth_token: str,
            approval_engine: ApprovalEngine,
            storage: SQLiteStorage,
            status_provider: Callable[[], dict[str, Any]],
            desktop_bridge_registry: DesktopBridgeRegistry | None = None,
            agent_task_manager: AgentTaskManager | None = None,
        ) -> None:
            self._socket_path = socket_path.expanduser()
            self._socket_path.parent.mkdir(parents=True, exist_ok=True)
            if self._socket_path.exists():
                self._socket_path.unlink()
            self._httpd = _ThreadingUnixHTTPServer(
                str(self._socket_path),
                auth_token=auth_token,
                approval_engine=approval_engine,
                storage=storage,
                status_provider=status_provider,
                desktop_bridge_registry=desktop_bridge_registry,
                agent_task_manager=agent_task_manager,
            )
            if os.name == "posix":
                try:
                    os.chmod(self._socket_path, 0o600)
                except OSError:
                    pass
            self._thread: threading.Thread | None = None

        @property
        def transport_kind(self) -> str:
            return "unix_socket"

        @property
        def address_str(self) -> str:
            return f"unix://{self._socket_path}"

        def start_background(self) -> None:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._httpd.serve_forever,
                name="ai-connector-ipc-unix",
                daemon=True,
            )
            self._thread.start()

        def shutdown(self) -> None:
            self._httpd.shutdown()
            self._httpd.server_close()
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(timeout=2.0)
            try:
                if self._socket_path.exists():
                    self._socket_path.unlink()
            except OSError:
                pass


def create_ipc_server(
    gateway_config: GatewayConfig,
    *,
    auth_token: str,
    approval_engine: ApprovalEngine,
    storage: SQLiteStorage,
    status_provider: Callable[[], dict[str, Any]],
    desktop_bridge_registry: DesktopBridgeRegistry | None = None,
    agent_task_manager: AgentTaskManager | None = None,
) -> BaseLocalIPCServer:
    """根据平台与配置选择本地回环 TCP 或 Unix Domain Socket IPC 服务端。"""
    mode = gateway_config.ipc_mode
    unix_supported = (
        os.name == "posix"
        and hasattr(socket, "AF_UNIX")
        and hasattr(socketserver, "UnixStreamServer")
    )

    if mode == "unix_socket":
        if not unix_supported:
            raise RuntimeError("当前操作系统不支持 Unix Domain Socket IPC 模式")
        return UnixSocketHTTPIPCServer(
            gateway_config.unix_socket_path,
            auth_token=auth_token,
            approval_engine=approval_engine,
            storage=storage,
            status_provider=status_provider,
            desktop_bridge_registry=desktop_bridge_registry,
            agent_task_manager=agent_task_manager,
        )

    if mode == "auto" and unix_supported:
        return UnixSocketHTTPIPCServer(
            gateway_config.unix_socket_path,
            auth_token=auth_token,
            approval_engine=approval_engine,
            storage=storage,
            status_provider=status_provider,
            desktop_bridge_registry=desktop_bridge_registry,
            agent_task_manager=agent_task_manager,
        )

    return LoopbackHTTPIPCServer(
        gateway_config.tcp_host,
        gateway_config.tcp_port,
        auth_token=auth_token,
        approval_engine=approval_engine,
        storage=storage,
        status_provider=status_provider,
        desktop_bridge_registry=desktop_bridge_registry,
        agent_task_manager=agent_task_manager,
    )
