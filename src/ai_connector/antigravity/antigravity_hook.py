#!/usr/bin/env python3
"""Google Antigravity 极轻生命周期 Hook 转发器（零第三方依赖）。

严格遵循 AGENTS.md 第 3.2 条与第 4.2 条铁律：
1. 本文件仅使用 Python 3.11+ 标准库，严禁导入任何第三方库或 `ai_connector.*` 模块，
   保证既可作为入口点执行，也可单文件被系统 Python 毫秒级冷启动；
2. 强制使用 UTF-8 字节流读写 stdin/stdout，严禁向 stdout 打印调试信息；
3. 严格遵循 Google Antigravity protojson camelCase 契约；
4. PreToolUse 在任何网络异常、网关未启动、401 鉴权失败、非法 JSON 或超时下，
   一律以 exit 0 显式输出 `{"decision": "deny", "reason": "..."}` 守住 Fail-Closed。
"""

from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import os
import re
import socket
import sys
import tomllib
import uuid
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import unquote, urlparse

_WHITESPACE_RE = re.compile(r"\s+")
_MAX_VOICE_BRIEF_CHARS = 40
_MAX_EXTRACTED_SUMMARY_CHARS = 350
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_AUTO_ATTACH_IMAGE_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
)
_AUTO_ATTACH_DOC_EXTS = frozenset(
    {
        ".pdf",
        ".txt",
        ".md",
        ".csv",
        ".tsv",
        ".xlsx",
        ".xls",
        ".docx",
        ".doc",
        ".pptx",
        ".ppt",
        ".html",
        ".svg",
        ".zip",
    }
)
_AUTO_ATTACH_IGNORED_NAMES = frozenset(
    {"agents.md", "readme.md", "skill.md", "gemini.md", "claude.md"}
)
_MAX_AUTO_ATTACHMENTS = 3
_MARKDOWN_REF_RE = re.compile(
    r"(!?)\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)"
)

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


def _clamp_brief(text: str, limit: int = _MAX_VOICE_BRIEF_CHARS) -> str:
    cleaned = _WHITESPACE_RE.sub(" ", text).strip()
    if not cleaned:
        return "任务状态更新。"
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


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


def _load_ipc_target(config_path: Path | None) -> dict[str, Any]:
    """仅用标准库读取 `~/.ai-connector/config.toml` 的本地 IPC 连接参数。"""
    target = config_path
    if target is None:
        env_cfg = os.environ.get("AI_CONNECTOR_CONFIG", "").strip()
        target = Path(env_cfg).expanduser() if env_cfg else (Path.home() / ".ai-connector" / "config.toml")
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
        "l3_bash_patterns": list((data.get("approval") or {}).get("l3_bash_patterns") or [])
        if target.is_file() and isinstance(data.get("approval"), dict)
        else [],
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
        err_msg = parsed.get("error", f"HTTP {resp.status}") if isinstance(parsed, dict) else resp.status
        raise RuntimeError(f"网关返回错误 status={resp.status}: {err_msg}")
    if not isinstance(parsed, dict):
        raise ValueError("网关返回非 JSON 对象")
    return parsed


def _maybe_sync_desktop_endpoint(ipc: dict[str, Any]) -> None:
    """若当前进程继承了桌面端 Antigravity 环境变量，顺手静默上报给网关（失败忽略）。"""
    ls_address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_address or not csrf_token:
        return
    app_data_dir = (
        os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
        or str((Path.home() / ".gemini" / "antigravity").expanduser())
    )
    payload: dict[str, Any] = {
        "ls_address": ls_address,
        "csrf_token": csrf_token,
        "app_data_dir": app_data_dir,
        "supports_send_as_user": False,
        "source": "hook",
        "pid": os.getpid(),
    }
    agentapi_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if agentapi_exe:
        payload["agentapi_exe"] = agentapi_exe
    try:
        _post_ipc_json(ipc, "/v1/desktop-bridge/register", payload, timeout=0.5)
    except Exception:
        pass


def _read_stop_transcript(
    transcript_path: str | None,
    *,
    max_read_bytes: int = 262144,
) -> tuple[bool, str]:
    """从同一段对话记录判断末条工具调用状态，并取最近的非空回复。"""
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return False, ""
    path = Path(transcript_path).expanduser()
    try:
        if not path.is_file():
            return False, ""
        with path.open("rb") as fp:
            size = fp.seek(0, os.SEEK_END)
            # 多读一个字节判断边界，避免丢掉恰好从行首开始的完整记录。
            start = max(0, size - max_read_bytes)
            fp.seek(max(0, start - 1))
            data = fp.read(max_read_bytes + 1)
            if start:
                data = data.partition(b"\n")[2]
    except OSError:
        return False, ""

    pending: bool | None = None
    for line in reversed(data.decode("utf-8", errors="replace").splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if pending is None:
            calls = entry.get("tool_calls")
            pending = (
                entry.get("type") == "PLANNER_RESPONSE" and isinstance(calls, list) and bool(calls)
            )
        if entry.get("type") != "PLANNER_RESPONSE":
            continue
        content = entry.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        return pending, re.sub(r"\n{3,}", "\n\n", content.strip())
    return bool(pending), ""


def _finalize_summary_lines(
    collected: list[str],
    *,
    in_quote: bool,
) -> str:
    """清洗并合并提取出的摘要行，剥离引用前缀并防止三反引号撑破飞书代码块。"""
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
    """从 Agent 回复正文中提取专用任务摘要块，忽略围栏代码块内的模板示例。"""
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
                if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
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
                # 交由外层循环继续检查，防止新标题本身是另一个摘要块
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


def _collect_allowed_roots(stdin_data: dict[str, Any]) -> list[Path]:
    """从 Antigravity stdin 载荷提取合法工作区与产物根目录列表。"""
    candidates: list[str] = []
    ws_paths = stdin_data.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    for key in ("cwd", "artifactDirectoryPath"):
        val = stdin_data.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())

    roots: list[Path] = []
    for raw in candidates:
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _resolve_markdown_target_path(
    raw_target: str, *, allowed_roots: Sequence[Path]
) -> Path | None:
    """将 Markdown 图片/链接目标转为本地 Path（跳过网络 URL 与代码行号锚点）。"""
    cleaned = raw_target.strip().strip("<>")
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower.startswith(("http://", "https://", "mailto:", "conversation://")):
        return None
    if "#" in cleaned:
        return None

    if lower.startswith("file://"):
        parsed = urlparse(cleaned)
        url_path = unquote(parsed.path or "")
        if not url_path:
            return None
        if os.name == "nt" and len(url_path) >= 3 and url_path[0] == "/" and url_path[2] == ":":
            url_path = url_path[1:]
        candidate = Path(url_path)
    else:
        candidate = Path(cleaned).expanduser()

    if candidate.is_absolute():
        try:
            return candidate.resolve(strict=True)
        except OSError:
            return None

    for root in allowed_roots:
        try:
            resolved = (root / candidate).resolve(strict=True)
            if resolved.is_file():
                return resolved
        except OSError:
            continue
    return None


