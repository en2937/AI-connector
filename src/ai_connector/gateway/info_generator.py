"""双层信息生成器：同步产出 <=40 字 voice_brief 与完整交互卡片详情载荷。

遵循 AGENTS.md 第 4 节的摘要要求。短文本摘要最多 40 字，生成前先脱敏，
大段代码 Diff 或长报错堆栈须压缩成可在卡片上快速扫读的文字。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ai_connector.config import SemanticConfig
from ai_connector.gateway.risk_engine import RiskAssessment
from ai_connector.gateway.sanitizer import (
    ALLOWED_PRIVACY_MODES,
    PRIVACY_MODE_BLIND,
    PRIVACY_MODE_STRICT,
    build_detail_url,
    redact_path,
    redact_secrets,
    sanitize_event_summary_strict,
    summarize_tool_input_strict,
)
from ai_connector.protocol import MAX_VOICE_BRIEF_CHARS, AgentState, RiskLevel
from ai_connector.storage import DecisionRecord

STATE_TO_CARD_TEMPLATE: dict[AgentState, str] = {
    AgentState.RUNNING: "blue",
    AgentState.DONE: "green",
    AgentState.NEED_APPROVAL: "orange",
    AgentState.ERROR: "red",
}

_STATE_TITLES: dict[AgentState, str] = {
    AgentState.RUNNING: "任务运行中",
    AgentState.DONE: "任务已完成",
    AgentState.NEED_APPROVAL: "需要人工审批 (L3)",
    AgentState.ERROR: "异常中断 / Fail-Closed",
}

# 统一来源展示名称映射（用于同一群聊内一眼区分 Antigravity / DeepSeek Harness / Claude Code 等来源）
SOURCE_DISPLAY_LABELS: dict[str, str] = {
    "antigravity_hook": "Antigravity",
    "deepseek_harness_hook": "DeepSeek Harness",
    "claude_code_hook": "Claude Code",
    "mcp_server": "MCP",
    "cli_probe": "科研探针",
    "pytorch_sdk": "科研探针",
    "gateway": "Gateway",
    "relay": "Relay",
    "hardware": "微硬件",
    "agent_delegation": "Agent 委派",
    "codex_hook": "Codex",
    "codex_app_server": "Codex",
}

# 以“任务完成/异常”交互形态推送的 Hook 来源（Antigravity 与 DeepSeek Harness）。
# 这些来源的终态事件卡片支持直接回复卡片续跑同一会话，因此统一渲染为
# task_result 交互并附带回复提示；Claude Code 等其他来源保持原有事件卡片形态。
TASK_RESULT_EVENT_SOURCES: frozenset[str] = frozenset(
    {"antigravity_hook", "deepseek_harness_hook"}
)


def is_task_result_event(source: str | None, event_type: str | None) -> bool:
    """判断事件是否应渲染为可续聊的 task_result 完成/异常卡片。"""
    return (
        (source or "").strip() in TASK_RESULT_EVENT_SOURCES
        and (event_type or "").strip() in {"task_completed", "agent_error"}
    )


def format_source_label(source: str | None) -> str:
    """将协议 source_kind 映射为面向飞书卡片的简明来源标签。"""
    raw = (source or "").strip()
    if not raw:
        return "未知来源"
    return SOURCE_DISPLAY_LABELS.get(raw, raw)


def _format_source_detail_value(source: str | None) -> str:
    """构造卡片详情区的来源字段文本，同时保留友好标签与原始标识。"""
    raw = (source or "").strip()
    label = format_source_label(raw)
    if not raw or label == raw:
        return label
    return f"{label} ({raw})"


def _agent_route_fields(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """从任务/审批上下文中提取 Agent 标签字段（[from → to] / [agent] / 任务树）。"""
    if not isinstance(payload, dict):
        return []
    fields: list[tuple[str, str]] = []
    from_agent = payload.get("from_agent")
    to_agent = payload.get("to_agent")
    if isinstance(from_agent, str) and from_agent.strip() and isinstance(to_agent, str) and to_agent.strip():
        fields.append(("Agent 路由", f"[{from_agent.strip()} → {to_agent.strip()}]"))
    agent_id = payload.get("agent_id")
    if isinstance(agent_id, str) and agent_id.strip():
        fields.append(("Agent", f"[{agent_id.strip()}]"))
    task_id = payload.get("task_id")
    if isinstance(task_id, str) and task_id.strip():
        depth = payload.get("depth")
        root_task = payload.get("root_task_id")
        parent_task = payload.get("parent_task_id")
        tree_bits = [f"task={task_id.strip()}"]
        if isinstance(root_task, str) and root_task.strip():
            tree_bits.append(f"root={root_task.strip()}")
        if isinstance(parent_task, str) and parent_task.strip():
            tree_bits.append(f"parent={parent_task.strip()}")
        if isinstance(depth, int) and not isinstance(depth, bool):
            tree_bits.append(f"depth={depth}")
        fields.append(("任务树", " · ".join(tree_bits)))
    return fields


_WHITESPACE_RE = re.compile(r"\s+")
_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_MAX_DETAIL_TEXT_CHARS = 1500
_MAX_EXTRACTED_SUMMARY_CHARS = 350
_MAX_LLM_CONTEXT_CHARS = 1200
_MAX_LLM_RESPONSE_BYTES = 65536
_LLM_PROVIDERS = frozenset({"ollama", "openai_compatible"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SYSTEM_PROMPT_VOICE_BRIEF = (
    "你是科研 Agent 中枢的文字摘要压缩器。"
    "请将给定的脱敏事件、报错堆栈、命令或审批上下文压缩为不超过 40 个字符的中文短句，"
    "便于在飞书卡片上快速阅读。仅输出摘要正文，不要换行、不要引号、不要 Markdown 格式、不要解释。"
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


def extract_task_summary(
    reply_text: str,
    *,
    max_chars: int = _MAX_EXTRACTED_SUMMARY_CHARS,
) -> str | None:
    """从 Agent 回复正文中提取 `📋 **任务摘要**` 块，忽略围栏代码块中的模板示例。"""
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
                break
            if in_quote and body_line.strip() and not body_line.lstrip().startswith(">"):
                break
            collected.append(body_line)
            idx += 1

        normalized_lines: list[str] = []
        for item in collected:
            ln = item
            if in_quote or ln.lstrip().startswith(">"):
                ln = _BLOCKQUOTE_PREFIX_RE.sub("", ln, count=1)
            ln = ln.replace("```", "'''").rstrip()
            normalized_lines.append(ln)

        while normalized_lines and not normalized_lines[0].strip():
            normalized_lines.pop(0)
        while normalized_lines and not normalized_lines[-1].strip():
            normalized_lines.pop()

        if normalized_lines:
            joined = re.sub(r"\n{3,}", "\n\n", "\n".join(normalized_lines).strip())
            if joined:
                candidates.append(joined)

    if not candidates:
        return None

    selected = candidates[-1]
    if len(selected) > max_chars:
        if max_chars <= 12:
            return selected[:max_chars]
        return selected[: max_chars - 10] + "\n...（已截断）"
    return selected


def clamp_voice_brief(text: str, max_chars: int = MAX_VOICE_BRIEF_CHARS) -> str:
    """折叠空白并硬性截断文本，确保长度满足 1 <= len <= min(max_chars, 40)。"""
    limit = max(1, min(max_chars, MAX_VOICE_BRIEF_CHARS))
    normalized = _WHITESPACE_RE.sub(" ", (text or "")).strip()
    if not normalized:
        normalized = "待确认操作，请查看详情。"
    if len(normalized) <= limit:
        return normalized
    if limit == 1:
        return normalized[:1]
    return normalized[: limit - 1] + "…"


def _truncate_detail(text: str, max_chars: int = _MAX_DETAIL_TEXT_CHARS) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 24] + "\n...（内容过长已截断）"


def _resolve_llm_request(
    *,
    provider: str,
    endpoint: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    api_key: str,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """根据 provider 与 endpoint 规范构造请求 URL、请求头与 JSON 载荷。"""
    base = endpoint.strip().rstrip("/")
    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    if provider == "openai_compatible":
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": 80,
            "stream": False,
        }
        return url, headers, payload

    # ollama: 兼容 /v1（OpenAI 兼容端点）、/api/generate 与默认 /api/chat
    if base.endswith("/v1") or base.endswith("/v1/chat/completions"):
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": 80,
            "stream": False,
        }
        return url, headers, payload

    if base.endswith("/api/generate"):
        payload = {
            "model": model,
            "system": system_prompt,
            "prompt": user_prompt,
            "stream": False,
            "options": {"temperature": 0.1, "num_predict": 80},
        }
        return base, headers, payload

    url = base if base.endswith("/api/chat") else f"{base}/api/chat"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "options": {"temperature": 0.1, "num_predict": 80},
    }
    return url, headers, payload


def _extract_llm_text(payload: Any) -> str | None:
    """从 OpenAI 兼容或 Ollama 响应 JSON 中提取纯文本摘要。"""
    if not isinstance(payload, dict):
        return None

    raw_text: str | None = None
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                raw_text = msg["content"]
            elif isinstance(first.get("text"), str):
                raw_text = first["text"]

    if raw_text is None:
        msg = payload.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            raw_text = msg["content"]
        elif isinstance(payload.get("response"), str):
            raw_text = payload["response"]

    if not isinstance(raw_text, str):
        return None

    cleaned = _THINK_BLOCK_RE.sub(" ", raw_text)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None

    # 剥离首尾成对引号与常见 Markdown 包裹符
    for left, right in (
        ('"', '"'),
        ("'", "'"),
        ("“", "”"),
        ("`", "`"),
        ("**", "**"),
    ):
        while (
            len(cleaned) > len(left) + len(right)
            and cleaned.startswith(left)
            and cleaned.endswith(right)
        ):
            cleaned = cleaned[len(left) : len(cleaned) - len(right)].strip()

    cleaned = cleaned.replace("**", "").replace("`", "").strip()
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned or None


@dataclass(frozen=True)
class CardDetailPayload:
    """用于渲染移动端 / 飞书交互卡片的结构化详情载荷。"""

    title: str
    subtitle: str
    state: AgentState
    header_template: str
    voice_brief: str
    approval_id: str | None
    plan_hash: str | None
    plan_hash_short: str | None
    session_id: str
    source: str
    risk_level: str | None
    risk_reason: str | None
    tool_name: str | None
    command_or_summary: str
    detail_fields: tuple[tuple[str, str], ...]
    options: tuple[str, ...]
    timeout_seconds: int | None
    expires_at: str | None
    status_note: str | None = None
    privacy_mode: str = PRIVACY_MODE_STRICT
    detail_url: str | None = None
    interaction_kind: str = "tool_approval"
    embedded_images: tuple[tuple[str, str], ...] = ()
    attachment_notes: tuple[str, ...] = ()
    reply_hint: str | None = None


@dataclass(frozen=True)
class DualLayerPayload:
    """双层语义压缩输出：音频短摘要 + 卡片完整详情。"""

    state: AgentState
    voice_brief: str
    card_payload: CardDetailPayload


class DualLayerInfoGenerator:
    """双层信息生成器（支持规则压缩、本地隐私脱敏并确保 40 字硬性边界）。"""

    def __init__(
        self,
        config: SemanticConfig,
        *,
        privacy_mode: str = PRIVACY_MODE_STRICT,
        detail_web_base_url: str = "",
    ) -> None:
        if privacy_mode not in ALLOWED_PRIVACY_MODES:
            raise ValueError(f"非法的 privacy_mode: {privacy_mode!r}")
        self._config = config
        self._max_chars = min(config.max_voice_brief_chars, MAX_VOICE_BRIEF_CHARS)
        self._privacy_mode = privacy_mode
        self._detail_web_base_url = detail_web_base_url.strip().rstrip("/")

    def _invoke_semantic_llm(
        self,
        *,
        scene: str,
        sanitized_context: str,
    ) -> str | None:
        """在非 blind 模式下调用本地/兼容 LLM 将脱敏上下文压成 <=40 字短文本摘要。

        任何网络错误、超时、非 200 响应或解析异常均静默返回 `None`，由调用方无缝回退至
        `rule_based` 规则生成器，绝不阻断审批流程。
        """
        if self._privacy_mode == PRIVACY_MODE_BLIND:
            return None
        if self._config.provider not in _LLM_PROVIDERS:
            return None

        safe_ctx = redact_path(redact_secrets(sanitized_context or "")).strip()
        if not safe_ctx:
            return None
        if len(safe_ctx) > _MAX_LLM_CONTEXT_CHARS:
            safe_ctx = safe_ctx[:_MAX_LLM_CONTEXT_CHARS] + "\n...(已截断)"

        endpoint = (self._config.endpoint or "").strip()
        parsed_ep = urlparse(endpoint)
        if parsed_ep.scheme not in {"http", "https"} or not parsed_ep.netloc:
            return None

        api_key = os.environ.get(self._config.api_key_env, "").strip()
        user_prompt = (
            f"场景: {scene}\n"
            f"请输出不超过 {self._max_chars} 字、便于阅读的中文摘要：\n"
            f"{safe_ctx}"
        )
        url, headers, body = _resolve_llm_request(
            provider=self._config.provider,
            endpoint=endpoint,
            model=self._config.model,
            system_prompt=_SYSTEM_PROMPT_VOICE_BRIEF,
            user_prompt=user_prompt,
            api_key=api_key,
        )
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url=url, data=raw_body, headers=headers, method="POST")
        timeout = max(0.1, min(float(self._config.timeout_seconds), 30.0))
        host = (parsed_ep.hostname or "").lower()

        try:
            if host in _LOOPBACK_HOSTS:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                resp_cm = opener.open(req, timeout=timeout)
            else:
                resp_cm = urllib.request.urlopen(req, timeout=timeout)

            with resp_cm as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                if status != 200:
                    return None
                resp_bytes = resp.read(_MAX_LLM_RESPONSE_BYTES + 1)
                if len(resp_bytes) > _MAX_LLM_RESPONSE_BYTES:
                    resp_bytes = resp_bytes[:_MAX_LLM_RESPONSE_BYTES]
            parsed = json.loads(resp_bytes.decode("utf-8"))
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            http.client.HTTPException,
            OSError,
            ValueError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ):
            return None

        extracted = _extract_llm_text(parsed)
        if not extracted:
            return None
        safe_brief = redact_path(redact_secrets(extracted))
        return clamp_voice_brief(safe_brief, self._max_chars)

    def _build_approval_voice_brief(
        self,
        *,
        tool_name: str,
        tool_input: dict[str, Any],
        existing_voice_brief: str | None,
    ) -> str:
        if isinstance(existing_voice_brief, str) and existing_voice_brief.strip():
            return clamp_voice_brief(existing_voice_brief, self._max_chars)

        cmd = str(
            tool_input.get("command")
            or tool_input.get("CommandLine")
            or tool_input.get("cmd")
            or ""
        ).strip()
        lower_cmd = cmd.lower()
        if "rm -rf" in lower_cmd or "rm -r" in lower_cmd:
            raw = "请求执行删除命令，是否批准？"
        elif "git push" in lower_cmd:
            raw = "请求推送代码至远程仓库，是否批准？"
        elif "scancel" in lower_cmd or tool_name == "slurm_submit":
            raw = "请求变更 SLURM 集群作业，是否批准？"
        elif tool_name in {
            "Write",
            "Edit",
            "MultiEdit",
            "write_file",
            "edit_file",
            "replace_file_content",
            "multi_replace_file_content",
        }:
            path_val = str(
                tool_input.get("file_path")
                or tool_input.get("path")
                or tool_input.get("Path")
                or tool_input.get("TargetFile")
                or "核心文件"
            )
            short_name = path_val.replace("\\", "/").rsplit("/", 1)[-1]
            raw = f"请求修改 {short_name}，是否批准？"
        elif tool_name == "call_mcp_tool":
            raw_srv = str(
                tool_input.get("ServerName")
                or tool_input.get("server_name")
                or tool_input.get("serverName")
                or ""
            ).strip().strip('"')
            raw_tool = str(
                tool_input.get("ToolName")
                or tool_input.get("tool_name")
                or tool_input.get("toolName")
                or ""
            ).strip().strip('"')
            target = f"{raw_srv}/{raw_tool}" if (raw_srv and raw_tool) else (raw_tool or raw_srv or "MCP")
            raw = f"请求调用 MCP 工具 {target}，是否批准？"
        elif tool_name in {"request_human_decision", "request_remote_decision"}:
            raw = "Agent 请求人工确认决策，请查看。"
        else:
            raw = f"请求执行 {tool_name} 操作，是否批准？"

        return clamp_voice_brief(raw, self._max_chars)

    def _build_event_voice_brief(
        self,
        *,
        event_type: str,
        state: AgentState,
        voice_brief: str | None,
        summary: str | None,
    ) -> str:
        if isinstance(voice_brief, str) and voice_brief.strip():
            return clamp_voice_brief(voice_brief, self._max_chars)

        presets = {
            "gpu_oom": "检测到 GPU 显存溢出，任务已中断。",
            "loss_nan": "训练出现 Loss NaN，请立即检查。",
            "task_completed": "科研任务已完成，请查看结果。",
            "metric_high": "验证集指标刷新最优记录！",
            "slurm_state_changed": "SLURM 作业状态发生变更。",
            "session_started": "后台科研会话已启动。",
            "agent_error": "Agent 执行出现异常中断。",
        }
        raw = presets.get(event_type)
        if not raw:
            if summary and summary.strip():
                raw = summary.strip()
            else:
                raw = f"{_STATE_TITLES[state]}：{event_type}"
        return clamp_voice_brief(raw, self._max_chars)

    def generate_for_approval(
        self,
        *,
        approval_id: str,
        session_id: str,
        source: str,
        tool_name: str,
        tool_input: dict[str, Any],
        plan_hash: str,
        assessment: RiskAssessment,
        timeout_seconds: int,
        expires_at: str | None = None,
        context: dict[str, Any] | None = None,
        existing_voice_brief: str | None = None,
    ) -> DualLayerPayload:
        """为审批请求生成双层负载（voice_brief <= 40 字 + 按 privacy_mode 脱敏后的卡片上下文）。"""
        ctx = context or {}
        source_label = format_source_label(source)
        raw_kind = str(ctx.get("interaction_kind") or "tool_approval").strip()
        interaction_kind = (
            raw_kind
            if raw_kind in {"tool_approval", "ask_question", "task_followup"}
            else "tool_approval"
        )
        if interaction_kind == "ask_question":
            state = AgentState.NEED_APPROVAL
            card_title = "AI-connector · 需要人工判断"
            card_subtitle = f"[{source_label}] 问题单 {approval_id} · {timeout_seconds}s 内可远程回答"
            status_note = "请点击选项按钮或直接回复本卡片输入自定义答案"
            if approval_id.startswith("apr_codex_async_"):
                status_note = "点选或回复本卡片。收齐后提交到原对话，桌面忙时排队续聊。"
            risk_reason_val: str | None = None
        elif interaction_kind == "task_followup":
            is_task_err = str(ctx.get("task_state") or "") == AgentState.ERROR.value
            state = AgentState.ERROR if is_task_err else AgentState.DONE
            card_title = (
                "AI-connector · 任务异常终止"
                if is_task_err
                else "AI-connector · 任务已完成"
            )
            card_subtitle = f"[{source_label}] 完成反馈 {approval_id} · {timeout_seconds}s 内可直接回复指导下一步"
            status_note = "直接回复本卡片消息即可驱动 Agent 继续下一步，或点击按钮结束本轮"
            risk_reason_val = None
        else:
            state = (
                AgentState.NEED_APPROVAL
                if assessment.risk_level == RiskLevel.L3
                else AgentState.RUNNING
            )
            card_title = f"AI-connector · {_STATE_TITLES[state]}"
            card_subtitle = f"[{source_label}] 审批单 {approval_id} · 超时 {timeout_seconds}s Fail-Closed"
            status_note = "等待人类拍板中（超时或网络异常将自动拒绝执行）"
            risk_reason_val = redact_secrets(assessment.reason)

        detail_url = build_detail_url(
            self._detail_web_base_url,
            kind="approvals",
            item_id=approval_id,
        )
        short_hash = plan_hash[:19] + "…" if len(plan_hash) > 20 else plan_hash

        if self._privacy_mode == PRIVACY_MODE_BLIND:
            blind_brief = clamp_voice_brief(
                f"收到 {assessment.risk_level.value} 审批请求，请在本机详情页确认。",
                self._max_chars,
            )
            blind_fields: tuple[tuple[str, str], ...] = (
                ("来源", source_label),
                ("审批单 ID", approval_id),
                ("风险等级", assessment.risk_level.value),
                ("隐私模式", "BLIND（零明文盲推）"),
            )
            blind_fields = blind_fields + tuple(_agent_route_fields(ctx))
            card = CardDetailPayload(
                title=card_title,
                subtitle=card_subtitle,
                state=state,
                header_template=STATE_TO_CARD_TEMPLATE[state],
                voice_brief=blind_brief,
                approval_id=approval_id,
                plan_hash=plan_hash,
                plan_hash_short=short_hash,
                session_id=session_id,
                source=source,
                risk_level=assessment.risk_level.value,
                risk_reason=None,
                tool_name=None,
                command_or_summary="[blind 模式已隐藏命令、路径与参数，请通过本机或 Tailscale 详情页核对]",
                detail_fields=blind_fields,
                options=(),
                timeout_seconds=timeout_seconds,
                expires_at=expires_at,
                status_note=status_note,
                privacy_mode=self._privacy_mode,
                detail_url=detail_url,
                interaction_kind=interaction_kind,
            )
            return DualLayerPayload(state=state, voice_brief=blind_brief, card_payload=card)

        cmd_preview = (
            ctx.get("command_preview")
            if isinstance(ctx.get("command_preview"), str)
            else None
        )
        strict_preview = summarize_tool_input_strict(
            tool_name,
            tool_input,
            command_preview=cmd_preview,
        )
        if self._privacy_mode == PRIVACY_MODE_STRICT:
            command_or_summary = strict_preview
        else:
            # debug 模式保留完整结构化细节，但仍强制抹除密钥明文
            if isinstance(ctx.get("command_preview"), str) and ctx["command_preview"].strip():
                detail_body = ctx["command_preview"]
            elif isinstance(tool_input.get("command"), str):
                detail_body = tool_input["command"]
            elif isinstance(tool_input.get("CommandLine"), str):
                detail_body = tool_input["CommandLine"]
            else:
                detail_body = json.dumps(tool_input, ensure_ascii=False, indent=2)
            command_or_summary = _truncate_detail(redact_secrets(detail_body))

        raw_options = ctx.get("options")
        options: tuple[str, ...] = (
            tuple(
                redact_secrets(str(item))
                for item in raw_options
                if str(item).strip()
            )
            if isinstance(raw_options, list)
            else ()
        )

        needs_llm = (
            self._config.provider in _LLM_PROVIDERS
            and (
                not isinstance(existing_voice_brief, str)
                or not existing_voice_brief.strip()
                or len(existing_voice_brief.strip()) > self._max_chars
            )
        )
        llm_brief: str | None = None
        if needs_llm:
            # 无论 strict 还是 debug，发往 LLM 的工具上下文统一使用脱敏摘要，严禁外传源码/密钥
            llm_lines = [
                f"交互类型: {interaction_kind}",
                f"工具: {tool_name}",
                f"风险级别: {assessment.risk_level.value}",
            ]
            if risk_reason_val:
                llm_lines.append(f"风险原因: {risk_reason_val}")
            if isinstance(existing_voice_brief, str) and existing_voice_brief.strip():
                llm_lines.append(
                    f"原始摘要: {redact_path(redact_secrets(existing_voice_brief.strip()))}"
                )
            llm_lines.append(f"操作内容:\n{strict_preview}")
            if options:
                llm_lines.append("可选预案: " + " | ".join(options[:4]))
            llm_brief = self._invoke_semantic_llm(
                scene=f"approval:{interaction_kind}",
                sanitized_context="\n".join(llm_lines),
            )

        if llm_brief is not None:
            voice_brief = llm_brief
        else:
            raw_brief = self._build_approval_voice_brief(
                tool_name=tool_name,
                tool_input=tool_input,
                existing_voice_brief=existing_voice_brief,
            )
            voice_brief = clamp_voice_brief(redact_secrets(raw_brief), self._max_chars)

        fields: list[tuple[str, str]] = [
            ("会话 ID", session_id),
            ("来源", _format_source_detail_value(source)),
            ("工具", tool_name),
            ("风险等级", f"{assessment.risk_level.value} ({assessment.matched_rule})"),
        ]
        if isinstance(ctx.get("host"), str) and ctx["host"]:
            fields.append(("宿主机", redact_secrets(ctx["host"])))
        if isinstance(ctx.get("cwd"), str) and ctx["cwd"]:
            cwd_val = (
                redact_path(redact_secrets(ctx["cwd"]))
                if self._privacy_mode == PRIVACY_MODE_STRICT
                else redact_secrets(ctx["cwd"])
            )
            fields.append(("工作目录", cwd_val))
        if isinstance(ctx.get("job_id"), str) and ctx["job_id"]:
            fields.append(("SLURM Job", redact_secrets(ctx["job_id"])))
        fields.extend(_agent_route_fields(ctx))

        card = CardDetailPayload(
            title=card_title,
            subtitle=card_subtitle,
            state=state,
            header_template=STATE_TO_CARD_TEMPLATE[state],
            voice_brief=voice_brief,
            approval_id=approval_id,
            plan_hash=plan_hash,
            plan_hash_short=short_hash,
            session_id=session_id,
            source=source,
            risk_level=assessment.risk_level.value,
            risk_reason=risk_reason_val,
            tool_name=tool_name,
            command_or_summary=command_or_summary,
            detail_fields=tuple(fields),
            options=options,
            timeout_seconds=timeout_seconds,
            expires_at=expires_at,
            status_note=status_note,
            privacy_mode=self._privacy_mode,
            detail_url=detail_url,
            interaction_kind=interaction_kind,
        )
        return DualLayerPayload(state=state, voice_brief=voice_brief, card_payload=card)

    def generate_for_event(
        self,
        *,
        event_id: str,
        session_id: str,
        source: str,
        event_type: str,
        state: AgentState,
        severity: str,
        voice_brief: str | None = None,
        summary: str | None = None,
        metrics: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        verified_codex_result: bool = False,
    ) -> DualLayerPayload:
        """为状态/实验监控事件生成双层负载（按 privacy_mode 执行脱敏）。"""
        source_label = format_source_label(source)
        is_task_result = is_task_result_event(source, event_type)
        is_codex_task = source == "agent_delegation" and (metadata or {}).get("to_agent") == "codex"
        if is_codex_task:
            source_label = "Codex"
            is_task_result = bool((metadata or {}).get("codex_thread_id")) and event_type in {
                "task_completed", "task_failed", "task_cancelled", "task_timeout"
            }
        elif source == "codex_hook" and verified_codex_result:
            # 只有适配器核对过的桌面终态才显示续聊提示，不接受外部事件自报可续聊。
            is_task_result = event_type in {"task_completed", "task_failed", "task_cancelled"}
        interaction_kind = "task_result" if is_task_result else "tool_approval"
        reply_hint = (
            "💬 *直接回复本卡片消息，即可在同一对话中继续下发后续任务（无 300 秒超时限制）。*"
            if is_task_result and session_id and session_id != "default"
            else None
        )
        if self._privacy_mode == PRIVACY_MODE_BLIND:
            blind_brief = clamp_voice_brief(
                f"收到状态事件（{state.value}），请在本机查看。",
                self._max_chars,
            )
            blind_fields: tuple[tuple[str, str], ...] = (
                ("来源", source_label),
                ("事件 ID", event_id),
                ("状态", state.value),
                ("严重程度", severity),
                ("隐私模式", "BLIND（零明文盲推）"),
            )
            blind_fields = blind_fields + tuple(_agent_route_fields(metadata or {}))
            blind_subtitle = f"[{source_label}] {event_id} · {severity.upper()}"
            if isinstance(metadata, dict):
                raw_from = metadata.get("from_agent")
                raw_to = metadata.get("to_agent")
                if isinstance(raw_from, str) and isinstance(raw_to, str):
                    blind_subtitle = (
                        f"[{source_label}] [{raw_from} → {raw_to}] {event_id} · {severity.upper()}"
                    )
            card = CardDetailPayload(
                title=f"AI-connector · {_STATE_TITLES[state]}",
                subtitle=blind_subtitle,
                state=state,
                header_template=STATE_TO_CARD_TEMPLATE[state],
                voice_brief=blind_brief,
                approval_id=None,
                plan_hash=None,
                plan_hash_short=None,
                session_id=session_id,
                source=source,
                risk_level=None,
                risk_reason=None,
                tool_name=None,
                command_or_summary="[blind 模式已隐藏事件摘要与实验指标]",
                detail_fields=blind_fields,
                options=(),
                timeout_seconds=None,
                expires_at=None,
                status_note=None,
                privacy_mode=self._privacy_mode,
                detail_url=None,
                interaction_kind=interaction_kind,
                reply_hint=reply_hint,
            )
            return DualLayerPayload(state=state, voice_brief=blind_brief, card_payload=card)

        raw_detail = (
            summary.strip()
            if isinstance(summary, str) and summary.strip()
            else f"{_STATE_TITLES[state]}：{event_type}"
        )
        strict_event_detail = sanitize_event_summary_strict(raw_detail)
        if self._privacy_mode == PRIVACY_MODE_STRICT:
            command_or_summary = strict_event_detail
        else:
            command_or_summary = _truncate_detail(redact_secrets(raw_detail))

        safe_metrics_str = ""
        if metrics:
            metrics_str = ", ".join(f"{k}={v}" for k, v in metrics.items())
            safe_metrics_str = _truncate_detail(redact_secrets(metrics_str), 300)

        needs_llm = (
            self._config.provider in _LLM_PROVIDERS
            and (
                not isinstance(voice_brief, str)
                or not voice_brief.strip()
                or len(voice_brief.strip()) > self._max_chars
            )
        )
        llm_brief: str | None = None
        if needs_llm:
            llm_lines = [
                f"事件类型: {event_type}",
                f"状态: {state.value}",
                f"严重程度: {severity}",
            ]
            if isinstance(voice_brief, str) and voice_brief.strip():
                llm_lines.append(
                    f"原始摘要: {redact_path(redact_secrets(voice_brief.strip()))}"
                )
            if strict_event_detail:
                llm_lines.append(f"事件详情:\n{strict_event_detail}")
            if safe_metrics_str:
                llm_lines.append(f"指标: {safe_metrics_str}")
            llm_brief = self._invoke_semantic_llm(
                scene=f"event:{event_type}",
                sanitized_context="\n".join(llm_lines),
            )

        if llm_brief is not None:
            brief = llm_brief
        else:
            raw_brief = self._build_event_voice_brief(
                event_type=event_type,
                state=state,
                voice_brief=voice_brief,
                summary=summary,
            )
            brief = clamp_voice_brief(redact_secrets(raw_brief), self._max_chars)
            if not (isinstance(summary, str) and summary.strip()):
                command_or_summary = brief

        fields: list[tuple[str, str]] = [
            ("事件 ID", event_id),
            ("会话 ID", session_id),
            ("来源", _format_source_detail_value(source)),
            ("事件类型", event_type),
            ("严重程度", severity),
        ]
        ws_display = ""
        if is_task_result and isinstance(metadata, dict):
            raw_pname = metadata.get("project_name")
            if isinstance(raw_pname, str) and raw_pname.strip():
                ws_display = redact_secrets(raw_pname.strip())
            else:
                ws_candidates: list[str] = []
                raw_ws_paths = metadata.get("workspace_paths")
                if isinstance(raw_ws_paths, list):
                    ws_candidates.extend(
                        item for item in raw_ws_paths if isinstance(item, str) and item.strip()
                    )
                if isinstance(metadata.get("cwd"), str) and metadata["cwd"].strip():
                    ws_candidates.append(metadata["cwd"].strip())
                raw_roots = metadata.get("allowed_roots")
                if isinstance(raw_roots, list):
                    ws_candidates.extend(
                        item for item in raw_roots if isinstance(item, str) and item.strip()
                    )
                for cand in ws_candidates:
                    name = Path(cand).name
                    if name:
                        ws_display = redact_secrets(name)
                        break
            if ws_display:
                fields.insert(2, ("工作区", ws_display))
        if safe_metrics_str:
            fields.append(("实验指标", safe_metrics_str))
        if metadata and isinstance(metadata.get("host"), str):
            fields.append(("宿主机", redact_secrets(metadata["host"])))
        if isinstance(metadata, dict):
            fields.extend(_agent_route_fields(metadata))

        if is_task_result:
            abnormal = event_type == "agent_error" or (
                (is_codex_task or source == "codex_hook") and state == AgentState.ERROR
            )
            card_title = (
                "AI-connector · 任务异常终止"
                if abnormal
                else "AI-connector · 任务已完成"
            )
            conv_tag = f"对话 {session_id[:8]}" if session_id else event_id
            route_label = ""
            if (
                isinstance(metadata, dict)
                and isinstance(metadata.get("from_agent"), str)
                and isinstance(metadata.get("to_agent"), str)
            ):
                route_label = f"[{metadata['from_agent']} → {metadata['to_agent']}] "
            card_subtitle = (
                f"[{source_label}] {route_label}工作区 {ws_display} · {conv_tag}"
                if ws_display
                else f"[{source_label}] {route_label}{conv_tag}"
            )
        else:
            card_title = f"AI-connector · {_STATE_TITLES[state]}"
            route_label = ""
            if (
                source == "agent_delegation"
                and isinstance(metadata, dict)
                and isinstance(metadata.get("from_agent"), str)
                and isinstance(metadata.get("to_agent"), str)
            ):
                route_label = f"[{metadata['from_agent']} → {metadata['to_agent']}] "
            card_subtitle = f"[{source_label}] {route_label}{event_type} · {severity.upper()}"

        card = CardDetailPayload(
            title=card_title,
            subtitle=card_subtitle,
            state=state,
            header_template=STATE_TO_CARD_TEMPLATE[state],
            voice_brief=brief,
            approval_id=None,
            plan_hash=None,
            plan_hash_short=None,
            session_id=session_id,
            source=source,
            risk_level=None,
            risk_reason=None,
            tool_name=None,
            command_or_summary=command_or_summary,
            detail_fields=tuple(fields),
            options=(),
            timeout_seconds=None,
            expires_at=None,
            status_note=None,
            privacy_mode=self._privacy_mode,
            detail_url=None,
            interaction_kind=interaction_kind,
            reply_hint=reply_hint,
        )
        return DualLayerPayload(state=state, voice_brief=brief, card_payload=card)

    def generate_for_decision(
        self,
        original: DualLayerPayload,
        decision: DecisionRecord,
    ) -> DualLayerPayload:
        """审批终结后生成原地刷新卡片所需的双层负载。"""
        orig_card = original.card_payload
        kind = orig_card.interaction_kind
        is_local_desktop = decision.decided_by == "human_cli"
        if kind == "ask_question":
            if decision.behavior == "allow":
                final_state = AgentState.DONE
                title = (
                    "AI-connector · 已在电脑端收到人工判断"
                    if is_local_desktop
                    else "AI-connector · 已收到人工判断"
                )
                brief_raw = (
                    "已在电脑端提交回答，Agent 继续执行。"
                    if is_local_desktop
                    else "已收到你的回答，Agent 继续执行。"
                )
                if decision.request_id.startswith("apr_codex_async_"):
                    brief_raw = "已收到回答，收齐后将提交至原 Codex 对话。"
            elif decision.fail_closed_triggered:
                final_state = AgentState.ERROR
                title = "AI-connector · 远程回答超时（已回退本地）"
                brief_raw = "未收到回复，已回退本地窗口等待。"
                if decision.request_id.startswith("apr_codex_async_"):
                    title = "AI-connector · 问题已失效"
                    brief_raw = "未提交远程回答，请查看原 Codex 对话。"
            else:
                final_state = AgentState.ERROR
                title = (
                    "AI-connector · 已在电脑端取消该问题"
                    if is_local_desktop
                    else "AI-connector · 已取消该问题"
                )
                brief_raw = (
                    "问题已在电脑端取消。"
                    if is_local_desktop
                    else "问题已被人工取消。"
                )
        elif kind == "task_followup":
            if decision.behavior == "allow":
                final_state = AgentState.RUNNING
                title = "AI-connector · 已收到下一步指令"
                brief_raw = "已收到后续指令，Agent 正在继续执行。"
            else:
                final_state = AgentState.DONE
                title = "AI-connector · 本轮任务已结束"
                brief_raw = "本轮任务已结束。"
        else:
            if decision.behavior == "allow":
                final_state = AgentState.DONE
                title = (
                    "AI-connector · 审批已批准（电脑端）"
                    if is_local_desktop
                    else "AI-connector · 审批已批准"
                )
                brief_raw = (
                    "已在电脑端批准，继续执行。"
                    if is_local_desktop
                    else "审批已通过，继续执行。"
                )
            elif decision.fail_closed_triggered:
                final_state = AgentState.ERROR
                title = "AI-connector · Fail-Closed 已拒绝"
                if decision.reason_code == "timeout_fail_closed":
                    brief_raw = "审批超时，已触发 Fail-Closed 拒绝。"
                elif decision.reason_code == "plan_hash_mismatch_fail_closed":
                    brief_raw = "计划哈希不一致，已拒绝执行。"
                else:
                    brief_raw = "链路异常，已触发 Fail-Closed 拒绝。"
            else:
                final_state = AgentState.ERROR
                title = (
                    "AI-connector · 审批已拒绝（电脑端）"
                    if is_local_desktop
                    else "AI-connector · 审批已拒绝"
                )
                brief_raw = (
                    "操作已在电脑端拒绝。"
                    if is_local_desktop
                    else "操作已被人工拒绝。"
                )

        voice_brief = clamp_voice_brief(brief_raw, self._max_chars)
        extra_fields = list(orig_card.detail_fields) + [
            ("最终动作", decision.behavior.upper()),
            ("原因码", decision.reason_code),
            ("决策来源", decision.decided_by),
            ("决策时间", decision.decided_at),
        ]

        safe_selected: str | None = None
        safe_instruction: str | None = None
        if self._privacy_mode != PRIVACY_MODE_BLIND:
            if decision.selected_option:
                safe_selected = redact_secrets(decision.selected_option)
                extra_fields.append(("选中预案", safe_selected))
            if decision.instruction:
                safe_instruction = _truncate_detail(redact_secrets(decision.instruction), 400)
                extra_fields.append(("附加指令", safe_instruction))

        status_parts = [f"{decision.behavior.upper()} ({decision.reason_code})"]
        if safe_instruction:
            status_parts.append(f"指令：{safe_instruction}")
        status_note = " · ".join(status_parts)

        refreshed_card = replace(
            orig_card,
            title=title,
            subtitle=f"[{format_source_label(orig_card.source)}] 审批单 {decision.request_id} · 已终结",
            state=final_state,
            header_template=STATE_TO_CARD_TEMPLATE[final_state],
            voice_brief=voice_brief,
            detail_fields=tuple(extra_fields),
            options=(),
            status_note=status_note,
        )
        return DualLayerPayload(
            state=final_state,
            voice_brief=voice_brief,
            card_payload=refreshed_card,
        )
