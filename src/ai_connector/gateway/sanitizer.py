"""本地隐私脱敏引擎（Local-First Privacy Sanitizer）。

在任何事件或审批载荷离开本地进程发往飞书等第三方通道前，执行强正则密钥抹除、
本机用户路径折叠与代码正文/堆栈裁剪，确保源码全文、密钥明文与敏感日志永不外泄。
"""

from __future__ import annotations

import json
import re
from typing import Any

PRIVACY_MODE_STRICT = "strict"
PRIVACY_MODE_BLIND = "blind"
PRIVACY_MODE_DEBUG = "debug"
ALLOWED_PRIVACY_MODES = frozenset(
    {PRIVACY_MODE_STRICT, PRIVACY_MODE_BLIND, PRIVACY_MODE_DEBUG}
)

_MAX_STRICT_SUMMARY_CHARS = 400
_TRUNCATED_SUFFIX = "\n...（内容过长已截断）"

# 1. PEM 私钥块脱敏
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)

# 2. 常见云厂商 / LLM / Git / IM 密钥前缀
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-ant-[A-Za-z0-9_-]{8,}"
    r"|sk-[A-Za-z0-9_-]{12,}"
    r"|ghp_[A-Za-z0-9]{16,}"
    r"|gho_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|cli_[A-Za-z0-9]{8,}"
    r")\b"
)

# 3. Authorization / Bearer 凭据
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")

# 4. 带认证信息的 URL（保留协议与主机，隐藏 user:pass）
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+:[^\s/@]+)@")

# 5. 常见环境变量或键=值敏感赋值（支持 = 与 :）
_KV_SECRET_RE = re.compile(
    r"(?i)(\b[A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET_KEY|APP_SECRET|CLIENT_SECRET|PRIVATE_KEY|AUTH_TOKEN|ACCESS_TOKEN|PASSWORD|PASSWD|SECRET|TOKEN)\b\s*[:=]\s*)"
    r"(['\"]?)([^\s'\",;}{]+)\2"
)

# 6. 家目录路径脱敏（避免泄露本机用户名）
_WIN_HOME_RE = re.compile(
    r"""[A-Z]:[\\/]Users[\\/][^\\/:\s"']+"""
    r"""(?:(?: +[^\\/:\s"']+)+(?=[\\/"']|$))?""",
    re.IGNORECASE,
)
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s\"']+")

# 7. 代码编辑类工具（strict 模式下严禁外发源码正文与 Diff）
_CODE_EDIT_TOOLS = frozenset(
    {
        "Write",
        "Edit",
        "MultiEdit",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
_CODE_CONTENT_KEYS = frozenset(
    {
        "content",
        "Content",
        "Replacement",
        "Target",
        "TargetContent",
        "ReplacementContent",
        "old_str",
        "new_str",
        "Edits",
        "ReplacementChunks",
        "CodeContent",
    }
)
_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "app_secret",
        "client_secret",
        "password",
        "passwd",
        "token",
        "auth_token",
        "access_token",
        "access_key",
        "secret_key",
        "private_key",
        "authorization",
    }
)


def _is_sensitive_field(key: str) -> bool:
    """识别带命名空间或驼峰前缀的凭据字段，保留 token_count 等指标。"""
    key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    normalized = re.sub(r"[-.\s]+", "_", key).lower()
    return any(
        normalized == name or normalized.endswith("_" + name)
        for name in _SENSITIVE_FIELD_NAMES
    )


def _redact_json_fields(text: str) -> str:
    """事件摘要和 debug 卡片可能已序列化为 JSON，按字段整体隐藏敏感值。"""
    changed = False

    def mask(fields: dict[str, Any]) -> dict[str, Any]:
        nonlocal changed
        for key in fields:
            if _is_sensitive_field(key):
                fields[key] = "[REDACTED_SECRET]"
                changed = True
        return fields

    try:
        obj = json.loads(text, object_hook=mask)
    except (ValueError, RecursionError):
        return text
    return json.dumps(obj, ensure_ascii=False) if changed else text