def _is_ignored_reference_doc(resolved: Path) -> bool:
    """过滤项目规范/文档及技能目录文件，避免把参考文档误作为任务产物发出。"""
    if resolved.name.lower() in _AUTO_ATTACH_IGNORED_NAMES:
        return True
    parts_lower = [part.lower() for part in resolved.parts]
    if "docs" in parts_lower:
        return True
    if ".gemini" in parts_lower and "skills" in parts_lower:
        return True
    return False


def _extract_output_attachments_from_reply(
    reply_text: str,
    *,
    allowed_roots: Sequence[Path],
    max_items: int = _MAX_AUTO_ATTACHMENTS,
) -> list[dict[str, Any]]:
    """从回复文本的 Markdown 引用中自动提取本轮产出的图片与非源码文件列表。"""
    if not reply_text or not allowed_roots:
        return []

    allowed_exts = _AUTO_ATTACH_IMAGE_EXTS | _AUTO_ATTACH_DOC_EXTS
    attachments: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()

    for match in _MARKDOWN_REF_RE.finditer(reply_text):
        is_image_syntax = bool(match.group(1))
        label = match.group(2).strip()
        raw_target = match.group(3)

        resolved = _resolve_markdown_target_path(raw_target, allowed_roots=allowed_roots)
        if resolved is None or resolved in seen_paths or not resolved.is_file():
            continue

        if not any(resolved.is_relative_to(root) for root in allowed_roots):
            continue

        ext = resolved.suffix.lower()
        if ext not in allowed_exts or _is_ignored_reference_doc(resolved):
            continue

        try:
            if resolved.stat().st_size <= 0:
                continue
        except OSError:
            continue

        seen_paths.add(resolved)
        kind = "image" if (is_image_syntax or ext in _AUTO_ATTACH_IMAGE_EXTS) else "file"
        caption = (label or resolved.name)[:200]
        attachments.append(
            {
                "path": str(resolved),
                "kind": kind,
                "caption": caption,
            }
        )
        if len(attachments) >= max_items:
            break

    return attachments


def _format_ask_question_payload(
    tool_input: dict[str, Any],
) -> tuple[str, str, list[str]]:
    """将 ask_question 参数格式化为卡片问题详情、<=40 字摘要及单题快捷选项列表。"""
    raw_questions = tool_input.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        fallback = json.dumps(tool_input, ensure_ascii=False, indent=2)[:1000]
        return fallback, _clamp_brief("Agent 需要人工判断，请查看。"), []

    parsed_items: list[tuple[str, list[str], bool]] = []
    for item in raw_questions:
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("question") or "").strip()
        raw_opts = item.get("options")
        opts = (
            [str(o).strip() for o in raw_opts if isinstance(o, str) and str(o).strip()]
            if isinstance(raw_opts, list)
            else []
        )
        is_multi = bool(item.get("is_multi_select"))
        if q_text or opts:
            parsed_items.append((q_text or "请确认以下选项", opts, is_multi))

    if not parsed_items:
        fallback = json.dumps(tool_input, ensure_ascii=False, indent=2)[:1000]
        return fallback, _clamp_brief("Agent 需要人工判断，请查看。"), []

    first_q = parsed_items[0][0]
    brief = _clamp_brief(f"Agent 提问：{first_q}")

    blocks: list[str] = []
    for idx, (q_text, opts, is_multi) in enumerate(parsed_items):
        if len(parsed_items) == 1:
            header = f"问题：{q_text}" + ("（可多选，请直接回复）" if is_multi else "")
        else:
            header = f"问题 {idx + 1}：{q_text}" + ("（可多选）" if is_multi else "")
        lines = [header]
        if opts:
            if len(parsed_items) == 1:
                lines.append("选项：")
            for opt_idx, opt in enumerate(opts, start=1):
                lines.append(f"{opt_idx}. {opt}")
        blocks.append("\n".join(lines))

    preview = "\n\n".join(blocks)[:1000]
    quick_options: list[str] = []
    if len(parsed_items) == 1:
        _, single_opts, is_multi = parsed_items[0]
        if not is_multi and single_opts:
            quick_options = single_opts[:6]

    return preview, brief, quick_options


def _handle_ask_question_pre_tool_use(
    stdin_data: dict[str, Any],
    *,
    tool_input: dict[str, Any],
    config_path: Path | None,
    timeout_override: float | None,
) -> dict[str, Any]:
    """将 ask_question 转发到飞书卡片，超时或断连时平滑回退本地 Antigravity 弹窗。"""
    preview, brief, quick_options = _format_ask_question_payload(tool_input)
    session_id = str(stdin_data.get("conversationId") or "default").strip() or "default"
    request_id = f"agq_{uuid.uuid4().hex[:16]}"

    context: dict[str, Any] = {
        "interaction_kind": "ask_question",
        "command_preview": preview,
    }
    cwd = stdin_data.get("cwd")
    if isinstance(cwd, str) and cwd:
        context["cwd"] = cwd[:1024]
    if quick_options:
        context["options"] = quick_options

    try:
        ipc = _load_ipc_target(config_path)
        _maybe_sync_desktop_endpoint(ipc)
        timeout_sec = (
            max(1, int(timeout_override))
            if timeout_override is not None
            else max(1, int(ipc["default_timeout"]))
        )
        req_body = {
            "request_id": request_id,
            "session_id": session_id,
            "source": "antigravity_hook",
            "tool_name": "ask_question",
            "tool_input": tool_input,
            "risk_level": "L3",
            "timeout_seconds": timeout_sec,
            "fail_closed": True,
            "voice_brief": brief,
            "context": context,
        }
        decision = _post_ipc_json(
            ipc,
            "/v1/approvals?wait=true",
            req_body,
            timeout=float(timeout_sec) + 2.0,
        )
    except Exception as exc:
        _log_stderr(f"[ai-conn-hook] ask_question 远程通道不可用，已回退本地弹窗: {exc}")
        return {"decision": "allow"}

    # 飞书超时、通道断连或异常触发 Fail-Closed 时，放行给本地 Antigravity 弹窗兜底
    if decision.get("fail_closed_triggered"):
        return {"decision": "allow"}

    if decision.get("behavior") == "allow":
        selected_opt = str(decision.get("selected_option") or "").strip()
        instruction = str(decision.get("instruction") or "").strip()
        if selected_opt and instruction:
            answer_text = f"{selected_opt}（补充：{instruction}）"
        elif selected_opt:
            answer_text = selected_opt
        elif instruction:
            answer_text = instruction
        else:
            answer_text = "确认继续"
        return {
            "decision": "deny",
            "reason": (
                f"用户已在飞书远程回答了此问题：{answer_text}。"
                "请直接采纳该回复继续执行后续任务，无需再次调用 ask_question 重复询问。"
            ),
        }

    reason_code = str(decision.get("reason_code") or "human_denied")
    instruction = str(decision.get("instruction") or "").strip()
    reason_parts = [f"用户在飞书取消了此人工确认 ({reason_code})"]
    if instruction:
        reason_parts.append(f"用户说明：{instruction}")
    return {"decision": "deny", "reason": "；".join(reason_parts)}


