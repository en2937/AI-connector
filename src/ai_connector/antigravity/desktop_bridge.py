"""桌面端 Google Antigravity 2.0 本地桥接注册表与官方 ConversationService 客户端。

严格遵循项目安全与进程边界规范：
1. 仅使用 Python 标准库实现，不引入任何第三方包；
2. 仅允许连接本地回环地址（127.0.0.1 / localhost / ::1），严禁将内部凭据外传；
3. `csrf_token` 与 `bridge_token` 仅保留在网关进程内存中，永不落盘 SQLite 或暴露给状态接口；
4. 所有桌面端交互严格基于官方 `ConversationService` Connect HTTP+JSON 契约与 Sidecar `agentapi`。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SIDECAR_KEEPALIVE_GRACE_SECONDS = 45.0


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_loopback_address(addr: str) -> str:
    """校验 `host:port` 格式并强制限定为本地回环地址与合法端口。"""
    if not isinstance(addr, str) or not addr.strip():
        raise ValueError("ls_address 不能为空")
    raw = addr.strip()
    if "://" in raw:
        raise ValueError("ls_address 必须为 host:port 格式（不可包含协议头）")
    parsed = urlparse(f"http://{raw}")
    host = (parsed.hostname or "").strip().lower()
    if host not in _ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"安全铁律拒绝非回环 ls_address: {raw!r}")
    port = parsed.port
    if port is None or not (1 <= port <= 65535):
        raise ValueError(f"ls_address 端口非法: {raw!r}")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"ls_address 包含非法路径或参数: {raw!r}")
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def validate_loopback_url(url: str) -> str:
    """校验 HTTP 回环 URL 并强制限定为本地回环地址。"""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("bridge_url 不能为空")
    raw = url.strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme != "http":
        raise ValueError(f"bridge_url 仅允许本地 http 回环协议: {raw!r}")
    host = (parsed.hostname or "").strip().lower()
    if host not in _ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"安全铁律拒绝非回环 bridge_url: {raw!r}")
    port = parsed.port
    if port is None or not (1 <= port <= 65535):
        raise ValueError(f"bridge_url 端口非法: {raw!r}")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"bridge_url 不允许携带路径或查询串: {raw!r}")
    host_str = f"[{host}]" if ":" in host else host
    return f"http://{host_str}:{port}"


@dataclass(frozen=True)
class DesktopEndpoint:
    """当前在线的桌面端连接端点（仅常驻内存，默认指向 Antigravity）。"""

    ls_address: str
    csrf_token: str
    app_data_dir: Path
    agentapi_exe: str | None
    bridge_url: str | None
    bridge_token: str | None
    supports_send_as_user: bool
    source: str
    pid: int | None
    registered_at: str
    last_seen_monotonic: float
    harness: str = "antigravity"


class DesktopBridgeRegistry:
    """线程安全的桌面端桥接注册表，优先保留完整 Sidecar 续聊能力。"""

    def __init__(self, *, default_app_data_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._endpoint: DesktopEndpoint | None = None
        self._default_app_data_dir = (
            default_app_data_dir.expanduser()
            if default_app_data_dir is not None
            else Path("~/.gemini/antigravity").expanduser()
        )

    def register(self, payload: dict[str, Any]) -> dict[str, Any]:
        """校验并注册桌面端连接信息；同一 `ls_address` 上不降级已在线 Sidecar。"""
        if not isinstance(payload, dict):
            raise ValueError("注册载荷必须为 JSON 对象")

        ls_address = validate_loopback_address(str(payload.get("ls_address") or ""))
        csrf_token = str(payload.get("csrf_token") or "").strip()
        if not csrf_token:
            raise ValueError("csrf_token 不能为空")

        raw_source = str(payload.get("source") or "unknown").strip().lower() or "unknown"
        raw_harness = str(payload.get("harness") or "antigravity").strip().lower() or "antigravity"
        raw_app_dir = str(payload.get("app_data_dir") or "").strip()
        app_data_dir = (
            Path(raw_app_dir).expanduser() if raw_app_dir else self._default_app_data_dir
        )

        raw_agentapi = payload.get("agentapi_exe")
        agentapi_exe = (
            str(raw_agentapi).strip()
            if isinstance(raw_agentapi, str) and raw_agentapi.strip()
            else None
        )

        raw_bridge_url = payload.get("bridge_url")
        raw_bridge_token = payload.get("bridge_token")
        bridge_url = (
            validate_loopback_url(raw_bridge_url)
            if isinstance(raw_bridge_url, str) and raw_bridge_url.strip()
            else None
        )
        bridge_token = (
            str(raw_bridge_token).strip()
            if isinstance(raw_bridge_token, str) and raw_bridge_token.strip()
            else None
        )
        supports_send_as_user = bool(
            payload.get("supports_send_as_user") and bridge_url and bridge_token
        )

        raw_pid = payload.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None

        now_mono = time.monotonic()
        now_iso = _utc_iso()

        with self._lock:
            cur = self._endpoint
            # 若当前已有同一 LS 地址的在线 Sidecar 续聊通道且未过期，hook/mcp 顺手注册绝不降级它
            if (
                cur is not None
                and cur.source == "sidecar"
                and cur.supports_send_as_user
                and cur.ls_address == ls_address
                and raw_source != "sidecar"
                and (now_mono - cur.last_seen_monotonic) <= _SIDECAR_KEEPALIVE_GRACE_SECONDS
            ):
                self._endpoint = DesktopEndpoint(
                    ls_address=ls_address,
                    csrf_token=csrf_token,
                    app_data_dir=app_data_dir,
                    agentapi_exe=agentapi_exe or cur.agentapi_exe,
                    bridge_url=cur.bridge_url,
                    bridge_token=cur.bridge_token,
                    supports_send_as_user=True,
                    source=cur.source,
                    pid=cur.pid,
                    registered_at=cur.registered_at,
                    last_seen_monotonic=cur.last_seen_monotonic,
                    harness=cur.harness,
                )
            else:
                self._endpoint = DesktopEndpoint(
                    ls_address=ls_address,
                    csrf_token=csrf_token,
                    app_data_dir=app_data_dir,
                    agentapi_exe=agentapi_exe,
                    bridge_url=bridge_url if supports_send_as_user else None,
                    bridge_token=bridge_token if supports_send_as_user else None,
                    supports_send_as_user=supports_send_as_user,
                    source=raw_source,
                    pid=pid,
                    registered_at=now_iso,
                    last_seen_monotonic=now_mono,
                    harness=raw_harness,
                )
            return self.get_status_summary()

    def get_active_endpoint(self) -> DesktopEndpoint | None:
        """返回当前已注册的桌面端连接端点（副本）。"""
        with self._lock:
            return self._endpoint

    def clear(self) -> None:
        """清空当前已注册的桌面端连接端点（用于测试或连接失效重置）。"""
        with self._lock:
            self._endpoint = None

    def get_status_summary(self) -> dict[str, Any]:
        """返回不含任何敏感 Token 的脱敏状态摘要。"""
        with self._lock:
            ep = self._endpoint
            if ep is None:
                return {
                    "connected": False,
                    "source": None,
                    "harness": None,
                    "ls_address": None,
                    "supports_send_as_user": False,
                    "registered_at": None,
                }
            return {
                "connected": True,
                "source": ep.source,
                "harness": ep.harness,
                "ls_address": ep.ls_address,
                "supports_send_as_user": ep.supports_send_as_user,
                "registered_at": ep.registered_at,
            }


def _split_host_port(addr: str) -> tuple[str, int]:
    parsed = urlparse(f"http://{addr}")
    if not parsed.hostname or parsed.port is None:
        raise ValueError(f"非法地址: {addr!r}")
    return parsed.hostname, int(parsed.port)


class AntigravityDesktopClient:
    """基于 Antigravity ConversationService 与 Sidecar 的桌面端对话客户端。"""

    def _post_connect_json(
        self,
        endpoint: DesktopEndpoint,
        method: str,
        body: dict[str, Any],
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        host, port = _split_host_port(endpoint.ls_address)
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": endpoint.csrf_token,
        }
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            conn.request(
                "POST",
                f"/product.v1.ConversationService/{method}",
                body=raw_body,
                headers=headers,
            )
            resp = conn.getresponse()
            resp_bytes = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise ConnectionError(f"连接桌面端 ConversationService 失败 ({method}): {exc}") from exc
        finally:
            conn.close()

        text = resp_bytes.decode("utf-8", errors="replace") if resp_bytes else "{}"
        try:
            parsed = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"桌面端 ConversationService 返回非法 JSON: {exc}") from exc

        if resp.status >= 400:
            err_msg = (
                parsed.get("message") or parsed.get("error") or text[:200]
                if isinstance(parsed, dict)
                else text[:200]
            )
            raise RuntimeError(
                f"桌面端 ConversationService.{method} 失败 (HTTP {resp.status}): {err_msg}"
            )
        if not isinstance(parsed, dict):
            raise RuntimeError("桌面端 ConversationService 返回结构非 JSON 对象")
        return parsed

    def create_conversation(
        self,
        endpoint: DesktopEndpoint,
        *,
        project_id: str | None,
        prompt: str,
        title: str | None = None,
        model: str | None = None,
        tags: tuple[str, ...] = ("ai-connector-remote",),
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """在桌面端 Antigravity 中创建原生新对话并立即提交首条用户指令。"""
        body: dict[str, Any] = {
            "prompt": [{"text": prompt}],
        }
        if isinstance(project_id, str) and project_id.strip():
            body["projectId"] = project_id.strip()
        if isinstance(title, str) and title.strip():
            body["title"] = title.strip()
        if isinstance(model, str) and model.strip():
            body["model"] = model.strip()
        if tags:
            body["tags"] = [t for t in tags if t]
        return self._post_connect_json(endpoint, "CreateConversation", body, timeout=timeout)

    def get_conversation(
        self,
        endpoint: DesktopEndpoint,
        conversation_id: str,
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """查询桌面端原生对话元数据与运行状态（runState / updateTime / summary）。"""
        return self._post_connect_json(
            endpoint,
            "GetConversation",
            {"conversationId": conversation_id},
            timeout=timeout,
        )

    def list_conversations(
        self,
        endpoint: DesktopEndpoint,
        *,
        project_id: str | None = None,
        parent_conversation_id: str | None = None,
        page_size: int = 5,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """列举桌面端交互对话列表。"""
        body: dict[str, Any] = {
            "pageSize": max(1, min(100, int(page_size))),
            "includeArchived": False,
        }
        if isinstance(project_id, str) and project_id.strip():
            body["projectId"] = project_id.strip()
        if isinstance(parent_conversation_id, str) and parent_conversation_id.strip():
            body["parentConversationId"] = parent_conversation_id.strip()
        return self._post_connect_json(endpoint, "ListConversations", body, timeout=timeout)

    def send_message_as_user(
        self,
        endpoint: DesktopEndpoint,
        *,
        conversation_id: str,
        prompt: str,
        model: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """通过 Sidecar 本地桥接调用 `agentapi send-message --as-user` 在已有桌面端对话续聊。"""
        if not (endpoint.supports_send_as_user and endpoint.bridge_url and endpoint.bridge_token):
            raise RuntimeError(
                "当前仅支持在桌面端新建对话；如需在已有桌面端对话中远程续聊，"
                "请在 Antigravity 的 Automations 面板中启用 AI-connector Desktop Bridge"
            )

        parsed = urlparse(endpoint.bridge_url)
        if not parsed.hostname or parsed.port is None:
            raise RuntimeError(f"非法 bridge_url: {endpoint.bridge_url!r}")

        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "Authorization": f"Bearer {endpoint.bridge_token}",
        }
        payload: dict[str, Any] = {
            "conversation_id": conversation_id,
            "prompt": prompt,
        }
        if isinstance(model, str) and model.strip():
            payload["model"] = model.strip()
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        try:
            conn.request("POST", "/v1/conversations/send", body=raw_body, headers=headers)
            resp = conn.getresponse()
            resp_bytes = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise ConnectionError(f"调用 Sidecar 桌面续聊桥接失败: {exc}") from exc
        finally:
            conn.close()

        text = resp_bytes.decode("utf-8", errors="replace") if resp_bytes else "{}"
        try:
            data = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Sidecar 桥接返回非法 JSON: {exc}") from exc

        if resp.status >= 400 or (isinstance(data, dict) and data.get("ok") is False):
            err_msg = (
                data.get("error") or text[:200]
                if isinstance(data, dict)
                else text[:200]
            )
            raise RuntimeError(f"桌面端续聊投递失败 (HTTP {resp.status}): {err_msg}")
        if not isinstance(data, dict):
            return {"ok": True}
        return data


def inspect_desktop_transcript_state(
    app_data_dir: Path,
    conversation_id: str,
    *,
    max_read_bytes: int = 262144,
) -> dict[str, Any]:
    """读取桌面端对话最新回复、文件大小、末条记录类型及是否存在未完结 tool_calls。"""
    result: dict[str, Any] = {
        "latest_reply": "",
        "file_size": 0,
        "has_pending_tool_call": False,
        "last_entry_type": "",
    }
    cid = (conversation_id or "").strip()
    if not cid:
        return result
    transcript_path = (
        app_data_dir.expanduser()
        / "brain"
        / cid
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    if not transcript_path.is_file():
        return result

    try:
        file_size = transcript_path.stat().st_size
        with transcript_path.open("rb") as fp:
            if file_size > max_read_bytes:
                fp.seek(-max_read_bytes, os.SEEK_END)
                raw_text = fp.read().decode("utf-8", errors="replace")
                lines = raw_text.splitlines()[1:]
            else:
                raw_text = fp.read().decode("utf-8", errors="replace")
                lines = raw_text.splitlines()
    except OSError:
        return result

    result["file_size"] = file_size
    saw_last_entry = False
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        entry_type = str(entry.get("type") or "").strip()
        if not saw_last_entry:
            saw_last_entry = True
            result["last_entry_type"] = entry_type
            if entry_type == "PLANNER_RESPONSE":
                tcalls = entry.get("tool_calls")
                result["has_pending_tool_call"] = (
                    isinstance(tcalls, list) and len(tcalls) > 0
                )
        if entry_type == "PLANNER_RESPONSE" and not result["latest_reply"]:
            content = entry.get("content")
            if isinstance(content, str) and content.strip():
                result["latest_reply"] = re.sub(r"\n{3,}", "\n\n", content.strip())
        if saw_last_entry and result["latest_reply"]:
            break
    return result


def read_desktop_latest_reply(
    app_data_dir: Path,
    conversation_id: str,
    *,
    max_read_bytes: int = 262144,
) -> tuple[str, int]:
    """从桌面端对话 `transcript.jsonl` 末尾读取最新一条 `PLANNER_RESPONSE` 回复及文件大小。"""
    state = inspect_desktop_transcript_state(
        app_data_dir,
        conversation_id,
        max_read_bytes=max_read_bytes,
    )
    return str(state["latest_reply"]), int(state["file_size"])
