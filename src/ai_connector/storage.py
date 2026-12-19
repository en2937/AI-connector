"""AI-connector 本地 SQLite 持久化层。

负责审批请求、不可变决策记录（含 Fail-Closed 强校验与数据库级 CHECK 约束）、
会话状态机与事件流水的原子化持久化。仅使用 Python 标准库，确保跨语言迁移时
表结构与语义边界完全稳定。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from ai_connector.jcs import canonicalize_jcs
from ai_connector.protocol import (
    MAX_VOICE_BRIEF_CHARS,
    AGENT_TASK_STATUS_TO_STATE,
    AgentState,
    AgentTaskEventType,
    AgentTaskStatus,
    DecisionBehavior,
    DecisionReasonCode,
    RiskLevel,
    SourceKind,
)

SCHEMA_VERSION = 1

@dataclass(frozen=True)
class CodexTaskDelivery:
    """某个任务在 Codex 线程中的持久化投递凭据。"""

    task_id: str
    thread_id: str
    turn_id: str | None
    phase: str


_PLAN_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_VALID_STATES = frozenset(s.value for s in AgentState)
_VALID_RISK_LEVELS = frozenset(r.value for r in RiskLevel)
_VALID_SOURCES = frozenset(s.value for s in SourceKind)
_VALID_BEHAVIORS = frozenset(b.value for b in DecisionBehavior)
_VALID_REASON_CODES = frozenset(c.value for c in DecisionReasonCode)
_VALID_DECIDED_BY = frozenset(
    {
        "policy_engine",
        "human_mobile",
        "human_hardware",
        "human_cli",
        "timeout_guard",
        "fail_closed_guard",
    }
)
_VALID_SEVERITIES = frozenset({"info", "warning", "error", "critical"})
_VALID_REMOTE_TASK_STATUSES = frozenset(
    {"queued", "running", "completed", "failed", "cancelled", "timeout"}
)
_VALID_CARD_KINDS = frozenset(
    {"launcher_panel", "new_workspace_panel", "task_running", "task_result"}
)
_VALID_AGENT_TASK_STATUSES = frozenset(s.value for s in AgentTaskStatus)
_VALID_AGENT_TASK_EVENT_TYPES = frozenset(e.value for e in AgentTaskEventType)
_TERMINAL_AGENT_TASK_STATUSES = frozenset({"completed", "failed", "cancelled", "timeout"})
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TASK_ERROR_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
# 事件类型到任务状态/统一 4 态的固定映射（与 protocol 契约保持同步）
_EVENT_TYPE_TO_STATUS: dict[str, str] = {
    AgentTaskEventType.TASK_CREATED.value: AgentTaskStatus.QUEUED.value,
    AgentTaskEventType.TASK_STARTED.value: AgentTaskStatus.RUNNING.value,
    AgentTaskEventType.TASK_PROGRESS.value: AgentTaskStatus.RUNNING.value,
    AgentTaskEventType.TASK_WAITING_APPROVAL.value: AgentTaskStatus.WAITING_APPROVAL.value,
    AgentTaskEventType.TASK_COMPLETED.value: AgentTaskStatus.COMPLETED.value,
    AgentTaskEventType.TASK_FAILED.value: AgentTaskStatus.FAILED.value,
    AgentTaskEventType.TASK_CANCELLED.value: AgentTaskStatus.CANCELLED.value,
    AgentTaskEventType.TASK_TIMEOUT.value: AgentTaskStatus.TIMEOUT.value,
}
# 任务状态到允许的下一个状态集合（终态严格不可回退，Fail-Closed）
_ALLOWED_AGENT_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    AgentTaskStatus.QUEUED.value: frozenset(
        {
            "queued",
            "running",
            "waiting_approval",
            "completed",
            "failed",
            "cancelled",
            "timeout",
        }
    ),
    AgentTaskStatus.RUNNING.value: frozenset(
        {
            "running",
            "waiting_approval",
            "completed",
            "failed",
            "cancelled",
            "timeout",
        }
    ),
    AgentTaskStatus.WAITING_APPROVAL.value: frozenset(
        {
            "waiting_approval",
            "running",
            "completed",
            "failed",
            "cancelled",
            "timeout",
        }
    ),
}
_REMOTE_TASK_UPDATABLE_FIELDS = frozenset(
    {
        "conversation_id",
        "status",
        "launcher_card_message_id",
        "running_card_message_id",
        "result_card_message_id",
        "summary",
        "error",
        "finished_at",
    }
)
_DENY_ONLY_REASONS = frozenset(
    {
        DecisionReasonCode.HUMAN_DENIED.value,
        DecisionReasonCode.TIMEOUT_FAIL_CLOSED.value,
        DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED.value,
        DecisionReasonCode.PLAN_HASH_MISMATCH_FAIL_CLOSED.value,
        DecisionReasonCode.POLICY_DENIED.value,
        DecisionReasonCode.GATEWAY_ERROR_FAIL_CLOSED.value,
    }
)


class StorageError(Exception):
    """持久化层基础异常。"""


class ApprovalNotFoundError(StorageError):
    """指定的审批请求不存在时抛出。"""


class ApprovalAlreadyDecidedError(StorageError):
    """试图对已终结的审批请求重复写决策时抛出。"""


class DuplicateRecordError(StorageError):
    """主键或唯一业务 ID 冲突时抛出。"""


class AgentTaskNotFoundError(StorageError):
    """指定的 Agent 任务不存在时抛出。"""


@dataclass(frozen=True)
class SessionRecord:
    """会话状态机持久化记录。"""

    session_id: str
    source: str
    current_state: str
    last_voice_brief: str | None
    metadata: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ApprovalRecord:
    """审批请求持久化记录。"""

    request_id: str
    session_id: str
    source: str
    tool_name: str
    tool_input: dict[str, Any]
    plan_hash: str
    risk_level: str
    status: str
    voice_brief: str | None
    context: dict[str, Any]
    timeout_seconds: int
    fail_closed: bool
    created_at: str
    expires_at: str
    expires_at_ms: int
    decided_at: str | None


@dataclass(frozen=True)
class DecisionRecord:
    """审批决策持久化记录。"""

    decision_id: str
    request_id: str
    session_id: str
    plan_hash: str
    behavior: str
    reason_code: str
    decided_by: str
    instruction: str | None
    selected_option: str | None
    fail_closed_triggered: bool
    decided_at: str


@dataclass(frozen=True)
class ApprovalWithDecision:
    """包含审批请求与关联决策（如有）的联合视图。"""

    request: ApprovalRecord
    decision: DecisionRecord | None


@dataclass(frozen=True)
class EventRecord:
    """事件通知流水记录。"""

    id: int
    event_id: str
    session_id: str
    source: str
    event_type: str
    state: str
    severity: str
    voice_brief: str
    summary: str | None
    metrics: dict[str, Any]
    metadata: dict[str, Any]
    created_at: str
    created_at_ms: int


@dataclass(frozen=True)
class RemoteTaskRecord:
    """飞书主动发起远程任务的持久化记录。"""

    task_id: str
    project_id: str
    project_name: str
    workspace_path: str
    conversation_id: str | None
    prompt: str
    mode: str
    status: str
    operator_id: str
    launcher_card_message_id: str | None
    running_card_message_id: str | None
    result_card_message_id: str | None
    summary: str | None
    error: str | None
    created_at: str
    updated_at: str
    finished_at: str | None


@dataclass(frozen=True)
class CardSessionRecord:
    """飞书卡片消息 ID 与工作区/对话/运行上下文的持久化映射记录。"""

    message_id: str
    card_kind: str
    project_id: str | None
    project_name: str | None
    workspace_path: str | None
    conversation_id: str | None
    conversation_title: str | None
    mode: str
    task_id: str | None
    operator_id: str
    created_at: str
    updated_at: str
    harness: str = "antigravity"
    agent_id: str | None = None
    channel_account: str | None = None


@dataclass(frozen=True)
class AgentRecord:
    """Agent 注册中心持久化记录（声明信息来自 config.toml，运行信息来自心跳）。"""

    agent_id: str
    display_name: str
    enabled: bool
    capabilities: tuple[str, ...]
    workspace_roots: tuple[str, ...]
    allowed_delegators: tuple[str, ...]
    description: str
    remote_launch: dict[str, Any]
    runtime_status: str
    last_heartbeat_at: str | None
    last_heartbeat_ms: int | None
    metadata: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AgentTaskRecord:
    """Agent 任务持久化记录。"""

    task_id: str
    parent_task_id: str | None
    root_task_id: str
    from_agent: str
    to_agent: str
    operator_id: str
    workspace_path: str
    status: str
    state: str
    depth: int
    instruction: str | None
    timeout_seconds: int
    session_id: str
    card_message_id: str | None
    approval_request_id: str | None
    error: dict[str, Any] | None
    result_summary: str | None
    voice_brief: str | None
    metadata: dict[str, Any]
    client_request_id: str | None
    acknowledged_at: str | None
    deadline_at: str
    deadline_at_ms: int
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None


@dataclass(frozen=True)
class AgentTaskEventRecord:
    """Agent 任务生命周期事件记录（event_id 唯一，用于事件幂等）。"""

    event_id: str
    task_id: str
    event_type: str
    status: str
    state: str
    agent_id: str
    from_agent: str
    to_agent: str
    root_task_id: str
    parent_task_id: str | None
    operator_id: str
    workspace_path: str
    depth: int
    severity: str
    voice_brief: str | None
    summary: str | None
    error: dict[str, Any] | None
    approval_request_id: str | None
    metadata: dict[str, Any]
    created_at: str
    created_at_ms: int


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_epoch_ms(dt: datetime) -> int:
    return int(round(dt.astimezone(timezone.utc).timestamp() * 1000))


def _row_to_session(row: sqlite3.Row) -> SessionRecord:
    return SessionRecord(
        session_id=row["session_id"],
        source=row["source"],
        current_state=row["current_state"],
        last_voice_brief=row["last_voice_brief"],
        metadata=json.loads(row["metadata_json"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_approval(row: sqlite3.Row) -> ApprovalRecord:
    return ApprovalRecord(
        request_id=row["request_id"],
        session_id=row["session_id"],
        source=row["source"],
        tool_name=row["tool_name"],
        tool_input=json.loads(row["tool_input_json"]),
        plan_hash=row["plan_hash"],
        risk_level=row["risk_level"],
        status=row["status"],
        voice_brief=row["voice_brief"],
        context=json.loads(row["context_json"]),
        timeout_seconds=row["timeout_seconds"],
        fail_closed=bool(row["fail_closed"]),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        expires_at_ms=row["expires_at_ms"],
        decided_at=row["decided_at"],
    )


def _row_to_decision(row: sqlite3.Row) -> DecisionRecord:
    return DecisionRecord(
        decision_id=row["decision_id"],
        request_id=row["request_id"],
        session_id=row["session_id"],
        plan_hash=row["plan_hash"],
        behavior=row["behavior"],
        reason_code=row["reason_code"],
        decided_by=row["decided_by"],
        instruction=row["instruction"],
        selected_option=row["selected_option"],
        fail_closed_triggered=bool(row["fail_closed_triggered"]),
        decided_at=row["decided_at"],
    )


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    return EventRecord(
        id=row["id"],
        event_id=row["event_id"],
        session_id=row["session_id"],
        source=row["source"],
        event_type=row["event_type"],
        state=row["state"],
        severity=row["severity"],
        voice_brief=row["voice_brief"],
        summary=row["summary"],
        metrics=json.loads(row["metrics_json"]),
        metadata=json.loads(row["metadata_json"]),
        created_at=row["created_at"],
        created_at_ms=row["created_at_ms"],
    )


def _row_to_remote_task(row: sqlite3.Row) -> RemoteTaskRecord:
    return RemoteTaskRecord(
        task_id=row["task_id"],
        project_id=row["project_id"],
        project_name=row["project_name"],
        workspace_path=row["workspace_path"],
        conversation_id=row["conversation_id"],
        prompt=row["prompt"],
        mode=row["mode"],
        status=row["status"],
        operator_id=row["operator_id"],
        launcher_card_message_id=row["launcher_card_message_id"],
        running_card_message_id=row["running_card_message_id"],
        result_card_message_id=row["result_card_message_id"],
        summary=row["summary"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
    )


def _row_to_card_session(row: sqlite3.Row) -> CardSessionRecord:
    keys = row.keys()
    harness_val = (
        row["harness"]
        if "harness" in keys and isinstance(row["harness"], str) and row["harness"].strip()
        else "antigravity"
    )
    agent_val = (
        row["agent_id"]
        if "agent_id" in keys and isinstance(row["agent_id"], str) and row["agent_id"].strip()
        else None
    )
    channel_account_val = (
        row["channel_account"]
        if "channel_account" in keys
        and isinstance(row["channel_account"], str)
        and row["channel_account"].strip()
        else None
    )
    return CardSessionRecord(
        message_id=row["message_id"],
        card_kind=row["card_kind"],
        project_id=row["project_id"],
        project_name=row["project_name"],
        workspace_path=row["workspace_path"],
        conversation_id=row["conversation_id"],
        conversation_title=row["conversation_title"],
        mode=row["mode"],
        task_id=row["task_id"],
        operator_id=row["operator_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        harness=harness_val,
        agent_id=agent_val,
        channel_account=channel_account_val,
    )


def _row_to_agent(row: sqlite3.Row) -> AgentRecord:
    return AgentRecord(
        agent_id=row["agent_id"],
        display_name=row["display_name"],
        enabled=bool(row["enabled"]),
        capabilities=tuple(json.loads(row["capabilities_json"] or "[]")),
        workspace_roots=tuple(json.loads(row["workspace_roots_json"] or "[]")),
        allowed_delegators=tuple(json.loads(row["allowed_delegators_json"] or "[]")),
        description=row["description"] or "",
        remote_launch=json.loads(row["remote_launch_json"] or "{}"),
        runtime_status=row["runtime_status"] or "registered",
        last_heartbeat_at=row["last_heartbeat_at"],
        last_heartbeat_ms=row["last_heartbeat_ms"],
        metadata=json.loads(row["metadata_json"] or "{}"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_agent_task(row: sqlite3.Row) -> AgentTaskRecord:
    return AgentTaskRecord(
        task_id=row["task_id"],
        parent_task_id=row["parent_task_id"],
        root_task_id=row["root_task_id"],
        from_agent=row["from_agent"],
        to_agent=row["to_agent"],
        operator_id=row["operator_id"],
        workspace_path=row["workspace_path"],
        status=row["status"],
        state=row["state"],
        depth=row["depth"],
        instruction=row["instruction"],
        timeout_seconds=row["timeout_seconds"],
        session_id=row["session_id"],
        card_message_id=row["card_message_id"],
        approval_request_id=row["approval_request_id"],
        error=json.loads(row["error_json"]) if row["error_json"] else None,
        result_summary=row["result_summary"],
        voice_brief=row["voice_brief"],
        metadata=json.loads(row["metadata_json"] or "{}"),
        client_request_id=row["client_request_id"],
        acknowledged_at=row["acknowledged_at"],
        deadline_at=row["deadline_at"],
        deadline_at_ms=row["deadline_at_ms"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


def _row_to_agent_task_event(row: sqlite3.Row) -> AgentTaskEventRecord:
    return AgentTaskEventRecord(
        event_id=row["event_id"],
        task_id=row["task_id"],
        event_type=row["event_type"],
        status=row["status"],
        state=row["state"],
        agent_id=row["agent_id"],
        from_agent=row["from_agent"],
        to_agent=row["to_agent"],
        root_task_id=row["root_task_id"],
        parent_task_id=row["parent_task_id"],
        operator_id=row["operator_id"],
        workspace_path=row["workspace_path"],
        depth=row["depth"],
        severity=row["severity"],
        voice_brief=row["voice_brief"],
        summary=row["summary"],
        error=json.loads(row["error_json"]) if row["error_json"] else None,
        approval_request_id=row["approval_request_id"],
        metadata=json.loads(row["metadata_json"] or "{}"),
        created_at=row["created_at"],
        created_at_ms=row["created_at_ms"],
    )


_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        current_state TEXT NOT NULL CHECK (current_state IN ('Running', 'Done', 'NeedApproval', 'Error')),
        last_voice_brief TEXT CHECK (last_voice_brief IS NULL OR length(last_voice_brief) <= 40),
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_requests (
        request_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        source TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        tool_input_json TEXT NOT NULL,
        plan_hash TEXT NOT NULL,
        risk_level TEXT NOT NULL CHECK (risk_level IN ('L1', 'L2', 'L3')),
        status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'failed_closed')),
        voice_brief TEXT CHECK (voice_brief IS NULL OR (length(voice_brief) >= 1 AND length(voice_brief) <= 40)),
        context_json TEXT NOT NULL DEFAULT '{}',
        timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds > 0 AND timeout_seconds <= 86400),
        fail_closed INTEGER NOT NULL DEFAULT 1 CHECK (fail_closed = 1),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        expires_at_ms INTEGER NOT NULL,
        decided_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_approval_requests_status_expires
        ON approval_requests (status, expires_at_ms)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_approval_requests_session
        ON approval_requests (session_id, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_decisions (
        decision_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL UNIQUE REFERENCES approval_requests(request_id) ON DELETE RESTRICT,
        session_id TEXT NOT NULL,
        plan_hash TEXT NOT NULL,
        behavior TEXT NOT NULL CHECK (behavior IN ('allow', 'deny')),
        reason_code TEXT NOT NULL,
        decided_by TEXT NOT NULL,
        instruction TEXT,
        selected_option TEXT,
        fail_closed_triggered INTEGER NOT NULL CHECK (fail_closed_triggered IN (0, 1)),
        decided_at TEXT NOT NULL,
        CHECK (fail_closed_triggered = 0 OR behavior = 'deny')
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL,
        source TEXT NOT NULL,
        event_type TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('Running', 'Done', 'NeedApproval', 'Error')),
        severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'error', 'critical')),
        voice_brief TEXT NOT NULL CHECK (length(voice_brief) >= 1 AND length(voice_brief) <= 40),
        summary TEXT,
        metrics_json TEXT NOT NULL DEFAULT '{}',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_event_logs_session_time
        ON event_logs (session_id, created_at_ms DESC, id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_event_logs_state_time
        ON event_logs (state, created_at_ms DESC, id DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS remote_tasks (
        task_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        project_name TEXT NOT NULL,
        workspace_path TEXT NOT NULL,
        conversation_id TEXT,
        prompt TEXT NOT NULL,
        mode TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'timeout')),
        operator_id TEXT NOT NULL,
        launcher_card_message_id TEXT,
        running_card_message_id TEXT,
        result_card_message_id TEXT,
        summary TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        finished_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_remote_tasks_status_created
        ON remote_tasks (status, created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_remote_tasks_conversation
        ON remote_tasks (conversation_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS feishu_card_sessions (
        message_id TEXT PRIMARY KEY,
        card_kind TEXT NOT NULL CHECK (card_kind IN ('launcher_panel', 'new_workspace_panel', 'task_running', 'task_result')),
        project_id TEXT,
        project_name TEXT,
        workspace_path TEXT,
        conversation_id TEXT,
        conversation_title TEXT,
        mode TEXT NOT NULL DEFAULT 'default',
        task_id TEXT,
        operator_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        harness TEXT NOT NULL DEFAULT 'antigravity',
        agent_id TEXT,
        channel_account TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_feishu_card_sessions_updated
        ON feishu_card_sessions (updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS agents (
        agent_id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        capabilities_json TEXT NOT NULL DEFAULT '[]',
        workspace_roots_json TEXT NOT NULL DEFAULT '[]',
        allowed_delegators_json TEXT NOT NULL DEFAULT '[]',
        description TEXT NOT NULL DEFAULT '',
        remote_launch_json TEXT NOT NULL DEFAULT '{}',
        runtime_status TEXT NOT NULL DEFAULT 'registered',
        last_heartbeat_at TEXT,
        last_heartbeat_ms INTEGER,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_tasks (
        task_id TEXT PRIMARY KEY,
        parent_task_id TEXT,
        root_task_id TEXT NOT NULL,
        from_agent TEXT NOT NULL,
        to_agent TEXT NOT NULL,
        operator_id TEXT NOT NULL,
        workspace_path TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'waiting_approval', 'completed', 'failed', 'cancelled', 'timeout')),
        state TEXT NOT NULL CHECK (state IN ('Running', 'Done', 'NeedApproval', 'Error')),
        depth INTEGER NOT NULL CHECK (depth >= 0 AND depth <= 8),
        instruction TEXT,
        timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds > 0 AND timeout_seconds <= 86400),
        session_id TEXT NOT NULL,
        card_message_id TEXT,
        approval_request_id TEXT,
        error_json TEXT,
        result_summary TEXT,
        voice_brief TEXT CHECK (voice_brief IS NULL OR (length(voice_brief) >= 1 AND length(voice_brief) <= 40)),
        metadata_json TEXT NOT NULL DEFAULT '{}',
        client_request_id TEXT,
        acknowledged_at TEXT,
        deadline_at TEXT NOT NULL,
        deadline_at_ms INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        UNIQUE (from_agent, client_request_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_queue
        ON agent_tasks (to_agent, status, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_parent
        ON agent_tasks (parent_task_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_root
        ON agent_tasks (root_task_id, depth)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_deadline
        ON agent_tasks (status, deadline_at_ms)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_tasks_session
        ON agent_tasks (session_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS codex_task_deliveries (
        task_id TEXT PRIMARY KEY REFERENCES agent_tasks(task_id) ON DELETE RESTRICT,
        thread_id TEXT NOT NULL,
        turn_id TEXT,
        phase TEXT NOT NULL CHECK (phase IN ('ready', 'sent', 'settled'))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_codex_deliveries_thread_pending
        ON codex_task_deliveries (thread_id, phase)
    """,
    """
    CREATE TABLE IF NOT EXISTS codex_desktop_threads (
        thread_id TEXT PRIMARY KEY
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_task_events (
        event_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE RESTRICT,
        event_type TEXT NOT NULL CHECK (event_type IN ('task_created', 'task_started', 'task_progress', 'task_waiting_approval', 'task_completed', 'task_failed', 'task_cancelled', 'task_timeout')),
        status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'waiting_approval', 'completed', 'failed', 'cancelled', 'timeout')),
        state TEXT NOT NULL CHECK (state IN ('Running', 'Done', 'NeedApproval', 'Error')),
        agent_id TEXT NOT NULL,
        from_agent TEXT NOT NULL,
        to_agent TEXT NOT NULL,
        root_task_id TEXT NOT NULL,
        parent_task_id TEXT,
        operator_id TEXT NOT NULL,
        workspace_path TEXT NOT NULL,
        depth INTEGER NOT NULL CHECK (depth >= 0 AND depth <= 8),
        severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'error', 'critical')),
        voice_brief TEXT CHECK (voice_brief IS NULL OR (length(voice_brief) >= 1 AND length(voice_brief) <= 40)),
        summary TEXT,
        error_json TEXT,
        approval_request_id TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_task_events_task_time
        ON agent_task_events (task_id, created_at_ms ASC, event_id ASC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_task_events_agent_time
        ON agent_task_events (agent_id, created_at_ms DESC)
    """,
)