_PERMISSION_FILE_READ_TOOLS = frozenset({"read_file", "view_file"})
_PERMISSION_FILE_WRITE_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
_PERMISSION_FILE_TOOLS = _PERMISSION_FILE_READ_TOOLS | _PERMISSION_FILE_WRITE_TOOLS
_BUILTIN_HIGH_RISK_CMD_PATTERNS = (
    r"rm\s+-rf",
    r"git\s+push",
    r"git\s+reset\s+--hard",
    r"mkfs",
    r"dd\s+if=",
    r"chmod\s+-R\s+777",
    r"scancel",
    r"SetEnvironmentVariable",
    r"irm\s+.*\|\s*iex",
    r"Remove-Item\s+.*-Recurse",
)


def _unwrap_arg_str(val: Any) -> str:
    """安全去除可能被额外 JSON 序列化包裹的字符串首尾双引号。"""
    if not isinstance(val, str):
        return ""
    text = val.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded.strip()
        except json.JSONDecodeError:
            pass
    return text


def _normalize_grant_path(raw_path: str) -> str:
    """规范化本地文件路径为用于 Antigravity 权限匹配的正斜杠字符串。"""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    try:
        resolved = Path(cleaned).expanduser().resolve()
        return str(resolved).replace("\\", "/")
    except OSError:
        return str(Path(cleaned).expanduser()).replace("\\", "/")


def _path_is_within_roots(target_path: str, roots: Sequence[Path]) -> bool:
    """判断目标文件路径是否落在工作区或产物根目录之内。"""
    if not target_path or not roots:
        return False
    try:
        cand = Path(target_path).expanduser().resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved_root = root.resolve()
        except OSError:
            resolved_root = root
        if os.name == "nt":
            cand_norm = os.path.normcase(str(cand))
            root_norm = os.path.normcase(str(resolved_root))
            if cand_norm == root_norm or cand_norm.startswith(root_norm.rstrip("\\/") + os.sep):
                return True
        else:
            if cand == resolved_root or cand.is_relative_to(resolved_root):
                return True
    return False


