"""Agent 任务总线：TaskRouter 策略路由与 AgentTaskManager 队列编排。

- Core Gateway 作为唯一任务队列，worker 通过本地回环长轮询拉取任务；
- 所有父子关系、深度、环路、工作区与操作者白名单均由网关裁定；
- 任务事件按 event_id 幂等落盘，并按 agent_id 记录审计；
- 任务事件会投影到既有事件/卡片流水，卡片展示 [from → to] / [agent] 标签。
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from hashlib import sha256
from datetime import datetime, timezone
from typing import Any, Callable

from ai_connector.config import DelegationConfig
from ai_connector.gateway.agent_registry import AgentPolicyError, AgentRegistry
from ai_connector.codex.codex_results import turn_event_id
from ai_connector.gateway.info_generator import clamp_voice_brief
from ai_connector.gateway.sanitizer import redact_secrets
from ai_connector.protocol import (
    PROTOCOL_VERSION,
    AgentState,
    AgentTaskEventType,
    AgentTaskStatus,
    SourceKind,
)
from ai_connector.storage import (
    AgentRecord,
    AgentTaskEventRecord,
    AgentTaskNotFoundError,
    AgentTaskRecord,
    DuplicateRecordError,
    SQLiteStorage,
)

_TERMINAL_STATUSES = frozenset(
    {
        AgentTaskStatus.COMPLETED.value,
        AgentTaskStatus.FAILED.value,
        AgentTaskStatus.CANCELLED.value,
        AgentTaskStatus.TIMEOUT.value,
    }
)
_VALID_EVENT_TYPES = frozenset(e.value for e in AgentTaskEventType)
_DEFAULT_EVENT_VOICE: dict[str, str] = {
    AgentTaskEventType.TASK_CREATED.value: "委派任务已创建。",
    AgentTaskEventType.TASK_STARTED.value: "委派任务开始执行。",
    AgentTaskEventType.TASK_PROGRESS.value: "委派任务执行中。",
    AgentTaskEventType.TASK_WAITING_APPROVAL.value: "委派任务等待人工审批。",
    AgentTaskEventType.TASK_COMPLETED.value: "委派任务已完成。",
    AgentTaskEventType.TASK_FAILED.value: "委派任务执行失败。",
    AgentTaskEventType.TASK_CANCELLED.value: "委派任务已取消。",
    AgentTaskEventType.TASK_TIMEOUT.value: "委派任务超时已中止。",
}
_GATEWAY_TASK_SOURCE = SourceKind.AGENT_DELEGATION.value
_CODEX_INTERNAL_KEYS = frozenset({"codex_requested_thread", "codex_register", "codex_answer_to"})


class AgentTaskError(Exception):
    """任务总线可预期的业务/策略错误（携带 code 与 HTTP 状态码）。"""

    def __init__(self, code: str, message: str, *, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _now_utc(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def agent_task_to_schema_dict(record: AgentTaskRecord) -> dict[str, Any]:
    """将持久化任务记录转换为符合 agent_task_record.schema.json 的公开字典。"""
    payload: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "task_id": record.task_id,
        "parent_task_id": record.parent_task_id,
        "root_task_id": record.root_task_id,
        "from_agent": record.from_agent,
        "to_agent": record.to_agent,
        "operator_id": record.operator_id,
        "workspace_path": record.workspace_path,
        "status": record.status,
        "state": record.state,
        "depth": record.depth,
        "session_id": record.session_id,
        "timeout_seconds": record.timeout_seconds,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }
    if record.client_request_id:
        payload["client_request_id"] = record.client_request_id
    if record.card_message_id:
        payload["card_message_id"] = record.card_message_id
    if record.instruction:
        payload["instruction"] = record.instruction
    if record.started_at:
        payload["started_at"] = record.started_at
    if record.finished_at:
        payload["finished_at"] = record.finished_at
    if record.error is not None:
        payload["error"] = record.error
    if record.approval_request_id:
        payload["approval_request_id"] = record.approval_request_id
    if record.result_summary:
        payload["result_summary"] = record.result_summary
    if record.voice_brief:
        payload["voice_brief"] = record.voice_brief
    if record.metadata:
        payload["metadata"] = {
            key: value for key, value in record.metadata.items()
            if record.to_agent != "codex" or key not in _CODEX_INTERNAL_KEYS
        }
    return payload


def agent_task_event_to_schema_dict(
    record: AgentTaskEventRecord,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """将持久化事件记录转换为符合 agent_task_event.schema.json 的公开字典。"""
    payload: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "event_id": record.event_id,
        "event_type": record.event_type,
        "task_id": record.task_id,
        "parent_task_id": record.parent_task_id,
        "root_task_id": record.root_task_id,
        "from_agent": record.from_agent,
        "to_agent": record.to_agent,
        "operator_id": record.operator_id,
        "workspace_path": record.workspace_path,
        "status": record.status,
        "state": record.state,
        "depth": record.depth,
        "timestamp": record.created_at,
        "source": _GATEWAY_TASK_SOURCE,
        "agent_id": record.agent_id,
        "severity": record.severity,
    }
    if session_id:
        payload["session_id"] = session_id
    if record.voice_brief:
        payload["voice_brief"] = record.voice_brief
    if record.summary:
        payload["summary"] = record.summary
    if record.error is not None:
        payload["error"] = record.error
    if record.approval_request_id:
        payload["approval_request_id"] = record.approval_request_id
    metadata = dict(record.metadata)
    # 明确记录上报者，满足按 agent_id 审计要求
    metadata.setdefault("reported_by", record.agent_id)
    if metadata:
        payload["metadata"] = metadata
    return payload


class TaskRouter:
    """任务路由策略器：所有委派方向、深度、环路与工作区检查的唯一入口。"""

    def __init__(self, *, registry: AgentRegistry, storage: SQLiteStorage) -> None:
        self._registry = registry
        self._storage = storage

    @property
    def registry(self) -> AgentRegistry:
        return self._registry

    def ancestors(self, parent: AgentTaskRecord) -> list[AgentTaskRecord]:
        """沿 parent_task_id 链向上回溯祖先任务（防御异常环路导致死循环）。"""
        chain: list[AgentTaskRecord] = []
        seen: set[str] = set()
        parent_id: str | None = parent.task_id
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            current = self._storage.get_agent_task(parent_id)
            if current is None:
                break
            chain.append(current)
            parent_id = current.parent_task_id
        return chain

    def would_create_cycle(
        self, parent: AgentTaskRecord, target_agent_id: str
    ) -> bool:
        """目标 Agent 若已在祖先任务链的 to_agent 中出现，则判定为委派环路。"""
        return any(
            ancestor.to_agent == target_agent_id for ancestor in self.ancestors(parent)
        )

    def route_root(
        self,
        *,
        operator_id: Any,
        to_agent: Any,
        workspace_path: Any,
        required_capabilities: Any,
    ) -> tuple[Any, str, str]:
        """校验人类/本地发起根任务：操作者白名单、默认目标、工作区与能力。"""
        self._registry.ensure_delegation_enabled()
        operator = self._registry.validate_operator(operator_id)
        target = self._registry.resolve_target_agent(to_agent)
        workspace = self._registry.validate_workspace(target, workspace_path)
        self._registry.validate_capabilities(target, required_capabilities)
        return target, operator, workspace

    def route_child(
        self,
        *,
        parent: AgentTaskRecord,
        caller_agent_id: Any,
        to_agent: Any,
        workspace_path: Any,
        required_capabilities: Any,
        operator_id: Any,
    ) -> tuple[Any, str, str, int]:
        """校验子任务：调用者必须是父任务执行者、方向白名单、深度、环路与工作区。"""
        self._registry.ensure_delegation_enabled()
        if not isinstance(caller_agent_id, str) or not caller_agent_id.strip():
            raise AgentPolicyError(
                "unauthorized_task_access",
                "创建子任务必须提供调用者 agent_id（MCP 环境变量 AI_CONNECTOR_AGENT_ID）",
            )
        caller = self._registry.require_agent(caller_agent_id)
        if caller.agent_id != parent.to_agent:
            raise AgentPolicyError(
                "unauthorized_task_access",
                f"Agent {caller.agent_id!r} 不是父任务 {parent.task_id!r} 的执行者，禁止继续委派",
            )
        if parent.status in _TERMINAL_STATUSES:
            raise AgentPolicyError(
                "parent_task_terminal",
                f"父任务 {parent.task_id!r} 已终结（{parent.status}），禁止继续委派",
                http_status=409,
            )
        target = self._registry.resolve_target_agent(to_agent)
        self._registry.validate_delegation_direction(caller.agent_id, target.agent_id)
        depth = parent.depth + 1
        self._registry.validate_max_depth(depth)
        if self.would_create_cycle(parent, target.agent_id):
            raise AgentPolicyError(
                "delegation_cycle_detected",
                f"检测到委派环路：目标 Agent {target.agent_id!r} 已在祖先任务链中出现",
            )
        effective_workspace = workspace_path if workspace_path is not None else parent.workspace_path
        workspace = self._registry.validate_workspace(target, effective_workspace)
        self._registry.validate_capabilities(target, required_capabilities)
        if isinstance(operator_id, str) and operator_id.strip():
            if operator_id.strip() != parent.operator_id:
                raise AgentPolicyError(
                    "operator_mismatch",
                    "子任务 operator_id 必须从父任务原样继承，禁止替换",
                )
        return target, parent.operator_id, workspace, depth


class AgentTaskManager:
    """线程安全的 Agent 任务总线编排器（队列、长轮询、事件幂等与卡片投影）。"""

    def __init__(
        self,
        *,
        storage: SQLiteStorage,
        registry: AgentRegistry,
        event_projector: Callable[[dict[str, Any]], str | None] | None = None,
        channel_account: str = "",
    ) -> None:
        self._storage = storage
        self._registry = registry
        self._router = TaskRouter(registry=registry, storage=storage)
        self._event_projector = event_projector
        self.codex_turn_hint_handler: Callable[[dict[str, Any]], None] | None = None
        self.codex_question_wait_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self._channel_account = channel_account.strip()
        self._cond = threading.Condition(threading.RLock())
        self._pulls_stopping = False

    # ===== 基础属性与装配 =====

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    @property
    def registry(self) -> AgentRegistry:
        return self._registry

    @property
    def channel_account(self) -> str:
        """当前卡片使用的通道账号，供适配器保存续聊映射。"""
        return self._channel_account

    @property
    def router(self) -> TaskRouter:
        return self._router

    @property
    def delegation(self) -> DelegationConfig:
        return self._registry.delegation

    def set_event_projector(
        self, projector: Callable[[dict[str, Any]], str | None] | None
    ) -> None:
        """绑定/替换任务事件到既有事件/卡片流水的投影器（返回卡片消息 ID）。"""
        with self._cond:
            self._event_projector = projector

    def sync_registry(self, *, now_utc: datetime | None = None) -> list[AgentRecord]:
        """把配置声明的 Agent 幂等同步到 agents 表。"""
        return self._storage.sync_agents(
            self._registry.list_descriptors(),
            now_utc=now_utc,
        )

    def bootstrap(self, *, now_utc: datetime | None = None) -> list[AgentRecord]:
        """网关启动时调用：同步注册表并返回当前 Agent 列表。"""
        return self.sync_registry(now_utc=now_utc)

    # ===== Agent 注册与心跳 =====

    def register_agent(
        self,
        agent_id: Any,
        *,
        metadata: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """校验声明并登记 Agent 在线状态，返回描述符与运行时心跳。"""
        agent = self._registry.require_agent(agent_id)
        # 确保注册表记录已落库（幂等），随后刷新心跳
        self._storage.upsert_agent(
            self._registry.descriptor_to_dict(agent),
            now_utc=now_utc,
        )
        rec = self._storage.mark_agent_heartbeat(
            agent.agent_id,
            status="online",
            metadata=metadata if isinstance(metadata, dict) else None,
            now_utc=now_utc,
        )
        return {
            "agent": self._registry.descriptor_to_dict(agent),
            "runtime": self._runtime_to_dict(rec),
        }

    def heartbeat_agent(
        self,
        agent_id: Any,
        *,
        metadata: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """刷新 Agent 心跳（必须已声明且启用）。"""
        return self.register_agent(agent_id, metadata=metadata, now_utc=now_utc)

    @staticmethod
    def _runtime_to_dict(record: AgentRecord) -> dict[str, Any]:
        return {
            "agent_id": record.agent_id,
            "enabled": record.enabled,
            "status": record.runtime_status,
            "last_heartbeat_at": record.last_heartbeat_at,
            "last_heartbeat_ms": record.last_heartbeat_ms,
        }

    def list_agents(self) -> dict[str, Any]:
        """返回声明描述符、运行心跳与策略摘要（描述符字段严格符合协议契约）。"""
        runtime = {
            rec.agent_id: self._runtime_to_dict(rec)
            for rec in self._storage.list_agents()
        }
        snapshot = self._registry.snapshot()
        return {
            "agents": self._registry.list_descriptors(),
            "runtime": runtime,
            "delegation": {
                "enabled": snapshot.enabled,
                "default_agent": snapshot.default_agent,
                "max_depth": snapshot.max_depth,
                "task_timeout_seconds": snapshot.task_timeout_seconds,
                "max_concurrent_tasks": snapshot.max_concurrent_tasks,
                "max_children_per_parent": snapshot.max_children_per_parent,
                "allowed_pairs": [
                    {"from_agent": src, "to_agent": dst}
                    for src, dst in snapshot.allowed_pairs
                ],
            },
        }

    def list_agent_workspaces(self, agent_id: Any) -> list[dict[str, str]]:
        """读取 Agent 心跳上报的原生工作区快照（仅返回 id / title / path）。

        DSH 等接入 adapter 会在心跳 metadata 中上报其工作区列表，供飞书 `/task`
        启动卡片直接展示与选择；这里只做结构清洗，路径白名单与目录存在性由调用方
        （RemoteTaskManager）按 Agent 的 workspace_roots 再次校验。
        """
        try:
            agent = self._registry.require_agent(agent_id)
        except Exception:
            return []
        try:
            record = self._storage.get_agent(agent.agent_id)
        except Exception:
            record = None
        raw = record.metadata.get("workspaces") if record is not None else None
        if not isinstance(raw, list):
            return []
        workspaces: list[dict[str, str]] = []
        for item in raw[:64]:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            raw_id = item.get("id")
            raw_title = item.get("title")
            workspaces.append(
                {
                    "id": str(raw_id).strip() if isinstance(raw_id, str) else "",
                    "title": raw_title.strip() if isinstance(raw_title, str) else "",
                    "path": raw_path.strip(),
                }
            )
        return workspaces

    # ===== 任务创建（根任务 / 子任务） =====

    def register_codex_thread(self, payload: dict[str, Any]) -> dict[str, Any]:
        """在任务总线上登记由本地人类提供的 Codex 桌面线程。"""
        if set(payload) != {"thread_id", "operator_id", "workspace_path"}:
            raise AgentTaskError("invalid_request", "登记需提供 thread_id、operator_id 和 workspace_path")
        operator_id = payload["operator_id"]
        workspace_path = payload["workspace_path"]
        if not isinstance(operator_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", operator_id):
            raise AgentTaskError("invalid_request", "operator_id 必须为合法的操作者标识")
        if not isinstance(workspace_path, str) or not 1 <= len(workspace_path) <= 1024:
            raise AgentTaskError("invalid_request", "workspace_path 必须为 1 到 1024 字符的路径")
        thread_id = payload["thread_id"]
        try:
            if not isinstance(thread_id, str) or str(uuid.UUID(thread_id)) != thread_id:
                raise ValueError
        except ValueError as exc:
            raise AgentTaskError("invalid_request", "thread_id 必须为小写 UUID") from exc
        agent = self._registry.require_codex_launch()
        operator = self._registry.validate_operator(operator_id)
        workspace = self._registry.validate_workspace(agent, workspace_path)
        digest = sha256(f"{operator}\0{workspace}\0{thread_id}".encode()).hexdigest()
        request_key = f"codex-register:{digest}"
        while previous := self._storage.find_agent_task_by_client_request("operator", request_key):
            if previous.status not in {"failed", "cancelled", "timeout"}:
                break
            request_key = f"codex-register:{previous.task_id}"
        return self.delegate_task(
            {
                "to_agent": agent.agent_id,
                "operator_id": operator,
                "workspace_path": workspace,
                "client_request_id": request_key,
                "instruction": "登记 Codex 桌面会话",
                "metadata": {"suppress_created_card": True},
            },
            codex_thread=thread_id,
            codex_register=True,
        )

    def delegate_task(
        self, payload: dict[str, Any], *, codex_thread: str | None = None, codex_register: bool = False,
        codex_answer_to: str | None = None,
    ) -> dict[str, Any]:
        """创建根任务或子任务；携带 client_request_id 时实现幂等返回。"""
        if not isinstance(payload, dict):
            raise AgentTaskError("invalid_request", "委派请求必须为 JSON 对象")
        self._registry.ensure_delegation_enabled()

        instruction_raw = payload.get("instruction")
        if not isinstance(instruction_raw, str) or not instruction_raw.strip():
            raise AgentTaskError("invalid_request", "instruction 必须为非空字符串")
        instruction = redact_secrets(instruction_raw.strip())
        if len(instruction) > 4000:
            raise AgentTaskError("invalid_request", "instruction 最长 4000 字符")

        caller_raw = payload.get("agent_id")
        caller_agent_id = caller_raw.strip() if isinstance(caller_raw, str) and caller_raw.strip() else ""
        parent_task_id = payload.get("parent_task_id")
        parent_task_id = (
            parent_task_id.strip()
            if isinstance(parent_task_id, str) and parent_task_id.strip()
            else None
        )
        # 调用者身份以注册表规范化后的 Agent id 为准（支持 DSH 历史别名兼容）
        canonical_caller = (
            self._registry.require_agent(caller_agent_id).agent_id
            if caller_agent_id
            else ""
        )
        client_request_id = payload.get("client_request_id")
        if client_request_id is not None:
            if not isinstance(client_request_id, str) or not client_request_id.strip():
                raise AgentTaskError("invalid_request", "client_request_id 必须为非空字符串")
            client_request_id = client_request_id.strip()
            # 幂等重放优先返回既有任务：即使父任务已终结或子任务数量已达上限，
            # 同一调用者重复提交同一幂等键也不得创建新任务或触发无限重试。
            prospective_from = canonical_caller or (
                "operator" if parent_task_id is None else ""
            )
            if prospective_from:
                existing = self._storage.find_agent_task_by_client_request(
                    prospective_from, client_request_id
                )
                if existing is not None:
                    return {
                        "task": agent_task_to_schema_dict(existing),
                        "created": False,
                    }
        requested_timeout = payload.get("timeout_seconds")
        timeout_seconds = self._registry.effective_timeout_seconds(requested_timeout)
        required_capabilities = payload.get("required_capabilities")
        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise AgentTaskError("invalid_request", "metadata 必须为 JSON 对象")
        task_id = f"task_{uuid.uuid4().hex[:16]}"
        now = _now_utc()
        now_iso = _utc_iso(now)

        if parent_task_id is not None:
            parent = self._storage.get_agent_task(parent_task_id)
            if parent is None:
                raise AgentTaskError(
                    "task_not_found",
                    f"父任务不存在: {parent_task_id!r}",
                    http_status=404,
                )
            target, operator_id, workspace, depth = self._router.route_child(
                parent=parent,
                caller_agent_id=caller_agent_id,
                to_agent=payload.get("to_agent"),
                workspace_path=payload.get("workspace_path"),
                required_capabilities=required_capabilities,
                operator_id=payload.get("operator_id"),
            )
            # 子任务数量上限：按父任务全部直接子任务计数（含终态任务），
            # 阻断无限重试/无限扇出；幂等重放已在前面提前返回，不占用新配额。
            existing_children = len(
                self._storage.list_agent_tasks(
                    parent_task_id=parent.task_id, limit=1000
                )
            )
            self._registry.validate_children_limit(existing_children)
            from_agent = canonical_caller
            root_task_id = parent.root_task_id
            session_id = parent.session_id
            event_metadata: dict[str, Any] = {
                "parent_task_id": parent.task_id,
                "root_task_id": root_task_id,
            }
        else:
            target, operator_id, workspace = self._router.route_root(
                operator_id=payload.get("operator_id"),
                to_agent=payload.get("to_agent"),
                workspace_path=payload.get("workspace_path"),
                required_capabilities=required_capabilities,
            )
            if caller_agent_id:
                from_agent = canonical_caller
            else:
                from_agent = "operator"
            depth = 0
            root_task_id = task_id
            raw_session = payload.get("session_id")
            session_id = (
                raw_session.strip()
                if isinstance(raw_session, str) and raw_session.strip()
                else task_id
            )
            event_metadata = {"root_task_id": root_task_id}

        context = payload.get("context")
        if isinstance(context, dict):
            metadata = {**metadata, "context": context}
        metadata = {
            **metadata,
            "source": _GATEWAY_TASK_SOURCE,
            "required_capabilities": list(required_capabilities or []),
        }
        if target.agent_id == "codex":
            self._registry.require_codex_launch()
            timeout_seconds = min(timeout_seconds, target.remote_launch.task_timeout_seconds)
            for reserved in (*_CODEX_INTERNAL_KEYS, "execution_mode", "suppress_card_projection"):
                metadata.pop(reserved, None)
            # 只接受本地登记或已持久化卡片的绑定请求，普通 IPC 委派始终启动新线程。
            session_id = task_id
            if codex_thread:
                metadata["codex_requested_thread"] = codex_thread
                metadata["codex_register"] = codex_register
                if codex_answer_to:
                    metadata["codex_answer_to"] = codex_answer_to
        voice_input = payload.get("voice_brief")
        if isinstance(voice_input, str) and voice_input.strip():
            task_voice = clamp_voice_brief(redact_secrets(voice_input.strip()))
        else:
            task_voice = "委派任务已创建。"
        task_payload: dict[str, Any] = {
            "task_id": task_id,
            "parent_task_id": parent_task_id,
            "root_task_id": root_task_id,
            "from_agent": from_agent,
            "to_agent": target.agent_id,
            "operator_id": operator_id,
            "workspace_path": workspace,
            "status": AgentTaskStatus.QUEUED.value,
            "state": AgentState.RUNNING.value,
            "depth": depth,
            "instruction": instruction,
            "timeout_seconds": timeout_seconds,
            "session_id": session_id,
            "voice_brief": task_voice,
            "metadata": metadata,
            "client_request_id": client_request_id,
            "created_at": now_iso,
        }
        created_event = {
            "event_id": f"evt_created_{task_id}",
            "task_id": task_id,
            "event_type": AgentTaskEventType.TASK_CREATED.value,
            "agent_id": from_agent,
            "severity": "info",
            "voice_brief": task_voice,
            "summary": f"[{from_agent} → {target.agent_id}] 任务已创建",
            "metadata": event_metadata,
        }
        # 仅对 task_created 卡片投影做抑制（例如 /task 已用运行中卡片替换面板），
        # 后续终态事件仍按各自 metadata 正常推送，任务事件照常落盘审计。
        if metadata.get("suppress_created_card") is True:
            created_event["metadata"] = {
                **event_metadata,
                "suppress_card_projection": True,
            }
        try:
            task, event_rec = self._storage.create_agent_task(
                task_payload,
                initial_event=created_event,
                now_utc=now,
            )
        except DuplicateRecordError:
            # 幂等键竞争兜底：返回既有任务而非重复创建
            if client_request_id:
                existing = self._storage.find_agent_task_by_client_request(
                    from_agent, client_request_id
                )
                if existing is not None:
                    return {
                        "task": agent_task_to_schema_dict(existing),
                        "created": False,
                    }
            raise AgentTaskError(
                "duplicate_task", "任务创建冲突或重复提交", http_status=409
            )
        with self._cond:
            self._cond.notify_all()
        if event_rec is not None:
            self._emit_event(event_rec, task)
            refreshed = self._storage.get_agent_task(task_id)
            if refreshed is not None:
                task = refreshed
        return {
            "task": agent_task_to_schema_dict(task),
            "created": True,
        }

    # ===== Worker 拉取、确认与事件回传 =====

    def set_pulls_stopping(self, stopping: bool) -> None:
        with self._cond:
            self._pulls_stopping = stopping
            self._cond.notify_all()

    def pull_tasks(
        self,
        agent_id: Any,
        *,
        wait_seconds: Any = 0.0,
        max_tasks: Any = 1,
        internal: bool = False,
    ) -> dict[str, Any]:
        """Agent 长轮询拉取 queued 任务；严格遵守并发上限与回环鉴权边界。"""
        agent = self._registry.require_agent(agent_id)
        self._registry.ensure_delegation_enabled()
        if agent.agent_id == "codex" and not internal:
            raise AgentTaskError("managed_adapter", "Codex 任务由网关内的适配器领取", http_status=403)
        try:
            wait = float(wait_seconds or 0.0)
        except (TypeError, ValueError) as exc:
            raise AgentTaskError("invalid_request", "wait_seconds 必须为数值") from exc
        if wait < 0.0 or wait > 30.0:
            raise AgentTaskError("invalid_request", "wait_seconds 必须在 0..30 秒之间")
        if isinstance(max_tasks, bool) or not isinstance(max_tasks, int) or not (
            1 <= max_tasks <= 10
        ):
            raise AgentTaskError("invalid_request", "max_tasks 必须为 1..10 整数")
        max_active = self._registry.delegation.max_concurrent_tasks
        deadline = time.monotonic() + wait
        claimed: list[AgentTaskRecord] = []
        with self._cond:
            while True:
                if self._pulls_stopping:
                    raise AgentTaskError("gateway_stopping", "Gateway is stopping", http_status=503)
                while len(claimed) < max_tasks:
                    task = self._storage.claim_next_agent_task(
                        agent.agent_id,
                        max_active=max_active,
                        serial_sessions=agent.agent_id == "codex",
                    )
                    if task is None:
                        break
                    claimed.append(task)
                if claimed or time.monotonic() >= deadline:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=min(remaining, 0.25))
        return {
            "agent_id": agent.agent_id,
            "tasks": [agent_task_to_schema_dict(t) for t in claimed],
            "wait_seconds": wait,
        }

    def ack_task(self, task_id: str, agent_id: Any) -> dict[str, Any]:
        """确认任务接收（幂等）；仅目标 Agent 可确认，已终结任务拒绝确认。"""
        agent = self._registry.require_agent(agent_id)
        with self._cond:
            task = self._storage.get_agent_task(task_id)
            if task is None:
                raise AgentTaskError("task_not_found", f"任务不存在: {task_id!r}", http_status=404)
            if task.to_agent != agent.agent_id:
                raise AgentTaskError(
                    "unauthorized_task_access",
                    f"Agent {agent.agent_id!r} 无权确认任务 {task_id!r}",
                    http_status=403,
                )
            if task.status in _TERMINAL_STATUSES:
                raise AgentTaskError(
                    "task_already_terminal",
                    f"任务 {task_id!r} 已处于终态 {task.status!r}",
                    http_status=409,
                )
            try:
                updated = self._storage.ack_agent_task(task_id, agent.agent_id)
            except AgentTaskNotFoundError as exc:
                raise AgentTaskError("task_not_found", str(exc), http_status=404) from exc
            except ValueError as exc:
                raise AgentTaskError("invalid_ack", str(exc), http_status=409) from exc
            self._cond.notify_all()
        return {"task": agent_task_to_schema_dict(updated), "acknowledged": True}

    def record_event(
        self,
        task_id: str,
        payload: dict[str, Any],
        *,
        agent_id: Any = None,
        internal: bool = False,
    ) -> dict[str, Any]:
        """幂等记录任务事件并推进状态；仅任务执行者 Agent 可上报。"""
        if not isinstance(payload, dict):
            raise AgentTaskError("invalid_request", "任务事件必须为 JSON 对象")
        event_type = payload.get("event_type")
        if event_type not in _VALID_EVENT_TYPES:
            raise AgentTaskError("invalid_event", f"非法的任务事件类型: {event_type!r}")
        reporter_raw = agent_id if agent_id is not None else payload.get("agent_id")
        if not isinstance(reporter_raw, str) or not reporter_raw.strip():
            raise AgentTaskError(
                "agent_id_required",
                "任务事件必须提供上报者 agent_id",
                http_status=403,
            )
        reporter = self._registry.require_agent(reporter_raw).agent_id
        if reporter == "codex" and not internal:
            raise AgentTaskError("managed_adapter", "Codex 事件由网关内的适配器上报", http_status=403)
        with self._cond:
            task = self._storage.get_agent_task(task_id)
            if task is None:
                raise AgentTaskError("task_not_found", f"任务不存在: {task_id!r}", http_status=404)
            if task.to_agent != reporter:
                raise AgentTaskError(
                    "unauthorized_task_access",
                    f"Agent {reporter!r} 无权上报任务 {task_id!r} 的事件",
                    http_status=403,
                )
            if payload.get("task_id") not in (None, task_id):
                raise AgentTaskError(
                    "event_identity_mismatch",
                    "事件 task_id 与请求路径不一致",
                    http_status=409,
                )
            # 若请求携带任务身份字段，必须与持久化任务一致，防止伪造父子关系
            for field in (
                "parent_task_id",
                "root_task_id",
                "from_agent",
                "to_agent",
                "operator_id",
                "workspace_path",
                "depth",
            ):
                if field in payload and payload.get(field) != getattr(task, field):
                    raise AgentTaskError(
                        "event_identity_mismatch",
                        f"事件字段 {field} 与任务记录不一致",
                        http_status=409,
                    )
            event_id = payload.get("event_id")
            if event_id is None:
                event_id = f"evt_{uuid.uuid4().hex[:16]}"
            if not isinstance(event_id, str) or not event_id.strip():
                raise AgentTaskError("invalid_event", "event_id 必须为非空字符串")
            severity = payload.get("severity")
            if severity is None:
                severity = (
                    "critical"
                    if event_type == AgentTaskEventType.TASK_TIMEOUT.value
                    else "error"
                    if event_type in (
                        AgentTaskEventType.TASK_FAILED.value,
                    )
                    else "warning"
                    if event_type == AgentTaskEventType.TASK_WAITING_APPROVAL.value
                    else "info"
                )
            voice_raw = payload.get("voice_brief")
            voice_brief = (
                clamp_voice_brief(redact_secrets(voice_raw.strip()))
                if isinstance(voice_raw, str) and voice_raw.strip()
                else None
            )
            summary = payload.get("summary")
            if isinstance(summary, str):
                summary = redact_secrets(summary.strip())[:500] or None
            else:
                summary = None
            error = payload.get("error")
            if isinstance(error, dict):
                cleaned_error: dict[str, Any] = {}
                for key in ("code", "message", "fail_closed", "retryable"):
                    if key in error:
                        cleaned_error[key] = (
                            redact_secrets(error[key])
                            if key == "message" and isinstance(error[key], str)
                            else error[key]
                        )
                error = cleaned_error
            event_input: dict[str, Any] = {
                "event_id": event_id.strip(),
                "task_id": task_id,
                "event_type": event_type,
                "agent_id": reporter,
                "severity": severity,
                "voice_brief": voice_brief,
                "summary": summary,
                "error": error,
                "approval_request_id": payload.get("approval_request_id"),
                "metadata": payload.get("metadata")
                if isinstance(payload.get("metadata"), dict)
                else {},
            }
            for field in ("status", "state"):
                if field in payload:
                    event_input[field] = payload.get(field)
            task_updates: dict[str, Any] = {}
            result_summary = payload.get("result_summary")
            if isinstance(result_summary, str):
                task_updates["result_summary"] = redact_secrets(result_summary.strip())[:500]
            try:
                event_rec, created, task_after = self._storage.record_agent_task_event(
                    event_input,
                    task_updates=task_updates or None,
                )
            except AgentTaskNotFoundError as exc:
                raise AgentTaskError("task_not_found", str(exc), http_status=404) from exc
            except ValueError as exc:
                message = str(exc)
                if "终态" in message:
                    code, status = "task_already_terminal", 409
                elif "状态流转" in message:
                    code, status = "event_transition_invalid", 409
                elif "不一致" in message:
                    code, status = "event_status_mismatch", 409
                else:
                    code, status = "invalid_event", 400
                raise AgentTaskError(code, message, http_status=status) from exc
            except DuplicateRecordError as exc:
                raise AgentTaskError("event_conflict", str(exc), http_status=409) from exc
            if created:
                self._cond.notify_all()
        if not created:
            if task_after.status in _TERMINAL_STATUSES:
                self._propagate_child_result(task_after)
            return {
                "event": agent_task_event_to_schema_dict(
                    event_rec, session_id=task.session_id
                ),
                "task": agent_task_to_schema_dict(task_after),
                "duplicate": True,
            }
        self._emit_event(event_rec, task_after)
        refreshed = self._storage.get_agent_task(task_id)
        if refreshed is not None:
            task_after = refreshed
        if task_after.status in _TERMINAL_STATUSES:
            self._propagate_child_result(task_after)
        return {
            "event": agent_task_event_to_schema_dict(
                event_rec, session_id=task_after.session_id
            ),
            "task": agent_task_to_schema_dict(task_after),
            "duplicate": False,
        }

    # ===== 查询、等待、取消 =====

    def get_task(self, task_id: str, *, include_events: bool = True) -> dict[str, Any]:
        """查询任务详情（可选附带事件流水）。"""
        task = self._storage.get_agent_task(task_id)
        if task is None:
            raise AgentTaskError("task_not_found", f"任务不存在: {task_id!r}", http_status=404)
        events = (
            self._storage.list_agent_task_events(task_id=task_id)
            if include_events
            else []
        )
        return {
            "task": agent_task_to_schema_dict(task),
            "events": [
                agent_task_event_to_schema_dict(evt, session_id=task.session_id)
                for evt in events
            ],
            "children": self._children_schema_dicts(task_id),
            "session_id": task.session_id,
            "card_message_id": task.card_message_id,
        }

    def wait_task(self, task_id: str, *, wait_seconds: Any = 25.0) -> dict[str, Any]:
        """长轮询等待任务进入终态，最多等待 wait_seconds 秒（上限 30）。"""
        try:
            wait = float(wait_seconds)
        except (TypeError, ValueError) as exc:
            raise AgentTaskError("invalid_request", "wait_seconds 必须为数值") from exc
        if wait < 0.0 or wait > 30.0:
            raise AgentTaskError("invalid_request", "wait_seconds 必须在 0..30 秒之间")
        deadline = time.monotonic() + wait
        pending_events: list[AgentTaskEventRecord] = []
        task: AgentTaskRecord | None = None
        while True:
            with self._cond:
                task = self._storage.get_agent_task(task_id)
                if task is None:
                    raise AgentTaskError(
                        "task_not_found", f"任务不存在: {task_id!r}", http_status=404
                    )
                if task.status in _TERMINAL_STATUSES:
                    break
                now_ms = int(_now_utc().timestamp() * 1000)
                if task.deadline_at_ms <= now_ms:
                    pending_events.extend(self._storage.expire_agent_tasks())
                    self._cond.notify_all()
                    task = self._storage.get_agent_task(task_id)
                    if task is not None and task.status in _TERMINAL_STATUSES:
                        break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=min(remaining, 0.25))
        for expired in pending_events:
            exp_task = self._storage.get_agent_task(expired.task_id)
            if exp_task is not None:
                self._emit_event(expired, exp_task)
        if task is None:
            raise AgentTaskError("task_not_found", f"任务不存在: {task_id!r}", http_status=404)
        refreshed = self._storage.get_agent_task(task_id)
        if refreshed is not None:
            task = refreshed
        events = self._storage.list_agent_task_events(task_id=task_id)
        return {
            "task": agent_task_to_schema_dict(task),
            "events": [
                agent_task_event_to_schema_dict(evt, session_id=task.session_id)
                for evt in events
            ],
            "children": self._children_schema_dicts(task_id),
            "terminal": task.status in _TERMINAL_STATUSES,
            "wait_seconds": wait,
        }

    def cancel_task(
        self,
        task_id: str,
        *,
        agent_id: Any = None,
        operator_id: Any = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """取消非终态任务；Agent 仅可取消自己参与的任务，人工必须命中操作者白名单。"""
        caller_agent: str | None = None
        if agent_id is not None and str(agent_id).strip():
            caller_agent = self._registry.require_agent(agent_id).agent_id
        operator: str | None = None
        if operator_id is not None and str(operator_id).strip():
            operator = self._registry.validate_operator(operator_id)
        if caller_agent is None and operator is None:
            raise AgentPolicyError(
                "operator_not_allowed",
                "取消任务必须提供参与者 agent_id 或白名单内 operator_id",
            )
        with self._cond:
            task = self._storage.get_agent_task(task_id)
            if task is None:
                raise AgentTaskError(
                    "task_not_found", f"任务不存在: {task_id!r}", http_status=404
                )
            if caller_agent is not None and caller_agent not in {
                task.from_agent,
                task.to_agent,
            }:
                raise AgentTaskError(
                    "unauthorized_task_access",
                    f"Agent {caller_agent!r} 无权取消任务 {task_id!r}",
                    http_status=403,
                )
            if operator is not None and operator != task.operator_id:
                raise AgentTaskError(
                    "unauthorized_task_access",
                    "操作者与任务 operator_id 不一致，禁止取消",
                    http_status=403,
                )
            if task.status in _TERMINAL_STATUSES:
                if task.status == AgentTaskStatus.CANCELLED.value:
                    return {
                        "task": agent_task_to_schema_dict(task),
                        "cancelled": False,
                        "already_terminal": True,
                    }
                raise AgentTaskError(
                    "task_already_terminal",
                    f"任务 {task_id!r} 已处于终态 {task.status!r}，禁止取消",
                    http_status=409,
                )
            safe_reason = (
                redact_secrets(reason.strip())[:500]
                if isinstance(reason, str) and reason.strip()
                else ""
            )
            reporter = caller_agent if caller_agent is not None else "operator"
            error_code = (
                "cancelled_by_agent" if caller_agent is not None else "cancelled_by_operator"
            )
            event_input: dict[str, Any] = {
                "event_id": f"evt_cancel_{uuid.uuid4().hex[:16]}",
                "task_id": task_id,
                "event_type": AgentTaskEventType.TASK_CANCELLED.value,
                "agent_id": reporter,
                "severity": "warning",
                "voice_brief": "委派任务已取消。",
                "summary": safe_reason or "任务已被取消",
                "error": {
                    "code": error_code,
                    "message": safe_reason or "任务已被取消",
                },
                "metadata": {
                    "operator_id": task.operator_id,
                    "cancelled_by_agent": caller_agent,
                    "reason": safe_reason,
                },
            }
            try:
                event_rec, _, task_after = self._storage.record_agent_task_event(event_input)
            except ValueError as exc:
                raise AgentTaskError("task_already_terminal", str(exc), http_status=409) from exc
            self._cond.notify_all()
        self._emit_event(event_rec, task_after)
        refreshed = self._storage.get_agent_task(task_id)
        if refreshed is not None:
            task_after = refreshed
        self._propagate_child_result(task_after)
        return {
            "task": agent_task_to_schema_dict(task_after),
            "cancelled": True,
            "already_terminal": False,
        }

    # ===== 超时扫描与卡片投影 =====

    def sweep_expired(
        self, *, now_utc: datetime | None = None
    ) -> list[AgentTaskEventRecord]:
        """后台扫描超时任务并投影事件卡片，返回本次新增超时事件。"""
        with self._cond:
            events = self._storage.expire_agent_tasks(now_utc=now_utc)
            if events:
                self._cond.notify_all()
        for event in events:
            task = self._storage.get_agent_task(event.task_id)
            if task is not None:
                self._emit_event(event, task)
                self._propagate_child_result(task)
        return events

    def _children_schema_dicts(self, task_id: str) -> list[dict[str, Any]]:
        """返回直接子任务的任务记录列表（默认最多 50 条，按创建时间倒序）。"""
        try:
            children = self._storage.list_agent_tasks(
                parent_task_id=task_id, limit=50
            )
        except Exception:
            return []
        return [agent_task_to_schema_dict(child) for child in children]

    def _propagate_child_result(self, child: AgentTaskRecord) -> None:
        """把子任务终态结果写入父任务的事件流水与 result_summary。

        采用 wait_task 拉取为主、父任务结果归档为辅的策略：Antigravity 等调用方
        既可 wait_task 直接读取子任务结果，也可 get_task_status(parent_task_id)
        从父任务事件或 children 中读取。该通知事件带 suppress_card_projection，
        避免与子任务自身的终态卡片重复推送；父任务已终结或不存在时静默跳过。
        """
        if not child.parent_task_id or child.status not in _TERMINAL_STATUSES:
            return
        parent = self._storage.get_agent_task(child.parent_task_id)
        if parent is None or parent.status in _TERMINAL_STATUSES:
            return
        raw_summary = (
            child.result_summary
            or child.voice_brief
            or f"子任务 {child.task_id} 终态为 {child.status}"
        )
        summary = redact_secrets(str(raw_summary)).strip()[:500]
        # 父任务正在等待人工审批时不得用进度事件把状态改回 running：
        # 仅归档结果摘要，子任务结果仍可通过 wait_task/get_task 直接读取。
        if parent.status == AgentTaskStatus.WAITING_APPROVAL.value:
            try:
                self._storage.update_agent_task_result_summary(parent.task_id, summary)
            except Exception:
                pass
            return
        status_label = {
            AgentTaskStatus.COMPLETED.value: "已完成",
            AgentTaskStatus.FAILED.value: "执行失败",
            AgentTaskStatus.CANCELLED.value: "已取消",
            AgentTaskStatus.TIMEOUT.value: "已超时",
        }.get(child.status, child.status)
        voice = clamp_voice_brief(
            f"子任务{status_label}：{child.to_agent}"
        )
        event_payload: dict[str, Any] = {
            "event_id": f"evt_child_{child.task_id}_{child.status}",
            "task_id": parent.task_id,
            "event_type": AgentTaskEventType.TASK_PROGRESS.value,
            "agent_id": "gateway",
            "severity": (
                "info"
                if child.status == AgentTaskStatus.COMPLETED.value
                else "warning"
                if child.status == AgentTaskStatus.CANCELLED.value
                else "error"
            ),
            "voice_brief": voice,
            "summary": (
                f"[{child.from_agent} → {child.to_agent}] 子任务 {child.task_id} {status_label}"
            )[:500],
            "result_summary": summary,
            "metadata": {
                "child_task_id": child.task_id,
                "child_status": child.status,
                "child_result_summary": summary,
                "child_from_agent": child.from_agent,
                "child_to_agent": child.to_agent,
                "suppress_card_projection": True,
            },
        }
        try:
            self._storage.record_agent_task_event(event_payload)
        except Exception:
            # 父任务并发终结/状态迁移冲突不得影响子任务终态与后续通知
            return

    def _emit_event(
        self, event_rec: AgentTaskEventRecord, task: AgentTaskRecord
    ) -> None:
        """将任务事件投影到既有事件/卡片流水；网络或通道失败不影响任务总线。"""
        with self._cond:
            projector = self._event_projector
        if projector is None:
            return
        # Adapter 自身上报卡片（例如 DSH adapter 通过 /v1/events 发送 source=deepseek_harness_hook）
        # 时，可在任务事件 metadata 中显式声明 suppress_card_projection，避免同一次生命周期
        # 被任务总线再投影一张重复卡片；任务事件仍会完整落盘并更新状态，保证审计不丢失。
        if event_rec.metadata.get("suppress_card_projection") is True:
            return
        # 任务级抑制：用于 /task 路由到 Antigravity 等由既有推送桥负责卡片的根任务，
        # 只落盘任务事件审计，不重复投影卡片。
        if task.metadata.get("suppress_card_projection") is True:
            return
        metadata: dict[str, Any] = dict(event_rec.metadata)
        is_codex = task.to_agent == "codex"
        if is_codex and event_rec.event_type == "task_started" and task.metadata.get("suppress_created_card"):
            return
        delivery = self._storage.get_codex_delivery(task.task_id) if is_codex else None
        codex_thread = delivery.thread_id if delivery is not None else None
        codex_turn = metadata.get("codex_turn_id") if delivery and is_codex else None
        attachments = metadata.pop("codex_attachments", None) if is_codex else None
        event_id = event_rec.event_id
        if codex_turn and task.status in _TERMINAL_STATUSES:
            event_id = turn_event_id(codex_thread, codex_turn)
        if attachments:
            metadata["allowed_roots"] = [task.workspace_path]
        if codex_thread and task.status in _TERMINAL_STATUSES:
            metadata["codex_thread_id"] = codex_thread
        metadata.update(
            {
                "task_id": task.task_id,
                "parent_task_id": task.parent_task_id,
                "root_task_id": task.root_task_id,
                "from_agent": task.from_agent,
                "to_agent": task.to_agent,
                "operator_id": task.operator_id,
                "workspace_path": task.workspace_path,
                "depth": task.depth,
                "agent_id": event_rec.agent_id,
                "session_id": task.session_id,
            }
        )
        voice_brief = event_rec.voice_brief or _DEFAULT_EVENT_VOICE.get(
            event_rec.event_type, "委派任务状态更新。"
        )
        frame: dict[str, Any] = {
            "event_id": event_id,
            "session_id": task.session_id,
            "source": _GATEWAY_TASK_SOURCE,
            "event_type": event_rec.event_type,
            "state": event_rec.state,
            "severity": event_rec.severity,
            "voice_brief": voice_brief,
            "summary": event_rec.summary
            or f"[{task.from_agent} → {task.to_agent}] {event_rec.event_type}",
            "agent_id": event_rec.agent_id,
            "task_id": task.task_id,
            "parent_task_id": task.parent_task_id,
            "root_task_id": task.root_task_id,
            "from_agent": task.from_agent,
            "to_agent": task.to_agent,
            "operator_id": task.operator_id,
            "workspace_path": task.workspace_path,
            "depth": task.depth,
            "task_status": task.status,
            "metadata": metadata,
        }
        if attachments:
            frame["attachments"] = attachments
        try:
            message_id = projector(frame)
        except Exception:
            return
        if not isinstance(message_id, str) or not message_id.strip():
            return
        try:
            self._storage.update_agent_task_card_message(task.task_id, message_id)
            self._storage.upsert_card_session(
                {
                    "message_id": message_id,
                    "card_kind": "task_result" if not is_codex or task.status in _TERMINAL_STATUSES else "task_running",
                    "project_id": None,
                    "project_name": None,
                    "workspace_path": task.workspace_path,
                    "conversation_id": codex_thread,
                    "conversation_title": None,
                    "mode": "default",
                    "task_id": task.task_id,
                    "operator_id": task.operator_id,
                    "harness": "codex" if is_codex else "agent_delegation",
                    "agent_id": task.to_agent,
                    "channel_account": self._channel_account
                    or task.metadata.get("channel_account"),
                }
            )
        except Exception:
            pass
