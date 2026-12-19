#!/usr/bin/env python3
"""Claude Code 极轻确定性生命周期 Hook 转发器（零第三方依赖）。

严格遵循 AGENTS.md 第 3.2 条与第 4.2 条铁律：
1. 本文件仅使用 Python 3.11+ 标准库，严禁导入 `ai_connector.*`、`lark_oapi` 或任何第三方库，
   保证毫秒级冷启动，避免每次 Hook 调用拖慢 Claude Code；
2. 强制使用 UTF-8 字节流读写 stdin/stdout，严禁向 stdout 打印调试信息；
3. 严格对齐 Claude Code Hooks 契约（PermissionRequest / Notification / Stop）；
4. PermissionRequest 在任何超时、网关离线、401 鉴权失败、JSON 解析失败或字段缺失下，
   一律以 exit 0 输出标准 Fail-Closed `deny` 决策。
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import sys
import tomllib
import uuid
from pathlib import Path
from typing import Any, Sequence

_WHITESPACE_RE = re.compile(r"\s+")
_IDENTIFIER_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_MAX_VOICE_BRIEF_CHARS = 40
_MAX_EXTRACTED_SUMMARY_CHARS = 400
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_ALLOWED_SOURCES = ("claude_code_hook", "deepseek_harness_hook")
_SOURCE_CLIENT_NAMES = {
    "claude_code_hook": "Claude Code",
    "deepseek_harness_hook": "DeepSeek Harness",
}
_SOURCE_ID_PREFIXES = {
    "claude_code_hook": ("cch_", "ccn_", "ccs_"),
    "deepseek_harness_hook": ("dsh_", "dshn_", "dshs_"),
}

_SUMMARY_HEADER_RE = re.compile(
    r"^(?P<quote>\s*>\s*)?"
    r"(?:"
    r"(?:[📋📌📝]\s*)(?:\*\*)?(?:任务摘要|飞书摘要|完成摘要)(?:\*\*)?"
    r"|#{1,6}\s+(?:[📋📌📝]\s*)?(?:\*\*)?(?:任务摘要|飞书摘要|完成摘要)(?:\*\*)?"
    r"|\*\*(?:[📋📌📝]\s*)?(?:任务摘要|飞书摘要|完成摘要)\*\*"
    r"|(?:任务摘要|飞书摘要|完成摘要)(?=\s*[:：]?\s*$)"
    r")"
    r"\s*(?:[:：]\s*(?P<inline>.*))?$"
)
_SUMMARY_BLOCK_END_RULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_SUMMARY_BLOCK_END_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_BLOCKQUOTE_PREFIX_RE = re.compile(r"^\s*>\s?")


class _UnixHTTPConnection(http.client.HTTPConnection):
    """基于 POSIX Unix Domain Socket 的标准库 HTTPConnection。"""

    def __init__(self, socket_path: Path, timeout: float = 30.0) -> None:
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


def _clamp_brief(
    text: str,
    limit: int = _MAX_VOICE_BRIEF_CHARS,
    *,
    default_text: str = "Claude Code 状态更新。",
) -> str:
    """折叠空白并硬性截断为 <=40 字短文本摘要。"""
    max_len = max(1, min(limit, _MAX_VOICE_BRIEF_CHARS))
    cleaned = _WHITESPACE_RE.sub(" ", (text or "")).strip()
    if not cleaned:
        cleaned = default_text
    if len(cleaned) <= max_len:
        return cleaned
    if max_len == 1:
        return cleaned[:1]
    return cleaned[: max_len - 1] + "…"


def _sanitize_identifier(raw: Any, default: str = "default") -> str:
    """清洗并截断标识符，确保符合协议 `^[A-Za-z0-9._:-]+$` 且不超过 128 字符。"""
    text = str(raw).strip() if raw is not None else ""
    cleaned = _IDENTIFIER_SANITIZE_RE.sub("_", text).strip("_")
    if not cleaned:
        return default
    return cleaned[:128]


def _write_stdout_json(payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def _log_stderr(msg: str) -> None:
    try:
        sys.stderr.buffer.write((msg.rstrip() + "\n").encode("utf-8", errors="replace"))
        sys.stderr.buffer.flush()
    except OSError:
        pass


def _build_permission_allow_output() -> dict[str, Any]:
    """构造符合 Claude Code PermissionRequest 契约的放行输出。"""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {
                "behavior": "allow",
            },
        }
    }


def _build_permission_deny_output(message: str) -> dict[str, Any]:
    """构造符合 Claude Code PermissionRequest 契约的拒绝输出。"""
    clean_msg = (message or "").strip() or "AI-connector Fail-Closed: 拒绝执行此操作。"
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {
                "behavior": "deny",
                "message": clean_msg,
            },
        }
    }


def _load_ipc_target(config_path: Path | None) -> dict[str, Any]:
    """仅用标准库读取 `~/.ai-connector/config.toml` 的本地 IPC 连接参数。"""
    target = config_path
    if target is None:
        env_cfg = os.environ.get("AI_CONNECTOR_CONFIG", "").strip()
        target = (
            Path(env_cfg).expanduser()
            if env_cfg
            else (Path.home() / ".ai-connector" / "config.toml")
        )
    else:
        target = target.expanduser()

    ipc_mode = "auto"
    host = "127.0.0.1"
    port = 19780
    unix_socket = Path.home() / ".ai-connector" / "gateway.sock"
    token_path = Path.home() / ".ai-connector" / "gateway.token"
    token_env = "AI_CONNECTOR_IPC_TOKEN"
    default_timeout = 300

    if target.is_file():
        data = tomllib.loads(target.read_bytes().decode("utf-8"))
        gw = data.get("gateway") or {}
        if isinstance(gw, dict):
            ipc_mode = str(gw.get("ipc_mode", ipc_mode))
            host = str(gw.get("tcp_host", host))
            if host not in _ALLOWED_LOOPBACK_HOSTS:
                raise ValueError(f"拒绝连接非回环地址: {host!r}")
            port = int(gw.get("tcp_port", port))
            unix_socket = Path(str(gw.get("unix_socket_path", unix_socket))).expanduser()
            token_path = Path(str(gw.get("auth_token_path", token_path))).expanduser()
            token_env = str(gw.get("auth_token_env", token_env))
        ap = data.get("approval") or {}
        if isinstance(ap, dict) and isinstance(ap.get("default_timeout_seconds"), int):
            default_timeout = int(ap["default_timeout_seconds"])

    token = os.environ.get("AI_CONNECTOR_IPC_TOKEN", "").strip()
    if not token and token_env:
        token = os.environ.get(token_env, "").strip()
    if not token and token_path.is_file():
        token = token_path.read_text(encoding="utf-8").strip()

    unix_supported = os.name == "posix" and hasattr(socket, "AF_UNIX")
    use_unix = ipc_mode == "unix_socket" or (
        ipc_mode == "auto" and unix_supported and unix_socket.exists()
    )

    return {
        "host": host,
        "port": port,
        "unix_socket": unix_socket if use_unix else None,
        "token": token,
        "default_timeout": default_timeout,
    }


def _post_ipc_json(
    ipc: dict[str, Any],
    path: str,
    payload: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    """通过本地回环 HTTP 或 Unix Socket 向 Core Gateway 发送 JSON POST 请求。"""
    unix_sock: Path | None = ipc["unix_socket"]
    conn: http.client.HTTPConnection
    if unix_sock is not None:
        conn = _UnixHTTPConnection(unix_sock, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(ipc["host"], ipc["port"], timeout=timeout)

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if ipc["token"]:
        headers["Authorization"] = f"Bearer {ipc['token']}"

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        conn.request("POST", path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        resp_bytes = resp.read()
    finally:
        conn.close()

    parsed = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
    if resp.status >= 400:
        err_msg = (
            parsed.get("error", f"HTTP {resp.status}")
            if isinstance(parsed, dict)
            else resp.status
        )
        raise RuntimeError(f"网关返回错误 status={resp.status}: {err_msg}")
    if not isinstance(parsed, dict):
        raise ValueError("网关返回非 JSON 对象")
    return parsed


def _finalize_summary_lines(
    collected: list[str],
    *,
    in_quote: bool,
) -> str:
    """清洗并合并提取出的摘要行，剥离引用前缀并防止三反引号破坏卡片格式。"""
    normalized_lines: list[str] = []
    for item in collected:
        line = item
        if in_quote or line.lstrip().startswith(">"):
            line = _BLOCKQUOTE_PREFIX_RE.sub("", line, count=1)
        line = line.replace("```", "'''").rstrip()
        normalized_lines.append(line)

    while normalized_lines and not normalized_lines[0].strip():
        normalized_lines.pop(0)
    while normalized_lines and not normalized_lines[-1].strip():
        normalized_lines.pop()

    if not normalized_lines:
        return ""
    joined = "\n".join(normalized_lines).strip()
    return re.sub(r"\n{3,}", "\n\n", joined)


def _extract_task_summary(
    reply_text: str,
    *,
    max_chars: int = _MAX_EXTRACTED_SUMMARY_CHARS,
) -> str | None:
    """从回复正文中提取专用任务摘要块，忽略围栏代码块内的模板示例。"""
    if not isinstance(reply_text, str) or not reply_text.strip():
        return None

    lines = reply_text.splitlines()
    candidates: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        fence_match = _FENCE_LINE_RE.match(line)
        if in_fence:
            if fence_match:
                marker = fence_match.group(1)
                if (
                    marker[0] == fence_char
                    and len(marker) >= fence_len
                    and line.strip() == marker
                ):
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
            idx += 1
            continue

        if fence_match:
            marker = fence_match.group(1)
            in_fence = True
            fence_char = marker[0]
            fence_len = len(marker)
            idx += 1
            continue

        header_match = _SUMMARY_HEADER_RE.match(line)
        if not header_match:
            idx += 1
            continue

        in_quote = bool(header_match.group("quote"))
        collected: list[str] = []
        inline_text = (header_match.group("inline") or "").strip()
        if inline_text:
            collected.append(inline_text)

        idx += 1
        while idx < total:
            body_line = lines[idx]
            body_fence = _FENCE_LINE_RE.match(body_line)
            if body_fence:
                marker = body_fence.group(1)
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                idx += 1
                break
            if _SUMMARY_BLOCK_END_RULE_RE.match(body_line):
                idx += 1
                break
            if _SUMMARY_BLOCK_END_HEADING_RE.match(body_line):
                break
            if in_quote and body_line.strip() and not body_line.lstrip().startswith(">"):
                break
            collected.append(body_line)
            idx += 1

        cleaned = _finalize_summary_lines(collected, in_quote=in_quote)
        if cleaned:
            candidates.append(cleaned)

    if not candidates:
        return None

    selected = candidates[-1]
    if len(selected) > max_chars:
        if max_chars <= 12:
            return selected[:max_chars]
        return selected[: max_chars - 10] + "\n...（已截断）"
    return selected


def _extract_claude_transcript_reply(
    transcript_path: str | None,
    *,
    max_read_bytes: int = 262144,
) -> str:
    """从 Claude Code transcript JSONL 末尾读取最近一条 assistant 回复文本。"""
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return ""
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return ""
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fp:
            if file_size > max_read_bytes:
                fp.seek(-max_read_bytes, os.SEEK_END)
                raw_text = fp.read().decode("utf-8", errors="replace")
                lines = raw_text.splitlines()[1:]
            else:
                raw_text = fp.read().decode("utf-8", errors="replace")
                lines = raw_text.splitlines()
    except OSError:
        return ""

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

        entry_type = str(entry.get("type") or entry.get("role") or "").strip().lower()
        if entry_type != "assistant":
            continue

        content: Any = entry.get("content")
        if content is None and isinstance(entry.get("message"), dict):
            content = entry["message"].get("content")

        if isinstance(content, str) and content.strip():
            return re.sub(r"\n{3,}", "\n\n", content.strip())
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = block.get("text")
                    if isinstance(txt, str) and txt.strip():
                        parts.append(txt.strip())
            if parts:
                return re.sub(r"\n{3,}", "\n\n", "\n".join(parts))
    return ""


def _handle_permission_request(
    stdin_data: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_override: float | None,
    source: str = "claude_code_hook",
) -> dict[str, Any]:
    """处理 PermissionRequest：转发网关审批并严守 Fail-Closed。"""
    tool_name = stdin_data.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name.strip():
        return _build_permission_deny_output(
            "AI-connector Fail-Closed: PermissionRequest 缺少有效的 tool_name 字段。"
        )

    raw_input = stdin_data.get("tool_input")
    if raw_input is None:
        tool_input: dict[str, Any] = {}
    elif isinstance(raw_input, dict):
        tool_input = raw_input
    else:
        return _build_permission_deny_output(
            "AI-connector Fail-Closed: tool_input 必须为 JSON 对象。"
        )

    ipc = _load_ipc_target(config_path)
    timeout_sec = (
        max(1, int(timeout_override))
        if timeout_override is not None
        else max(1, int(ipc["default_timeout"]))
    )

    req_prefix = _SOURCE_ID_PREFIXES.get(source, ("cch_", "ccn_", "ccs_"))[0]
    session_id = _sanitize_identifier(stdin_data.get("session_id"), default="default")
    request_id = f"{req_prefix}{uuid.uuid4().hex[:16]}"
    context: dict[str, Any] = {}

    cwd = stdin_data.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        context["cwd"] = cwd.strip()[:1024]
    perm_mode = stdin_data.get("permission_mode")
    if isinstance(perm_mode, str) and perm_mode.strip():
        context["permission_mode"] = perm_mode.strip()[:64]
    tool_use_id = stdin_data.get("tool_use_id")
    if isinstance(tool_use_id, str) and tool_use_id.strip():
        context["tool_use_id"] = tool_use_id.strip()[:128]

    req_body: dict[str, Any] = {
        "request_id": request_id,
        "session_id": session_id,
        "source": source,
        "tool_name": tool_name.strip()[:128],
        "tool_input": tool_input,
        "timeout_seconds": timeout_sec,
        "fail_closed": True,
        "context": context,
    }

    # socket 等待超时略高于网关内部审批超时，确保外部超时前能拿到确定性 Fail-Closed 决策
    decision = _post_ipc_json(
        ipc,
        "/v1/approvals?wait=true",
        req_body,
        timeout=float(timeout_sec) + 2.0,
    )

    if decision.get("behavior") == "allow" and not decision.get("fail_closed_triggered"):
        return _build_permission_allow_output()

    reason_code = str(decision.get("reason_code") or "fail_closed")
    reason_parts = [f"AI-connector 拒绝执行 ({reason_code})"]
    instruction = decision.get("instruction")
    if isinstance(instruction, str) and instruction.strip():
        reason_parts.append(f"用户指令：{instruction.strip()}")
    return _build_permission_deny_output("；".join(reason_parts))


def _handle_notification(
    stdin_data: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_override: float | None,
    source: str = "claude_code_hook",
) -> dict[str, Any]:
    """处理 Notification Hook：非阻塞上报事件，失败仅记 stderr 降级。"""
    client_name = _SOURCE_CLIENT_NAMES.get(source, "Claude Code")
    notif_prefix = _SOURCE_ID_PREFIXES.get(source, ("cch_", "ccn_", "ccs_"))[1]
    notif_type = str(stdin_data.get("notification_type") or "").strip().lower()
    title = str(stdin_data.get("title") or "").strip()
    message = str(stdin_data.get("message") or "").strip()
    detail_text = "：".join(part for part in (title, message) if part)

    if notif_type == "permission_prompt":
        event_type = "permission_prompt"
        state = "NeedApproval"
        severity = "warning"
        brief = _clamp_brief(
            f"{client_name} 等待授权：{title or message}"
            if (title or message)
            else f"{client_name} 等待权限确认。",
            default_text=f"{client_name} 状态更新。",
        )
    elif notif_type == "idle_prompt":
        event_type = "idle_prompt"
        state = "Done"
        severity = "info"
        brief = _clamp_brief(
            f"{client_name} 空闲等待：{message or title}"
            if (message or title)
            else f"{client_name} 空闲，等待你的指令。",
            default_text=f"{client_name} 状态更新。",
        )
    else:
        event_type = "progress_update"
        state = "Running"
        severity = "info"
        brief = _clamp_brief(
            title or message or f"{client_name} 状态通知。",
            default_text=f"{client_name} 状态更新。",
        )

    session_id = _sanitize_identifier(stdin_data.get("session_id"), default="default")
    metadata: dict[str, Any] = {}
    if notif_type:
        metadata["notification_type"] = notif_type
    if title:
        metadata["title"] = title[:200]
    cwd = stdin_data.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        metadata["cwd"] = cwd.strip()[:1024]

    event_body: dict[str, Any] = {
        "event_id": f"{notif_prefix}{uuid.uuid4().hex[:16]}",
        "session_id": session_id,
        "source": source,
        "event_type": event_type,
        "state": state,
        "severity": severity,
        "voice_brief": brief,
        "summary": (detail_text or brief)[:500],
        "metadata": metadata,
    }

    push_timeout = min(float(timeout_override), 2.0) if timeout_override else 1.5
    try:
        ipc = _load_ipc_target(config_path)
        _post_ipc_json(ipc, "/v1/events", event_body, timeout=push_timeout)
    except Exception as exc:
        _log_stderr(f"[ai-conn-claude-hook] Notification 上报网关失败（已降级忽略）: {exc}")

    return {}


def _handle_stop(
    stdin_data: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_override: float | None,
    source: str = "claude_code_hook",
) -> dict[str, Any]:
    """处理 Stop Hook：提取任务摘要非阻塞上报 /v1/events，绝不阻塞退出。"""
    client_name = _SOURCE_CLIENT_NAMES.get(source, "Claude Code")
    stop_prefix = _SOURCE_ID_PREFIXES.get(source, ("cch_", "ccn_", "ccs_"))[2]
    err = stdin_data.get("error")
    err_text = err.strip() if isinstance(err, str) else ""
    stop_reason = str(
        stdin_data.get("stop_reason") or stdin_data.get("reason") or ""
    ).strip()

    raw_reply = stdin_data.get("last_assistant_message")
    reply_text = raw_reply.strip() if isinstance(raw_reply, str) else ""
    if not reply_text:
        reply_text = _extract_claude_transcript_reply(stdin_data.get("transcript_path"))

    extracted_summary = _extract_task_summary(reply_text)
    is_error = bool(err_text) or stop_reason.upper() == "ERROR"

    if is_error:
        state = "Error"
        event_type = "agent_error"
        severity = "error"
        brief = _clamp_brief(
            f"{client_name} 异常终止：{err_text or stop_reason}",
            default_text=f"{client_name} 状态更新。",
        )
        summary_text = (err_text or extracted_summary or reply_text or brief)[:500]
    else:
        state = "Done"
        event_type = "task_completed"
        severity = "info"
        if extracted_summary:
            if extracted_summary.startswith(("任务已完成", "已完成", "本轮已完成")):
                brief = _clamp_brief(extracted_summary, default_text=f"{client_name} 任务已完成。")
            else:
                brief = _clamp_brief(f"任务已完成：{extracted_summary}", default_text=f"{client_name} 任务已完成。")
            summary_text = extracted_summary[:500]
        elif reply_text:
            brief = _clamp_brief(f"任务已完成：{reply_text}", default_text=f"{client_name} 任务已完成。")
            summary_text = reply_text[:500]
        else:
            brief = _clamp_brief(f"{client_name} 本轮任务已完成。", default_text=f"{client_name} 任务已完成。")
            summary_text = (
                f"stop_reason={stop_reason}" if stop_reason else f"{client_name} 回合结束。"
            )[:500]

    session_id = _sanitize_identifier(stdin_data.get("session_id"), default="default")
    metadata: dict[str, Any] = {}
    if stop_reason:
        metadata["stop_reason"] = stop_reason
    if stdin_data.get("stop_hook_active") is not None:
        metadata["stop_hook_active"] = bool(stdin_data.get("stop_hook_active"))
    cwd = stdin_data.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        metadata["cwd"] = cwd.strip()[:1024]

    event_body: dict[str, Any] = {
        "event_id": f"{stop_prefix}{uuid.uuid4().hex[:16]}",
        "session_id": session_id,
        "source": source,
        "event_type": event_type,
        "state": state,
        "severity": severity,
        "voice_brief": brief,
        "summary": summary_text,
        "metadata": metadata,
    }

    push_timeout = min(float(timeout_override), 2.0) if timeout_override else 1.5
    try:
        ipc = _load_ipc_target(config_path)
        _post_ipc_json(ipc, "/v1/events", event_body, timeout=push_timeout)
    except Exception as exc:
        _log_stderr(f"[ai-conn-claude-hook] Stop 上报网关失败（已降级忽略）: {exc}")

    return {}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-conn-claude-hook",
        description="Claude Code / DeepSeek Harness 极轻确定性生命周期 Hook 转发器（纯标准库，PermissionRequest Fail-Closed）",
    )
    parser.add_argument(
        "--event",
        choices=["PermissionRequest", "Notification", "Stop"],
        default=None,
        help="显式指定 Hook 事件类型（默认从 stdin JSON 的 hook_event_name 读取）",
    )
    parser.add_argument(
        "--source",
        choices=list(_ALLOWED_SOURCES),
        default="claude_code_hook",
        help="上报给 Core Gateway 的来源标识（默认 claude_code_hook，DeepSeek Harness 使用 deepseek_harness_hook）",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定 ~/.ai-connector/config.toml 路径",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="PermissionRequest 等待超时或事件上报超时秒数",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Claude Code Hook 主入口：严守 UTF-8 与 PermissionRequest Fail-Closed（exit 0 + deny）。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    event_hint = args.event

    try:
        raw_text = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
        stdin_data = json.loads(raw_text) if raw_text else {}
        if not isinstance(stdin_data, dict):
            raise ValueError("stdin 载荷必须为 JSON 对象")
    except Exception as exc:
        _log_stderr(f"[ai-conn-claude-hook] 解析 stdin JSON 失败: {exc}")
        if event_hint in {"Notification", "Stop"}:
            _write_stdout_json({})
        else:
            # 未知事件或 PermissionRequest 一律 Fail-Closed 拒绝
            _write_stdout_json(
                _build_permission_deny_output(
                    f"AI-connector Fail-Closed: Hook 输入解析失败 ({exc})"
                )
            )
        return 0

    event_name = event_hint or str(
        stdin_data.get("hook_event_name") or stdin_data.get("hookEventName") or ""
    ).strip()

    if event_name == "PermissionRequest":
        try:
            out = _handle_permission_request(
                stdin_data,
                config_path=args.config,
                timeout_override=args.timeout,
                source=args.source,
            )
        except Exception as exc:
            _log_stderr(f"[ai-conn-claude-hook] PermissionRequest 触发 Fail-Closed: {exc}")
            out = _build_permission_deny_output(
                f"AI-connector Fail-Closed: 网关不可达或校验失败 ({exc})"
            )
        _write_stdout_json(out)
        return 0

    if event_name == "Notification":
        _write_stdout_json(
            _handle_notification(
                stdin_data,
                config_path=args.config,
                timeout_override=args.timeout,
                source=args.source,
            )
        )
        return 0

    if event_name == "Stop":
        _write_stdout_json(
            _handle_stop(
                stdin_data,
                config_path=args.config,
                timeout_override=args.timeout,
                source=args.source,
            )
        )
        return 0

    _log_stderr(f"[ai-conn-claude-hook] 未识别的 Hook 事件: {event_name!r}")
    _write_stdout_json({})
    return 0


def main_dsh(argv: Sequence[str] | None = None) -> int:
    """DeepSeek Harness 专用 Hook 快捷入口（默认注入 `--source deepseek_harness_hook`）。"""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    has_source_flag = any(
        tok == "--source" or tok.startswith("--source=") for tok in raw_args
    )
    effective_args = (
        raw_args
        if has_source_flag
        else ["--source", "deepseek_harness_hook", *raw_args]
    )
    return main(effective_args)


if __name__ == "__main__":
    raise SystemExit(main())