def _load_antigravity_permission_state(
    stdin_data: dict[str, Any],
) -> dict[str, Any]:
    """只读加载 Antigravity 全局与匹配工作区的项目权限配置（容错不改写原文件）。"""
    env_cfg = os.environ.get("AI_CONNECTOR_ANTIGRAVITY_CONFIG", "").strip()
    cfg_path = (
        Path(env_cfg).expanduser()
        if env_cfg
        else (Path.home() / ".gemini" / "config" / "config.json")
    )

    allow_grants: set[str] = set()
    deny_grants: set[str] = set()
    non_workspace_policy = "AGENT_SETTING_POLICY_ASK"
    auto_execution_policy = "CASCADE_COMMANDS_AUTO_EXECUTION_AUTO"

    if cfg_path.is_file():
        try:
            cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cfg_data = {}
        if isinstance(cfg_data, dict):
            user_settings = cfg_data.get("userSettings")
            if isinstance(user_settings, dict):
                nwp = user_settings.get("nonWorkspaceFileAccessPolicy")
                if isinstance(nwp, str) and nwp.strip():
                    non_workspace_policy = nwp.strip()
                aep = user_settings.get("autoExecutionPolicy")
                if isinstance(aep, str) and aep.strip():
                    auto_execution_policy = aep.strip()
                global_grants = user_settings.get("globalPermissionGrants")
                if isinstance(global_grants, dict):
                    for g in global_grants.get("allow") or []:
                        if isinstance(g, str) and g.strip():
                            allow_grants.add(g.strip())
                    for g in global_grants.get("deny") or []:
                        if isinstance(g, str) and g.strip():
                            deny_grants.add(g.strip())

    # 匹配当前工作区对应的 projects/*.json 项目级权限
    projects_dir = cfg_path.parent / "projects"
    ws_roots: list[Path] = []
    raw_ws = stdin_data.get("workspacePaths")
    if isinstance(raw_ws, list):
        for item in raw_ws:
            if isinstance(item, str) and item.strip():
                try:
                    ws_roots.append(Path(item.strip()).expanduser().resolve())
                except OSError:
                    pass
    cwd_raw = stdin_data.get("cwd")
    if isinstance(cwd_raw, str) and cwd_raw.strip():
        try:
            ws_roots.append(Path(cwd_raw.strip()).expanduser().resolve())
        except OSError:
            pass

    if projects_dir.is_dir() and ws_roots:
        for proj_file in projects_dir.glob("*.json"):
            try:
                pdata = json.loads(proj_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(pdata, dict):
                continue
            resources = (pdata.get("projectResources") or {}).get("resources")
            if not isinstance(resources, list):
                continue
            matched = False
            for res in resources:
                if not isinstance(res, dict):
                    continue
                for key in ("gitFolder", "folder"):
                    sub = res.get(key)
                    uri = sub.get("folderUri") if isinstance(sub, dict) else None
                    if uri:
                        p = _resolve_markdown_target_path(str(uri), allowed_roots=())
                        if p is not None and _path_is_within_roots(str(p), ws_roots):
                            matched = True
                            break
                uri_top = res.get("folderUri")
                if not matched and isinstance(uri_top, str) and uri_top.strip():
                    p = _resolve_markdown_target_path(uri_top, allowed_roots=())
                    if p is not None and _path_is_within_roots(str(p), ws_roots):
                        matched = True
                if matched:
                    break
            if not matched:
                continue

            proj_settings = pdata.get("settings")
            if isinstance(proj_settings, dict):
                paep = proj_settings.get("autoExecutionPolicy")
                if isinstance(paep, str) and paep.strip():
                    auto_execution_policy = paep.strip()
                pnwp = proj_settings.get("nonWorkspaceFileAccessPolicy")
                if isinstance(pnwp, str) and pnwp.strip():
                    non_workspace_policy = pnwp.strip()

            pg = pdata.get("permissionGrants")
            if isinstance(pg, dict):
                containers = [pg]
                nested = pg.get("permissionGrants")
                if isinstance(nested, dict):
                    containers.append(nested)
                for cont in containers:
                    for g in cont.get("allow") or []:
                        if isinstance(g, str) and g.strip():
                            allow_grants.add(g.strip())
                    for g in cont.get("deny") or []:
                        if isinstance(g, str) and g.strip():
                            deny_grants.add(g.strip())

    return {
        "allow_grants": allow_grants,
        "deny_grants": deny_grants,
        "non_workspace_policy": non_workspace_policy,
        "auto_execution_policy": auto_execution_policy,
    }


def _match_mcp_grant(grants: set[str], server: str, tool: str) -> bool:
    if not server and not tool:
        return False
    candidates = {
        f"mcp({server}/{tool})",
        f"mcp({server}/*)",
        "mcp(*)",
    }
    return any(c in grants for c in candidates)


def _match_file_grant(
    grants: set[str],
    tool_aliases: Sequence[str],
    norm_path: str,
) -> bool:
    """检查文件读写权限是否已被精确匹配或目录前缀授权（Windows 下不区分大小写）。"""
    if not norm_path:
        return False
    target_cmp = norm_path.lower() if os.name == "nt" else norm_path
    alias_set = {a.lower() for a in tool_aliases}

    for entry in grants:
        if "(" not in entry or not entry.endswith(")"):
            continue
        fn_name, inner = entry[:-1].split("(", 1)
        if fn_name.strip().lower() not in alias_set:
            continue
        pat = inner.strip().replace("\\", "/")
        if not pat:
            continue
        if pat == "*":
            return True
        pat_cmp = pat.lower() if os.name == "nt" else pat
        pat_prefix = pat_cmp.rstrip("/")
        if target_cmp == pat_cmp or target_cmp.startswith(pat_prefix + "/"):
            return True
    return False


def _forward_permission_prompt_to_gateway(
    *,
    stdin_data: dict[str, Any],
    tool_name: str,
    tool_input: dict[str, Any],
    voice_brief: str,
    command_preview: str,
    permission_grant: str | None,
    config_path: Path | None,
    timeout_override: float | None,
) -> dict[str, Any]:
    """将预期会触发 Antigravity 弹窗的权限判断转发到飞书卡片，批准时附带 permissionOverrides。"""
    session_id = str(stdin_data.get("conversationId") or "default").strip() or "default"
    request_id = f"agh_{uuid.uuid4().hex[:16]}"
    context: dict[str, Any] = {
        "interaction_kind": "tool_approval",
        "command_preview": command_preview[:1000],
    }
    cwd = stdin_data.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        context["cwd"] = cwd.strip()[:1024]
    if tool_call_id := (stdin_data.get("toolCall") or {}).get("id"):
        context["tool_call_id"] = str(tool_call_id)
    if stdin_data.get("stepIdx") is not None:
        context["step_idx"] = stdin_data["stepIdx"]
    if permission_grant:
        context["permission_override"] = permission_grant

    try:
        ipc = _load_ipc_target(config_path)
        _maybe_sync_desktop_endpoint(ipc)
        timeout_sec = (
            max(1, int(timeout_override))
            if timeout_override is not None
            else max(1, int(ipc["default_timeout"]))
        )
        req_body = {
            "request_id": request_id,
            "session_id": session_id,
            "source": "antigravity_hook",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "risk_level": "L3",
            "timeout_seconds": timeout_sec,
            "fail_closed": True,
            "voice_brief": _clamp_brief(voice_brief),
            "context": context,
        }
        decision = _post_ipc_json(
            ipc,
            "/v1/approvals?wait=true",
            req_body,
            timeout=float(timeout_sec) + 2.0,
        )
    except Exception as exc:
        _log_stderr(f"[ai-conn-hook] 权限审批转发网关失败，已回退本地弹窗: {exc}")
        return {
            "decision": "ask",
            "reason": f"飞书远程权限审批网关不可用，已交回本地权限弹窗确认 ({exc})",
        }

    reason_code = str(decision.get("reason_code") or "fail_closed")
    if decision.get("fail_closed_triggered") and reason_code != "plan_hash_mismatch_fail_closed":
        return {
            "decision": "ask",
            "reason": f"飞书远程权限审批超时或通道不可用 ({reason_code})，已交回本地权限弹窗确认",
        }

    if decision.get("behavior") == "allow":
        out: dict[str, Any] = {"decision": "allow"}
        if permission_grant:
            out["permissionOverrides"] = [permission_grant]
        return out

    instruction = decision.get("instruction")
    reason_parts = [f"用户在飞书拒绝了此权限请求 ({reason_code})"]
    if isinstance(instruction, str) and instruction.strip():
        reason_parts.append(f"用户说明：{instruction.strip()}")
    return {"decision": "deny", "reason": "；".join(reason_parts)}


def _handle_permission_prompt_pre_tool_use(
    stdin_data: dict[str, Any],
    *,
    tool_name: str,
    tool_input: dict[str, Any],
    config_path: Path | None,
    timeout_override: float | None,
) -> dict[str, Any]:
    """仅拦截会触发 Antigravity 本地权限弹窗的操作并转发飞书，已授权/工作区内日常操作直接放行。"""
    perm_state = _load_antigravity_permission_state(stdin_data)
    allow_grants: set[str] = perm_state["allow_grants"]
    deny_grants: set[str] = perm_state["deny_grants"]
    non_ws_policy: str = perm_state["non_workspace_policy"]
    auto_exec_policy: str = perm_state["auto_execution_policy"]

    if tool_name == "call_mcp_tool":
        server = _unwrap_arg_str(
            tool_input.get("ServerName")
            or tool_input.get("server_name")
            or tool_input.get("serverName")
        )
        mcp_tool = _unwrap_arg_str(
            tool_input.get("ToolName")
            or tool_input.get("tool_name")
            or tool_input.get("toolName")
        )
        grant = f"mcp({server}/{mcp_tool})" if server and mcp_tool else ""
        if server and mcp_tool:
            if _match_mcp_grant(deny_grants, server, mcp_tool):
                return {"decision": "deny", "reason": f"命中 Antigravity 禁止权限规则：{grant}"}
            if _match_mcp_grant(allow_grants, server, mcp_tool):
                return {"decision": "allow"}

        raw_args = tool_input.get("Arguments")
        if isinstance(raw_args, str):
            args_preview = raw_args.strip()
        elif raw_args is not None:
            args_preview = json.dumps(raw_args, ensure_ascii=False)
        else:
            args_preview = json.dumps(tool_input, ensure_ascii=False)
        target_label = f"{server}/{mcp_tool}" if (server or mcp_tool) else "MCP 工具"
        preview = (
            f"工具类型：MCP 工具调用权限确认\n"
            f"MCP 服务：{server or '未知'}\n"
            f"目标工具：{mcp_tool or '未知'}\n"
            f"调用参数：{args_preview[:650]}"
        )
        return _forward_permission_prompt_to_gateway(
            stdin_data=stdin_data,
            tool_name=tool_name,
            tool_input=tool_input,
            voice_brief=f"权限确认：调用 MCP 工具 {target_label}",
            command_preview=preview,
            permission_grant=grant or None,
            config_path=config_path,
            timeout_override=timeout_override,
        )

    if tool_name in _PERMISSION_FILE_TOOLS:
        raw_path = ""
        for key in ("Path", "TargetFile", "AbsolutePath", "file_path", "path"):
            val = _unwrap_arg_str(tool_input.get(key))
            if val:
                raw_path = val
                break
        if not raw_path:
            return {"decision": "allow"}

        allowed_roots = _collect_allowed_roots(stdin_data)
        if _path_is_within_roots(raw_path, allowed_roots):
            return {"decision": "allow"}

        upper_nwp = non_ws_policy.upper()
        if "ALLOW" in upper_nwp:
            return {"decision": "allow"}
        if "DENY" in upper_nwp:
            return {"decision": "deny", "reason": "Antigravity 配置禁止访问工作区外文件"}

        norm_path = _normalize_grant_path(raw_path)
        if tool_name in _PERMISSION_FILE_READ_TOOLS:
            aliases = ("read_file", "view_file")
            grant_tool = "read_file"
            action_desc = "读取工作区外文件"
        else:
            aliases = (
                "write_file",
                "edit_file",
                "replace_file_content",
                "multi_replace_file_content",
            )
            grant_tool = "write_file"
            action_desc = "修改工作区外文件"

        grant = f"{grant_tool}({norm_path})"
        if _match_file_grant(deny_grants, aliases, norm_path):
            return {"decision": "deny", "reason": f"命中 Antigravity 禁止文件规则：{grant}"}
        if _match_file_grant(allow_grants, aliases, norm_path):
            return {"decision": "allow"}

        base_name = Path(norm_path).name or norm_path
        preview = (
            f"工具类型：{action_desc}权限确认\n"
            f"调用工具：{tool_name}\n"
            f"目标路径：{norm_path}"
        )
        return _forward_permission_prompt_to_gateway(
            stdin_data=stdin_data,
            tool_name=tool_name,
            tool_input=tool_input,
            voice_brief=f"权限确认：{action_desc} {base_name}",
            command_preview=preview,
            permission_grant=grant,
            config_path=config_path,
            timeout_override=timeout_override,
        )

    if tool_name == "run_command":
        cmd = _unwrap_arg_str(
            tool_input.get("CommandLine")
            or tool_input.get("command")
            or tool_input.get("cmd")
        )
        if not cmd:
            return {"decision": "allow"}

        grant = f"command({cmd})"
        if grant in deny_grants:
            return {"decision": "deny", "reason": f"命中 Antigravity 禁止命令规则：{grant}"}
        if grant in allow_grants:
            return {"decision": "allow"}

        upper_aep = auto_exec_policy.upper()
        auto_allowed_mode = any(tok in upper_aep for tok in ("AUTO", "EAGER", "ALWAYS_ALLOW"))
        unsafe_flag = (
            tool_input.get("SafeToAutoRun") is False
            or tool_input.get("BypassSandbox") is True
            or tool_input.get("disableSandbox") is True
        )

        # 检查是否命中高危命令正则（优先读取 config.toml 的 l3_bash_patterns）
        try:
            ipc_cfg = _load_ipc_target(config_path)
            cfg_patterns = ipc_cfg.get("l3_bash_patterns") or []
        except Exception:
            cfg_patterns = []
        high_risk = False
        for pat in (*_BUILTIN_HIGH_RISK_CMD_PATTERNS, *cfg_patterns):
            if not isinstance(pat, str) or not pat:
                continue
            try:
                if re.search(pat, cmd, re.IGNORECASE):
                    high_risk = True
                    break
            except re.error:
                continue

        if auto_allowed_mode and not unsafe_flag and not high_risk:
            return {"decision": "allow"}

        preview = (
            f"工具类型：终端命令权限确认\n"
            f"执行命令：{cmd[:750]}"
        )
        return _forward_permission_prompt_to_gateway(
            stdin_data=stdin_data,
            tool_name=tool_name,
            tool_input=tool_input,
            voice_brief=f"权限确认：执行命令 {cmd[:24]}",
            command_preview=preview,
            permission_grant=grant,
            config_path=config_path,
            timeout_override=timeout_override,
        )

    return {"decision": "allow"}


_WORKSPACE_AGENT_DIRS = (".agents", ".agent", "_agents", "_agent")
_MAX_HOOK_ANCESTOR_DEPTH = 8


def _iter_workspace_hook_files(stdin_data: dict[str, Any]) -> list[Path]:
    """收集当前会话工作区向上至仓库根的 hooks.json（严格排除全局 ~/.gemini/config）。"""
    global_cfg_dir = (Path.home() / ".gemini" / "config").resolve()
    seeds: list[Path] = []
    raw_ws = stdin_data.get("workspacePaths")
    if isinstance(raw_ws, list):
        for item in raw_ws:
            if isinstance(item, str) and item.strip():
                try:
                    seeds.append(Path(item.strip()).expanduser().resolve())
                except OSError:
                    continue
    cwd_raw = stdin_data.get("cwd")
    if isinstance(cwd_raw, str) and cwd_raw.strip():
        try:
            seeds.append(Path(cwd_raw.strip()).expanduser().resolve())
        except OSError:
            pass

    found: list[Path] = []
    seen: set[Path] = set()
    for seed in seeds:
        cur = seed if seed.is_dir() else seed.parent
        for _ in range(_MAX_HOOK_ANCESTOR_DEPTH):
            try:
                cur_resolved = cur.resolve()
            except OSError:
                break
            if cur_resolved == global_cfg_dir:
                break
            for dir_name in _WORKSPACE_AGENT_DIRS:
                cand = cur_resolved / dir_name / "hooks.json"
                if cand.is_file():
                    try:
                        cand_resolved = cand.resolve()
                    except OSError:
                        cand_resolved = cand
                    if cand_resolved not in seen and cand_resolved.parent != global_cfg_dir:
                        seen.add(cand_resolved)
                        found.append(cand_resolved)
            # 到达仓库根或文件系统根目录即停止向上回溯，与 Antigravity 发现规则一致
            if (cur_resolved / ".git").exists() or cur_resolved.parent == cur_resolved:
                break
            cur = cur_resolved.parent
    return found


def _matcher_covers_tool(matcher: Any, tool_name: str) -> bool:
    """判断 Antigravity hooks.json 中的 matcher 是否匹配指定工具名。"""
    if not tool_name:
        return False
    if matcher is None:
        return True
    if not isinstance(matcher, str):
        return False
    pat = matcher.strip()
    if not pat or pat == "*":
        return True
    try:
        return re.search(pat, tool_name) is not None
    except re.error:
        return False


def _workspace_hook_covers_event(
    stdin_data: dict[str, Any],
    *,
    event_name: str,
    tool_name: str = "",
) -> bool:
    """判断工作区 hooks.json 是否已启用 ai-connector 并覆盖当前事件/工具。"""
    for hook_file in _iter_workspace_hook_files(stdin_data):
        try:
            data = json.loads(hook_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        section = data.get("ai-connector")
        if not isinstance(section, dict) or section.get("enabled") is False:
            continue
        if event_name == "Stop":
            handlers = section.get("Stop")
            if isinstance(handlers, list) and any(
                isinstance(h, dict) and isinstance(h.get("command"), str) and h["command"].strip()
                for h in handlers
            ):
                return True
        elif event_name == "PreToolUse":
            groups = section.get("PreToolUse")
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                hooks_list = group.get("hooks")
                has_valid_cmd = isinstance(hooks_list, list) and any(
                    isinstance(h, dict)
                    and isinstance(h.get("command"), str)
                    and h["command"].strip()
                    for h in hooks_list
                )
                if has_valid_cmd and _matcher_covers_tool(group.get("matcher"), tool_name):
                    return True
    return False


def _handle_pre_tool_use(
    stdin_data: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_override: float | None,
    permission_prompt_mode: bool = False,
    skip_if_workspace_hook: bool = False,
) -> dict[str, Any]:
    """处理 PreToolUse：ask_question 与 permission-prompt-mode 转发飞书，其余严守 Fail-Closed。"""
    tool_call = stdin_data.get("toolCall")
    if not isinstance(tool_call, dict):
        if permission_prompt_mode:
            return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": "AI-connector Fail-Closed: PreToolUse 缺少 toolCall 字段。",
        }

    tool_name = tool_call.get("name")
    if not isinstance(tool_name, str) or not tool_name.strip():
        if permission_prompt_mode:
            return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": "AI-connector Fail-Closed: toolCall.name 为空。",
        }

    raw_args = tool_call.get("args")
    tool_input = raw_args if isinstance(raw_args, dict) else {}
    clean_tool = tool_name.strip()

    # 全局 Hook 自动避让工作区已启用并覆盖同一工具的 ai-connector Hook，防止重复触发
    if skip_if_workspace_hook and _workspace_hook_covers_event(
        stdin_data, event_name="PreToolUse", tool_name=clean_tool
    ):
        return {"decision": "allow"}

    if clean_tool == "ask_question":
        return _handle_ask_question_pre_tool_use(
            stdin_data,
            tool_input=tool_input,
            config_path=config_path,
            timeout_override=timeout_override,
        )

    if permission_prompt_mode:
        return _handle_permission_prompt_pre_tool_use(
            stdin_data,
            tool_name=clean_tool,
            tool_input=tool_input,
            config_path=config_path,
            timeout_override=timeout_override,
        )

    ipc = _load_ipc_target(config_path)
    _maybe_sync_desktop_endpoint(ipc)
    timeout_sec = (
        max(1, int(timeout_override))
        if timeout_override is not None
        else max(1, int(ipc["default_timeout"]))
    )

    session_id = str(stdin_data.get("conversationId") or "default").strip() or "default"
    request_id = f"agh_{uuid.uuid4().hex[:16]}"
    cwd = stdin_data.get("cwd")
    context: dict[str, Any] = {}
    if isinstance(cwd, str) and cwd:
        context["cwd"] = cwd[:1024]
    if tool_call.get("id") is not None:
        context["tool_call_id"] = str(tool_call["id"])
    if stdin_data.get("stepIdx") is not None:
        context["step_idx"] = stdin_data["stepIdx"]

    req_body = {
        "request_id": request_id,
        "session_id": session_id,
        "source": "antigravity_hook",
        "tool_name": tool_name.strip(),
        "tool_input": tool_input,
        "timeout_seconds": timeout_sec,
        "fail_closed": True,
        "context": context,
    }

    # socket 超时略大于网关审批超时窗口，确保在外部 Hook 强杀前主动捕获并输出 deny
    decision = _post_ipc_json(
        ipc,
        "/v1/approvals?wait=true",
        req_body,
        timeout=float(timeout_sec) + 2.0,
    )
    behavior = decision.get("behavior")
    if behavior == "allow":
        return {"decision": "allow"}

    reason_code = str(decision.get("reason_code") or "fail_closed")
    instruction = decision.get("instruction")
    reason_parts = [f"AI-connector 拒绝执行 ({reason_code})"]
    if isinstance(instruction, str) and instruction.strip():
        reason_parts.append(f"用户指令：{instruction.strip()}")
    return {
        "decision": "deny",
        "reason": "；".join(reason_parts),
    }