def _clamp_with_suffix(text: str, max_chars: int = _MAX_STRICT_SUMMARY_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cut = max(1, max_chars - len(_TRUNCATED_SUFFIX))
    return cleaned[:cut] + _TRUNCATED_SUFFIX


def redact_secrets(text: str) -> str:
    """对任意文本执行强正则脱敏，抹除私钥、Token、密码及带凭据 URL。"""
    if not text:
        return ""
    if text.lstrip().startswith(("{", "[")):
        text = _redact_json_fields(text)
    result = _PEM_PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    result = _URL_CRED_RE.sub(r"\1[REDACTED_CRED]@", result)
    result = _BEARER_RE.sub("Bearer [REDACTED_TOKEN]", result)
    result = _KNOWN_TOKEN_RE.sub("[REDACTED_SECRET]", result)
    result = _KV_SECRET_RE.sub(r"\1\2[REDACTED_SECRET]\2", result)
    return result


def redact_path(path: str) -> str:
    """将 Windows 与 POSIX 家目录前缀折叠为 `~`，避免暴露本机用户名。"""
    if not path:
        return ""
    result = _WIN_HOME_RE.sub("~", path)
    result = _POSIX_HOME_RE.sub("~", result)
    return result


def _sanitize_value(value: Any, *, max_str_len: int = 160) -> Any:
    """递归脱敏 JSON 值：抹除敏感键名、密钥字面量与超长正文。"""
    if isinstance(value, str):
        cleaned = redact_path(redact_secrets(value))
        if len(cleaned) > max_str_len:
            return f"<文本已省略: {len(value)} 字符>"
        return cleaned
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str in _CODE_CONTENT_KEYS:
                size_hint = len(v) if isinstance(v, (str, list, dict)) else "N/A"
                sanitized[key_str] = f"<源码/Diff 已隐藏: {size_hint}>"
            elif _is_sensitive_field(key_str):
                sanitized[key_str] = "[REDACTED_SECRET]"
            else:
                sanitized[key_str] = _sanitize_value(v, max_str_len=max_str_len)
        return sanitized
    if isinstance(value, list):
        if len(value) > 8:
            return [
                _sanitize_value(item, max_str_len=max_str_len) for item in value[:5]
            ] + [f"...（共 {len(value)} 项已折叠）"]
        return [_sanitize_value(item, max_str_len=max_str_len) for item in value]
    return value


def summarize_tool_input_strict(
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    command_preview: str | None = None,
) -> str:
    """在 strict 模式下生成脱敏后的工具摘要，严禁外发源码正文或完整 Diff。"""
    if isinstance(command_preview, str) and command_preview.strip():
        cleaned = redact_path(redact_secrets(command_preview))
        return _clamp_with_suffix(cleaned, _MAX_STRICT_SUMMARY_CHARS)

    if tool_name in _CODE_EDIT_TOOLS:
        raw_path = str(
            tool_input.get("file_path")
            or tool_input.get("path")
            or tool_input.get("Path")
            or tool_input.get("TargetFile")
            or "<未指定文件>"
        )
        safe_path = redact_path(redact_secrets(raw_path))
        present_fields = [k for k in tool_input.keys() if k in _CODE_CONTENT_KEYS]
        total_chars = 0
        for key in present_fields:
            val = tool_input[key]
            if isinstance(val, str):
                total_chars += len(val)
            elif isinstance(val, list):
                total_chars += len(json.dumps(val, ensure_ascii=False))
        fields_desc = ", ".join(present_fields) if present_fields else "元数据"
        summary = (
            f"目标文件: {safe_path}\n"
            f"变更字段: {fields_desc}（约 {total_chars} 字符；strict 模式已隐藏源码与 Diff 正文）"
        )
        return _clamp_with_suffix(summary, _MAX_STRICT_SUMMARY_CHARS)

    cmd = tool_input.get("command") or tool_input.get("CommandLine") or tool_input.get("cmd")
    if isinstance(cmd, str) and cmd.strip():
        cleaned = redact_path(redact_secrets(cmd))
        return _clamp_with_suffix(cleaned, _MAX_STRICT_SUMMARY_CHARS)

    sanitized_obj = _sanitize_value(tool_input)
    serialized = json.dumps(sanitized_obj, ensure_ascii=False, indent=2)
    return _clamp_with_suffix(serialized, _MAX_STRICT_SUMMARY_CHARS)


def sanitize_event_summary_strict(summary: str) -> str:
    """在 strict 模式下脱敏事件摘要并折叠多行 Python/CUDA Traceback。"""
    if not summary:
        return ""
    cleaned = redact_path(redact_secrets(summary)).strip()
    if "Traceback (most recent call last):" in cleaned:
        lines = [line.rstrip() for line in cleaned.splitlines() if line.strip()]
        if len(lines) > 4:
            folded = "\n".join([lines[0], "...（中间堆栈已折叠）", *lines[-3:]])
            return _clamp_with_suffix(folded, _MAX_STRICT_SUMMARY_CHARS)
    return _clamp_with_suffix(cleaned, _MAX_STRICT_SUMMARY_CHARS)


def build_detail_url(base_url: str, *, kind: str, item_id: str) -> str | None:
    """根据配置的本机/Tailscale Web 基础地址拼接只读详情页链接。"""
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        return None
    return f"{cleaned}/ui/{kind}/{item_id}"