class SQLiteStorage:
    """基于标准 SQLite（WAL 模式）的审批与事件持久化存储引擎。"""

    def __init__(self, db_path: Path | str) -> None:
        self._db_target = str(db_path)
        self._is_memory = self._db_target == ":memory:" or "mode=memory" in self._db_target
        if not self._is_memory:
            resolved = Path(db_path).expanduser()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._db_target = str(resolved)

        # isolation_level=None 以便完全由 _tx() 显式控制 BEGIN IMMEDIATE 原子事务
        # RLock 防止工作线程与后台超时扫描线程交错调用同一连接导致嵌套事务冲突
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self._db_target,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        self._conn.execute("PRAGMA synchronous = NORMAL;")
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode = WAL;")

    def __enter__(self) -> SQLiteStorage:
        self.initialize()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """关闭数据库连接。"""
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
            else:
                self._conn.execute("COMMIT;")

    def initialize(self) -> None:
        """幂等初始化数据库表结构并执行旧库增量迁移。"""
        with self._tx():
            for ddl in _DDL_STATEMENTS:
                self._conn.execute(ddl)
            # 兼容升级既有库：为 feishu_card_sessions 幂等补齐 harness 路由预留列
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(feishu_card_sessions)").fetchall()
            }
            if "harness" not in cols:
                self._conn.execute(
                    "ALTER TABLE feishu_card_sessions ADD COLUMN harness TEXT NOT NULL DEFAULT 'antigravity'"
                )
            # 多 Agent 任务总线：卡片会话幂等补齐 agent_id / channel_account，保留旧记录默认值
            if "agent_id" not in cols:
                self._conn.execute(
                    "ALTER TABLE feishu_card_sessions ADD COLUMN agent_id TEXT"
                )
            if "channel_account" not in cols:
                self._conn.execute(
                    "ALTER TABLE feishu_card_sessions ADD COLUMN channel_account TEXT"
                )
            now_iso = _format_iso_utc(_utc_now())
            self._conn.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at)
                VALUES (?, ?)
                """,
                (SCHEMA_VERSION, now_iso),
            )

    def _upsert_session_tx(
        self,
        *,
        session_id: str,
        source: str,
        state: str,
        voice_brief: str | None,
        now_iso: str,
    ) -> None:
        existing = self._conn.execute(
            "SELECT session_id, last_voice_brief FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO sessions (
                    session_id, source, current_state, last_voice_brief,
                    metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, '{}', ?, ?)
                """,
                (session_id, source, state, voice_brief, now_iso, now_iso),
            )
        else:
            brief_to_store = (
                voice_brief if voice_brief is not None else existing["last_voice_brief"]
            )
            self._conn.execute(
                """
                UPDATE sessions
                SET current_state = ?, last_voice_brief = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (state, brief_to_store, now_iso, session_id),
            )

    def create_approval_request(
        self,
        request: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> ApprovalRecord:
        """校验并持久化一条审批请求。"""
        request_id = request.get("request_id")
        session_id = request.get("session_id")
        source = request.get("source")
        tool_name = request.get("tool_name")
        tool_input = request.get("tool_input")
        plan_hash = request.get("plan_hash")
        risk_level = request.get("risk_level")
        timeout_seconds = request.get("timeout_seconds")
        fail_closed = request.get("fail_closed")
        voice_brief = request.get("voice_brief")
        context = request.get("context") or {}

        if not isinstance(request_id, str) or not request_id:
            raise ValueError("request_id 必须为非空字符串")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id 必须为非空字符串")
        if source not in _VALID_SOURCES:
            raise ValueError(f"非法的 source: {source!r}")
        if not isinstance(tool_name, str) or not tool_name:
            raise ValueError("tool_name 必须为非空字符串")
        if not isinstance(tool_input, dict):
            raise ValueError("tool_input 必须为 dict 对象")
        if not isinstance(plan_hash, str) or not _PLAN_HASH_RE.match(plan_hash):
            raise ValueError(f"非法的 plan_hash 格式: {plan_hash!r}")
        if risk_level not in _VALID_RISK_LEVELS:
            raise ValueError(f"非法的 risk_level: {risk_level!r}")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not (1 <= timeout_seconds <= 86400)
        ):
            raise ValueError(f"timeout_seconds 必须为 1..86400 整数: {timeout_seconds!r}")
        if fail_closed is not True:
            raise ValueError("安全底线拒绝：fail_closed 必须为 True")
        if voice_brief is not None:
            if not isinstance(voice_brief, str) or not (
                1 <= len(voice_brief) <= MAX_VOICE_BRIEF_CHARS
            ):
                raise ValueError(
                    f"voice_brief 长度必须在 1..{MAX_VOICE_BRIEF_CHARS} 之间"
                )
        if not isinstance(context, dict):
            raise ValueError("context 必须为 dict 对象")

        now = _utc_now(now_utc)
        expires = now + timedelta(seconds=timeout_seconds)
        created_iso = _format_iso_utc(now)
        expires_iso = _format_iso_utc(expires)
        expires_ms = _to_epoch_ms(expires)

        tool_input_json = canonicalize_jcs(tool_input)
        context_json = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        session_state = (
            AgentState.NEED_APPROVAL.value
            if risk_level == RiskLevel.L3.value
            else AgentState.RUNNING.value
        )

        try:
            with self._tx():
                self._conn.execute(
                    """
                    INSERT INTO approval_requests (
                        request_id, session_id, source, tool_name, tool_input_json,
                        plan_hash, risk_level, status, voice_brief, context_json,
                        timeout_seconds, fail_closed, created_at, expires_at,
                        expires_at_ms, decided_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, 1, ?, ?, ?, NULL)
                    """,
                    (
                        request_id,
                        session_id,
                        source,
                        tool_name,
                        tool_input_json,
                        plan_hash,
                        risk_level,
                        voice_brief,
                        context_json,
                        timeout_seconds,
                        created_iso,
                        expires_iso,
                        expires_ms,
                    ),
                )
                self._upsert_session_tx(
                    session_id=session_id,
                    source=source,
                    state=session_state,
                    voice_brief=voice_brief,
                    now_iso=created_iso,
                )
                row = self._conn.execute(
                    "SELECT * FROM approval_requests WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecordError(
                f"审批请求 {request_id!r} 已存在或违反完整性约束: {exc}"
            ) from exc

        assert row is not None
        return _row_to_approval(row)

    def _insert_decision_tx(
        self,
        *,
        request_id: str,
        session_id: str,
        plan_hash: str,
        behavior: str,
        reason_code: str,
        decided_by: str,
        instruction: str | None,
        selected_option: str | None,
        fail_closed_triggered: bool,
        new_request_status: str,
        new_session_state: str,
        now_iso: str,
    ) -> DecisionRecord:
        decision_id = f"dec_{uuid.uuid4().hex}"
        self._conn.execute(
            """
            UPDATE approval_requests
            SET status = ?, decided_at = ?
            WHERE request_id = ?
            """,
            (new_request_status, now_iso, request_id),
        )
        self._conn.execute(
            """
            INSERT INTO approval_decisions (
                decision_id, request_id, session_id, plan_hash, behavior,
                reason_code, decided_by, instruction, selected_option,
                fail_closed_triggered, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                decision_id,
                request_id,
                session_id,
                plan_hash,
                behavior,
                reason_code,
                decided_by,
                instruction,
                selected_option,
                1 if fail_closed_triggered else 0,
                now_iso,
            ),
        )
        self._conn.execute(
            """
            UPDATE sessions
            SET current_state = ?, updated_at = ?
            WHERE session_id = ?
            """,
            (new_session_state, now_iso, session_id),
        )
        row = self._conn.execute(
            "SELECT * FROM approval_decisions WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        assert row is not None
        return _row_to_decision(row)

    def record_approval_decision(
        self,
        decision: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> DecisionRecord:
        """原子化记录审批决策，并在 PlanHash 失配或超时时强制触发 Fail-Closed 拒绝。"""
        request_id = decision.get("request_id")
        plan_hash = decision.get("plan_hash")
        behavior = decision.get("behavior")
        reason_code = decision.get("reason_code")
        decided_by = decision.get("decided_by")
        instruction = decision.get("instruction")
        selected_option = decision.get("selected_option")
        fail_closed_triggered = decision.get("fail_closed_triggered", False)

        if not isinstance(request_id, str) or not request_id:
            raise ValueError("request_id 必须为非空字符串")
        if not isinstance(plan_hash, str) or not _PLAN_HASH_RE.match(plan_hash):
            raise ValueError(f"非法的 plan_hash 格式: {plan_hash!r}")
        if behavior not in _VALID_BEHAVIORS:
            raise ValueError(f"非法的 behavior: {behavior!r}")
        if reason_code not in _VALID_REASON_CODES:
            raise ValueError(f"非法的 reason_code: {reason_code!r}")
        if decided_by not in _VALID_DECIDED_BY:
            raise ValueError(f"非法的 decided_by: {decided_by!r}")
        if not isinstance(fail_closed_triggered, bool):
            raise ValueError("fail_closed_triggered 必须为布尔值")
        if fail_closed_triggered and behavior != DecisionBehavior.DENY.value:
            raise ValueError("Fail-Closed 触发时 behavior 必须为 deny")
        if reason_code in _DENY_ONLY_REASONS and behavior != DecisionBehavior.DENY.value:
            raise ValueError(f"reason_code={reason_code!r} 不允许 behavior='allow'")

        now = _utc_now(now_utc)
        now_iso = _format_iso_utc(now)
        now_ms = _to_epoch_ms(now)

        with self._tx():
            req_row = self._conn.execute(
                "SELECT * FROM approval_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if req_row is None:
                raise ApprovalNotFoundError(f"审批请求不存在: {request_id!r}")
            if req_row["status"] != "pending":
                raise ApprovalAlreadyDecidedError(
                    f"审批请求 {request_id!r} 已处于终态 {req_row['status']!r}，禁止重复决策"
                )

            # 1. PlanHash 强一致性校验（Fail-Closed 兜底）
            if not hmac.compare_digest(plan_hash, req_row["plan_hash"]):
                mismatch_note = "plan_hash_mismatch: 决策摘要与挂起请求不一致，已强制 Fail-Closed 拒绝"
                return self._insert_decision_tx(
                    request_id=request_id,
                    session_id=req_row["session_id"],
                    plan_hash=req_row["plan_hash"],
                    behavior=DecisionBehavior.DENY.value,
                    reason_code=DecisionReasonCode.PLAN_HASH_MISMATCH_FAIL_CLOSED.value,
                    decided_by="fail_closed_guard",
                    instruction=mismatch_note,
                    selected_option=None,
                    fail_closed_triggered=True,
                    new_request_status="failed_closed",
                    new_session_state=AgentState.ERROR.value,
                    now_iso=now_iso,
                )

            # 2. 审批窗口超时兜底（迟到的 allow 一律转为超时 Fail-Closed 拒绝）
            if now_ms > req_row["expires_at_ms"] and behavior == DecisionBehavior.ALLOW.value:
                return self._insert_decision_tx(
                    request_id=request_id,
                    session_id=req_row["session_id"],
                    plan_hash=req_row["plan_hash"],
                    behavior=DecisionBehavior.DENY.value,
                    reason_code=DecisionReasonCode.TIMEOUT_FAIL_CLOSED.value,
                    decided_by="timeout_guard",
                    instruction=instruction,
                    selected_option=None,
                    fail_closed_triggered=True,
                    new_request_status="expired",
                    new_session_state=AgentState.ERROR.value,
                    now_iso=now_iso,
                )

            # 3. 正常决策落盘
            if behavior == DecisionBehavior.ALLOW.value:
                new_status = "approved"
                new_state = AgentState.RUNNING.value
            elif fail_closed_triggered:
                new_status = "failed_closed"
                new_state = AgentState.ERROR.value
            else:
                new_status = "denied"
                new_state = AgentState.RUNNING.value

            return self._insert_decision_tx(
                request_id=request_id,
                session_id=req_row["session_id"],
                plan_hash=req_row["plan_hash"],
                behavior=behavior,
                reason_code=reason_code,
                decided_by=decided_by,
                instruction=instruction,
                selected_option=selected_option,
                fail_closed_triggered=fail_closed_triggered,
                new_request_status=new_status,
                new_session_state=new_state,
                now_iso=now_iso,
            )

    def expire_pending_approvals(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> list[DecisionRecord]:
        """扫描并将所有已超时的 pending 请求原子转为 Fail-Closed 拒绝状态。"""
        now = _utc_now(now_utc)
        now_iso = _format_iso_utc(now)
        now_ms = _to_epoch_ms(now)

        decisions: list[DecisionRecord] = []
        with self._tx():
            expired_rows = self._conn.execute(
                """
                SELECT * FROM approval_requests
                WHERE status = 'pending' AND expires_at_ms <= ?
                ORDER BY expires_at_ms ASC, created_at ASC
                """,
                (now_ms,),
            ).fetchall()
            for req_row in expired_rows:
                dec = self._insert_decision_tx(
                    request_id=req_row["request_id"],
                    session_id=req_row["session_id"],
                    plan_hash=req_row["plan_hash"],
                    behavior=DecisionBehavior.DENY.value,
                    reason_code=DecisionReasonCode.TIMEOUT_FAIL_CLOSED.value,
                    decided_by="timeout_guard",
                    instruction=None,
                    selected_option=None,
                    fail_closed_triggered=True,
                    new_request_status="expired",
                    new_session_state=AgentState.ERROR.value,
                    now_iso=now_iso,
                )
                decisions.append(dec)
        return decisions

    def fail_close_pending_approvals(
        self,
        reason_code: str = DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED.value,
        *,
        session_id: str | None = None,
        now_utc: datetime | None = None,
    ) -> list[DecisionRecord]:
        """在中继失联或网关异常关闭时，对挂起审批执行 Fail-Closed 拒绝。"""
        if reason_code not in _DENY_ONLY_REASONS:
            raise ValueError(f"fail_close_pending_approvals 仅接受拒绝原因码: {reason_code!r}")

        now = _utc_now(now_utc)
        now_iso = _format_iso_utc(now)

        decisions: list[DecisionRecord] = []
        with self._tx():
            if session_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM approval_requests WHERE status = 'pending' ORDER BY created_at ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM approval_requests
                    WHERE status = 'pending' AND session_id = ?
                    ORDER BY created_at ASC
                    """,
                    (session_id,),
                ).fetchall()

            for req_row in rows:
                dec = self._insert_decision_tx(
                    request_id=req_row["request_id"],
                    session_id=req_row["session_id"],
                    plan_hash=req_row["plan_hash"],
                    behavior=DecisionBehavior.DENY.value,
                    reason_code=reason_code,
                    decided_by="fail_closed_guard",
                    instruction=None,
                    selected_option=None,
                    fail_closed_triggered=True,
                    new_request_status="failed_closed",
                    new_session_state=AgentState.ERROR.value,
                    now_iso=now_iso,
                )
                decisions.append(dec)
        return decisions

    def get_approval(self, request_id: str) -> ApprovalWithDecision | None:
        """按 request_id 查询审批请求及其决策记录。"""
        with self._lock:
            req_row = self._conn.execute(
                "SELECT * FROM approval_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if req_row is None:
                return None
            dec_row = self._conn.execute(
                "SELECT * FROM approval_decisions WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return ApprovalWithDecision(
                request=_row_to_approval(req_row),
                decision=_row_to_decision(dec_row) if dec_row is not None else None,
            )

    def list_pending_approvals(
        self, *, session_id: str | None = None
    ) -> list[ApprovalRecord]:
        """列出所有仍处于 pending 状态的审批请求。"""
        with self._lock:
            if session_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM approval_requests WHERE status = 'pending' ORDER BY created_at ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM approval_requests
                    WHERE status = 'pending' AND session_id = ?
                    ORDER BY created_at ASC
                    """,
                    (session_id,),
                ).fetchall()
            return [_row_to_approval(r) for r in rows]

    def list_approval_history(
        self, *, session_id: str | None = None, limit: int = 50
    ) -> list[ApprovalWithDecision]:
        """按时间倒序查询审批历史与决策结果。"""
        with self._lock:
            if session_id is None:
                req_rows = self._conn.execute(
                    """
                    SELECT * FROM approval_requests
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                req_rows = self._conn.execute(
                    """
                    SELECT * FROM approval_requests
                    WHERE session_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (session_id, limit),
                ).fetchall()

            results: list[ApprovalWithDecision] = []
            for req_row in req_rows:
                dec_row = self._conn.execute(
                    "SELECT * FROM approval_decisions WHERE request_id = ?",
                    (req_row["request_id"],),
                ).fetchone()
                results.append(
                    ApprovalWithDecision(
                        request=_row_to_approval(req_row),
                        decision=_row_to_decision(dec_row) if dec_row is not None else None,
                    )
                )
            return results

    def append_event(
        self,
        event: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> EventRecord:
        """写入一条事件通知流水，并同步更新所属会话状态。"""
        event_id = event.get("event_id")
        session_id = event.get("session_id")
        source = event.get("source")
        event_type = event.get("event_type")
        state = event.get("state")
        severity = event.get("severity")
        voice_brief = event.get("voice_brief")
        summary = event.get("summary")
        metrics = event.get("metrics") or {}
        metadata = event.get("metadata") or {}

        if not isinstance(event_id, str) or not event_id:
            raise ValueError("event_id 必须为非空字符串")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id 必须为非空字符串")
        if source not in _VALID_SOURCES:
            raise ValueError(f"非法的 source: {source!r}")
        if not isinstance(event_type, str) or not event_type:
            raise ValueError("event_type 必须为非空字符串")
        if state not in _VALID_STATES:
            raise ValueError(f"非法的 state: {state!r}")
        if severity not in _VALID_SEVERITIES:
            raise ValueError(f"非法的 severity: {severity!r}")
        if not isinstance(voice_brief, str) or not (
            1 <= len(voice_brief) <= MAX_VOICE_BRIEF_CHARS
        ):
            raise ValueError(
                f"voice_brief 必须为 1..{MAX_VOICE_BRIEF_CHARS} 字符的非空字符串"
            )
        if not isinstance(metrics, dict) or not isinstance(metadata, dict):
            raise ValueError("metrics 与 metadata 必须为 dict 对象")

        now = _utc_now(now_utc)
        now_iso = _format_iso_utc(now)
        now_ms = _to_epoch_ms(now)

        metrics_json = json.dumps(metrics, ensure_ascii=False, separators=(",", ":"))
        metadata_json = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))

        try:
            with self._tx():
                cursor = self._conn.execute(
                    """
                    INSERT INTO event_logs (
                        event_id, session_id, source, event_type, state, severity,
                        voice_brief, summary, metrics_json, metadata_json,
                        created_at, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        session_id,
                        source,
                        event_type,
                        state,
                        severity,
                        voice_brief,
                        summary,
                        metrics_json,
                        metadata_json,
                        now_iso,
                        now_ms,
                    ),
                )
                self._upsert_session_tx(
                    session_id=session_id,
                    source=source,
                    state=state,
                    voice_brief=voice_brief,
                    now_iso=now_iso,
                )
                row = self._conn.execute(
                    "SELECT * FROM event_logs WHERE id = ?",
                    (cursor.lastrowid,),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecordError(
                f"事件 {event_id!r} 已存在或违反完整性约束: {exc}"
            ) from exc

        assert row is not None
        return _row_to_event(row)

    def get_event(self, event_id: str) -> EventRecord | None:
        """按唯一事件 ID 核对历史卡片，不受最近事件查询条数限制。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM event_logs WHERE event_id = ?", (event_id,)
            ).fetchone()
        return _row_to_event(row) if row is not None else None

    def list_events(
        self,
        *,
        session_id: str | None = None,
        state: str | None = None,
        limit: int = 50,
    ) -> list[EventRecord]:
        """按时间倒序查询事件流水，支持按 session_id 与 state 过滤。"""
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if state is not None:
            clauses.append("state = ?")
            params.append(state)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM event_logs
                {where_sql}
                ORDER BY created_at_ms DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [_row_to_event(r) for r in rows]

    def get_session(self, session_id: str) -> SessionRecord | None:
        """查询单个会话当前状态记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return _row_to_session(row) if row is not None else None

    def list_sessions(self, *, limit: int = 50) -> list[SessionRecord]:
        """按最近更新时间倒序查询会话列表。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_session(r) for r in rows]

    def create_remote_task(
        self,
        task: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> RemoteTaskRecord:
        """创建并持久化一条飞书远程发起的任务记录。"""
        task_id = task.get("task_id")
        project_id = task.get("project_id")
        project_name = task.get("project_name")
        workspace_path = task.get("workspace_path")
        conversation_id = task.get("conversation_id")
        prompt = task.get("prompt")
        mode = str(task.get("mode") or "default")
        status = str(task.get("status") or "queued")
        operator_id = task.get("operator_id")

        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id 必须为非空字符串")
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id 必须为非空字符串")
        if not isinstance(project_name, str) or not project_name.strip():
            raise ValueError("project_name 必须为非空字符串")
        if not isinstance(workspace_path, str) or not workspace_path.strip():
            raise ValueError("workspace_path 必须为非空字符串")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt 必须为非空字符串")
        if status not in _VALID_REMOTE_TASK_STATUSES:
            raise ValueError(f"非法的远程任务状态: {status!r}")
        if not isinstance(operator_id, str) or not operator_id.strip():
            raise ValueError("operator_id 必须为非空字符串")

        now_iso = _format_iso_utc(_utc_now(now_utc))
        try:
            with self._tx():
                self._conn.execute(
                    """
                    INSERT INTO remote_tasks (
                        task_id, project_id, project_name, workspace_path,
                        conversation_id, prompt, mode, status, operator_id,
                        launcher_card_message_id, running_card_message_id,
                        result_card_message_id, summary, error,
                        created_at, updated_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id.strip(),
                        project_id.strip(),
                        project_name.strip(),
                        workspace_path.strip(),
                        conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None,
                        prompt,
                        mode,
                        status,
                        operator_id.strip(),
                        task.get("launcher_card_message_id"),
                        task.get("running_card_message_id"),
                        task.get("result_card_message_id"),
                        task.get("summary"),
                        task.get("error"),
                        now_iso,
                        now_iso,
                        task.get("finished_at"),
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM remote_tasks WHERE task_id = ?",
                    (task_id.strip(),),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecordError(
                f"远程任务 {task_id!r} 已存在或违反约束: {exc}"
            ) from exc

        assert row is not None
        return _row_to_remote_task(row)

    def update_remote_task(
        self,
        task_id: str,
        *,
        now_utc: datetime | None = None,
        **fields: Any,
    ) -> RemoteTaskRecord:
        """原子更新既有远程任务状态、关联卡片 ID、对话 ID 或结果摘要。"""
        if not task_id or not isinstance(task_id, str):
            raise ValueError("task_id 必须为非空字符串")
        unknown = set(fields.keys()) - _REMOTE_TASK_UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"不允许更新字段: {sorted(unknown)}")
        if "status" in fields and fields["status"] not in _VALID_REMOTE_TASK_STATUSES:
            raise ValueError(f"非法的远程任务状态: {fields['status']!r}")

        now_iso = _format_iso_utc(_utc_now(now_utc))
        assignments = ["updated_at = ?"]
        params: list[Any] = [now_iso]
        for key, val in fields.items():
            assignments.append(f"{key} = ?")
            params.append(val)
        params.append(task_id)

        with self._tx():
            cursor = self._conn.execute(
                f"UPDATE remote_tasks SET {', '.join(assignments)} WHERE task_id = ?",
                params,
            )
            if cursor.rowcount == 0:
                raise StorageError(f"远程任务不存在: {task_id!r}")
            row = self._conn.execute(
                "SELECT * FROM remote_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        assert row is not None
        return _row_to_remote_task(row)

    def get_remote_task(self, task_id: str) -> RemoteTaskRecord | None:
        """按 task_id 查询远程任务记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM remote_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return _row_to_remote_task(row) if row is not None else None

    def list_remote_tasks(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[RemoteTaskRecord]:
        """按创建时间倒序查询远程任务列表。"""
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    "SELECT * FROM remote_tasks ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM remote_tasks
                    WHERE status = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
        return [_row_to_remote_task(r) for r in rows]

    def upsert_card_session(
        self,
        session: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> CardSessionRecord:
        """持久化或刷新飞书卡片消息 ID 对应的工作区/对话/运行上下文。"""
        message_id = session.get("message_id")
        card_kind = session.get("card_kind")
        operator_id = session.get("operator_id")
        mode = str(session.get("mode") or "default")
        harness = str(session.get("harness") or "antigravity").strip() or "antigravity"
        raw_agent_id = session.get("agent_id")
        agent_id = (
            raw_agent_id.strip()
            if isinstance(raw_agent_id, str) and raw_agent_id.strip()
            else None
        )
        raw_channel_account = session.get("channel_account")
        channel_account = (
            raw_channel_account.strip()
            if isinstance(raw_channel_account, str) and raw_channel_account.strip()
            else None
        )

        if not isinstance(message_id, str) or not message_id.strip():
            raise ValueError("message_id 必须为非空字符串")
        if card_kind not in _VALID_CARD_KINDS:
            raise ValueError(f"非法的 card_kind: {card_kind!r}")
        if not isinstance(operator_id, str) or not operator_id.strip():
            raise ValueError("operator_id 必须为非空字符串")

        now_iso = _format_iso_utc(_utc_now(now_utc))
        msg_id = message_id.strip()
        with self._tx():
            conversation_id = session.get("conversation_id")
            if harness == "codex" and session.get("task_id"):
                delivery = self.get_codex_delivery(session["task_id"])
                if delivery is not None:
                    conversation_id = delivery.thread_id
            self._conn.execute(
                """
                INSERT INTO feishu_card_sessions (
                    message_id, card_kind, project_id, project_name, workspace_path,
                    conversation_id, conversation_title, mode, task_id,
                    operator_id, created_at, updated_at, harness, agent_id,
                    channel_account
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    card_kind = excluded.card_kind,
                    project_id = excluded.project_id,
                    project_name = excluded.project_name,
                    workspace_path = excluded.workspace_path,
                    conversation_id = excluded.conversation_id,
                    conversation_title = excluded.conversation_title,
                    mode = excluded.mode,
                    task_id = excluded.task_id,
                    operator_id = excluded.operator_id,
                    updated_at = excluded.updated_at,
                    harness = excluded.harness,
                    agent_id = excluded.agent_id,
                    channel_account = excluded.channel_account
                """,
                (
                    msg_id,
                    card_kind,
                    session.get("project_id"),
                    session.get("project_name"),
                    session.get("workspace_path"),
                    conversation_id,
                    session.get("conversation_title"),
                    mode,
                    session.get("task_id"),
                    operator_id.strip(),
                    now_iso,
                    now_iso,
                    harness,
                    agent_id,
                    channel_account,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM feishu_card_sessions WHERE message_id = ?",
                (msg_id,),
            ).fetchone()
        assert row is not None
        return _row_to_card_session(row)

    def get_card_session(self, message_id: str) -> CardSessionRecord | None:
        """按飞书 message_id 查询卡片持久化上下文。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM feishu_card_sessions WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        return _row_to_card_session(row) if row is not None else None

    def list_finished_codex_running_cards(self) -> list[tuple[CardSessionRecord, str, str]]:
        """查询任务已终结且飞书启动卡仍待更新的 Codex 会话。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.*, t.status, t.instruction
                FROM feishu_card_sessions AS c JOIN agent_tasks AS t ON t.task_id = c.task_id
                WHERE c.harness = 'codex' AND c.card_kind = 'task_running'
                  AND c.project_name IS NOT NULL AND t.to_agent = 'codex'
                  AND t.finished_at IS NOT NULL
                """
            ).fetchall()
        return [(_row_to_card_session(row), row["status"], row["instruction"]) for row in rows]

    def mark_codex_running_card_finished(self, message_id: str, task_id: str) -> None:
        """飞书确认更新后，标记该卡片已进入终态并保留其线程映射。"""
        with self._tx():
            self._conn.execute(
                """
                UPDATE feishu_card_sessions SET card_kind = 'task_result', updated_at = ?
                WHERE message_id = ? AND task_id = ? AND harness = 'codex' AND card_kind = 'task_running'
                """,
                (_format_iso_utc(_utc_now()), message_id, task_id),
            )

    # ===== 多 Agent 注册中心 =====

    @staticmethod
    def _validate_agent_id(value: Any, label: str = "agent_id") -> str:
        if not isinstance(value, str) or not _AGENT_ID_RE.match(value.strip()):
            raise ValueError(f"非法的 {label}: {value!r}")
        return value.strip()

    @staticmethod
    def _validate_task_error(value: Any) -> dict[str, Any] | None:
        """校验任务结构化错误对象，确保错误码与字段符合协议契约。"""
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("error 必须为 JSON 对象")
        code = value.get("code")
        message = value.get("message")
        if not isinstance(code, str) or not _TASK_ERROR_CODE_RE.match(code):
            raise ValueError(f"非法的 task error.code: {code!r}")
        if not isinstance(message, str) or not (1 <= len(message) <= 1000):
            raise ValueError("task error.message 长度必须在 1..1000 之间")
        cleaned: dict[str, Any] = {"code": code, "message": message}
        for flag in ("fail_closed", "retryable"):
            if flag in value:
                if not isinstance(value[flag], bool):
                    raise ValueError(f"task error.{flag} 必须为布尔值")
                cleaned[flag] = value[flag]
        return cleaned

    def _upsert_agent_tx(
        self,
        descriptor: dict[str, Any],
        *,
        now_iso: str,
    ) -> AgentRecord:
        """在既有事务内幂等写入单个 Agent 声明，保留运行期心跳与状态字段。"""
        if not isinstance(descriptor, dict):
            raise ValueError("Agent 描述符必须为 JSON 对象")
        agent_id = self._validate_agent_id(descriptor.get("agent_id"))
        display_name = descriptor.get("display_name") or agent_id
        if not isinstance(display_name, str) or not display_name.strip():
            raise ValueError("display_name 必须为非空字符串")
        enabled = descriptor.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须为布尔值")
        capabilities = descriptor.get("capabilities") or []
        workspace_roots = descriptor.get("workspace_roots") or []
        allowed_delegators = descriptor.get("allowed_delegators") or []
        for label, items in (
            ("capabilities", capabilities),
            ("workspace_roots", workspace_roots),
            ("allowed_delegators", allowed_delegators),
        ):
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                raise ValueError(f"Agent {label} 必须为字符串数组")
        remote_launch = descriptor.get("remote_launch") or {}
        if not isinstance(remote_launch, dict):
            raise ValueError("Agent remote_launch 必须为 JSON 对象")
        description = descriptor.get("description") or ""
        if not isinstance(description, str):
            raise ValueError("Agent description 必须为字符串")
        metadata = descriptor.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("Agent metadata 必须为 JSON 对象")

        existing = self._conn.execute(
            "SELECT * FROM agents WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO agents (
                    agent_id, display_name, enabled, capabilities_json,
                    workspace_roots_json, allowed_delegators_json, description,
                    remote_launch_json, runtime_status, last_heartbeat_at,
                    last_heartbeat_ms, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'registered', NULL, NULL, ?, ?, ?)
                """,
                (
                    agent_id,
                    display_name,
                    int(enabled),
                    json.dumps(capabilities, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(workspace_roots, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(allowed_delegators, ensure_ascii=False, separators=(",", ":")),
                    description,
                    json.dumps(remote_launch, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
                    now_iso,
                    now_iso,
                ),
            )
        else:
            # 声明字段随配置更新；运行时状态、心跳与历史 metadata 保持不丢
            old_meta = json.loads(existing["metadata_json"] or "{}")
            if isinstance(old_meta, dict):
                merged_meta = dict(old_meta)
                merged_meta.update(metadata)
            else:
                merged_meta = dict(metadata)
            self._conn.execute(
                """
                UPDATE agents SET
                    display_name = ?, enabled = ?, capabilities_json = ?,
                    workspace_roots_json = ?, allowed_delegators_json = ?,
                    description = ?, remote_launch_json = ?, metadata_json = ?,
                    updated_at = ?
                WHERE agent_id = ?
                """,
                (
                    display_name,
                    int(enabled),
                    json.dumps(capabilities, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(workspace_roots, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(allowed_delegators, ensure_ascii=False, separators=(",", ":")),
                    description,
                    json.dumps(remote_launch, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(merged_meta, ensure_ascii=False, separators=(",", ":")),
                    now_iso,
                    agent_id,
                ),
            )
        row = self._conn.execute(
            "SELECT * FROM agents WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        assert row is not None
        return _row_to_agent(row)

    def sync_agents(
        self,
        descriptors: list[dict[str, Any]],
        *,
        now_utc: datetime | None = None,
    ) -> list[AgentRecord]:
        """将配置中的 Agent 声明同步到 agents 表；未声明的旧 Agent 标记为禁用（Fail-Closed）。"""
        now_iso = _format_iso_utc(_utc_now(now_utc))
        declared_ids: list[str] = []
        with self._tx():
            for descriptor in descriptors:
                rec = self._upsert_agent_tx(descriptor, now_iso=now_iso)
                declared_ids.append(rec.agent_id)
            if declared_ids:
                placeholders = ", ".join("?" for _ in declared_ids)
                self._conn.execute(
                    f"UPDATE agents SET enabled = 0, updated_at = ? WHERE agent_id NOT IN ({placeholders})",
                    [now_iso, *declared_ids],
                )
            else:
                self._conn.execute(
                    "UPDATE agents SET enabled = 0, updated_at = ?",
                    (now_iso,),
                )
            rows = self._conn.execute(
                "SELECT * FROM agents ORDER BY agent_id ASC"
            ).fetchall()
        return [_row_to_agent(r) for r in rows]

    def upsert_agent(
        self,
        descriptor: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> AgentRecord:
        """幂等写入单个 Agent 声明记录。"""
        now_iso = _format_iso_utc(_utc_now(now_utc))
        with self._tx():
            return self._upsert_agent_tx(descriptor, now_iso=now_iso)

    def get_agent(self, agent_id: str) -> AgentRecord | None:
        """按 agent_id 查询 Agent 注册记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM agents WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
        return _row_to_agent(row) if row is not None else None

    def list_agents(self) -> list[AgentRecord]:
        """列出全部 Agent 注册记录。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM agents ORDER BY agent_id ASC"
            ).fetchall()
        return [_row_to_agent(r) for r in rows]

    def mark_agent_heartbeat(
        self,
        agent_id: str,
        *,
        status: str = "online",
        metadata: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> AgentRecord:
        """记录 Agent 心跳与在线状态，用于审计和运行观测。"""
        cleaned_id = self._validate_agent_id(agent_id)
        cleaned_status = (status or "online").strip()[:32] or "online"
        now = _utc_now(now_utc)
        now_iso = _format_iso_utc(now)
        now_ms = _to_epoch_ms(now)
        with self._tx():
            row = self._conn.execute(
                "SELECT * FROM agents WHERE agent_id = ?",
                (cleaned_id,),
            ).fetchone()
            if row is None:
                raise StorageError(f"Agent 未注册: {cleaned_id!r}")
            merged_meta = json.loads(row["metadata_json"] or "{}")
            if not isinstance(merged_meta, dict):
                merged_meta = {}
            if isinstance(metadata, dict):
                merged_meta.update(metadata)
            self._conn.execute(
                """
                UPDATE agents
                SET runtime_status = ?, last_heartbeat_at = ?,
                    last_heartbeat_ms = ?, metadata_json = ?, updated_at = ?
                WHERE agent_id = ?
                """,
                (
                    cleaned_status,
                    now_iso,
                    now_ms,
                    json.dumps(merged_meta, ensure_ascii=False, separators=(",", ":")),
                    now_iso,
                    cleaned_id,
                ),
            )
            updated = self._conn.execute(
                "SELECT * FROM agents WHERE agent_id = ?",
                (cleaned_id,),
            ).fetchone()
        assert updated is not None
        return _row_to_agent(updated)

    # ===== Agent 任务总线 =====

    def create_agent_task(
        self,
        task: dict[str, Any],
        *,
        initial_event: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> tuple[AgentTaskRecord, AgentTaskEventRecord | None]:
        """创建任务记录；可选地在同一事务内写入 task_created 初始事件。"""
        if not isinstance(task, dict):
            raise ValueError("任务记录必须为 JSON 对象")
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
            raise ValueError(f"非法的 task_id: {task_id!r}")
        root_task_id = task.get("root_task_id") or task_id
        if not isinstance(root_task_id, str) or not _TASK_ID_RE.match(root_task_id):
            raise ValueError(f"非法的 root_task_id: {root_task_id!r}")
        parent_task_id = task.get("parent_task_id")
        if parent_task_id is not None:
            if not isinstance(parent_task_id, str) or not _TASK_ID_RE.match(parent_task_id):
                raise ValueError(f"非法的 parent_task_id: {parent_task_id!r}")
        from_agent = self._validate_agent_id(task.get("from_agent"), "from_agent")
        to_agent = self._validate_agent_id(task.get("to_agent"), "to_agent")
        operator_id = task.get("operator_id")
        if not isinstance(operator_id, str) or not operator_id.strip():
            raise ValueError("operator_id 必须为非空字符串")
        workspace_path = task.get("workspace_path")
        if not isinstance(workspace_path, str) or not workspace_path.strip():
            raise ValueError("workspace_path 必须为非空字符串")
        depth = task.get("depth")
        if isinstance(depth, bool) or not isinstance(depth, int) or not (0 <= depth <= 8):
            raise ValueError(f"depth 必须为 0..8 整数: {depth!r}")
        if depth == 0 and parent_task_id is not None:
            raise ValueError("depth=0 的根任务 parent_task_id 必须为 null")
        if depth >= 1 and parent_task_id is None:
            raise ValueError("depth>=1 的子任务必须提供 parent_task_id")
        if depth == 0 and root_task_id != task_id:
            raise ValueError("根任务 root_task_id 必须等于 task_id")
        timeout_seconds = task.get("timeout_seconds")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not (1 <= timeout_seconds <= 86400)
        ):
            raise ValueError(f"timeout_seconds 必须为 1..86400 整数: {timeout_seconds!r}")
        instruction = task.get("instruction")
        if instruction is not None:
            if not isinstance(instruction, str) or not (1 <= len(instruction) <= 4000):
                raise ValueError("instruction 长度必须在 1..4000 之间")
        session_id = task.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            session_id = task_id
        metadata = task.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("任务 metadata 必须为 JSON 对象")
        error = self._validate_task_error(task.get("error"))
        voice_brief = task.get("voice_brief")
        if voice_brief is not None and (
            not isinstance(voice_brief, str)
            or not (1 <= len(voice_brief) <= MAX_VOICE_BRIEF_CHARS)
        ):
            raise ValueError("voice_brief 长度必须在 1..40 之间")
        client_request_id = task.get("client_request_id")
        if client_request_id is not None and (
            not isinstance(client_request_id, str) or not client_request_id.strip()
        ):
            raise ValueError("client_request_id 必须为非空字符串")

        now = _utc_now(now_utc)
        now_iso = _format_iso_utc(now)
        now_ms = _to_epoch_ms(now)
        deadline = now + timedelta(seconds=timeout_seconds)
        deadline_iso = _format_iso_utc(deadline)
        deadline_ms = _to_epoch_ms(deadline)
        status = str(task.get("status") or AgentTaskStatus.QUEUED.value)
        if status not in _VALID_AGENT_TASK_STATUSES:
            raise ValueError(f"非法的任务状态: {status!r}")
        state = AGENT_TASK_STATUS_TO_STATE[AgentTaskStatus(status)].value
        started_at = task.get("started_at")
        finished_at = task.get("finished_at")
        if status in _TERMINAL_AGENT_TASK_STATUSES and not finished_at:
            finished_at = now_iso
        if status in {"running", "waiting_approval"} and not started_at:
            started_at = now_iso

        try:
            with self._tx():
                self._conn.execute(
                    """
                    INSERT INTO agent_tasks (
                        task_id, parent_task_id, root_task_id, from_agent, to_agent,
                        operator_id, workspace_path, status, state, depth, instruction,
                        timeout_seconds, session_id, card_message_id, approval_request_id,
                        error_json, result_summary, voice_brief, metadata_json,
                        client_request_id, acknowledged_at, deadline_at, deadline_at_ms,
                        created_at, updated_at, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        parent_task_id,
                        root_task_id,
                        from_agent,
                        to_agent,
                        operator_id.strip(),
                        workspace_path.strip(),
                        status,
                        state,
                        depth,
                        instruction,
                        timeout_seconds,
                        session_id.strip(),
                        task.get("card_message_id"),
                        task.get("approval_request_id"),
                        json.dumps(error, ensure_ascii=False, separators=(",", ":"))
                        if error is not None
                        else None,
                        task.get("result_summary"),
                        voice_brief,
                        json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
                        client_request_id,
                        task.get("acknowledged_at"),
                        deadline_iso,
                        deadline_ms,
                        task.get("created_at") or now_iso,
                        now_iso,
                        started_at,
                        finished_at,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM agent_tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                assert row is not None
                event_rec: AgentTaskEventRecord | None = None
                if initial_event is not None:
                    event_payload = dict(initial_event)
                    event_payload.setdefault("task_id", task_id)
                    event_rec, _, _ = self._record_agent_task_event_tx(
                        event_payload,
                        now_iso=now_iso,
                        now_ms=now_ms,
                        task_updates=None,
                    )
                final_row = self._conn.execute(
                    "SELECT * FROM agent_tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                assert final_row is not None
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecordError(
                f"任务 {task_id!r} 或幂等键 {client_request_id!r} 已存在/违反约束: {exc}"
            ) from exc
        return _row_to_agent_task(final_row), event_rec

    def get_agent_task(self, task_id: str) -> AgentTaskRecord | None:
        """按 task_id 查询任务记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM agent_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return _row_to_agent_task(row) if row is not None else None

    def get_codex_delivery(self, task_id: str) -> CodexTaskDelivery | None:
        """查询已验证的线程映射及投递阶段。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM codex_task_deliveries WHERE task_id = ?", (task_id,)
            ).fetchone()
        return CodexTaskDelivery(**dict(row)) if row else None

    def list_codex_thread_deliveries(self, thread_id: str) -> list[CodexTaskDelivery]:
        """读取可能归任务总线投影的自动轮次，排除手工登记。"""
        with self._lock:
            rows = self._conn.execute(
                """SELECT delivery.* FROM codex_task_deliveries AS delivery
                   JOIN agent_tasks USING (task_id) WHERE thread_id = ? AND phase != 'ready'
                   AND json_extract(metadata_json, '$.codex_register') IS NULL""", (thread_id,)
            ).fetchall()
        return [CodexTaskDelivery(**dict(row)) for row in rows]

    def codex_result_owner(self, thread_id: str, allowed: frozenset[str]) -> str | None:
        """已有任务按完整投递历史确认唯一人工归属，纯桌面线程只接受单人白名单。"""
        with self._lock:
            rows = self._conn.execute(
                """SELECT DISTINCT t.operator_id, t.from_agent, t.to_agent
                   FROM codex_task_deliveries d JOIN agent_tasks t USING (task_id)
                   WHERE d.thread_id = ? LIMIT 2""", (thread_id,)
            ).fetchall()
        if not rows:
            return next(iter(allowed)) if len(allowed) == 1 else None
        if len(rows) != 1 or rows[0]["from_agent"] != "operator" or rows[0]["to_agent"] != "codex":
            return None
        owner = rows[0]["operator_id"]
        return owner if owner in allowed else None

    def codex_question_owners(self) -> dict[str, AgentTaskRecord]:
        """只返回人类明确绑定、归属唯一且最近一次投递有效的桌面线程。"""
        with self._lock:
            rows = self._conn.execute(
                """
                WITH owners AS (
                    SELECT thread_id, MAX(t.rowid) AS latest
                    FROM codex_task_deliveries d JOIN agent_tasks t USING (task_id)
                    WHERE d.turn_id IS NOT NULL AND t.to_agent = 'codex'
                    GROUP BY thread_id
                    HAVING COUNT(DISTINCT t.operator_id) = 1 AND MIN(t.from_agent = 'operator') = 1
                       AND MAX(json_extract(t.metadata_json, '$.codex_answer_to') IS NULL) = 1
                )
                SELECT t.* FROM owners o JOIN agent_tasks t ON t.rowid = o.latest
                WHERE t.session_id = o.thread_id AND t.status IN ('running', 'completed')
                  AND (EXISTS (SELECT 1 FROM codex_desktop_threads s WHERE s.thread_id = o.thread_id)
                       OR json_extract(t.metadata_json, '$.codex_register') = 1)
                """
            ).fetchall()
        return {row["session_id"]: _row_to_agent_task(row) for row in rows}

    def codex_workspace_question_allowed(self, thread_id: str, operator_id: str) -> bool:
        """只允许无投递历史或仅有本人答题的线程，答题本身不构成长期登记。"""
        with self._lock:
            return self._conn.execute(
                """SELECT 1 FROM codex_task_deliveries d JOIN agent_tasks t USING (task_id)
                   WHERE d.thread_id = ? AND (
                       t.operator_id != ? OR t.from_agent != 'operator' OR t.to_agent != 'codex'
                       OR json_extract(t.metadata_json, '$.codex_answer_to') IS NULL
                   ) LIMIT 1""",
                (thread_id, operator_id),
            ).fetchone() is None

    def codex_thread_runs_on_desktop(self, thread_id: str) -> bool:
        """查询该线程是否由网关交给桌面执行。"""
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM codex_desktop_threads WHERE thread_id = ?",
                (thread_id,),
            ).fetchone() is not None

    def bind_codex_delivery(self, task_id: str, thread_id: str, *, run_on_desktop: bool = False) -> None:
        """原子绑定任务及已生成的运行卡片，重放必须使用相同线程。"""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO codex_task_deliveries VALUES (?, ?, NULL, 'ready')",
                (task_id, thread_id),
            )
            delivery = self.get_codex_delivery(task_id)
            if delivery is None or delivery.thread_id != thread_id:
                raise ValueError("Codex 任务已经绑定到其他线程")
            if run_on_desktop:
                conn.execute("INSERT OR IGNORE INTO codex_desktop_threads VALUES (?)", (thread_id,))
            conn.execute("UPDATE agent_tasks SET session_id = ? WHERE task_id = ?", (thread_id, task_id))
            conn.execute(
                "UPDATE feishu_card_sessions SET conversation_id = ? WHERE task_id = ? AND harness = 'codex'",
                (thread_id, task_id),
            )

    def mark_codex_sent(self, task_id: str) -> bool:
        """在写入 App Server 前提交投递意图，并阻止同线程存在两笔未结清投递。"""
        with self._tx() as conn:
            updated = conn.execute(
                """
                UPDATE codex_task_deliveries AS current SET phase = 'sent'
                WHERE task_id = ? AND phase = 'ready' AND EXISTS (
                    SELECT 1 FROM agent_tasks WHERE task_id = current.task_id
                    AND status = 'running' AND deadline_at_ms > ?
                ) AND NOT EXISTS (
                    SELECT 1 FROM codex_task_deliveries AS other
                    WHERE other.thread_id = current.thread_id AND other.phase = 'sent'
                )
                """,
                (task_id, _to_epoch_ms(_utc_now())),
            )
            return updated.rowcount == 1

    def update_codex_delivery(
        self, task_id: str, *, turn_id: str | None = None, settled: bool = False
    ) -> None:
        """保存轮次回执。结清后不会重新进入待投递状态。"""
        with self._tx() as conn:
            updated = conn.execute(
                """
                UPDATE codex_task_deliveries SET turn_id = COALESCE(turn_id, ?),
                    phase = CASE WHEN ? THEN 'settled' ELSE phase END
                WHERE task_id = ? AND (? IS NULL OR turn_id IS NULL OR turn_id = ?)
                """,
                (turn_id, settled, task_id, turn_id, turn_id),
            )
            if not updated.rowcount:
                raise ValueError("Codex 轮次回执与已有映射不一致")

    def list_terminal_codex_deliveries(self) -> list[CodexTaskDelivery]:
        """查找网关已终止但 Codex 侧还需要核对的投递。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery.* FROM codex_task_deliveries AS delivery
                JOIN agent_tasks USING (task_id) WHERE phase = 'sent'
                AND status IN ('completed', 'failed', 'cancelled', 'timeout')
                """
            ).fetchall()
        return [CodexTaskDelivery(**dict(row)) for row in rows]

    def list_agent_tasks(
        self,
        *,
        to_agent: str | None = None,
        from_agent: str | None = None,
        status: str | None = None,
        parent_task_id: str | None = None,
        root_task_id: str | None = None,
        session_id: str | None = None,
        limit: int = 100,
    ) -> list[AgentTaskRecord]:
        """按条件查询任务列表（按创建时间倒序）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if to_agent is not None:
            clauses.append("to_agent = ?")
            params.append(to_agent)
        if from_agent is not None:
            clauses.append("from_agent = ?")
            params.append(from_agent)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if parent_task_id is not None:
            clauses.append("parent_task_id = ?")
            params.append(parent_task_id)
        if root_task_id is not None:
            clauses.append("root_task_id = ?")
            params.append(root_task_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 1000)))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM agent_tasks
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [_row_to_agent_task(r) for r in rows]

    def find_agent_task_by_client_request(
        self, from_agent: str, client_request_id: str
    ) -> AgentTaskRecord | None:
        """按 (from_agent, client_request_id) 查询幂等创建的任务。"""
        if not from_agent or not client_request_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM agent_tasks
                WHERE from_agent = ? AND client_request_id = ?
                """,
                (from_agent, client_request_id),
            ).fetchone()
        return _row_to_agent_task(row) if row is not None else None

    def claim_next_agent_task(
        self,
        to_agent: str,
        *,
        max_active: int,
        serial_sessions: bool = False,
        now_utc: datetime | None = None,
    ) -> AgentTaskRecord | None:
        """原子领取一个 queued 任务；受全局并发上限约束，无可用任务返回 None。"""
        cleaned_agent = self._validate_agent_id(to_agent, "to_agent")
        if isinstance(max_active, bool) or not isinstance(max_active, int) or max_active < 1:
            raise ValueError("max_active 必须为正整数")
        now_iso = _format_iso_utc(_utc_now(now_utc))
        with self._tx():
            active_rows = self._conn.execute(
                """
                SELECT metadata_json FROM agent_tasks
                WHERE status IN ('running', 'waiting_approval')
                """
            ).fetchall()
            # 推送型适配器（如 Antigravity 根任务）由既有推送桥执行，不占用
            # 本地轮询 Worker 的并发名额；否则父子任务可能互相占满并发导致死锁。
            active_count = 0
            for row in active_rows:
                try:
                    metadata = json.loads(row["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                if isinstance(metadata, dict) and metadata.get("execution_mode") == "push":
                    continue
                active_count += 1
            if active_count >= max_active:
                return None
            queued_rows = self._conn.execute(
                """
                SELECT * FROM agent_tasks
                WHERE to_agent = ? AND status = 'queued'
                ORDER BY created_at ASC, rowid ASC
                """,
                (cleaned_agent,),
            ).fetchall()
            row = None
            for candidate in queued_rows:
                if serial_sessions and self._conn.execute(
                    """
                    SELECT 1 FROM agent_tasks AS active
                    LEFT JOIN codex_task_deliveries AS delivery USING (task_id)
                    WHERE to_agent = ? AND COALESCE(delivery.thread_id,
                        json_extract(active.metadata_json, '$.codex_requested_thread'), active.session_id)
                      = COALESCE(json_extract(?, '$.codex_requested_thread'), ?)
                    AND (status IN ('running', 'waiting_approval') OR delivery.phase = 'sent') LIMIT 1
                    """,
                    (cleaned_agent, candidate["metadata_json"], candidate["session_id"]),
                ).fetchone():
                    continue
                try:
                    candidate_meta = json.loads(candidate["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    candidate_meta = {}
                if (
                    isinstance(candidate_meta, dict)
                    and candidate_meta.get("execution_mode") == "push"
                ):
                    continue
                row = candidate
                break
            if row is None:
                return None
            self._conn.execute(
                """
                UPDATE agent_tasks
                SET status = 'running', state = 'Running',
                    started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE task_id = ? AND status = 'queued'
                """,
                (now_iso, now_iso, row["task_id"]),
            )
            updated = self._conn.execute(
                "SELECT * FROM agent_tasks WHERE task_id = ?",
                (row["task_id"],),
            ).fetchone()
        return _row_to_agent_task(updated) if updated is not None else None

    def ack_agent_task(
        self,
        task_id: str,
        agent_id: str,
        *,
        now_utc: datetime | None = None,
    ) -> AgentTaskRecord:
        """确认任务已被目标 Agent 接收；对已 running 的任务幂等更新确认时间。"""
        cleaned_agent = self._validate_agent_id(agent_id)
        now_iso = _format_iso_utc(_utc_now(now_utc))
        with self._tx():
            row = self._conn.execute(
                "SELECT * FROM agent_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise AgentTaskNotFoundError(f"任务不存在: {task_id!r}")
            if row["to_agent"] != cleaned_agent:
                raise ValueError(f"Agent {cleaned_agent!r} 无权确认任务 {task_id!r}")
            if row["status"] in _TERMINAL_AGENT_TASK_STATUSES:
                raise ValueError(f"任务 {task_id!r} 已处于终态 {row['status']!r}，禁止确认")
            if row["status"] == "queued":
                self._conn.execute(
                    """
                    UPDATE agent_tasks
                    SET status = 'running', state = 'Running',
                        started_at = COALESCE(started_at, ?), acknowledged_at = ?,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (now_iso, now_iso, now_iso, task_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE agent_tasks
                    SET acknowledged_at = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (now_iso, now_iso, task_id),
                )
            updated = self._conn.execute(
                "SELECT * FROM agent_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        assert updated is not None
        return _row_to_agent_task(updated)

    def _record_agent_task_event_tx(
        self,
        event: dict[str, Any],
        *,
        now_iso: str,
        now_ms: int,
        task_updates: dict[str, Any] | None,
    ) -> tuple[AgentTaskEventRecord, bool, AgentTaskRecord]:
        """在事务内幂等写入任务事件并按事件类型原子推进任务状态。"""
        if not isinstance(event, dict):
            raise ValueError("任务事件必须为 JSON 对象")
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or not _TASK_ID_RE.match(event_id):
            raise ValueError(f"非法的 event_id: {event_id!r}")
        event_type = event.get("event_type")
        if event_type not in _VALID_AGENT_TASK_EVENT_TYPES:
            raise ValueError(f"非法的任务事件类型: {event_type!r}")
        task_id = event.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("任务事件缺少 task_id")

        existing_event = self._conn.execute(
            "SELECT * FROM agent_task_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        task_row = self._conn.execute(
            "SELECT * FROM agent_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if task_row is None:
            raise AgentTaskNotFoundError(f"任务不存在: {task_id!r}")
        task = _row_to_agent_task(task_row)
        if existing_event is not None:
            if existing_event["task_id"] != task_id:
                raise DuplicateRecordError(
                    f"事件 {event_id!r} 已属于其他任务 {existing_event['task_id']!r}"
                )
            if existing_event["event_type"] != event_type:
                raise DuplicateRecordError(
                    f"事件 {event_id!r} 已记录为 {existing_event['event_type']!r}，"
                    f"禁止复用为 {event_type!r}"
                )
            return _row_to_agent_task_event(existing_event), False, task

        target_status = _EVENT_TYPE_TO_STATUS[event_type]
        target_state = AGENT_TASK_STATUS_TO_STATE[AgentTaskStatus(target_status)].value
        provided_status = event.get("status")
        provided_state = event.get("state")
        if provided_status is not None and provided_status != target_status:
            raise ValueError(
                f"event_type={event_type!r} 与 status={provided_status!r} 不一致"
            )
        if provided_state is not None and provided_state != target_state:
            raise ValueError(
                f"event_type={event_type!r} 与 state={provided_state!r} 不一致"
            )
        if task.status in _TERMINAL_AGENT_TASK_STATUSES:
            raise ValueError(
                f"任务 {task_id!r} 已处于终态 {task.status!r}，禁止追加事件 {event_type!r}"
            )
        allowed_next = _ALLOWED_AGENT_TASK_TRANSITIONS.get(task.status, frozenset())
        if target_status not in allowed_next:
            raise ValueError(
                f"非法任务状态流转: {task.status!r} -> {target_status!r}"
            )

        reporter_agent = event.get("agent_id")
        if not isinstance(reporter_agent, str) or not _AGENT_ID_RE.match(reporter_agent):
            raise ValueError(f"任务事件缺少合法的上报 agent_id: {reporter_agent!r}")
        severity = str(event.get("severity") or "info")
        if severity not in _VALID_SEVERITIES:
            raise ValueError(f"非法的 severity: {severity!r}")
        voice_brief = event.get("voice_brief")
        if voice_brief is not None and (
            not isinstance(voice_brief, str)
            or not (1 <= len(voice_brief) <= MAX_VOICE_BRIEF_CHARS)
        ):
            raise ValueError("voice_brief 长度必须在 1..40 之间")
        summary = event.get("summary")
        if summary is not None and (not isinstance(summary, str) or len(summary) > 500):
            raise ValueError("summary 必须为最长 500 字符的字符串")
        error = self._validate_task_error(event.get("error"))
        if target_status in {"failed", "timeout"} and error is None:
            raise ValueError(f"event_type={event_type!r} 必须携带 error")
        if target_status in {"queued", "running", "waiting_approval", "completed"}:
            error = None
        approval_request_id = event.get("approval_request_id")
        if target_status == "waiting_approval":
            if not isinstance(approval_request_id, str) or not approval_request_id.strip():
                raise ValueError("task_waiting_approval 必须携带 approval_request_id")
            approval_request_id = approval_request_id.strip()
        elif approval_request_id is not None and not isinstance(approval_request_id, str):
            raise ValueError("approval_request_id 必须为字符串")
        metadata = event.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("任务事件 metadata 必须为 JSON 对象")

        updates = task_updates or {}
        result_summary = updates.get("result_summary", event.get("result_summary"))
        if result_summary is not None:
            if not isinstance(result_summary, str) or len(result_summary) > 500:
                raise ValueError("result_summary 必须为最长 500 字符的字符串")
        card_message_id = updates.get("card_message_id")
        terminal = target_status in _TERMINAL_AGENT_TASK_STATUSES
        finished_at = now_iso if terminal else task.finished_at
        started_at = task.started_at
        if target_status in {"running", "waiting_approval"} and started_at is None:
            started_at = now_iso
        stored_error = error

        self._conn.execute(
            """
            UPDATE agent_tasks SET
                status = ?, state = ?, updated_at = ?, started_at = ?,
                finished_at = ?, error_json = ?, approval_request_id = ?,
                result_summary = COALESCE(?, result_summary),
                voice_brief = COALESCE(?, voice_brief),
                card_message_id = COALESCE(?, card_message_id),
                acknowledged_at = COALESCE(?, acknowledged_at)
            WHERE task_id = ?
            """,
            (
                target_status,
                target_state,
                now_iso,
                started_at,
                finished_at,
                json.dumps(stored_error, ensure_ascii=False, separators=(",", ":"))
                if stored_error is not None
                else None,
                approval_request_id if approval_request_id is not None else task.approval_request_id,
                result_summary,
                voice_brief,
                card_message_id,
                updates.get("acknowledged_at"),
                task_id,
            ),
        )
        updated_row = self._conn.execute(
            "SELECT * FROM agent_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        assert updated_row is not None
        updated_task = _row_to_agent_task(updated_row)

        self._conn.execute(
            """
            INSERT INTO agent_task_events (
                event_id, task_id, event_type, status, state, agent_id,
                from_agent, to_agent, root_task_id, parent_task_id, operator_id,
                workspace_path, depth, severity, voice_brief, summary,
                error_json, approval_request_id, metadata_json,
                created_at, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                task_id,
                event_type,
                target_status,
                target_state,
                reporter_agent,
                updated_task.from_agent,
                updated_task.to_agent,
                updated_task.root_task_id,
                updated_task.parent_task_id,
                updated_task.operator_id,
                updated_task.workspace_path,
                updated_task.depth,
                severity,
                voice_brief,
                summary,
                json.dumps(error, ensure_ascii=False, separators=(",", ":"))
                if error is not None
                else None,
                approval_request_id,
                json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
                now_iso,
                now_ms,
            ),
        )
        event_row = self._conn.execute(
            "SELECT * FROM agent_task_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        assert event_row is not None
        return _row_to_agent_task_event(event_row), True, updated_task

    def record_agent_task_event(
        self,
        event: dict[str, Any],
        *,
        task_updates: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> tuple[AgentTaskEventRecord, bool, AgentTaskRecord]:
        """幂等记录任务事件并推进任务状态，返回 (事件, 是否新建, 任务)。"""
        now = _utc_now(now_utc)
        try:
            with self._tx():
                return self._record_agent_task_event_tx(
                    event,
                    now_iso=_format_iso_utc(now),
                    now_ms=_to_epoch_ms(now),
                    task_updates=task_updates,
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateRecordError(f"任务事件写入冲突: {exc}") from exc

    def expire_agent_tasks(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> list[AgentTaskEventRecord]:
        """扫描并把超过 deadline 的非终态任务原子转为 timeout / Error（Fail-Closed）。"""
        now = _utc_now(now_utc)
        now_iso = _format_iso_utc(now)
        now_ms = _to_epoch_ms(now)
        expired_events: list[AgentTaskEventRecord] = []
        with self._tx():
            rows = self._conn.execute(
                """
                SELECT * FROM agent_tasks
                WHERE status IN ('queued', 'running', 'waiting_approval')
                  AND deadline_at_ms <= ?
                ORDER BY deadline_at_ms ASC, created_at ASC
                """,
                (now_ms,),
            ).fetchall()
            for row in rows:
                timeout_event_id = f"evt_timeout_{row['task_id']}"
                if len(timeout_event_id) > 128:
                    timeout_event_id = (
                        f"evt_timeout_{hashlib.sha256(str(row['task_id']).encode('utf-8')).hexdigest()[:32]}"
                    )
                event = {
                    "event_id": timeout_event_id,
                    "task_id": row["task_id"],
                    "event_type": AgentTaskEventType.TASK_TIMEOUT.value,
                    "agent_id": "gateway",
                    "severity": "critical",
                    "voice_brief": "委派任务超时，已安全中止。",
                    "summary": "任务超过超时窗口，已按 Fail-Closed 安全中止",
                    "error": {
                        "code": "task_timeout_fail_closed",
                        "message": "任务超过超时窗口，已按 Fail-Closed 安全中止",
                        "fail_closed": True,
                    },
                    "metadata": {
                        "timeout_seconds": row["timeout_seconds"],
                        "deadline_at": row["deadline_at"],
                    },
                }
                try:
                    event_rec, created, _ = self._record_agent_task_event_tx(
                        event,
                        now_iso=now_iso,
                        now_ms=now_ms,
                        task_updates=None,
                    )
                except ValueError:
                    # 并发扫描期间任务可能已被其他路径终结，跳过即可
                    continue
                if created:
                    expired_events.append(event_rec)
        return expired_events

    def list_agent_task_events(
        self,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 200,
    ) -> list[AgentTaskEventRecord]:
        """按任务或上报 Agent 审计查询事件，默认按时间正序返回。"""
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if agent_id is not None:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 2000)))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM agent_task_events
                {where_sql}
                ORDER BY created_at_ms DESC, rowid DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [_row_to_agent_task_event(r) for r in reversed(rows)]

    def update_agent_task_card_message(
        self,
        task_id: str,
        card_message_id: str | None,
        *,
        now_utc: datetime | None = None,
    ) -> AgentTaskRecord:
        """记录任务最近一次投影出来飞书卡片消息 ID。"""
        if not isinstance(card_message_id, str) or not card_message_id.strip():
            raise ValueError("card_message_id 必须为非空字符串")
        now_iso = _format_iso_utc(_utc_now(now_utc))
        with self._tx():
            cursor = self._conn.execute(
                """
                UPDATE agent_tasks
                SET card_message_id = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (card_message_id.strip(), now_iso, task_id),
            )
            if cursor.rowcount == 0:
                raise AgentTaskNotFoundError(f"任务不存在: {task_id!r}")
            row = self._conn.execute(
                "SELECT * FROM agent_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        assert row is not None
        return _row_to_agent_task(row)

    def update_agent_task_result_summary(
        self,
        task_id: str,
        summary: str,
        *,
        now_utc: datetime | None = None,
    ) -> AgentTaskRecord:
        """仅更新任务 result_summary 而不改变任务状态（用于等待审批中的父任务归档子结果）。"""
        if not isinstance(summary, str) or len(summary) > 500:
            raise ValueError("result_summary 必须为最长 500 字符的字符串")
        now_iso = _format_iso_utc(_utc_now(now_utc))
        with self._tx():
            cursor = self._conn.execute(
                """
                UPDATE agent_tasks
                SET result_summary = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (summary, now_iso, task_id),
            )
            if cursor.rowcount == 0:
                raise AgentTaskNotFoundError(f"任务不存在: {task_id!r}")
            row = self._conn.execute(
                "SELECT * FROM agent_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        assert row is not None
        return _row_to_agent_task(row)

    def count_active_agent_tasks(self) -> int:
        """统计当前处于 running / waiting_approval 的活跃任务数量。"""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM agent_tasks
                WHERE status IN ('running', 'waiting_approval')
                """
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0