def _handle_post_tool_use(
    stdin_data: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_override: float | None,
) -> dict[str, Any]:
    """处理 PostToolUse：仅当 tool 执行发生 error 时向网关异步推送故障事件。"""
    err = stdin_data.get("error")
    if not isinstance(err, str) or not err.strip():
        return {}

    err_text = err.strip()
    lower_err = err_text.lower()
    tool_call = stdin_data.get("toolCall") if isinstance(stdin_data.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "tool")

    if "cuda out of memory" in lower_err or "oom" in lower_err:
        event_type = "gpu_oom"
        severity = "critical"
        brief = _clamp_brief(f"检测到 GPU 显存溢出（{tool_name}）。")
    elif "nan" in lower_err:
        event_type = "loss_nan"
        severity = "critical"
        brief = _clamp_brief(f"检测到训练 NaN 异常（{tool_name}）。")
    else:
        event_type = "agent_error"
        severity = "error"
        brief = _clamp_brief(f"工具 {tool_name} 执行报错：{err_text}")

    session_id = str(stdin_data.get("conversationId") or "default").strip() or "default"
    event_body = {
        "event_id": f"agp_{uuid.uuid4().hex[:16]}",
        "session_id": session_id,
        "source": "antigravity_hook",
        "event_type": event_type,
        "state": "Error",
        "severity": severity,
        "voice_brief": brief,
        "summary": err_text[:500],
        "metadata": {
            "tool_name": tool_name,
            "step_idx": stdin_data.get("stepIdx"),
        },
    }

    push_timeout = min(float(timeout_override), 2.0) if timeout_override else 1.5
    try:
        ipc = _load_ipc_target(config_path)
        _maybe_sync_desktop_endpoint(ipc)
        _post_ipc_json(ipc, "/v1/events", event_body, timeout=push_timeout)
    except Exception as exc:
        _log_stderr(f"[ai-conn-hook] PostToolUse 上报网关失败（已降级忽略）: {exc}")

    return {}


