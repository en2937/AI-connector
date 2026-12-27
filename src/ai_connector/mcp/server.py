"""AI-connector 独立进程 Stdio MCP Server。

严格遵循 AGENTS.md 第 3.2 条进程隔离规范：
- 仅通过 `LocalIPCClient` 与 Core Gateway 守护进程通信；
- 严禁导入 `ai_connector.gateway`、`ai_connector.channels` 或 `lark_oapi`；
- 暴露 `notify_progress`（同步进度/告警）与 `request_remote_decision`（阻塞请求人类拍板）；
- 遇到网关不可达或通信异常时，严格执行 Fail-Closed 返回 `behavior="deny"`。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Sequence

from ai_connector.config import ensure_config, load_config
from ai_connector.ipc_client import (
    IPCClientError,
    LocalIPCClient,
    build_fail_closed_decision,
)
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.protocol import MAX_VOICE_BRIEF_CHARS, AgentState, DecisionReasonCode

_SUPPORTED_PROTOCOL_VERSION = "2024-11-05"
_WHITESPACE_RE = re.compile(r"\s+")

_CODEX_WAIT_TOOL = {
    "name": "wait_for_feishu_answer",
    "description": (
        "在 request_user_input_async 发出选择卡后立即调用，等待当前 Codex 轮次的飞书回答。"
        "question 必须逐字填写第一题标题。仅供问答，不能授权操作。"
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["question"],
        "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 350}},
    },
}

_TOOLS_DEFINITION: list[dict[str, Any]] = [
    {
        "name": "notify_progress",
        "description": (
            "向 AI-connector Core Gateway 上报科研实验进度、阶段完成、指标突破或异常告警，"
            "同步更新四色状态机并推送 <=40 字飞书卡片摘要。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["voice_brief"],
            "properties": {
                "voice_brief": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_VOICE_BRIEF_CHARS,
                    "description": "<=40 字短文本摘要（超出将自动折叠空白并截断）。",
                },
                "session_id": {
                    "type": "string",
                    "description": "会话或实验标识，默认 'default'。",
                },
                "state": {
                    "type": "string",
                    "enum": ["Running", "Done", "NeedApproval", "Error"],
                    "default": "Running",
                    "description": "统一状态机编码：Running/Done/NeedApproval/Error。",
                },
                "event_type": {
                    "type": "string",
                    "enum": [
                        "session_started",
                        "progress_update",
                        "task_completed",
                        "permission_prompt",
                        "idle_prompt",
                        "gpu_oom",
                        "loss_nan",
                        "metric_high",
                        "slurm_state_changed",
                        "process_exited",
                        "agent_error",
                        "heartbeat",
                    ],
                    "default": "progress_update",
                },
                "severity": {
                    "type": "string",
                    "enum": ["info", "warning", "error", "critical"],
                    "default": "info",
                },
                "summary": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "可选完整文字说明（展示在飞书卡片详情中）。",
                },
                "metrics": {
                    "type": "object",
                    "description": "可选实验指标键值对（如 loss、epoch、gpu_mem_mb）。",
                },
                "attachments": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {"type": "string"},
                    "description": "可选本地图片或文件路径列表（经网关敏感文件安全审计后推送到飞书）。",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选附件目录，限 MCP 启动目录及其子目录。",
                },
            },
        },
    },
    {
        "name": "send_artifact",
        "description": (
            "向手机飞书主动发送本地图片或文件结果（经过网关隐私模式与敏感文件黑名单安全审计，"
            "图片上限 10MB、文件上限 30MB）。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["paths"],
            "properties": {
                "paths": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 5,
                    "items": {"type": "string"},
                    "description": "待发送的本地图片或文件路径列表（最多 5 个）。",
                },
                "caption": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "可选附带说明文案。",
                },
                "session_id": {
                    "type": "string",
                    "description": "会话或实验标识，默认 'default'。",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选附件目录，限 MCP 启动目录及其子目录。",
                },
            },
        },
    },
    {
        "name": "request_remote_decision",
        "description": (
            "针对 L3 高危操作或策略分支阻塞挂起并请求人类远程拍板。"
            "内部绑定 RFC 8785 PlanHash，任何断连、篡改或超时均严格 Fail-Closed 返回 deny。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["action_summary"],
            "properties": {
                "action_summary": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": "待审批动作或分支决策的清晰文字说明。",
                },
                "voice_brief": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_VOICE_BRIEF_CHARS,
                    "description": "可选 <=40 字短文本摘要。",
                },
                "session_id": {
                    "type": "string",
                    "description": "会话或实验标识，默认 'default'。",
                },
                "tool_name": {
                    "type": "string",
                    "default": "request_human_decision",
                    "description": "逻辑工具/动作名称，默认 request_human_decision。",
                },
                "parameters": {
                    "type": "object",
                    "description": "待执行不可变参数字典（参与 RFC 8785 PlanHash 密码学封签）。",
                },
                "options": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {"type": "string"},
                    "description": "可选供人类快捷选择的修复或执行预案列表。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 86400,
                    "description": "审批超时窗口（秒），超时触发 Fail-Closed 拒绝。",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选当前工作目录。",
                },
            },
        },
    },
    {
        "name": "list_agents",
        "description": (
            "列出 Core Gateway 已声明并注册的 Agent 描述符、心跳状态与委派策略"
            "（只读；不包含任何密钥或 Token）。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    },
    {
        "name": "delegate_task",
        "description": (
            "通过 Core Gateway 任务总线创建根任务或向其他 Agent 委派子任务。"
            "调用者 Agent 身份取自环境变量 AI_CONNECTOR_AGENT_ID；方向/深度/工作区/白名单均由网关裁定。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["instruction"],
            "properties": {
                "instruction": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "description": "面向目标 Agent 的任务指令正文。",
                },
                "to_agent": {
                    "type": "string",
                    "description": "目标 Agent id；省略时使用 [delegation].default_agent。",
                },
                "workspace_path": {
                    "type": "string",
                    "description": "任务工作区路径（必须位于目标 Agent 的 workspace_roots 内）。",
                },
                "cwd": {
                    "type": "string",
                    "description": "可选工作区路径别名（workspace_path 未提供时使用）。",
                },
                "parent_task_id": {
                    "type": "string",
                    "description": "父任务 ID；提供时为子任务，必须由父任务执行者发起。",
                },
                "operator_id": {
                    "type": "string",
                    "description": "人类操作者标识（根任务必填且须在 allowed_operator_ids 白名单内）。",
                },
                "session_id": {
                    "type": "string",
                    "description": "可选会话 ID；子任务自动继承父任务会话。",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 86400,
                    "description": "任务超时窗口（秒），受 [delegation].task_timeout_seconds 上限约束。",
                },
                "required_capabilities": {
                    "type": "array",
                    "maxItems": 16,
                    "items": {"type": "string"},
                    "description": "目标 Agent 必须声明具备的能力标签。",
                },
                "context": {
                    "type": "object",
                    "description": "可选任务上下文（随任务记录持久化）。",
                },
                "metadata": {
                    "type": "object",
                    "description": "可选任务元数据。",
                },
                "voice_brief": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_VOICE_BRIEF_CHARS,
                    "description": "可选 <=40 字短文本摘要。",
                },
                "client_request_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "可选幂等键，同一调用者 Agent 重复提交返回既有任务。",
                },
            },
        },
    },
    {
        "name": "get_task_status",
        "description": "查询 Agent 任务当前状态、父子关系、错误信息与事件流水。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["task_id"],
            "properties": {
                "task_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "由网关生成的任务 ID。",
                },
            },
        },
    },
    {
        "name": "wait_task",
        "description": (
            "长轮询等待 Agent 任务进入终态（completed/failed/cancelled/timeout），"
            "返回最终任务状态与事件流水。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["task_id"],
            "properties": {
                "task_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "由网关生成的任务 ID。",
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 30,
                    "default": 25,
                    "description": "最长等待秒数（0..30，默认 25）。",
                },
            },
        },
    },
    {
        "name": "cancel_task",
        "description": (
            "取消一个非终态 Agent 任务。Agent 调用者仅可取消自己参与的任务；"
            "人工调用需提供白名单内 operator_id。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["task_id"],
            "properties": {
                "task_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "由网关生成的任务 ID。",
                },
                "reason": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "可选取消原因（会写入任务事件审计）。",
                },
                "operator_id": {
                    "type": "string",
                    "description": "可选人类操作者标识（须在 allowed_operator_ids 白名单内）。",
                },
            },
        },
    },
]


def _clamp_brief(text: str, limit: int = MAX_VOICE_BRIEF_CHARS) -> str:
    cleaned = _WHITESPACE_RE.sub(" ", text).strip()
    if not cleaned:
        return "任务进度更新。"
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


class _InvalidParamsError(ValueError):
    """MCP 工具参数不合法。"""


class MCPStdioServer:
    """基于纯标准库的 MCP JSON-RPC 2.0 Stdio 服务器。"""

    def __init__(
        self,
        ipc_client: LocalIPCClient,
        *,
        default_timeout_seconds: int = 300,
        codex_wait_only: bool = False,
        in_stream: BinaryIO | None = None,
        out_stream: BinaryIO | None = None,
    ) -> None:
        self._ipc = ipc_client
        self._base_cwd = Path.cwd().resolve()
        self._default_timeout = default_timeout_seconds
        self._codex_wait_only = codex_wait_only
        self._in = in_stream if in_stream is not None else sys.stdin.buffer
        self._out = out_stream if out_stream is not None else sys.stdout.buffer

    def _write_message(self, payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._out.write(encoded)
        self._out.flush()

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    @staticmethod
    def _caller_agent_id() -> str | None:
        """读取调用者 Agent 标识；未设置时保持旧工具行为完全兼容。"""
        raw = os.environ.get("AI_CONNECTOR_AGENT_ID", "").strip()
        return raw or None

    @staticmethod
    def _json_tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload, ensure_ascii=False),
                }
            ],
            "isError": is_error,
        }

    def _call_notify_progress(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_brief = args.get("voice_brief")
        if not isinstance(raw_brief, str) or not raw_brief.strip():
            raise _InvalidParamsError("notify_progress 需要非空字符串参数 voice_brief")

        session_id = str(args.get("session_id") or "default").strip() or "default"
        state = str(args.get("state") or AgentState.RUNNING.value)
        if state not in {s.value for s in AgentState}:
            raise _InvalidParamsError(f"非法 state: {state!r}")

        event_type = str(args.get("event_type") or "progress_update")
        severity = str(args.get("severity") or "info")
        summary = args.get("summary")
        metrics = args.get("metrics") or {}
        if not isinstance(metrics, dict):
            raise _InvalidParamsError("metrics 必须为对象")

        event_frame: dict[str, Any] = {
            "event_id": f"mcp_evt_{uuid.uuid4().hex[:14]}",
            "session_id": session_id,
            "source": "mcp_server",
            "event_type": event_type,
            "state": state,
            "severity": severity,
            "voice_brief": _clamp_brief(raw_brief),
            "metrics": metrics,
        }
        if isinstance(summary, str) and summary.strip():
            event_frame["summary"] = summary.strip()[:500]

        raw_attachments = args.get("attachments")
        has_attachments = False
        if raw_attachments is not None:
            if not isinstance(raw_attachments, list) or not all(
                isinstance(item, str) and item.strip() for item in raw_attachments
            ):
                raise _InvalidParamsError("attachments 必须为非空字符串数组")
            if raw_attachments:
                has_attachments = True
                event_frame["attachments"] = [
                    {"path": item.strip()} for item in raw_attachments[:8]
                ]
                effective_cwd = self._attachment_cwd(args)
                event_frame["metadata"] = {"allowed_roots": [effective_cwd]}

        agent_id = self._caller_agent_id()
        if agent_id:
            event_frame["agent_id"] = agent_id
            meta = event_frame.get("metadata")
            if isinstance(meta, dict):
                meta["agent_id"] = agent_id
            else:
                event_frame["metadata"] = {"agent_id": agent_id}

        try:
            res = self._ipc.send_event(
                event_frame,
                timeout=30.0 if has_attachments else 5.0,
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(res, ensure_ascii=False),
                    }
                ],
                "isError": False,
            }
        except IPCClientError as exc:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"ok": False, "error": str(exc)}, ensure_ascii=False
                        ),
                    }
                ],
                "isError": True,
            }

    def _attachment_cwd(self, args: dict[str, Any]) -> str:
        """附件目录只能在 MCP 启动目录内收窄。"""
        raw = args.get("cwd", ".")
        if not isinstance(raw, str) or not raw.strip():
            raise _InvalidParamsError("cwd 必须是非空目录")
        try:
            candidate = self._base_cwd / raw.strip()
            if candidate.drive.startswith("\\\\"):
                raise _InvalidParamsError("cwd 必须是本地目录")
            directory = candidate.resolve(strict=True)
        except (OSError, ValueError, RuntimeError) as exc:
            raise _InvalidParamsError("cwd 无法解析") from exc
        if not directory.is_relative_to(self._base_cwd) or not directory.is_dir():
            raise _InvalidParamsError("cwd 超出 MCP 工作区或不是目录")
        return str(directory)

    def _call_send_artifact(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_paths = args.get("paths")
        if (
            not isinstance(raw_paths, list)
            or not raw_paths
            or not all(isinstance(p, str) and p.strip() for p in raw_paths)
        ):
            raise _InvalidParamsError("send_artifact 需要非空字符串数组参数 paths")

        session_id = str(args.get("session_id") or "default").strip() or "default"
        effective_cwd = self._attachment_cwd(args)
        payload: dict[str, Any] = {
            "session_id": session_id,
            "source": "mcp_server",
            "attachments": [{"path": p.strip()} for p in raw_paths[:5]],
            "cwd": effective_cwd,
            "allowed_roots": [effective_cwd],
        }
        caption = args.get("caption")
        if isinstance(caption, str) and caption.strip():
            payload["caption"] = caption.strip()[:200]
        agent_id = self._caller_agent_id()
        if agent_id:
            payload["agent_id"] = agent_id

        try:
            res = self._ipc.send_artifacts(payload, timeout=30.0)
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(res, ensure_ascii=False),
                    }
                ],
                "isError": False,
            }
        except IPCClientError as exc:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"ok": False, "error": str(exc)}, ensure_ascii=False
                        ),
                    }
                ],
                "isError": True,
            }

    def _call_request_remote_decision(self, args: dict[str, Any]) -> dict[str, Any]:
        action_summary = args.get("action_summary")
        if not isinstance(action_summary, str) or not action_summary.strip():
            raise _InvalidParamsError(
                "request_remote_decision 需要非空字符串参数 action_summary"
            )

        session_id = str(args.get("session_id") or "default").strip() or "default"
        tool_name = (
            str(args.get("tool_name") or "request_human_decision").strip()
            or "request_human_decision"
        )
        parameters = args.get("parameters")
        if parameters is None:
            parameters = {}
        if not isinstance(parameters, dict):
            raise _InvalidParamsError("parameters 必须为对象")

        tool_input = dict(parameters)
        tool_input.setdefault("action_summary", action_summary.strip())

        cwd = args.get("cwd") if isinstance(args.get("cwd"), str) else None
        raw_options = args.get("options")
        options: list[str] | None = None
        if raw_options is not None:
            if not isinstance(raw_options, list) or not all(
                isinstance(item, str) for item in raw_options
            ):
                raise _InvalidParamsError("options 必须为字符串数组")
            options = list(raw_options)

        timeout_sec = args.get("timeout_seconds", self._default_timeout)
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, int)
            or not (1 <= timeout_sec <= 86400)
        ):
            raise _InvalidParamsError(f"timeout_seconds 必须为 1..86400 整数: {timeout_sec!r}")

        request_id = f"mcp_apr_{uuid.uuid4().hex[:14]}"
        plan_hash = compute_approval_plan_hash(
            tool_name=tool_name,
            tool_input=tool_input,
            session_id=session_id,
            cwd=cwd,
            options=options,
        )

        context: dict[str, Any] = {
            "command_preview": action_summary.strip()[:500],
        }
        agent_id = self._caller_agent_id()
        if agent_id:
            context["agent_id"] = agent_id
        if cwd:
            context["cwd"] = cwd
        if options:
            context["options"] = options
            context["interaction_kind"] = "tool_approval"

        req_frame: dict[str, Any] = {
            "request_id": request_id,
            "session_id": session_id,
            "source": "mcp_server",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "plan_hash": plan_hash,
            "risk_level": "L3",
            "timeout_seconds": timeout_sec,
            "fail_closed": True,
            "context": context,
        }
        voice_brief = args.get("voice_brief")
        if isinstance(voice_brief, str) and voice_brief.strip():
            req_frame["voice_brief"] = _clamp_brief(voice_brief)

        try:
            decision = self._ipc.request_approval(
                req_frame,
                wait=True,
                timeout=float(timeout_sec) + 5.0,
            )
        except Exception as exc:
            # 网关未启动、断连、鉴权失败或超时一律严格执行 Fail-Closed 返回 deny
            decision = build_fail_closed_decision(
                request_id=request_id,
                session_id=session_id,
                plan_hash=plan_hash,
                reason_code=DecisionReasonCode.GATEWAY_ERROR_FAIL_CLOSED.value,
                instruction=f"AI-connector MCP Fail-Closed: {exc}",
            )

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(decision, ensure_ascii=False),
                }
            ],
            "isError": False,
        }

    def _call_list_agents(self, args: dict[str, Any]) -> dict[str, Any]:
        del args
        try:
            res = self._ipc.list_agents(timeout=10.0)
        except IPCClientError as exc:
            return self._json_tool_result({"ok": False, "error": str(exc)}, is_error=True)
        return self._json_tool_result(res)

    def _call_delegate_task(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_instruction = args.get("instruction")
        if not isinstance(raw_instruction, str) or not raw_instruction.strip():
            raise _InvalidParamsError("delegate_task 需要非空字符串参数 instruction")
        payload: dict[str, Any] = {"instruction": raw_instruction.strip()[:4000]}
        for key in (
            "to_agent",
            "parent_task_id",
            "operator_id",
            "session_id",
            "client_request_id",
        ):
            value = args.get(key)
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise _InvalidParamsError(f"{key} 必须为非空字符串")
                payload[key] = value.strip()
        raw_workspace = args.get("workspace_path") or args.get("cwd")
        if raw_workspace is not None:
            if not isinstance(raw_workspace, str):
                raise _InvalidParamsError("workspace_path/cwd 必须为字符串")
            if raw_workspace.strip():
                payload["workspace_path"] = raw_workspace.strip()
        if "workspace_path" not in payload and not payload.get("parent_task_id"):
            # 根任务显式提供当前工作区，仍需网关校验是否位于目标 Agent 白名单内
            payload["workspace_path"] = os.getcwd()

        timeout_seconds = args.get("timeout_seconds")
        if timeout_seconds is not None:
            if (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, int)
                or not (1 <= timeout_seconds <= 86400)
            ):
                raise _InvalidParamsError(
                    f"timeout_seconds 必须为 1..86400 整数: {timeout_seconds!r}"
                )
            payload["timeout_seconds"] = timeout_seconds
        caps = args.get("required_capabilities")
        if caps is not None:
            if not isinstance(caps, list) or not all(
                isinstance(item, str) and item.strip() for item in caps
            ):
                raise _InvalidParamsError("required_capabilities 必须为非空字符串数组")
            payload["required_capabilities"] = [item.strip() for item in caps]
        for dict_key in ("context", "metadata"):
            value = args.get(dict_key)
            if value is not None:
                if not isinstance(value, dict):
                    raise _InvalidParamsError(f"{dict_key} 必须为对象")
                payload[dict_key] = value
        voice_brief = args.get("voice_brief")
        if isinstance(voice_brief, str) and voice_brief.strip():
            payload["voice_brief"] = _clamp_brief(voice_brief)
        agent_id = self._caller_agent_id()
        if agent_id:
            payload["agent_id"] = agent_id
        try:
            res = self._ipc.delegate_task(payload, timeout=20.0)
        except IPCClientError as exc:
            return self._json_tool_result({"ok": False, "error": str(exc)}, is_error=True)
        return self._json_tool_result(res)

    @staticmethod
    def _require_task_id(args: dict[str, Any]) -> str:
        task_id = args.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise _InvalidParamsError("需要非空字符串参数 task_id")
        return task_id.strip()

    def _call_get_task_status(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = self._require_task_id(args)
        try:
            res = self._ipc.get_task(
                task_id,
                agent_id=self._caller_agent_id(),
                timeout=10.0,
            )
        except IPCClientError as exc:
            return self._json_tool_result({"ok": False, "error": str(exc)}, is_error=True)
        return self._json_tool_result(res)

    def _call_wait_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = self._require_task_id(args)
        raw_wait = args.get("wait_seconds", 25)
        if (
            isinstance(raw_wait, bool)
            or not isinstance(raw_wait, int)
            or not (0 <= raw_wait <= 30)
        ):
            raise _InvalidParamsError("wait_seconds 必须为 0..30 整数")
        try:
            res = self._ipc.wait_task(
                task_id,
                wait_seconds=float(raw_wait),
                agent_id=self._caller_agent_id(),
                timeout=float(raw_wait) + 10.0,
            )
        except IPCClientError as exc:
            return self._json_tool_result({"ok": False, "error": str(exc)}, is_error=True)
        return self._json_tool_result(res)

    def _call_cancel_task(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = self._require_task_id(args)
        reason = args.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise _InvalidParamsError("reason 必须为字符串")
        operator_id = args.get("operator_id")
        if operator_id is not None and not isinstance(operator_id, str):
            raise _InvalidParamsError("operator_id 必须为字符串")
        try:
            res = self._ipc.cancel_task(
                task_id,
                agent_id=self._caller_agent_id(),
                operator_id=operator_id,
                reason=reason,
                timeout=10.0,
            )
        except IPCClientError as exc:
            return self._json_tool_result({"ok": False, "error": str(exc)}, is_error=True)
        return self._json_tool_result(res)

    def _wait_for_feishu_answer(self, args: dict[str, Any], meta: Any) -> dict[str, Any]:
        """只用宿主提供的线程和启动目录，不允许模型通过参数改投其他会话。"""
        thread = meta.get("threadId") if isinstance(meta, dict) else None
        question = args.get("question")
        if (set(args) != {"question"} or not isinstance(question, str) or not question.strip()
                or len(question) > 350 or not isinstance(thread, str) or not thread):
            raise _InvalidParamsError("需要 Codex 提供的线程身份和第一题完整标题")
        try:
            result = self._ipc.wait_codex_answer(thread, str(Path.cwd().resolve()), question)
        except (IPCClientError, ValueError, OSError) as exc:
            return self._json_tool_result({"error": str(exc)}, is_error=True)
        return self._json_tool_result(result)

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 JSON-RPC 2.0 消息；通知类消息返回 None。"""
        method = msg.get("method")
        req_id = msg.get("id")
        is_notification = "id" not in msg or req_id is None

        if not isinstance(method, str) or not method:
            return None if is_notification else self._error(req_id, -32600, "Invalid Request")

        if method.startswith("notifications/") and is_notification:
            return None

        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return None if is_notification else self._error(req_id, -32602, "params must be an object")

        if method == "initialize":
            client_proto = params.get("protocolVersion")
            proto = (
                str(client_proto)
                if isinstance(client_proto, str) and client_proto
                else _SUPPORTED_PROTOCOL_VERSION
            )
            return self._ok(
                req_id,
                {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "ai-connector", "version": "0.1.0"},
                },
            )

        if method == "ping":
            return self._ok(req_id, {})

        if method == "tools/list":
            return self._ok(req_id, {"tools": [_CODEX_WAIT_TOOL] if self._codex_wait_only else _TOOLS_DEFINITION})

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                return self._error(req_id, -32602, "Invalid tool call params")
            try:
                if self._codex_wait_only:
                    if tool_name != _CODEX_WAIT_TOOL["name"] or is_notification:
                        return None if is_notification else self._error(req_id, -32602, "Unknown tool")
                    result = self._wait_for_feishu_answer(arguments, params.get("_meta"))
                elif tool_name == "notify_progress":
                    result = self._call_notify_progress(arguments)
                elif tool_name == "request_remote_decision":
                    result = self._call_request_remote_decision(arguments)
                elif tool_name == "send_artifact":
                    result = self._call_send_artifact(arguments)
                elif tool_name == "list_agents":
                    result = self._call_list_agents(arguments)
                elif tool_name == "delegate_task":
                    result = self._call_delegate_task(arguments)
                elif tool_name == "get_task_status":
                    result = self._call_get_task_status(arguments)
                elif tool_name == "wait_task":
                    result = self._call_wait_task(arguments)
                elif tool_name == "cancel_task":
                    result = self._call_cancel_task(arguments)
                else:
                    return self._error(req_id, -32602, f"Unknown tool: {tool_name}")
            except _InvalidParamsError as exc:
                return self._error(req_id, -32602, str(exc))
            return self._ok(req_id, result)

        if is_notification:
            return None
        return self._error(req_id, -32601, f"Method not found: {method}")

    def serve_forever(self) -> None:
        """循环读取 UTF-8 NDJSON 行并输出 JSON-RPC 2.0 响应。"""
        while True:
            raw_bytes = self._in.readline()
            if not raw_bytes:
                break
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    self._write_message(
                        self._error(None, -32600, "JSON-RPC message must be an object")
                    )
                    continue
            except json.JSONDecodeError as exc:
                self._write_message(self._error(None, -32700, f"Parse error: {exc}"))
                continue

            resp = self.handle_message(msg)
            if resp is not None:
                self._write_message(resp)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-conn-mcp",
        description="AI-connector 独立进程 Stdio MCP Server（通过本地 IPC 连接 Core Gateway）",
    )
    parser.add_argument("--codex-wait-only", action="store_true", help="仅提供 Codex 同轮等待，不开放委派与审批工具")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定 ~/.ai-connector/config.toml 路径",
    )
    return parser


def _maybe_sync_desktop_endpoint(ipc_client: LocalIPCClient) -> None:
    """MCP 启动时若处于桌面端 Antigravity 环境中，静默向网关注册连接端点（失败忽略）。"""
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
        "source": "mcp",
        "pid": os.getpid(),
    }
    agentapi_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip()
    if agentapi_exe:
        payload["agentapi_exe"] = agentapi_exe
    try:
        ipc_client.register_desktop_bridge(payload, timeout=0.8)
    except Exception:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    """Stdio MCP Server 主入口。"""
    parser = _build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config) if args.codex_wait_only else ensure_config(args.config)[0]
    ipc_client = LocalIPCClient.from_config(cfg)
    if not args.codex_wait_only:
        _maybe_sync_desktop_endpoint(ipc_client)
    server = MCPStdioServer(
        ipc_client,
        default_timeout_seconds=cfg.approval.default_timeout_seconds,
        codex_wait_only=args.codex_wait_only,
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
