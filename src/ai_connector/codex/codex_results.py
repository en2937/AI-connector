"""从 Codex 最终回复提取文本摘要和待审计的本地附件引用。"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

_SUMMARY = re.compile(r"(?m)^\s*📋\s*\*\*任务摘要\*\*\s*\n")
_LINK = re.compile(r"!?\[[^\]\r\n]*\]\((?:<([^>\r\n]+)>|([^()\r\n]+))\)")


def turn_event_id(thread_id: str, turn_id: str) -> str:
    """为同一原生线程和轮次生成跨进程稳定的终态流水 ID。"""
    key = f"ai-connector:codex:turn:{uuid.UUID(thread_id)}:{uuid.UUID(turn_id)}"
    return f"evt_codex_turn_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex}"


def result_content(reply: str, workspace: str) -> tuple[str, str, list[dict[str, str]]]:
    """摘要优先采用约定区块，附件只取最终回复中显式链接的本地路径。"""
    markers = list(_SUMMARY.finditer(reply))
    summary = reply[markers[-1].end():] if markers else reply
    summary = summary.strip()[:500] or "Codex 轮次已完成。"
    brief = summary.splitlines()[0][:40]
    paths: list[dict[str, str]] = []
    seen: set[str] = set()
    for match in _LINK.finditer(reply):
        raw = (match[1] or match[2]).strip()
        if raw.lower().startswith("file:"):
            try:
                url = urlsplit(raw)
            except ValueError:
                continue
            if url.netloc or url.query or url.fragment:
                continue
            raw = url.path
        raw = unquote(raw)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:[/\\]", raw):
            raw = raw[1:]
        if (not raw or any(ord(char) < 32 for char in raw) or raw.startswith(("//", "\\\\", "#"))
                or ":" in (raw[2:] if re.match(r"^[A-Za-z]:[/\\]", raw) else raw)):
            continue
        path = Path(raw)
        if path.anchor and not path.is_absolute():
            continue
        candidate = str(Path(workspace) / path)
        if len(candidate) > 1024:
            continue
        key = os.path.normcase(candidate)
        if key not in seen:
            seen.add(key)
            paths.append({"path": candidate})
        if len(paths) == 3:
            break
    return summary, brief, paths