def _format_followup_continue_reason(next_instruction: str) -> str:
    """构造带格式约束的 Stop continue 注入指令，要求回显用户指令并在末尾附带飞书摘要块。"""
    clean_inst = next_instruction.strip()
    if "\n" in clean_inst:
        quoted_lines = "\n".join(
            f"> {line}" if line else ">" for line in clean_inst.splitlines()
        )
        echo_block = f"> 💬 **用户指令**：\n{quoted_lines}"
    else:
        echo_block = f"> 💬 **用户指令**：{clean_inst}"
    return (
        f"用户在飞书回复了你的任务完成反馈，并指示下一步运行：\n"
        f"{clean_inst}\n\n"
        "请立即按上述用户指令继续执行。\n"
        "【回复格式要求】在你完成本次指令并向用户输出回复时，必须在最终回复正文的最开头"
        "（上下各保留至少一个空行）先输出以下图标强调块，然后再开始你的正式回答：\n\n"
        f"{echo_block}\n\n"
        "请确保上述用户指令块上下都有空行，紧接着再输出你的任务执行结果。\n"
        "同时请在最终回复正文的最末尾空一行并加 `---` 分隔线后，附带 `📋 **任务摘要**` 块"
        "（80–200 字，不超过 250 字的紧凑纯文本摘要，禁用代码块、链接和表格），"
        "以便飞书直接发送给用户。"
    )


def _query_local_conversation_metadata(conversation_id: str) -> dict[str, Any] | None:
    """若存在本机回环 Antigravity LS 凭据，查询对话 metadata（仅 0.5s，失败返回 None）。"""
    ls_address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    cid = (conversation_id or "").strip()
    if not ls_address or not csrf_token or not cid or cid == "default":
        return None
    parsed = urlparse(f"http://{ls_address}")
    host = (parsed.hostname or "").strip().lower()
    if host not in _ALLOWED_LOOPBACK_HOSTS or parsed.port is None:
        return None

    conn = http.client.HTTPConnection(host, int(parsed.port), timeout=0.5)
    try:
        conn.request(
            "POST",
            "/product.v1.ConversationService/GetConversation",
            body=json.dumps({"conversationId": cid}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf_token,
            },
        )
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200 or not raw:
            return None
        data = json.loads(raw.decode("utf-8", errors="replace"))
        meta = data.get("metadata") if isinstance(data, dict) else None
        return meta if isinstance(meta, dict) else None
    except Exception:
        return None
    finally:
        conn.close()


def _is_subagent_conversation(
    stdin_data: dict[str, Any],
    transcript_path: str | None,
) -> bool:
    """判断当前 Stop 会话是否属于后台子代理（subagent），防止子代理完成时误报主任务已完成。"""
    raw_parent = stdin_data.get("parentConversationId")
    if isinstance(raw_parent, str) and raw_parent.strip():
        return True

    conv_id = str(stdin_data.get("conversationId") or "").strip()
    meta = _query_local_conversation_metadata(conv_id)
    if meta is not None:
        parent_id = str(meta.get("parentConversationId") or "").strip()
        root_id = str(meta.get("rootConversationId") or "").strip()
        if parent_id:
            return True
        if root_id and conv_id and root_id != conv_id:
            return True
        return False

    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return False
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return False
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    first_entry: dict[str, Any] | None = None
    has_user_input = False
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if first_entry is None:
            first_entry = obj
        if obj.get("type") == "USER_INPUT":
            has_user_input = True
            break

    if first_entry is None or has_user_input:
        return False
    if (
        first_entry.get("source") == "SYSTEM"
        and first_entry.get("type") == "SYSTEM_MESSAGE"
    ):
        content = str(first_entry.get("content") or "")
        if "[Message]" in content and "sender=" in content:
            return True
    return False


def _handle_stop(
    stdin_data: dict[str, Any],
    *,
    config_path: Path | None,
    timeout_override: float | None,
    wait_followup: bool = False,
    skip_if_workspace_hook: bool = False,
) -> dict[str, Any]:
    """处理 Stop：优先提取任务摘要直发飞书，并在 wait_followup 模式下阻塞等待后续指令。"""
    # 由网关远程拉起的 agy 子进程统一由网关采集结果并推送完成卡片，此处跳过重复推卡与阻塞
    if os.environ.get("AI_CONNECTOR_REMOTE_LAUNCHED", "").strip() == "1":
        return {"decision": "stop"}

    # 全局 Hook 避让已启用本地 Stop Hook 的工作区，避免同一回合推送两张完成卡片
    if skip_if_workspace_hook and _workspace_hook_covers_event(
        stdin_data, event_name="Stop"
    ):
        return {"decision": "stop"}

    term_reason = str(stdin_data.get("terminationReason") or "NO_TOOL_CALL").strip()
    err = stdin_data.get("error")
    err_text = err.strip() if isinstance(err, str) else ""
    last_input = str(stdin_data.get("lastUserInput") or "").strip()
    fully_idle = stdin_data.get("fullyIdle")

    if fully_idle is False or term_reason == "USER_CANCELED":
        return {"decision": "stop"}

    transcript_path = stdin_data.get("transcriptPath")
    if _is_subagent_conversation(stdin_data, transcript_path):
        return {"decision": "stop"}

    is_error = bool(err_text) or term_reason == "ERROR"
    pending, raw_reply = _read_stop_transcript(transcript_path)
    if not is_error and pending:
        return {"decision": "stop"}

    extracted_summary = _extract_task_summary(raw_reply)
    if len(raw_reply) > 1000:
        fallback_reply = raw_reply[:990] + "\n...（已截断）"
    else:
        fallback_reply = raw_reply
    if is_error:
        state = "Error"
        event_type = "agent_error"
        severity = "error"
        brief = _clamp_brief(f"Agent 回合异常终止：{err_text or term_reason}")
    else:
        state = "Done"
        event_type = "task_completed"
        severity = "info"
        if extracted_summary:
            if extracted_summary.startswith(("任务已完成", "已完成", "本轮已完成")):
                brief = _clamp_brief(extracted_summary)
            else:
                brief = _clamp_brief(f"任务已完成：{extracted_summary}")
        elif fallback_reply:
            brief = _clamp_brief(f"任务已完成：{fallback_reply}")
        elif last_input:
            brief = _clamp_brief(f"任务已完成：{last_input}")
        else:
            brief = _clamp_brief(f"Agent 本轮执行已完成 ({term_reason})。")

    session_id = str(stdin_data.get("conversationId") or "default").strip() or "default"
    summary_parts = [f"terminationReason={term_reason}"]
    if last_input:
        summary_parts.append(f"lastUserInput={last_input[:200]}")
    if err_text:
        summary_parts.append(f"error={err_text[:200]}")
    fallback_summary = " | ".join(summary_parts)[:500]
    if extracted_summary:
        completion_summary = (
            f"{extracted_summary}\n\n[异常信息] {err_text[:150]}"
            if is_error and err_text
            else extracted_summary
        )
    elif fallback_reply:
        completion_summary = (
            f"{fallback_reply}\n\n[异常信息] {err_text[:200]}"
            if is_error and err_text
            else fallback_reply
        )
    else:
        completion_summary = fallback_summary

    allowed_roots = _collect_allowed_roots(stdin_data)
    auto_attachments = (
        _extract_output_attachments_from_reply(raw_reply, allowed_roots=allowed_roots)
        if raw_reply and allowed_roots
        else []
    )
    allowed_roots_strs = [str(p) for p in allowed_roots]

    if not wait_followup:
        metadata: dict[str, Any] = {
            "termination_reason": term_reason,
            "execution_num": stdin_data.get("executionNum"),
            "fully_idle": fully_idle,
            "continuation_active": stdin_data.get("continuationActive"),
        }
        if allowed_roots_strs:
            metadata["allowed_roots"] = allowed_roots_strs
        cwd = stdin_data.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            metadata["cwd"] = cwd.strip()[:1024]
        ws_paths_raw = stdin_data.get("workspacePaths")
        if isinstance(ws_paths_raw, list):
            ws_paths = [
                item.strip()[:1024]
                for item in ws_paths_raw
                if isinstance(item, str) and item.strip()
            ]
            if ws_paths:
                metadata["workspace_paths"] = ws_paths[:16]

        event_body: dict[str, Any] = {
            "event_id": f"ags_{uuid.uuid4().hex[:16]}",
            "session_id": session_id,
            "source": "antigravity_hook",
            "event_type": event_type,
            "state": state,
            "severity": severity,
            "voice_brief": brief,
            "summary": completion_summary[:500],
            "metadata": metadata,
        }
        if auto_attachments:
            event_body["attachments"] = auto_attachments

        default_push = 10.0 if auto_attachments else 1.5
        push_timeout = min(float(timeout_override), 10.0) if timeout_override else default_push
        try:
            ipc = _load_ipc_target(config_path)
            _maybe_sync_desktop_endpoint(ipc)
            _post_ipc_json(ipc, "/v1/events", event_body, timeout=push_timeout)
        except Exception as exc:
            _log_stderr(f"[ai-conn-hook] Stop 上报网关失败（已降级忽略）: {exc}")

        return {"decision": "stop"}

    try:
        ipc = _load_ipc_target(config_path)
        _maybe_sync_desktop_endpoint(ipc)
        timeout_sec = (
            max(1, int(timeout_override))
            if timeout_override is not None
            else max(1, int(ipc["default_timeout"]))
        )
        context: dict[str, Any] = {
            "interaction_kind": "task_followup",
            "task_state": state,
            "command_preview": completion_summary[:1000],
            "termination_reason": term_reason,
        }
        if auto_attachments:
            context["attachments"] = auto_attachments
        if allowed_roots_strs:
            context["allowed_roots"] = allowed_roots_strs

        req_body = {
            "request_id": f"agf_{uuid.uuid4().hex[:16]}",
            "session_id": session_id,
            "source": "antigravity_hook",
            "tool_name": "task_completion_followup",
            "tool_input": {
                "termination_reason": term_reason,
                "execution_num": stdin_data.get("executionNum"),
            },
            "risk_level": "L3",
            "timeout_seconds": timeout_sec,
            "fail_closed": True,
            "voice_brief": brief,
            "context": context,
        }
        decision = _post_ipc_json(
            ipc,
            "/v1/approvals?wait=true",
            req_body,
            timeout=float(timeout_sec) + 15.0,
        )
        if decision.get("behavior") == "allow":
            raw_inst = decision.get("instruction")
            if isinstance(raw_inst, str) and raw_inst.strip():
                next_instruction = raw_inst.strip()
                return {
                    "decision": "continue",
                    "reason": _format_followup_continue_reason(next_instruction),
                }
    except Exception as exc:
        _log_stderr(f"[ai-conn-hook] Stop 等待飞书后续指令失败（已结束本轮）: {exc}")

    return {"decision": "stop"}


def _dispatch_claude_code_hook(argv: Sequence[str]) -> int:
    """将 `ai-conn-hook claude-code ...` 兼容子入口零开销委托给同目录 claude_code_hook.py。"""
    target_path = Path(__file__).resolve().parents[1] / "hooks" / "claude_code_hook.py"
    try:
        spec = importlib.util.spec_from_file_location(
            "_ai_conn_claude_code_hook",
            target_path,
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载模块规范: {target_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return int(module.main(list(argv)))
    except Exception as exc:
        _log_stderr(f"[ai-conn-hook] 加载 Claude Code Hook 转发器失败: {exc}")
        is_non_blocking = any(arg in {"Notification", "Stop"} for arg in argv)
        if is_non_blocking:
            _write_stdout_json({})
        else:
            _write_stdout_json(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PermissionRequest",
                        "decision": {
                            "behavior": "deny",
                            "message": f"AI-connector Fail-Closed: 无法加载 Claude Code Hook ({exc})",
                        },
                    }
                }
            )
        return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-conn-hook",
        description="Google Antigravity 极轻生命周期 Hook 转发器（纯标准库，PreToolUse Fail-Closed）",
        epilog="兼容子入口：ai-conn-hook claude-code [--event PermissionRequest|Notification|Stop] ...",
    )
    parser.add_argument(
        "--event",
        choices=["PreToolUse", "PostToolUse", "Stop"],
        default=None,
        help="显式指定 Hook 事件类型（默认从 stdin JSON 的 hookEventName 读取）",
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
        help="PreToolUse / Stop 远程交互等待或事件上报超时秒数",
    )
    parser.add_argument(
        "--wait-followup",
        action="store_true",
        help="Stop 阶段向飞书发送完成反馈卡片并阻塞等待用户回复以继续下一轮执行",
    )
    parser.add_argument(
        "--permission-prompt-mode",
        action="store_true",
        help="PreToolUse 仅拦截会触发 Antigravity 权限弹窗的工具调用并转发飞书，其余自动放行",
    )
    parser.add_argument(
        "--skip-if-workspace-hook",
        action="store_true",
        help="供全局 ~/.gemini/config/hooks.json 使用：工作区已启用 ai-connector 覆盖同事件/工具时自动避让防重",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Hook 主入口：严守 UTF-8 与 PreToolUse Fail-Closed（exit 0 + deny）。"""
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if effective_argv and effective_argv[0] in {"claude-code", "claude"}:
        return _dispatch_claude_code_hook(effective_argv[1:])

    parser = _build_parser()
    args = parser.parse_args(effective_argv)
    event_hint = args.event

    try:
        raw_text = sys.stdin.buffer.read().decode("utf-8", errors="replace").strip()
        stdin_data = json.loads(raw_text) if raw_text else {}
        if not isinstance(stdin_data, dict):
            raise ValueError("stdin 载荷必须为 JSON 对象")
    except Exception as exc:
        _log_stderr(f"[ai-conn-hook] 解析 stdin JSON 失败: {exc}")
        if event_hint == "PreToolUse":
            _write_stdout_json(
                {
                    "decision": "deny",
                    "reason": f"AI-connector Fail-Closed: Hook 输入解析失败 ({exc})",
                }
            )
        elif event_hint == "Stop":
            _write_stdout_json({"decision": "stop"})
        else:
            _write_stdout_json({})
        return 0

    event_name = event_hint or str(stdin_data.get("hookEventName") or "").strip()

    if event_name == "PreToolUse":
        permission_prompt_mode = bool(args.permission_prompt_mode)
        try:
            out = _handle_pre_tool_use(
                stdin_data,
                config_path=args.config,
                timeout_override=args.timeout,
                permission_prompt_mode=permission_prompt_mode,
                skip_if_workspace_hook=bool(args.skip_if_workspace_hook),
            )
        except Exception as exc:
            _log_stderr(f"[ai-conn-hook] PreToolUse 触发 Fail-Closed: {exc}")
            if permission_prompt_mode:
                out = {
                    "decision": "ask",
                    "reason": f"飞书远程权限审批异常，已交回本地权限弹窗确认 ({exc})",
                }
            else:
                out = {
                    "decision": "deny",
                    "reason": f"AI-connector Fail-Closed: 网关不可达或校验失败 ({exc})",
                }
        _write_stdout_json(out)
        return 0

    if event_name == "PostToolUse":
        _write_stdout_json(
            _handle_post_tool_use(
                stdin_data,
                config_path=args.config,
                timeout_override=args.timeout,
            )
        )
        return 0

    if event_name == "Stop":
        _write_stdout_json(
            _handle_stop(
                stdin_data,
                config_path=args.config,
                timeout_override=args.timeout,
                wait_followup=bool(args.wait_followup),
                skip_if_workspace_hook=bool(args.skip_if_workspace_hook),
            )
        )
        return 0

    _log_stderr(f"[ai-conn-hook] 未识别的 Hook 事件: {event_name!r}")
    _write_stdout_json({})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
