"""手机飞书主动发起远程任务、新建工作区与持久化续聊编排引擎。

严格遵循 AGENTS.md 规范：
1. 仅使用 Python 标准库驱动子进程、代理探测与并发控制；
2. 严守 Fail-Closed 安全底线：必须开启 [remote_launch].enabled 并校验飞书
   allowed_operator_ids 白名单，绝不默认跳过权限确认；
3. 与 Antigravity Hook 通过 AI_CONNECTOR_REMOTE_LAUNCHED=1 协同防重复推卡；
4. 所有卡片与对话映射持久化到 SQLite，支持网关重启后直接回复历史卡片续聊。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable

from ai_connector.channels.base import (
    CardActionAck,
    IncomingMessage,
    InteractionChannel,
    LauncherActionCallback,
)
from ai_connector.channels.feishu import (
    build_launcher_card_json,
    build_new_workspace_card_json,
    build_remote_task_result_card_json,
    build_remote_task_running_card_json,
)
from ai_connector.config import MobileConfig, RemoteLaunchConfig
from ai_connector.delegation_contract import (
    build_task_context_block,
    prepend_task_context,
)
from ai_connector.gateway.agent_registry import AgentPolicyError
from ai_connector.codex.codex_results import turn_event_id
from ai_connector.antigravity.launcher import (
    AntigravityCLILauncher,
    AntigravityDesktopLauncher,
    HybridAgentLauncher,
    _detect_windows_proxy_env,
    _parse_agy_json_output,
)
from ai_connector.gateway.launch_types import (
    AgentLauncher,
    LaunchRequest,
    LaunchResult,
    RunningProcessHandle,
)
from ai_connector.gateway.info_generator import (
    DualLayerInfoGenerator,
    clamp_voice_brief,
    extract_task_summary,
)
from ai_connector.gateway.sanitizer import (
    PRIVACY_MODE_BLIND,
    PRIVACY_MODE_STRICT,
    redact_path,
    redact_secrets,
    sanitize_event_summary_strict,
)
from ai_connector.antigravity.workspace_registry import (
    ConversationSummaryItem,
    WorkspaceProject,
    WorkspaceRegistry,
    validate_workspace_name,
)
from ai_connector.storage import CardSessionRecord, EventRecord, SQLiteStorage

_ALLOWED_MODES = frozenset({"default", "plan", "accept-edits", "auto"})
_AGENT_WORKSPACE_PREFIX = "agentws:"
_ANTIGRAVITY_PROJECT_PREFIX = "ag:"
_CODEX_WORKSPACE_PREFIX = "codexws:"
_CODEX_LAUNCH_ACK_WINDOW_SECONDS = 3.0
_CODEX_FINISHED_LABELS = {
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已中止",
    "timeout": "已超时",
}
_DSH_AGENT_IDS = frozenset({"dsh", "deepseek-harness"})
_TRIGGER_PREFIX_RE = re.compile(
    r"^(?:/task|/new|/start|新建任务|开始任务|启动任务)(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_TO_COMMAND_RE = re.compile(
    r"^/to\s+([A-Za-z0-9][A-Za-z0-9._:-]{0,63})\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _codex_callback_key(kind: str, callback_id: str | None) -> str | None:
    """以飞书消息或启动面板为幂等单位，独立发送的同文指令仍可分别执行。"""
    if not callback_id:
        return None
    return f"codex-{kind}:{sha256(callback_id.encode()).hexdigest()}"


def _parse_trigger_command(text: str) -> tuple[bool, str]:
    """判断顶层文本消息是否命中远程任务触发词，并提取可选预填指令。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False, ""
    match = _TRIGGER_PREFIX_RE.match(cleaned)
    if not match:
        return False, ""
    prefill = (match.group(1) or "").strip()
    return True, prefill


def _parse_to_command(text: str) -> tuple[str | None, str]:
    """解析 `/to <agent> <指令>` 快捷入口，返回 (agent_id, instruction)。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return None, ""
    match = _TO_COMMAND_RE.match(cleaned)
    if not match:
        return None, ""
    return match.group(1).strip(), match.group(2).strip()


@dataclass
class _RunningTaskCtx:
    task_id: str
    conversation_id: str | None
    handle: RunningProcessHandle


class RemoteTaskManager:
    """飞书远程任务发起器：负责白名单鉴权、级联卡片交互、异步执行与持久化续聊。"""

    def __init__(
        self,
        *,
        config: RemoteLaunchConfig,
        mobile_config: MobileConfig,
        storage: SQLiteStorage,
        registry: WorkspaceRegistry,
        info_generator: DualLayerInfoGenerator,
        launcher: AgentLauncher,
        channel_getter: Callable[[], InteractionChannel | None],
        agent_task_manager: Any | None = None,
    ) -> None:
        self._config = config
        self._mobile_config = mobile_config
        self._storage = storage
        self._registry = registry
        self._info_generator = info_generator
        self._launcher = launcher
        self._channel_getter = channel_getter
        self._agent_task_manager = agent_task_manager

        self._lock = threading.RLock()
        self._running: dict[str, _RunningTaskCtx] = {}
        self._running_conversations: set[str] = set()
        self._threads: set[threading.Thread] = set()
        self._card_chat_ids: dict[str, str] = {}
        self._hook_notified_convs: dict[str, tuple[float, str | None]] = {}
        self._hook_inflight_convs: dict[str, float] = {}
        self._codex_card_retry_after: dict[str, float] = {}

    def set_agent_task_manager(self, agent_task_manager: Any | None) -> None:
        """注入多 Agent 任务总线管理器，用于 DSH 完成卡片回复续跑同一会话。"""
        self._agent_task_manager = agent_task_manager

    # ===== 多 Agent 启动卡片与路由辅助 =====

    def _agent_registry(self) -> Any | None:
        """返回任务总线管理的 AgentRegistry（未启用多 Agent 时返回 None）。"""
        manager = self._agent_task_manager
        if manager is None:
            return None
        return getattr(manager, "registry", None)

    def _multi_agent_enabled(self) -> bool:
        """判断是否应启用多 Agent 启动卡片（配置已开启委派且声明了 Agent）。"""
        registry = self._agent_registry()
        if registry is None:
            return False
        try:
            snapshot = registry.snapshot()
            return bool(snapshot.enabled and registry.list_descriptors())
        except Exception:
            return False

    def _agent_options(self) -> list[tuple[str, str]]:
        """生成启动器 Agent 下拉选项（展示启用状态与能力标签）。"""
        registry = self._agent_registry()
        if registry is None:
            return []
        try:
            descriptors = registry.list_descriptors()
        except Exception:
            return []
        options: list[tuple[str, str]] = []
        for item in descriptors:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("agent_id") or "").strip()
            if not aid:
                continue
            display = str(item.get("display_name") or aid).strip() or aid
            status = "启用" if item.get("enabled") else "已禁用"
            caps_raw = item.get("capabilities") or []
            caps = ", ".join(str(c) for c in caps_raw if str(c).strip()) or "无"
            options.append((aid, f"{display} ({aid}) · {status} · 能力: {caps}"))
        return options

    def _default_launcher_agent_id(self) -> str | None:
        """解析默认执行 Agent：优先 [delegation].default_agent，其次 antigravity/首个启用项。"""
        options = self._agent_options()
        if not options:
            return None
        available = {aid for aid, _ in options}
        enabled = {
            str(item.get("agent_id"))
            for item in (self._agent_registry().list_descriptors() if self._agent_registry() else [])
            if isinstance(item, dict) and item.get("enabled") and item.get("agent_id")
        }
        registry = self._agent_registry()
        default_agent = ""
        if registry is not None:
            try:
                default_agent = str(registry.snapshot().default_agent or "").strip()
            except Exception:
                default_agent = ""
        if default_agent and default_agent in available:
            return default_agent
        if "antigravity" in enabled:
            return "antigravity"
        for aid, _ in options:
            if aid != "codex" and aid in enabled:
                return aid
        if "codex" in enabled:
            return "codex"
        return next((aid for aid, _ in options if aid != "codex"), options[0][0])

    def _normalize_launcher_agent_id(self, raw_agent_id: Any) -> str | None:
        """把卡片上的 Agent 选择解析为注册表规范化后的 id（不存在时返回 None）。"""
        registry = self._agent_registry()
        if registry is None or not isinstance(raw_agent_id, str) or not raw_agent_id.strip():
            return None
        try:
            agent = registry.get(raw_agent_id.strip())
        except Exception:
            return None
        return agent.agent_id if agent is not None else None

    def _is_antigravity_route(self, agent_id: str) -> bool:
        """判断目标 Agent 是否由既有 Antigravity 推送桥/CLI 执行器承载。"""
        registry = self._agent_registry()
        if registry is None:
            return False
        try:
            agent = registry.get(agent_id)
        except Exception:
            agent = None
        if agent is None:
            return agent_id == "antigravity"
        if agent.agent_id == "antigravity":
            return True
        try:
            launcher = str(agent.remote_launch.launcher or "").strip().lower()
        except Exception:
            launcher = ""
        return launcher in {"agy", "antigravity_desktop"}

    def _validate_launcher_agent(
        self, raw_agent_id: Any
    ) -> tuple[str | None, str | None]:
        """校验启动卡片所选 Agent：必须已声明且启用，否则返回错误文案（Fail-Closed）。"""
        registry = self._agent_registry()
        if registry is None:
            return None, "网关未启用多 Agent 任务总线"
        if not isinstance(raw_agent_id, str) or not raw_agent_id.strip():
            return None, "请选择执行 Agent"
        try:
            agent = registry.require_agent(raw_agent_id)
        except Exception as exc:
            return None, str(exc) or "未找到可用的执行 Agent"
        if not getattr(agent, "enabled", False):
            return None, f"执行 Agent 已禁用：{agent.agent_id}"
        return agent.agent_id, None

    def _resolve_quick_workspace(
        self, agent_id: str
    ) -> WorkspaceProject | None:
        """为 `/to` 快捷入口解析默认工作区。

        Antigravity 复用已登记项目；DSH 等 Agent 优先使用 adapter 上报的原生工作区，
        没有上报时回退到 Agent 白名单根目录（首次下发由 adapter 自动创建同名工作区）。
        """
        registry = self._agent_registry()
        agent = registry.get(agent_id) if registry is not None else None
        if agent_id == "codex":
            return next(iter(self._launcher_workspaces(agent_id)), None)
        # Antigravity 需要真实项目 id，优先复用工作区注册表中已登记的本地项目
        if self._is_antigravity_route(agent_id):
            for project in self._registry.list_projects(limit=30):
                if project.workspace_path is not None and project.workspace_path.is_dir():
                    return project
        if agent is not None:
            for project in self._launcher_workspaces(agent.agent_id):
                if (
                    project.project_id.startswith(_AGENT_WORKSPACE_PREFIX)
                    and project.workspace_path is not None
                    and project.workspace_path.is_dir()
                ):
                    return project
            for root in getattr(agent, "workspace_roots", ()) or ():
                try:
                    path = Path(root).expanduser().resolve()
                except Exception:
                    continue
                if path.is_dir():
                    return WorkspaceProject(
                        project_id=f"agent-{agent.agent_id}",
                        name=path.name or agent.agent_id,
                        workspace_path=path,
                        folder_uri=None,
                        source_file=path / ".ai-connector-agent-workspace",
                    )
        return None

    def _send_text_to(
        self,
        text: str,
        *,
        chat_id: str | None = None,
        chat_type: str | None = None,
    ) -> None:
        """向来源会话尽力发送文本提示；发送失败不影响主流程。"""
        channel = self._channel_getter()
        if channel is None or not channel.is_connected:
            return
        try:
            channel.send_text_message(
                text,
                receive_id=chat_id,
                receive_id_type=chat_type,
            )
        except Exception:
            pass

    def mark_conversation_hook_inflight(self, conversation_id: str) -> None:
        """标记指定对话的 Stop Hook 正在上传附件/推卡，提示轮询端短暂等待。"""
        cid = (conversation_id or "").strip()
        if not cid:
            return
        with self._lock:
            self._hook_inflight_convs[cid] = time.monotonic()

    def clear_conversation_hook_inflight(self, conversation_id: str) -> None:
        """清除指定对话的 Stop Hook 进行中标记。"""
        cid = (conversation_id or "").strip()
        if not cid:
            return
        with self._lock:
            self._hook_inflight_convs.pop(cid, None)

    def is_hook_inflight_since(
        self, conversation_id: str, since_monotonic: float
    ) -> bool:
        """判断指定对话自本轮启动后是否有 Stop Hook 正在推卡中。"""
        cid = (conversation_id or "").strip()
        if not cid:
            return False
        with self._lock:
            ts = self._hook_inflight_convs.get(cid)
        return ts is not None and ts >= since_monotonic

    def mark_conversation_hook_notified(
        self, conversation_id: str, card_message_id: str | None = None
    ) -> None:
        """记录指定对话本轮已由 Stop Hook 推送过完成卡片，防止网关重复推卡。"""
        cid = (conversation_id or "").strip()
        if not cid:
            return
        with self._lock:
            self._hook_inflight_convs.pop(cid, None)
            self._hook_notified_convs[cid] = (time.monotonic(), card_message_id)

    @staticmethod
    def _extract_workspace_path_from_metadata(metadata: dict[str, Any]) -> Path | None:
        candidates: list[str] = []
        raw_ws_paths = metadata.get("workspace_paths")
        if isinstance(raw_ws_paths, list):
            candidates.extend(
                item for item in raw_ws_paths if isinstance(item, str) and item.strip()
            )
        cwd = metadata.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            candidates.append(cwd.strip())
        raw_roots = metadata.get("allowed_roots")
        if isinstance(raw_roots, list):
            candidates.extend(
                item for item in raw_roots if isinstance(item, str) and item.strip()
            )
        for raw in candidates:
            try:
                p = Path(raw).expanduser()
                if p.is_dir():
                    return p
            except OSError:
                continue
        return None

    def handle_hook_task_event_dispatched(
        self, event: EventRecord, card_message_id: str | None
    ) -> None:
        """为正常 Hook 任务完成/异常卡片登记持久化续聊上下文并同步防重标记。

        Antigravity 保持既有 harness=antigravity 映射与防重标记；DeepSeek Harness
        使用 harness=dsh、agent_id=dsh 并记录对应 DSH session，供卡片回复续跑同一会话。
        """
        self.clear_conversation_hook_inflight(event.session_id)
        if event.event_type not in {"task_completed", "agent_error"} or not card_message_id:
            return
        if event.source == "deepseek_harness_hook":
            self._register_dsh_hook_card_session(event, card_message_id)
            return
        if event.source != "antigravity_hook":
            return

        self.mark_conversation_hook_notified(event.session_id, card_message_id)
        conv_id = (event.session_id or "").strip()
        if not conv_id or conv_id == "default":
            return

        meta = event.metadata if isinstance(event.metadata, dict) else {}
        ws_path = self._extract_workspace_path_from_metadata(meta)
        project = self._registry.find_project_by_path(ws_path) if ws_path else None

        db_pid, db_title, db_ws = self._registry.find_conversation_context(conv_id)
        if project is None and db_pid:
            project = self._registry.get_project(db_pid)
        if ws_path is None:
            ws_path = (project.workspace_path if project else None) or db_ws

        final_project_id = project.project_id if project else None
        final_ws_path = (
            str(project.workspace_path)
            if project and project.workspace_path
            else (str(ws_path) if ws_path else None)
        )
        final_project_name = project.name if project else (ws_path.name if ws_path else None)
        final_title = db_title or f"对话 {conv_id[:8]}"
        default_op = (
            self._config.allowed_operator_ids[0]
            if self._config.allowed_operator_ids
            else "local_desktop"
        )

        self._storage.upsert_card_session(
            {
                "message_id": card_message_id,
                "card_kind": "task_result",
                "project_id": final_project_id,
                "project_name": final_project_name,
                "workspace_path": final_ws_path,
                "conversation_id": conv_id,
                "conversation_title": final_title,
                "mode": self._config.default_mode,
                "task_id": event.event_id,
                "operator_id": default_op,
                "harness": "antigravity",
            }
        )

    def _register_dsh_hook_card_session(
        self, event: EventRecord, card_message_id: str
    ) -> None:
        """登记 DeepSeek Harness 完成/异常卡片的持久化会话路由。"""
        conv_id = (event.session_id or "").strip()
        meta = event.metadata if isinstance(event.metadata, dict) else {}
        ws_path = self._extract_workspace_path_from_metadata(meta)
        project = self._registry.find_project_by_path(ws_path) if ws_path else None
        db_pid, db_title, db_ws = self._registry.find_conversation_context(conv_id)
        if project is None and db_pid:
            project = self._registry.get_project(db_pid)
        if ws_path is None:
            ws_path = (project.workspace_path if project else None) or db_ws
        raw_meta_ws = meta.get("workspace_path") or meta.get("cwd")
        final_ws_path = (
            str(project.workspace_path)
            if project and project.workspace_path
            else (str(ws_path) if ws_path else (str(raw_meta_ws) if isinstance(raw_meta_ws, str) and raw_meta_ws else None))
        )
        final_project_id = project.project_id if project else None
        final_project_name = project.name if project else (
            Path(final_ws_path).name if final_ws_path else None
        )
        final_title = db_title or (
            f"DeepSeek Harness 对话 {conv_id[:8]}" if conv_id else f"DSH 会话 {event.event_id[:8]}"
        )
        default_op = (
            self._config.allowed_operator_ids[0]
            if self._config.allowed_operator_ids
            else "local_desktop"
        )
        task_id_raw = meta.get("task_id")
        self._storage.upsert_card_session(
            {
                "message_id": card_message_id,
                "card_kind": "task_result",
                "project_id": final_project_id,
                "project_name": final_project_name,
                "workspace_path": final_ws_path,
                "conversation_id": conv_id or None,
                "conversation_title": final_title,
                "mode": self._config.default_mode,
                "task_id": (
                    task_id_raw.strip()
                    if isinstance(task_id_raw, str) and task_id_raw.strip()
                    else event.event_id
                ),
                "operator_id": default_op,
                "harness": "dsh",
                "agent_id": "dsh",
            }
        )

    def get_hook_notified_card(
        self, conversation_id: str | None, since_monotonic: float
    ) -> tuple[bool, str | None]:
        """查询指定对话自本轮启动后是否已被 Stop Hook 推送过卡片及其消息 ID。"""
        cid = (conversation_id or "").strip()
        if not cid:
            return False, None
        with self._lock:
            entry = self._hook_notified_convs.get(cid)
        if entry is None:
            return False, None
        ts, msg_id = entry
        if ts >= since_monotonic:
            return True, msg_id
        return False, None

    def is_hook_notified_since(
        self, conversation_id: str, since_monotonic: float
    ) -> bool:
        notified, _ = self.get_hook_notified_card(conversation_id, since_monotonic)
        return notified

    @staticmethod
    def _log_stderr(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    def _remember_card_chat(self, message_id: str | None, chat_id: str | None) -> None:
        if message_id and chat_id:
            with self._lock:
                self._card_chat_ids[message_id] = chat_id

    def _get_card_chat(self, message_id: str | None) -> str | None:
        if not message_id:
            return None
        with self._lock:
            return self._card_chat_ids.get(message_id)

    def active_task_count(self) -> int:
        with self._lock:
            return len(self._running)

    def _is_authorized_operator(self, operator_id: str | None) -> tuple[bool, str]:
        if not self._config.enabled:
            return False, "远程发起任务功能未开启（需在 config.toml 配置 [remote_launch].enabled = true）"
        if not self._config.allowed_operator_ids:
            return False, "未配置 [remote_launch].allowed_operator_ids 白名单，已执行 Fail-Closed 拒绝"
        op = (operator_id or "").strip()
        if not op or op not in self._config.allowed_operator_ids:
            return False, "当前飞书操作者不在允许远程发起任务的白名单内"
        return True, ""

    def _display_workspace_summary(
        self, project: WorkspaceProject | None, *, agent_id: str | None = None
    ) -> str:
        privacy = self._mobile_config.privacy_mode
        if project is None:
            return "当前未检测到已登记工作区，可点击 **➕ 新建工作区** 创建。"
        route_hint = ""
        if agent_id and not self._is_antigravity_route(agent_id):
            if project.project_id.startswith(_AGENT_WORKSPACE_PREFIX):
                route_hint = (
                    f"\n该工作区已在 {self._workspace_agent_label(agent_id)} 中原生登记，"
                    "新对话将直接归入该工作区。"
                )
            elif project.project_id.startswith(_ANTIGRAVITY_PROJECT_PREFIX):
                route_hint = (
                    f"\n首次下发时将在 {self._workspace_agent_label(agent_id)} 中"
                    "自动创建同名工作区并归入新对话。"
                )
        if privacy == PRIVACY_MODE_BLIND:
            return (
                f"已选工作区：**{project.name}**（blind 模式已隐藏本地路径）{route_hint}"
            )
        raw_path = str(project.workspace_path) if project.workspace_path else "无本地路径"
        shown_path = redact_path(raw_path) if privacy == PRIVACY_MODE_STRICT else raw_path
        return f"已选工作区：**{project.name}**（`{shown_path}`）{route_hint}"

    def _display_base_dir(self) -> str:
        privacy = self._mobile_config.privacy_mode
        if privacy == PRIVACY_MODE_BLIND:
            return "<配置默认工作区目录>"
        raw = str(self._registry.workspace_base_dir)
        return redact_path(raw) if privacy == PRIVACY_MODE_STRICT else raw

    def _sanitize_prompt_preview(self, prompt: str) -> str:
        privacy = self._mobile_config.privacy_mode
        if privacy == PRIVACY_MODE_BLIND:
            return "[blind 模式已隐藏指令正文]"
        cleaned = redact_path(redact_secrets(prompt.strip()))
        if len(cleaned) <= 400:
            return cleaned
        return cleaned[:386] + "\n...（已截断）"

    @staticmethod
    def _workspace_agent_label(agent_id: str | None) -> str:
        """把 Agent 标识转换为卡片上简洁可读的工作区归属标签。"""
        cleaned = (agent_id or "").strip()
        if cleaned in _DSH_AGENT_IDS:
            return "DSH"
        return cleaned or "目标 Agent"

    @staticmethod
    def _workspace_path_key(path: Path) -> str:
        """规范化工作区目录用于去重与路径匹配（Windows 下大小写不敏感）。"""
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            resolved = path.expanduser()
        key = str(resolved).replace("\\", "/").rstrip("/")
        return key.lower() if os.name == "nt" else key

    def _within_remote_root(self, workspace: str | Path | None) -> bool:
        """远程边界按真实路径匹配，拒绝前缀兄弟及链接越界。"""
        if not workspace:
            return False
        try:
            target = Path(workspace)
            root = self._registry.workspace_base_dir.expanduser()
            if not target.is_absolute() or ".." in target.parts or not root.is_absolute():
                return False
            resolved_root = root.resolve(strict=True)
            return (resolved_root == root and resolved_root.parent != resolved_root
                    and resolved_root != Path.home().resolve()
                    and target.resolve(strict=True).is_relative_to(resolved_root))
        except (OSError, ValueError, RuntimeError):
            return False

    def _canonical_agent_workspace(
        self, agent_id: str, raw_path: Any
    ) -> Path | None:
        """按 Agent 的 workspace_roots 白名单校验上报工作区并返回真实目录。"""
        registry = self._agent_registry()
        agent = None
        if registry is not None:
            try:
                agent = registry.get(agent_id)
            except Exception:
                agent = None
        if agent is None or not isinstance(raw_path, str) or not raw_path.strip():
            return None
        try:
            canonical = registry.validate_workspace(agent, raw_path)
        except Exception:
            return None
        path = Path(canonical)
        return path if self._within_remote_root(raw_path) and path.is_dir() else None

    def _launcher_workspaces(self, agent_id: str | None) -> list[WorkspaceProject]:
        """返回启动卡片的工作区候选：DSH 等 Agent 优先使用其原生工作区快照。

        - Antigravity 路由保持既有 Antigravity 项目列表；
        - DSH 路由先列出 adapter 心跳上报的 DSH 原生工作区，再补充尚未在 DSH
          中登记的 Antigravity 项目（首次下发时由 adapter 自动创建同名 DSH 工作区）；
        - 其余 Agent 若上报了原生工作区则直接使用，否则保持既有 Antigravity 列表。
        """
        antigravity_projects = [project for project in self._registry.list_projects(limit=30)
                                if self._within_remote_root(project.workspace_path)]
        agent_id = (agent_id or "").strip()
        if not agent_id or self._is_antigravity_route(agent_id):
            return antigravity_projects
        if agent_id == "codex":
            return self._codex_workspaces(antigravity_projects)
        registry = self._agent_registry()
        agent = None
        if registry is not None:
            try:
                agent = registry.get(agent_id)
            except Exception:
                agent = None
        if agent is None:
            return antigravity_projects

        reported: list[WorkspaceProject] = []
        seen_paths: set[str] = set()
        manager = self._agent_task_manager
        getter = getattr(manager, "list_agent_workspaces", None)
        raw_workspaces: list[Any] = []
        if callable(getter):
            try:
                candidate = getter(agent.agent_id)
                if isinstance(candidate, list):
                    raw_workspaces = candidate
            except Exception:
                raw_workspaces = []
        for item in raw_workspaces:
            if not isinstance(item, dict):
                continue
            path = self._canonical_agent_workspace(agent.agent_id, item.get("path"))
            if path is None:
                continue
            key = self._workspace_path_key(path)
            if key in seen_paths:
                continue
            seen_paths.add(key)
            workspace_id = str(item.get("id") or "").strip()
            title = str(item.get("title") or "").strip() or path.name
            reported.append(
                WorkspaceProject(
                    project_id=(
                        f"{_AGENT_WORKSPACE_PREFIX}{agent.agent_id}:{workspace_id}"
                        if workspace_id
                        else f"{_AGENT_WORKSPACE_PREFIX}{agent.agent_id}:path:{key}"
                    ),
                    name=title[:80],
                    workspace_path=path,
                    folder_uri=None,
                    source_file=path,
                )
            )

        is_dsh = agent.agent_id in _DSH_AGENT_IDS
        if not reported and not is_dsh:
            return antigravity_projects

        extras: list[WorkspaceProject] = []
        if is_dsh:
            for project in antigravity_projects:
                if project.workspace_path is None:
                    continue
                path = self._canonical_agent_workspace(
                    agent.agent_id, str(project.workspace_path)
                )
                if path is None:
                    continue
                key = self._workspace_path_key(path)
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                extras.append(
                    WorkspaceProject(
                        project_id=f"{_ANTIGRAVITY_PROJECT_PREFIX}{project.project_id}",
                        name=project.name,
                        workspace_path=path,
                        folder_uri=project.folder_uri,
                        source_file=project.source_file,
                    )
                )
        return reported + extras

    def _codex_workspaces(self, projects: list[WorkspaceProject]) -> list[WorkspaceProject]:
        """从配置根目录、已登记项目和启动根目录的一级子目录发现 Codex 工作区。"""
        registry = self._agent_registry()
        agent = registry.get("codex") if registry is not None else None
        if agent is None:
            return []
        base = self._registry.workspace_base_dir
        try:
            children = sorted(
                (path for path in base.iterdir() if not path.name.startswith(".")),
                key=lambda path: path.name.casefold(),
            )
        except OSError:
            children = []
        candidates = [(root, root.name) for root in agent.workspace_roots]
        candidates.extend((project.workspace_path, project.name) for project in projects if project.workspace_path)
        candidates.extend((path, path.name) for path in children)
        workspaces: dict[str, WorkspaceProject] = {}
        for candidate, name in candidates:
            path = self._canonical_agent_workspace("codex", str(candidate))
            if path is None:
                continue
            key = self._workspace_path_key(path)
            if key not in workspaces:
                workspaces[key] = self._codex_workspace_project(path, name)
        return list(workspaces.values())

    def _codex_workspace_project(self, path: Path, name: str) -> WorkspaceProject:
        workspace_id = sha256(self._workspace_path_key(path).encode("utf-8")).hexdigest()[:24]
        return WorkspaceProject(
            project_id=f"{_CODEX_WORKSPACE_PREFIX}{workspace_id}",
            name=name,
            workspace_path=path,
            folder_uri=None,
            source_file=path,
        )

    def _create_codex_workspace(self, name: str) -> WorkspaceProject:
        """创建 Codex 工作目录，避免在 Antigravity 中登记项目。"""
        registry = self._agent_registry()
        if registry is None:
            raise ValueError("网关未启用多 Agent 任务总线")
        registry.ensure_delegation_enabled()
        agent = registry.require_codex_launch()
        clean_name = validate_workspace_name(name)
        base = self._registry.workspace_base_dir.expanduser().resolve()
        target = base / clean_name
        if target.exists() or target.is_symlink():
            raise ValueError(f"目标工作区目录已存在: {clean_name}")
        path = Path(registry.validate_workspace(agent, str(target)))
        if path.parent != base:
            raise ValueError("目标工作区路径越界，已拒绝创建")
        base.mkdir(parents=True, exist_ok=True)
        path.mkdir(exist_ok=False)
        return self._codex_workspace_project(path, clean_name)

    def _workspace_option_label(
        self, project: WorkspaceProject, agent_id: str | None
    ) -> str:
        """为非 Antigravity 路由的工作区选项标注来源，避免与宿主项目混淆。"""
        if (
            agent_id
            and self._multi_agent_enabled()
            and not self._is_antigravity_route(agent_id)
        ):
            label_agent = self._workspace_agent_label(agent_id)
            if agent_id == "codex":
                return f"{project.name}（Codex 工作区）"
            if project.project_id.startswith(_AGENT_WORKSPACE_PREFIX):
                return f"{project.name}（{label_agent} 工作区）"
            if project.project_id.startswith(_ANTIGRAVITY_PROJECT_PREFIX):
                return f"{project.name}（将创建 {label_agent} 工作区）"
        return project.name

    def _workspace_for_agent_path(
        self, agent_id: str | None, workspace_path: Path | None
    ) -> WorkspaceProject | None:
        """在新 Agent 的工作区候选中按目录匹配同一工作区（切换 Agent 时保持目录）。"""
        if workspace_path is None:
            return None
        target_key = self._workspace_path_key(workspace_path)
        for item in self._launcher_workspaces(agent_id):
            if item.workspace_path is None:
                continue
            if self._workspace_path_key(item.workspace_path) == target_key:
                return item
        return None

    def _route_workspace(
        self, agent_id: str | None, project: WorkspaceProject
    ) -> WorkspaceProject:
        """把通用工作区对象映射为目标 Agent 路由下的卡片工作区条目。"""
        if (
            not agent_id
            or not self._multi_agent_enabled()
            or self._is_antigravity_route(agent_id)
        ):
            return project
        matched = self._workspace_for_agent_path(agent_id, project.workspace_path)
        return matched if matched is not None else project

    def _resolve_launcher_project(
        self,
        agent_id: str | None,
        project_id: str,
        *,
        fallback_path: str | None = None,
    ) -> WorkspaceProject | None:
        """按当前 Agent 路由解析卡片选中的工作区（含带来源前缀的选项值）。"""
        pid = (project_id or "").strip()
        if agent_id == "codex":
            for project in self._launcher_workspaces(agent_id):
                if project.project_id == pid:
                    return project
            # 旧 Codex 面板曾使用 Antigravity 项目 ID，仍按 Codex 的目录边界核验。
            if not pid.startswith(_CODEX_WORKSPACE_PREFIX):
                project = self._resolve_project(pid, fallback_path=fallback_path)
                if project and project.workspace_path and self._canonical_agent_workspace(
                    "codex", str(project.workspace_path)
                ):
                    return project
            return None
        if pid.startswith(_CODEX_WORKSPACE_PREFIX):
            return None
        if (
            agent_id
            and self._multi_agent_enabled()
            and not self._is_antigravity_route(agent_id)
        ):
            for item in self._launcher_workspaces(agent_id):
                if item.project_id == pid:
                    return item
            if pid.startswith(_AGENT_WORKSPACE_PREFIX):
                parts = pid.split(":", 2)
                if len(parts) == 3:
                    target_agent, workspace_id = parts[1], parts[2]
                    manager = self._agent_task_manager
                    getter = getattr(manager, "list_agent_workspaces", None)
                    raw_workspaces: list[Any] = []
                    if callable(getter):
                        try:
                            candidate = getter(target_agent)
                            if isinstance(candidate, list):
                                raw_workspaces = candidate
                        except Exception:
                            raw_workspaces = []
                    for item in raw_workspaces:
                        if not isinstance(item, dict):
                            continue
                        if str(item.get("id") or "").strip() != workspace_id:
                            continue
                        path = self._canonical_agent_workspace(
                            target_agent, item.get("path")
                        )
                        if path is None:
                            continue
                        return WorkspaceProject(
                            project_id=pid,
                            name=str(item.get("title") or "").strip() or path.name,
                            workspace_path=path,
                            folder_uri=None,
                            source_file=path,
                        )
            if pid.startswith(_ANTIGRAVITY_PROJECT_PREFIX):
                found = self._registry.get_project(
                    pid[len(_ANTIGRAVITY_PROJECT_PREFIX) :]
                )
                if found is not None:
                    return found
        return self._resolve_project(project_id, fallback_path=fallback_path)

    def _build_launcher_card_for_state(
        self,
        *,
        panel_id: str,
        selected_project_id: str | None,
        selected_conversation_id: str = "__NEW__",
        selected_mode: str = "default",
        prefill_prompt: str = "",
        selected_agent_id: str | None = None,
    ) -> tuple[dict[str, Any], WorkspaceProject | None, list[ConversationSummaryItem]]:
        agent_options = self._agent_options() if self._multi_agent_enabled() else []
        eff_agent_id = ""
        if agent_options:
            normalized = self._normalize_launcher_agent_id(selected_agent_id)
            valid_ids = {aid for aid, _ in agent_options}
            if normalized and normalized in valid_ids:
                eff_agent_id = normalized
            else:
                eff_agent_id = self._default_launcher_agent_id() or ""

        # 工作区候选随执行 Agent 路由切换：DSH 路由展示其原生工作区，
        # 不再把 Antigravity 的对话列表直接挂到 DSH 会话选择器上。
        projects = self._launcher_workspaces(eff_agent_id or None)
        selected_proj: WorkspaceProject | None = None
        if selected_project_id:
            for p in projects:
                if p.project_id == selected_project_id:
                    selected_proj = p
                    break
        if selected_proj is None and projects:
            selected_proj = projects[0]
        if selected_proj is not None and eff_agent_id == "codex":
            # 飞书仅渲染前 50 项，保留已选择的项目供卡片刷新。
            projects = [selected_proj, *(p for p in projects if p != selected_proj)]

        conversations: list[ConversationSummaryItem] = []
        if selected_proj is not None and (
            not eff_agent_id or self._is_antigravity_route(eff_agent_id)
        ):
            conversations = self._registry.list_conversations(
                selected_proj.project_id,
                limit=15,
                workspace_path=selected_proj.workspace_path,
            )

        proj_items = [
            (
                p.project_id,
                self._workspace_option_label(p, eff_agent_id or None),
            )
            for p in projects
        ]
        conv_items = [(c.conversation_id, c.title) for c in conversations]
        eff_pid = selected_proj.project_id if selected_proj else "__EMPTY__"
        eff_mode = (
            selected_mode
            if selected_mode in _ALLOWED_MODES
            else self._config.default_mode
        )
        card = build_launcher_card_json(
            panel_id=panel_id,
            projects=proj_items,
            selected_project_id=eff_pid,
            conversations=conv_items,
            selected_conversation_id=selected_conversation_id or "__NEW__",
            selected_mode=eff_mode,
            prefill_prompt=prefill_prompt,
            workspace_summary=self._display_workspace_summary(
                selected_proj, agent_id=eff_agent_id or None
            ),
            agents=agent_options,
            selected_agent_id=eff_agent_id,
        )
        return card, selected_proj, conversations

    def handle_incoming_message(self, msg: IncomingMessage) -> None:
        """处理飞书顶层文本消息：识别 `/task` 等指令后弹出工作区与对话选择卡片。"""
        to_agent, to_instruction = _parse_to_command(msg.text)
        if to_agent and to_instruction:
            self._handle_to_command(msg, to_agent, to_instruction)
            return
        triggered, prefill = _parse_trigger_command(msg.text)
        if not triggered:
            return

        target_chat_id = (
            msg.chat_id.strip()
            if isinstance(msg.chat_id, str) and msg.chat_id.strip()
            else None
        )
        target_type = "chat_id" if target_chat_id else None

        allowed, reason = self._is_authorized_operator(msg.operator_id)
        channel = self._channel_getter()
        if channel is None or not channel.is_connected:
            self._log_stderr("[RemoteTaskManager] 收到远程触发指令但交互通道未连接，已忽略")
            return

        if not allowed:
            op_short = (msg.operator_id or "unknown").strip() or "unknown"
            self._log_stderr(
                f"[RemoteTaskManager] 拒绝远程触发: operator={op_short} reason={reason}"
            )
            if (msg.chat_type or "").lower() == "p2p":
                try:
                    channel.send_text_message(
                        f"⛔ 拒绝访问：{reason}",
                        receive_id=target_chat_id,
                        receive_id_type=target_type,
                    )
                except Exception:
                    pass
            return

        panel_id = f"pnl_{uuid.uuid4().hex[:10]}"
        card_dict, selected_proj, _ = self._build_launcher_card_for_state(
            panel_id=panel_id,
            selected_project_id=None,
            selected_conversation_id="__NEW__",
            selected_mode=self._config.default_mode,
            prefill_prompt=prefill,
        )
        delivery = channel.send_raw_card(
            card_dict,
            receive_id=target_chat_id,
            receive_id_type=target_type,
        )
        if not delivery.ok:
            err_detail = delivery.error or "未知发送错误"
            self._log_stderr(
                f"[RemoteTaskManager] 发送远程任务启动面板失败: {err_detail}"
            )
            try:
                channel.send_text_message(
                    f"⚠️ 弹出远程任务面板失败：{err_detail}",
                    receive_id=target_chat_id,
                    receive_id_type=target_type,
                )
            except Exception:
                pass
            return

        if delivery.message_id:
            self._remember_card_chat(delivery.message_id, target_chat_id)
            self._storage.upsert_card_session(
                {
                    "message_id": delivery.message_id,
                    "card_kind": "launcher_panel",
                    "project_id": selected_proj.project_id if selected_proj else None,
                    "project_name": selected_proj.name if selected_proj else None,
                    "workspace_path": (
                        str(selected_proj.workspace_path)
                        if selected_proj and selected_proj.workspace_path
                        else None
                    ),
                    "conversation_id": "__NEW__",
                    "conversation_title": "✨ 开启新对话",
                    "mode": self._config.default_mode,
                    "task_id": panel_id,
                    "operator_id": (msg.operator_id or "unknown").strip(),
                    "agent_id": (
                        self._default_launcher_agent_id()
                        if self._multi_agent_enabled()
                        else None
                    ),
                }
            )

    def _handle_to_command(
        self, msg: IncomingMessage, raw_agent_id: str, instruction: str
    ) -> None:
        """处理 `/to <agent> <指令>`：校验身份与 Agent 后直接路由到对应 adapter。"""
        target_chat_id = (
            msg.chat_id.strip()
            if isinstance(msg.chat_id, str) and msg.chat_id.strip()
            else None
        )
        target_type = "chat_id" if target_chat_id else None
        allowed, reason = self._is_authorized_operator(msg.operator_id)
        if not allowed:
            self._log_stderr(
                f"[RemoteTaskManager] 拒绝 /to 快捷任务: operator={(msg.operator_id or 'unknown')[:8]} reason={reason}"
            )
            if (msg.chat_type or "").lower() == "p2p":
                self._send_text_to(
                    f"⛔ 拒绝访问：{reason}",
                    chat_id=target_chat_id,
                    chat_type=target_type,
                )
            return
        channel = self._channel_getter()
        if channel is None or not channel.is_connected:
            self._log_stderr("[RemoteTaskManager] 收到 /to 指令但交互通道未连接，已忽略")
            return
        if not self._multi_agent_enabled():
            self._send_text_to(
                "⚠️ 尚未启用多 Agent 委派：请先在 config.toml 配置 [[agents]] 与 "
                "[delegation].enabled=true（默认 Agent 使用 default_agent），并重启网关。",
                chat_id=target_chat_id,
                chat_type=target_type,
            )
            return
        agent_id, err = self._validate_launcher_agent(raw_agent_id)
        if agent_id is None:
            self._send_text_to(
                f"⛔ /to 已拒绝：{err}",
                chat_id=target_chat_id,
                chat_type=target_type,
            )
            return
        if agent_id == "codex" and not msg.message_id:
            self._send_text_to("⚠️ 缺少飞书消息 ID，无法提交 Codex 任务。",
                               chat_id=target_chat_id, chat_type=target_type)
            return
        project = self._resolve_quick_workspace(agent_id)
        if project is None or project.workspace_path is None:
            self._send_text_to(
                f"⚠️ 未找到 Agent {agent_id} 可用的本地工作区，请先确认 workspace_roots "
                "目录存在，或使用 /task 选择工作区后下发。",
                chat_id=target_chat_id,
                chat_type=target_type,
            )
            return
        mode = self._config.default_mode
        if mode not in _ALLOWED_MODES:
            mode = "default"
        ok, err_or_task_id, _ = self._dispatch_task(
            project=project,
            conversation_id=None,
            conversation_title="⚡ /to 快捷任务",
            prompt=instruction,
            mode=mode,
            operator_id=(msg.operator_id or "unknown").strip(),
            source_card_message_id=None,
            inline_replace_card=False,
            agent_id=agent_id,
            target_chat_id=target_chat_id,
            target_chat_type=target_type,
            client_request_id=_codex_callback_key("to", msg.message_id) if agent_id == "codex" else None,
        )
        if not ok:
            self._send_text_to(
                f"⚠️ /to 启动失败：{err_or_task_id}",
                chat_id=target_chat_id,
                chat_type=target_type,
            )

    def handle_launcher_action(self, cb: LauncherActionCallback) -> CardActionAck:
        """处理启动器级联下拉、新建工作区表单、提交任务与中止按钮回调。"""
        allowed, reason = self._is_authorized_operator(cb.operator_id)
        if not allowed:
            return CardActionAck(toast_type="error", toast_content=reason[:80])

        action = cb.action
        msg_id = (cb.open_message_id or "").strip()
        session: CardSessionRecord | None = (
            self._storage.get_card_session(msg_id) if msg_id else None
        )
        panel_id = cb.panel_id or (session.task_id if session and session.task_id else f"pnl_{uuid.uuid4().hex[:8]}")
        operator_id = (cb.operator_id or (session.operator_id if session else "") or "human_mobile").strip()

        if action == "cancel_task":
            return self._handle_cancel_task(
                cb.task_id or (session.task_id if session else ""),
                operator_id=operator_id,
                codex=bool(session and session.harness == "codex"),
            )

        if session and session.harness == "codex" and session.card_kind in {"task_running", "task_result"}:
            return CardActionAck(toast_type="info", toast_content=f"任务已提交 {session.task_id}")

        if action == "open_new_workspace":
            new_ws_card = build_new_workspace_card_json(
                panel_id=panel_id,
                base_dir_display=self._display_base_dir(),
            )
            if msg_id:
                self._storage.upsert_card_session(
                    {
                        "message_id": msg_id,
                        "card_kind": "new_workspace_panel",
                        "project_id": session.project_id if session else None,
                        "project_name": session.project_name if session else None,
                        "workspace_path": session.workspace_path if session else None,
                        "conversation_id": session.conversation_id if session else "__NEW__",
                        "conversation_title": session.conversation_title if session else "✨ 开启新对话",
                        "mode": session.mode if session else self._config.default_mode,
                        "task_id": panel_id,
                        "operator_id": operator_id,
                        "agent_id": (
                            session.agent_id
                            if session and session.agent_id
                            else (
                                self._default_launcher_agent_id()
                                if self._multi_agent_enabled()
                                else None
                            )
                        ),
                    }
                )
            return CardActionAck(
                toast_type="info",
                toast_content="请填写新工作区名称",
                refreshed_raw_card=new_ws_card,
            )

        if action in {
            "select_project",
            "select_conversation",
            "select_mode",
            "select_agent",
            "refresh_panel",
            "back_to_launcher",
        }:
            cur_pid = session.project_id if session else None
            cur_cid = (session.conversation_id or "__NEW__") if session else "__NEW__"
            cur_mode = (session.mode or self._config.default_mode) if session else self._config.default_mode
            cur_agent = (
                session.agent_id
                if session and session.agent_id
                else (
                    self._default_launcher_agent_id()
                    if self._multi_agent_enabled()
                    else None
                )
            )

            if action == "select_project":
                picked = (cb.selected_option or cb.form_value.get("project_select") or "").strip()
                if picked and picked != "__EMPTY__":
                    if (cur_agent == "codex" or picked.startswith(_CODEX_WORKSPACE_PREFIX)) and (
                        self._resolve_launcher_project(cur_agent, picked) is None
                    ):
                        return CardActionAck(
                            toast_type="error", toast_content="工作区与当前执行 Agent 不匹配，请刷新面板"
                        )
                    cur_pid = picked
                    cur_cid = "__NEW__"
                toast_msg = "已切换工作区并刷新对话列表"
            elif action == "select_conversation":
                picked = (cb.selected_option or cb.form_value.get("conversation_select") or "").strip()
                if picked:
                    cur_cid = picked
                toast_msg = "已切换目标对话"
            elif action == "select_mode":
                picked = (cb.selected_option or cb.form_value.get("mode_select") or "").strip()
                if picked in _ALLOWED_MODES:
                    cur_mode = picked
                toast_msg = f"已切换模式：{cur_mode}"
            elif action == "select_agent":
                picked_raw = (
                    cb.selected_option or cb.form_value.get("agent_select") or ""
                ).strip()
                picked_agent = self._normalize_launcher_agent_id(picked_raw)
                if picked_agent is None:
                    return CardActionAck(
                        toast_type="error", toast_content="未找到该执行 Agent"
                    )
                if picked_agent != cur_agent:
                    previous = self._resolve_launcher_project(
                        cur_agent,
                        cur_pid or "",
                        fallback_path=session.workspace_path if session else None,
                    )
                    # 切换执行 Agent 时尽量保持同一目录，并重置对话选择
                    cur_cid = "__NEW__"
                    matched = self._workspace_for_agent_path(
                        picked_agent,
                        previous.workspace_path if previous is not None else None,
                    )
                    if matched is not None:
                        cur_pid = matched.project_id
                    elif "codex" in (cur_agent, picked_agent):
                        cur_pid = None
                cur_agent = picked_agent
                toast_msg = f"已切换执行 Agent：{cur_agent}"
            elif action == "refresh_panel":
                toast_msg = "已刷新工作区与对话列表"
            else:
                toast_msg = "已返回任务启动器"

            card_dict, selected_proj, conversations = self._build_launcher_card_for_state(
                panel_id=panel_id,
                selected_project_id=cur_pid,
                selected_conversation_id=cur_cid,
                selected_mode=cur_mode,
                selected_agent_id=cur_agent,
            )
            conv_title = "✨ 开启新对话"
            if cur_cid != "__NEW__":
                for c in conversations:
                    if c.conversation_id == cur_cid:
                        conv_title = c.title
                        break
                else:
                    cur_cid = "__NEW__"

            if msg_id:
                self._storage.upsert_card_session(
                    {
                        "message_id": msg_id,
                        "card_kind": "launcher_panel",
                        "project_id": selected_proj.project_id if selected_proj else None,
                        "project_name": selected_proj.name if selected_proj else None,
                        "workspace_path": (
                            str(selected_proj.workspace_path)
                            if selected_proj and selected_proj.workspace_path
                            else None
                        ),
                        "conversation_id": cur_cid,
                        "conversation_title": conv_title,
                        "mode": cur_mode,
                        "task_id": panel_id,
                        "operator_id": operator_id,
                        "agent_id": cur_agent,
                    }
                )
            return CardActionAck(
                toast_type="success",
                toast_content=toast_msg,
                refreshed_raw_card=card_dict,
            )

        if action == "create_workspace":
            ws_name = str(cb.form_value.get("workspace_name") or "").strip()
            init_prompt = str(cb.form_value.get("initial_prompt") or "").strip()
            mode = session.mode if session else self._config.default_mode
            selected_agent = (
                session.agent_id
                if session and session.agent_id
                else (
                    self._default_launcher_agent_id()
                    if self._multi_agent_enabled()
                    else None
                )
            )
            if selected_agent == "codex":
                try:
                    created_proj = route_proj = self._create_codex_workspace(ws_name)
                except (AgentPolicyError, OSError, ValueError) as exc:
                    return CardActionAck(toast_type="error", toast_content=str(exc)[:100])
            else:
                try:
                    created_proj = self._registry.create_workspace(ws_name)
                except ValueError as exc:
                    return CardActionAck(toast_type="error", toast_content=str(exc)[:100])
                route_proj = self._route_workspace(selected_agent, created_proj)
            if not init_prompt:
                card_dict, _, _ = self._build_launcher_card_for_state(
                    panel_id=panel_id,
                    selected_project_id=route_proj.project_id,
                    selected_conversation_id="__NEW__",
                    selected_mode=mode,
                    selected_agent_id=selected_agent,
                )
                if msg_id:
                    self._storage.upsert_card_session(
                        {
                            "message_id": msg_id,
                            "card_kind": "launcher_panel",
                            "project_id": route_proj.project_id,
                            "project_name": route_proj.name,
                            "workspace_path": str(route_proj.workspace_path or ""),
                            "conversation_id": "__NEW__",
                            "conversation_title": "✨ 开启新对话",
                            "mode": mode,
                            "task_id": panel_id,
                            "operator_id": operator_id,
                            "agent_id": selected_agent,
                        }
                    )
                return CardActionAck(
                    toast_type="success",
                    toast_content=f"已创建工作区：{created_proj.name}",
                    refreshed_raw_card=card_dict,
                )

            ok, err_or_task_id, running_card = self._dispatch_task(
                project=route_proj,
                conversation_id=None,
                conversation_title="✨ 开启新对话",
                prompt=init_prompt,
                mode=mode,
                operator_id=operator_id,
                source_card_message_id=msg_id or None,
                inline_replace_card=bool(msg_id),
                agent_id=selected_agent,
                client_request_id=_codex_callback_key("panel", msg_id or panel_id) if selected_agent == "codex" else None,
            )
            if not ok:
                return CardActionAck(toast_type="error", toast_content=err_or_task_id[:100])
            return CardActionAck(
                toast_type="success",
                toast_content=f"已创建工作区并启动任务：{created_proj.name}",
                refreshed_raw_card=running_card,
            )

        if action == "submit_task":
            prompt = str(cb.form_value.get("prompt") or "").strip()
            if not prompt:
                return CardActionAck(toast_type="error", toast_content="请输入任务指令")

            selected_agent: str | None = None
            if self._multi_agent_enabled():
                raw_agent = (
                    cb.form_value.get("agent_select")
                    or (session.agent_id if session else None)
                    or self._default_launcher_agent_id()
                )
                selected_agent, agent_err = self._validate_launcher_agent(raw_agent)
                if selected_agent is None:
                    return CardActionAck(
                        toast_type="error", toast_content=(agent_err or "请选择执行 Agent")[:100]
                    )
                saved_agent = self._normalize_launcher_agent_id(session.agent_id) if session else None
                if saved_agent and saved_agent != selected_agent and "codex" in (saved_agent, selected_agent):
                    return CardActionAck(
                        toast_type="error", toast_content="执行 Agent 已切换，请按当前卡片重新提交"
                    )

            cur_pid = (
                cb.form_value.get("project_select")
                or (session.project_id if session else None)
                or ""
            )
            if selected_agent != "codex" and str(cur_pid).startswith(_CODEX_WORKSPACE_PREFIX):
                return CardActionAck(
                    toast_type="error", toast_content="请选择当前执行 Agent 的工作区后重新提交"
                )
            proj = self._resolve_launcher_project(
                selected_agent,
                str(cur_pid),
                fallback_path=(
                    session.workspace_path
                    if session and (selected_agent != "codex" or cur_pid == session.project_id)
                    else None
                ),
            )
            if proj is None or proj.workspace_path is None:
                return CardActionAck(
                    toast_type="error",
                    toast_content="未找到有效工作区，请先新建或刷新工作区",
                )

            raw_conv = (
                cb.form_value.get("conversation_select")
                or (session.conversation_id if session else "__NEW__")
                or "__NEW__"
            )
            conv_id = None if str(raw_conv).strip() in {"", "__NEW__"} else str(raw_conv).strip()
            # DSH 等非 Antigravity 路由的卡片不提供历史对话级联，始终开启新对话
            if selected_agent and not self._is_antigravity_route(selected_agent):
                conv_id = None
            conv_title = (
                session.conversation_title
                if session and session.conversation_id == conv_id and session.conversation_title
                else (f"对话 {conv_id[:8]}" if conv_id else "✨ 开启新对话")
            )
            raw_mode = (
                cb.form_value.get("mode_select")
                or (session.mode if session else self._config.default_mode)
                or self._config.default_mode
            )
            mode = str(raw_mode).strip()
            if mode not in _ALLOWED_MODES:
                mode = self._config.default_mode

            ok, err_or_task_id, running_card = self._dispatch_task(
                project=proj,
                conversation_id=conv_id,
                conversation_title=conv_title,
                prompt=prompt,
                mode=mode,
                operator_id=operator_id,
                source_card_message_id=msg_id or None,
                inline_replace_card=bool(msg_id),
                agent_id=selected_agent,
                client_request_id=_codex_callback_key("panel", msg_id or panel_id) if selected_agent == "codex" else None,
            )
            if not ok:
                return CardActionAck(toast_type="error", toast_content=err_or_task_id[:100])
            return CardActionAck(
                toast_type="success",
                toast_content=f"已启动远程任务 {err_or_task_id}",
                refreshed_raw_card=running_card,
            )

        return CardActionAck(toast_type="error", toast_content=f"未知操作: {action}")

    def _codex_reply_thread(self, session: CardSessionRecord, operator_id: str) -> str | None:
        """核实结果卡的操作者和原生线程，桌面卡查终态事件，任务总线卡查投递记录。"""
        thread_id = session.conversation_id
        registry = self._agent_registry()
        if (session.card_kind != "task_result" or not thread_id or not session.task_id
                or session.operator_id != operator_id or not session.workspace_path
                or registry is None or not self._multi_agent_enabled()):
            return None
        try:
            agent = registry.require_codex_launch()
            workspace = registry.validate_workspace(agent, session.workspace_path)
            if Path(workspace) != Path(session.workspace_path) or str(uuid.UUID(thread_id)) != thread_id:
                return None
        except (AgentPolicyError, OSError, ValueError):
            return None
        if not session.task_id.startswith("evt_codex_turn_"):
            delivery = self._storage.get_codex_delivery(session.task_id)
            return thread_id if delivery and delivery.thread_id == thread_id else None

        event = self._storage.get_event(session.task_id)
        if (not event or event.source != "codex_hook" or event.session_id != thread_id
                or event.event_type not in {"task_completed", "task_failed", "task_cancelled"}
                or event.metadata.get("allowed_roots") != [session.workspace_path]
                or self._storage.codex_result_owner(thread_id, registry.allowed_operator_ids) != operator_id):
            return None
        try:
            expected_id = turn_event_id(thread_id, event.metadata.get("codex_turn_id"))
        except (TypeError, ValueError, AttributeError):
            return None
        return thread_id if expected_id == event.event_id else None

    def handle_reply_text(
        self,
        parent_message_id: str,
        reply_text: str,
        operator_id: str | None = None,
        *,
        reply_message_id: str | None = None,
    ) -> bool:
        """处理回复启动器卡片或历史任务结果卡片的文本，实现任意时长续聊。"""
        session = self._storage.get_card_session(parent_message_id)
        if session is None:
            return False

        prompt = (reply_text or "").strip()
        if not prompt:
            return True

        allowed, reason = self._is_authorized_operator(operator_id)
        channel = self._channel_getter()
        if not allowed:
            if channel is not None and channel.is_connected:
                try:
                    channel.send_text_message(f"⛔ 拒绝执行：{reason}")
                except Exception:
                    pass
            return True

        if not self._within_remote_root(session.workspace_path):
            self._send_best_effort_text("拒绝续聊：工作区不在已授权的远程项目根目录内。")
            return True

        if session.harness == "codex":
            thread_id = self._codex_reply_thread(session, (operator_id or "").strip())
            if not thread_id:
                self._send_best_effort_text("⚠️ 无法核对该卡片的 Codex 原对话或续聊权限，未提交任务。")
                return True
            if not reply_message_id or not reply_message_id.strip():
                self._send_best_effort_text("⚠️ 缺少回复消息 ID，请重新发送一条消息。")
                return True
            workspace = Path(session.workspace_path or "")
            project = WorkspaceProject(
                project_id=session.project_id or "codex", name=workspace.name,
                workspace_path=workspace, folder_uri=None, source_file=workspace,
            )
            ok, result, _ = self._dispatch_task(
                project=project, conversation_id=thread_id, conversation_title="Codex 续聊",
                prompt=prompt, mode="default", operator_id=(operator_id or "").strip(),
                source_card_message_id=parent_message_id, inline_replace_card=False, agent_id="codex",
                client_request_id=_codex_callback_key("reply", reply_message_id),
            )
            if not ok:
                self._send_best_effort_text(f"⚠️ 无法提交 Codex 续聊：{result}")
            return True

        if session.harness == "dsh":
            self._handle_dsh_card_reply(
                session=session,
                parent_message_id=parent_message_id,
                prompt=prompt,
                operator_id=(operator_id or session.operator_id).strip(),
            )
            return True
        if session.harness == "agent_delegation":
            self._handle_agent_card_reply(
                session=session,
                parent_message_id=parent_message_id,
                prompt=prompt,
                operator_id=(operator_id or session.operator_id).strip(),
            )
            return True

        proj = self._resolve_launcher_project(
            self._legacy_antigravity_agent_id(session),
            session.project_id or "",
            fallback_path=session.workspace_path,
        )
        if proj is None or proj.workspace_path is None:
            if channel is not None and channel.is_connected:
                try:
                    channel.send_text_message("⚠️ 找不到该卡片关联的本地工作区目录，请发送 /task 重新选择。")
                except Exception:
                    pass
            return True

        if session.card_kind == "launcher_panel":
            conv_id = (
                None
                if not session.conversation_id or session.conversation_id == "__NEW__"
                else session.conversation_id
            )
            conv_title = session.conversation_title or (
                f"对话 {conv_id[:8]}" if conv_id else "✨ 开启新对话"
            )
        elif session.card_kind == "task_result":
            conv_id = session.conversation_id if session.conversation_id else None
            conv_title = (
                f"续聊 {conv_id[:8]}" if conv_id else "✨ 开启新对话"
            )
        else:
            if channel is not None and channel.is_connected:
                try:
                    channel.send_text_message("⏳ 当前卡片对应任务尚未结束，请等待完成卡片或发送 /task 新建。")
                except Exception:
                    pass
            return True

        ok, err_or_task_id, _ = self._dispatch_task(
            project=proj,
            conversation_id=conv_id,
            conversation_title=conv_title,
            prompt=prompt,
            mode=session.mode if session.mode in _ALLOWED_MODES else self._config.default_mode,
            operator_id=(operator_id or session.operator_id).strip(),
            source_card_message_id=parent_message_id,
            inline_replace_card=False,
            agent_id=self._legacy_antigravity_agent_id(session),
        )
        if not ok and channel is not None and channel.is_connected:
            try:
                channel.send_text_message(f"⚠️ 无法启动任务：{err_or_task_id}")
            except Exception:
                pass
        return True

    def _send_best_effort_text(self, text: str) -> None:
        """在交互通道在线时尽力发送提示文本，发送失败不影响主流程。"""
        channel = self._channel_getter()
        if channel is None or not channel.is_connected:
            return
        try:
            channel.send_text_message(text)
        except Exception:
            pass

    def _resolve_dsh_target_agent(self, session: CardSessionRecord) -> str | None:
        """解析 DSH 续聊应投递到的任务总线 Agent id。"""
        manager = self._agent_task_manager
        if manager is None:
            return None
        registry = getattr(manager, "registry", None)
        if registry is None:
            return None
        candidates: list[str] = []
        if session.agent_id and session.agent_id != "dsh":
            candidates.append(session.agent_id)
        candidates.append("dsh")
        try:
            default_agent = registry.delegation.default_agent
        except Exception:
            default_agent = ""
        if isinstance(default_agent, str) and default_agent.strip():
            candidates.append(default_agent.strip())
        for candidate in candidates:
            try:
                agent_cfg = registry.get(candidate)
            except Exception:
                agent_cfg = None
            if agent_cfg is not None and getattr(agent_cfg, "enabled", False):
                return agent_cfg.agent_id
        # 单 Agent 典型部署兜底：配置中仅声明一个启用的 Agent 时用于 DSH 续聊。
        try:
            descriptors = registry.list_descriptors()
        except Exception:
            descriptors = []
        enabled_ids = [
            str(item.get("agent_id"))
            for item in descriptors
            if isinstance(item, dict) and item.get("enabled") and item.get("agent_id")
        ]
        if len(enabled_ids) == 1:
            try:
                agent_cfg = registry.get(enabled_ids[0])
            except Exception:
                agent_cfg = None
            return agent_cfg.agent_id if agent_cfg is not None else enabled_ids[0]
        return None

    def _legacy_antigravity_agent_id(
        self, session: CardSessionRecord
    ) -> str | None:
        """解析既有 Antigravity 卡片回复应归属的 Agent id（多 Agent 模式下做跟踪）。"""
        normalized = self._normalize_launcher_agent_id(session.agent_id)
        if normalized:
            return normalized
        if not self._multi_agent_enabled():
            return None
        registry = self._agent_registry()
        if registry is not None:
            try:
                agent = registry.get("antigravity")
            except Exception:
                agent = None
            if agent is not None and getattr(agent, "enabled", False):
                return agent.agent_id
        return None

    def _handle_agent_card_reply(
        self,
        *,
        session: CardSessionRecord,
        parent_message_id: str,
        prompt: str,
        operator_id: str,
    ) -> None:
        """处理任务总线 /agent_delegation 完成卡片的回复：续投给同一目标 Agent。"""
        manager = self._agent_task_manager
        if manager is None:
            self._send_best_effort_text("⚠️ 网关未启用多 Agent 任务总线，无法续聊该卡片。")
            return
        workspace = (session.workspace_path or "").strip()
        if not workspace:
            self._send_best_effort_text("⚠️ 该任务卡片缺少工作区路径，无法继续下发任务。")
            return
        registry = manager.registry
        raw_agent = (session.agent_id or "").strip()
        if not raw_agent:
            self._send_best_effort_text("⚠️ 该任务卡片缺少执行 Agent 标识，无法续聊。")
            return
        try:
            agent = registry.require_agent(raw_agent)
        except Exception as exc:
            self._send_best_effort_text(f"⚠️ 执行 Agent 不可用：{exc}")
            return
        if self._is_antigravity_route(agent.agent_id):
            project = self._resolve_project(
                session.project_id or "", fallback_path=workspace
            )
            if project is None or project.workspace_path is None:
                self._send_best_effort_text("⚠️ 找不到该卡片关联的本地工作区目录，请发送 /task 重新选择。")
                return
            conv_id = (
                None
                if not session.conversation_id or session.conversation_id == "__NEW__"
                else session.conversation_id
            )
            ok, err_or_task_id, _ = self._dispatch_task(
                project=project,
                conversation_id=conv_id,
                conversation_title="续聊任务",
                prompt=prompt,
                mode=session.mode if session.mode in _ALLOWED_MODES else self._config.default_mode,
                operator_id=operator_id,
                source_card_message_id=parent_message_id,
                inline_replace_card=False,
                agent_id=agent.agent_id,
            )
            if not ok:
                self._send_best_effort_text(f"⚠️ 无法启动任务：{err_or_task_id}")
            return
        metadata: dict[str, Any] = {
            "source": "feishu_card_reply",
            "card_message_id": parent_message_id,
        }
        conv_id = (session.conversation_id or "").strip()
        # DSH 类 Agent 的完成卡片会话携带其原生 session，回复时继续同一会话
        if conv_id and agent.agent_id in {"dsh", "deepseek-harness"}:
            metadata["dsh"] = {"session_id": conv_id}
            metadata["dsh_session_id"] = conv_id
        channel_account = (session.channel_account or "").strip()
        if channel_account:
            metadata["channel_account"] = channel_account
        payload: dict[str, Any] = {
            "instruction": prompt,
            "to_agent": agent.agent_id,
            "operator_id": operator_id,
            "workspace_path": workspace,
            "metadata": metadata,
        }
        if conv_id and agent.agent_id in {"dsh", "deepseek-harness"}:
            payload["session_id"] = conv_id
        try:
            created = manager.delegate_task(payload)
        except Exception as exc:
            self._send_best_effort_text(f"⚠️ 无法提交续聊任务：{exc}")
            return
        task = created.get("task") if isinstance(created, dict) else None
        task_id = task.get("task_id") if isinstance(task, dict) else ""
        self._send_best_effort_text(
            f"✅ 已提交给 Agent {agent.agent_id} 的续聊任务（task={task_id or 'unknown'}），"
            "完成后将推送新的完成卡片。"
        )

    def _handle_dsh_card_reply(
        self,
        *,
        session: CardSessionRecord,
        parent_message_id: str,
        prompt: str,
        operator_id: str,
    ) -> None:
        """把飞书对 DSH 完成卡片的回复作为根任务投递到任务总线并续跑同一 DSH 会话。"""
        conv_id = (session.conversation_id or "").strip()
        if not conv_id:
            self._send_best_effort_text("⚠️ 该 DSH 卡片缺少会话 ID，无法续聊，请发送 /task 重新发起。")
            return
        workspace = (session.workspace_path or "").strip()
        if not workspace:
            self._send_best_effort_text("⚠️ 该 DSH 卡片缺少工作区路径，无法续聊。")
            return
        manager = self._agent_task_manager
        if manager is None:
            self._send_best_effort_text("⚠️ 网关未启用多 Agent 任务总线，无法续聊 DSH 会话。")
            return
        target_agent = self._resolve_dsh_target_agent(session)
        if not target_agent:
            self._send_best_effort_text(
                "⚠️ 未找到可用的 DSH Agent 声明：请在 config.toml 的 [[agents]] 中声明 DSH Agent "
                "并开启 [delegation].enabled 后重试。"
            )
            return
        metadata: dict[str, Any] = {
            "dsh": {"session_id": conv_id},
            "dsh_session_id": conv_id,
            "source": "feishu_card_reply",
            "card_message_id": parent_message_id,
        }
        channel_account = (session.channel_account or "").strip()
        if channel_account:
            metadata["channel_account"] = channel_account
        try:
            created = manager.delegate_task(
                {
                    "instruction": prompt,
                    "to_agent": target_agent,
                    "operator_id": operator_id,
                    "workspace_path": workspace,
                    "session_id": conv_id,
                    "metadata": metadata,
                }
            )
        except Exception as exc:
            self._send_best_effort_text(f"⚠️ 无法提交 DeepSeek Harness 续聊任务：{exc}")
            return
        task = created.get("task") if isinstance(created, dict) else None
        task_id = task.get("task_id") if isinstance(task, dict) else ""
        self._send_best_effort_text(
            f"✅ 已提交 DeepSeek Harness 续聊任务（task={task_id or 'unknown'}），"
            "完成后将推送新的完成卡片。"
        )

    def _resolve_project(
        self,
        project_id: str,
        *,
        fallback_path: str | None = None,
    ) -> WorkspaceProject | None:
        if project_id and project_id != "__EMPTY__":
            found = self._registry.get_project(project_id)
            if found is not None:
                return found
        if fallback_path:
            p = Path(fallback_path)
            if p.is_dir():
                return WorkspaceProject(
                    project_id=project_id or "custom",
                    name=p.name,
                    workspace_path=p,
                    folder_uri=None,
                    source_file=p,
                )
        return None

    def _handle_cancel_task(
        self, task_id: str | None, *, operator_id: str | None = None, codex: bool = False
    ) -> CardActionAck:
        tid = (task_id or "").strip()
        if not tid:
            return CardActionAck(toast_type="error", toast_content="缺少 task_id")
        with self._lock:
            ctx = self._running.get(tid)
        if ctx is not None:
            ctx.handle.cancel()
            return CardActionAck(toast_type="info", toast_content="正在中止任务...")
        # 多 Agent 路由卡片：交由任务总线按操作者白名单取消
        manager = self._agent_task_manager
        if manager is not None and operator_id:
            try:
                result = manager.cancel_task(tid, operator_id=operator_id, reason="飞书卡片中止")
            except Exception as exc:
                return CardActionAck(
                    toast_type="warning", toast_content=f"无法中止任务：{exc}"[:100]
                )
            if codex and result.get("already_terminal"):
                return CardActionAck(toast_type="info", toast_content="任务已中止")
            return CardActionAck(toast_type="info", toast_content="正在中止 Agent 任务...")
        return CardActionAck(toast_type="warning", toast_content="任务已结束或不存在")

    def _dispatch_task(
        self,
        *,
        project: WorkspaceProject,
        conversation_id: str | None,
        conversation_title: str,
        prompt: str,
        mode: str,
        operator_id: str,
        source_card_message_id: str | None,
        inline_replace_card: bool,
        agent_id: str | None = None,
        target_chat_id: str | None = None,
        target_chat_type: str | None = None,
        client_request_id: str | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        if not self._within_remote_root(project.workspace_path):
            return False, "工作区不在已授权的远程项目根目录内。", None
        assert project.workspace_path is not None
        if not project.workspace_path.is_dir():
            return False, f"工作区目录不存在：{project.name}", None

        effective_agent: str | None = None
        if agent_id is not None:
            if self._multi_agent_enabled():
                effective_agent, agent_err = self._validate_launcher_agent(agent_id)
                if effective_agent is None:
                    return False, agent_err or "执行 Agent 不可用", None
            else:
                effective_agent = self._normalize_launcher_agent_id(agent_id)

        # 路由到任务总线 Agent adapter（如 DSH 原生 adapter / Mock Worker）
        if effective_agent and not self._is_antigravity_route(effective_agent):
            return self._dispatch_agent_task(
                project=project,
                conversation_id=conversation_id,
                conversation_title=conversation_title,
                prompt=prompt,
                mode=mode,
                operator_id=operator_id,
                source_card_message_id=source_card_message_id,
                inline_replace_card=inline_replace_card,
                agent_id=effective_agent,
                target_chat_id=target_chat_id,
                target_chat_type=target_chat_type,
                client_request_id=client_request_id,
            )

        with self._lock:
            if len(self._running) >= self._config.max_concurrent_tasks:
                return (
                    False,
                    f"已达最大并发任务上限（{self._config.max_concurrent_tasks}），请稍后再试",
                    None,
                )
            if conversation_id and conversation_id in self._running_conversations:
                return False, "该对话正在执行其他任务，请等待完成后再继续", None

        # 多 Agent 模式下为 Antigravity 根任务建立任务总线记录，
        # 并用任务上下文让 Antigravity 在 delegate_task 时携带 parent_task_id。
        agent_task_id: str | None = None
        agent_context_prompt = prompt
        if effective_agent and self._multi_agent_enabled():
            manager = self._agent_task_manager
            if manager is None:
                return False, "网关未启用多 Agent 任务总线", None
            metadata: dict[str, Any] = {
                "source": "remote_launcher",
                "project_id": project.project_id,
                "project_name": project.name,
                "conversation_id": conversation_id,
                "card_message_id": source_card_message_id,
                "suppress_created_card": True,
                "suppress_card_projection": True,
                # 由既有 Antigravity 推送桥执行，不占用任务总线轮询 Worker 并发名额
                "execution_mode": "push",
            }
            channel_account = (self._mobile_config.feishu_receive_id or "").strip()
            if channel_account:
                metadata["channel_account"] = channel_account
            try:
                created = manager.delegate_task(
                    {
                        "instruction": prompt,
                        "to_agent": effective_agent,
                        "operator_id": operator_id,
                        "workspace_path": str(project.workspace_path),
                        "conversation_id": conversation_id,
                        "session_id": conversation_id,
                        "metadata": metadata,
                    }
                )
                created_task = (
                    created.get("task") if isinstance(created, dict) else None
                )
                if not isinstance(created_task, dict) or not created_task.get("task_id"):
                    raise RuntimeError("任务总线未返回有效 task_id")
                agent_task_id = str(created_task["task_id"])
                context_block = build_task_context_block(
                    task_id=agent_task_id,
                    agent_id=effective_agent,
                    depth=int(created_task.get("depth") or 0),
                    parent_task_id=created_task.get("parent_task_id"),
                    root_task_id=created_task.get("root_task_id"),
                )
                agent_context_prompt = prepend_task_context(prompt, context_block)
            except Exception as exc:
                return False, f"多 Agent 根任务创建失败：{exc}", None

        task_id = f"rt_{uuid.uuid4().hex[:12]}"
        req = LaunchRequest(
            task_id=task_id,
            project_id=project.project_id,
            project_name=project.name,
            workspace_path=project.workspace_path,
            prompt=agent_context_prompt,
            conversation_id=conversation_id,
            mode=mode,
            timeout_seconds=self._config.task_timeout_seconds,
            agent_id=effective_agent,
            agent_task_id=agent_task_id,
            operator_id=operator_id,
            display_prompt=prompt,
        )

        started_monotonic = time.monotonic()
        with self._lock:
            try:
                handle = self._launcher.start(req)
            except Exception as exc:
                self._record_antigravity_root_failure(
                    agent_task_id, effective_agent, f"启动任务进程失败：{exc}"
                )
                return False, f"启动任务进程失败：{exc}", None

            eff_conv_id = conversation_id or handle.initial_conversation_id
            ctx = _RunningTaskCtx(
                task_id=task_id,
                conversation_id=eff_conv_id,
                handle=handle,
            )
            self._running[task_id] = ctx
            if eff_conv_id:
                self._running_conversations.add(eff_conv_id)

        if agent_task_id and effective_agent and self._agent_task_manager is not None:
            try:
                self._agent_task_manager.record_event(
                    agent_task_id,
                    {
                        "event_id": f"evt_ag_start_{task_id}",
                        "event_type": "task_started",
                        "agent_id": effective_agent,
                        "severity": "info",
                        "voice_brief": "远程任务开始执行。",
                        "summary": f"Agent {effective_agent} 开始执行远程任务 {task_id}",
                    },
                    agent_id=effective_agent,
                )
            except Exception as exc:
                self._log_stderr(
                    f"[RemoteTaskManager] 记录多 Agent 根任务开始事件失败: {exc}"
                )

        is_desktop_native = bool(handle.initial_conversation_id)
        running_note = (
            f"已在 Antigravity 桌面端开启原生对话（{(eff_conv_id or '')[:8]}），正在执行中..."
            if is_desktop_native
            else (
                f"已路由到 Agent {effective_agent}，任务正在本地后台执行中，完成后将自动推送任务摘要卡片..."
                if effective_agent
                else "任务正在本地后台执行中，完成后将自动推送任务摘要卡片..."
            )
        )
        running_card = build_remote_task_running_card_json(
            task_id=task_id,
            project_name=project.name,
            conversation_label=conversation_title,
            mode=mode,
            prompt_preview=self._sanitize_prompt_preview(prompt),
            status_note=running_note,
            interactive=True,
        )

        running_msg_id: str | None = None
        resolved_target_chat = target_chat_id or self._get_card_chat(source_card_message_id)
        target_type = target_chat_type or ("chat_id" if resolved_target_chat else None)
        if inline_replace_card and source_card_message_id:
            running_msg_id = source_card_message_id
        else:
            channel = self._channel_getter()
            if channel is not None and channel.is_connected:
                delivery = channel.send_raw_card(
                    running_card,
                    receive_id=resolved_target_chat,
                    receive_id_type=target_type,
                )
                if delivery.ok and delivery.message_id:
                    running_msg_id = delivery.message_id
                    self._remember_card_chat(running_msg_id, resolved_target_chat)
                elif not delivery.ok:
                    self._log_stderr(
                        f"[RemoteTaskManager] 发送远程任务运行中卡片失败 (task={task_id}): {delivery.error}"
                    )

        self._storage.create_remote_task(
            {
                "task_id": task_id,
                "project_id": project.project_id,
                "project_name": project.name,
                "workspace_path": str(project.workspace_path),
                "conversation_id": eff_conv_id,
                "prompt": prompt,
                "mode": mode,
                "status": "running",
                "operator_id": operator_id,
                "launcher_card_message_id": source_card_message_id,
                "running_card_message_id": running_msg_id,
            }
        )
        if running_msg_id:
            self._storage.upsert_card_session(
                {
                    "message_id": running_msg_id,
                    "card_kind": "task_running",
                    "project_id": project.project_id,
                    "project_name": project.name,
                    "workspace_path": str(project.workspace_path),
                    "conversation_id": eff_conv_id,
                    "conversation_title": conversation_title,
                    "mode": mode,
                    "task_id": task_id,
                    "operator_id": operator_id,
                    "agent_id": effective_agent,
                }
            )

        worker = threading.Thread(
            target=self._run_task_worker,
            args=(
                req,
                ctx,
                conversation_title,
                operator_id,
                running_msg_id,
                started_monotonic,
            ),
            name=f"ai-conn-remote-{task_id}",
            daemon=True,
        )
        with self._lock:
            self._threads.add(worker)
        worker.start()

        return True, task_id, running_card

    def _record_antigravity_root_failure(
        self, agent_task_id: str | None, agent_id: str | None, message: str
    ) -> None:
        """Antigravity 根任务启动失败时把任务总线记录终结为 failed（Fail-Closed）。"""
        if not agent_task_id or not agent_id or self._agent_task_manager is None:
            return
        try:
            self._agent_task_manager.record_event(
                agent_task_id,
                {
                    "event_id": f"evt_ag_launch_fail_{agent_task_id}",
                    "event_type": "task_failed",
                    "agent_id": agent_id,
                    "severity": "error",
                    "voice_brief": "远程任务启动失败。",
                    "summary": message[:500],
                    "error": {
                        "code": "remote_task_launch_failed",
                        "message": message[:400],
                        "fail_closed": True,
                    },
                },
                agent_id=agent_id,
            )
        except Exception:
            pass

    def _dispatch_agent_task(
        self,
        *,
        project: WorkspaceProject,
        conversation_id: str | None,
        conversation_title: str,
        prompt: str,
        mode: str,
        operator_id: str,
        source_card_message_id: str | None,
        inline_replace_card: bool,
        agent_id: str,
        target_chat_id: str | None,
        target_chat_type: str | None,
        client_request_id: str | None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """把 /task 或 /to 选择的任务路由到任务总线上的目标 Agent adapter。"""
        manager = self._agent_task_manager
        if manager is None:
            return False, "网关未启用多 Agent 任务总线", None
        assert project.workspace_path is not None
        metadata: dict[str, Any] = {
            "source": "remote_launcher",
            "project_id": project.project_id,
            "project_name": project.name,
            # adapter 用该名称在目标 Agent 中创建/匹配原生工作区（与 Antigravity 项目同名）
            "workspace_name": project.name,
            "conversation_id": conversation_id,
            "card_message_id": source_card_message_id,
            # /task 已有运行中卡片，抑制 task_created 卡片避免重复推送
            "suppress_created_card": True,
        }
        # 选中已上报的原生工作区时携带其稳定 id，adapter 直接把会话挂到该工作区；
        # 仅选了 Antigravity 项目（ag: 前缀）时由 adapter 按路径创建同名工作区。
        if project.project_id.startswith(_AGENT_WORKSPACE_PREFIX):
            parts = project.project_id.split(":", 2)
            if len(parts) == 3 and parts[2]:
                metadata["workspace_id"] = parts[2]
                if parts[1] in _DSH_AGENT_IDS:
                    metadata["dsh_workspace_id"] = parts[2]
                    metadata["dsh"] = {
                        "workspace_id": parts[2],
                        "workspace_title": project.name,
                    }
        channel_account = (self._mobile_config.feishu_receive_id or "").strip()
        if channel_account:
            metadata["channel_account"] = channel_account
        payload = {
            "instruction": prompt,
            "to_agent": agent_id,
            "operator_id": operator_id,
            "workspace_path": str(project.workspace_path),
            "metadata": metadata,
        }
        is_codex = agent_id == "codex"
        try:
            if is_codex:
                payload["client_request_id"] = client_request_id
                created = manager.delegate_task(payload, codex_thread=conversation_id)
            else:
                created = manager.delegate_task(payload)
            created_task = created.get("task") if isinstance(created, dict) else None
            if not isinstance(created_task, dict) or not created_task.get("task_id"):
                raise RuntimeError("任务总线未返回有效 task_id")
            agent_task_id = str(created_task["task_id"])
            if is_codex and not created.get("created", True):
                return True, agent_task_id, None
        except Exception as exc:
            return False, f"提交 Agent 任务失败：{exc}", None

        running_card = build_remote_task_running_card_json(
            task_id=agent_task_id,
            project_name=project.name,
            conversation_label=conversation_title,
            mode=mode,
            prompt_preview=self._sanitize_prompt_preview(prompt),
            status_note=(
                f"已提交给执行 Agent {agent_id}，由任务总线排队/执行，完成后将推送完成卡片..."
            ),
            interactive=True,
        )
        # 提交表单时只通过回调响应原地换卡，避免主动更新与表单回执相互覆盖。
        running_msg_id = source_card_message_id if inline_replace_card else None
        if running_msg_id and is_codex:
            # 在登记会话前预留回调窗口，防止快速任务的终态先于运行卡到达。
            self._codex_card_retry_after[running_msg_id] = time.monotonic() + _CODEX_LAUNCH_ACK_WINDOW_SECONDS
        if running_msg_id is None:
            resolved_target_chat = target_chat_id or self._get_card_chat(source_card_message_id)
            target_type = target_chat_type or ("chat_id" if resolved_target_chat else None)
            channel = self._channel_getter()
            if channel is not None and channel.is_connected:
                delivery = channel.send_raw_card(
                    running_card,
                    receive_id=resolved_target_chat,
                    receive_id_type=target_type,
                )
                if delivery.ok and delivery.message_id:
                    running_msg_id = delivery.message_id
                    self._remember_card_chat(running_msg_id, resolved_target_chat)
                elif not delivery.ok:
                    self._log_stderr(
                        f"[RemoteTaskManager] 发送 Agent 任务运行中卡片失败 "
                        f"(task={agent_task_id}): {delivery.error}"
                    )
        if running_msg_id:
            self._storage.upsert_card_session(
                {
                    "message_id": running_msg_id,
                    "card_kind": "task_running",
                    "project_id": project.project_id,
                    "project_name": project.name,
                    "workspace_path": str(project.workspace_path),
                    "conversation_id": conversation_id,
                    "conversation_title": conversation_title,
                    "mode": mode,
                    "task_id": agent_task_id,
                    "operator_id": operator_id,
                    "harness": "codex" if is_codex else "agent_delegation",
                    "agent_id": agent_id,
                    "channel_account": channel_account or None,
                }
            )
        return True, agent_task_id, running_card if inline_replace_card else None

    def refresh_finished_codex_cards(self) -> None:
        """用 SQLite 中的终态关闭 Codex 运行卡，飞书恢复连接后可继续更新。"""
        channel = self._channel_getter()
        if channel is None or not channel.is_connected:
            return
        for session, status, prompt in self._storage.list_finished_codex_running_cards():
            if time.monotonic() < self._codex_card_retry_after.get(session.message_id, 0):
                continue
            label = _CODEX_FINISHED_LABELS[status]
            note = f"Codex 任务{label}。"
            try:
                bound = (bool(session.workspace_path and session.operator_id)
                         and str(uuid.UUID(session.conversation_id or "")) == session.conversation_id)
            except ValueError:
                bound = False
            if bound:
                note += "直接回复本卡片，可在原对话中继续。"
            card = build_remote_task_running_card_json(
                task_id=session.task_id,
                project_name=session.project_name,
                conversation_label=session.conversation_title or "Codex 对话",
                mode=session.mode,
                prompt_preview=self._sanitize_prompt_preview(prompt),
                status_note=note,
                interactive=False,
                header_template="green" if status == "completed" else "red",
                title=f"AI-connector · Codex 任务{label}",
            )
            try:
                delivery = channel.update_raw_card(session.message_id, card)
            except Exception:
                delivery = None
            if delivery and delivery.ok:
                self._storage.mark_codex_running_card_finished(session.message_id, session.task_id)
                self._codex_card_retry_after.pop(session.message_id, None)
            else:
                self._codex_card_retry_after[session.message_id] = time.monotonic() + 15

    def _format_result_for_privacy(
        self,
        *,
        project_name: str,
        result: LaunchResult,
    ) -> tuple[str, str, str | None]:
        """按 privacy_mode 脱敏输出短文本摘要、任务完成摘要及错误说明。"""
        privacy = self._mobile_config.privacy_mode
        if result.cancelled:
            status_label = "已中止"
        elif result.timed_out:
            status_label = "已超时"
        elif result.ok:
            status_label = "已完成"
        else:
            status_label = "执行失败"

        if privacy == PRIVACY_MODE_BLIND:
            brief = clamp_voice_brief(
                f"远程任务{status_label}：{project_name}"
            )
            detail = "[blind 模式已隐藏回复摘要，请在本机查看]"
            err_out = "[blind 模式已隐藏错误详情]" if result.error else None
            return brief, detail, err_out

        extracted = extract_task_summary(result.response_text)
        raw_summary = extracted or result.response_text.strip()
        if not raw_summary:
            raw_summary = result.error or f"远程任务{status_label}（无文本输出）。"

        if privacy == PRIVACY_MODE_STRICT:
            detail = sanitize_event_summary_strict(raw_summary)
            err_out = (
                sanitize_event_summary_strict(result.error) if result.error else None
            )
        else:
            detail = redact_secrets(raw_summary)[:1500]
            err_out = redact_secrets(result.error)[:500] if result.error else None

        if result.ok:
            safe_brief_src = redact_secrets(raw_summary)
            if safe_brief_src.startswith(("任务已完成", "已完成", "本轮已完成")):
                brief = clamp_voice_brief(safe_brief_src)
            else:
                brief = clamp_voice_brief(f"任务已完成：{safe_brief_src}")
        else:
            brief = clamp_voice_brief(
                f"远程任务{status_label}：{redact_secrets(result.error or project_name)}"
            )
        return brief, detail, err_out

    def _run_task_worker(
        self,
        request: LaunchRequest,
        ctx: _RunningTaskCtx,
        conversation_title: str,
        operator_id: str,
        running_msg_id: str | None,
        started_monotonic: float = 0.0,
    ) -> None:
        try:
            result = ctx.handle.wait()
        except Exception as exc:
            result = LaunchResult(
                ok=False,
                conversation_id=ctx.conversation_id or request.conversation_id,
                response_text="",
                error=f"执行器异常：{exc}",
            )
        finally:
            with self._lock:
                self._running.pop(request.task_id, None)
                if ctx.conversation_id:
                    self._running_conversations.discard(ctx.conversation_id)

        if result.cancelled:
            final_status = "cancelled"
            status_label = "已中止"
        elif result.timed_out:
            final_status = "timeout"
            status_label = "已超时"
        elif result.ok:
            final_status = "completed"
            status_label = "已完成"
        else:
            final_status = "failed"
            status_label = "执行失败"

        final_conv_id = result.conversation_id or ctx.conversation_id or request.conversation_id
        voice_brief, summary_text, err_out = self._format_result_for_privacy(
            project_name=request.project_name,
            result=result,
        )

        hook_notified, hook_card_id = self.get_hook_notified_card(
            final_conv_id, started_monotonic
        )
        skip_duplicate_result_card = bool(
            result.ok and (result.hook_already_notified or hook_notified)
        )

        channel = self._channel_getter()
        result_msg_id: str | None = hook_card_id if skip_duplicate_result_card else None
        target_chat_id = self._get_card_chat(running_msg_id)
        target_type = "chat_id" if target_chat_id else None

        if channel is not None and channel.is_connected:
            if running_msg_id:
                ended_note = (
                    "✅ 任务已在 Antigravity 桌面端完成，详情请查看下方完成情况卡片。"
                    if skip_duplicate_result_card
                    else f"任务{status_label}，请查看下方任务完成情况卡片。"
                )
                ended_running_card = build_remote_task_running_card_json(
                    task_id=request.task_id,
                    project_name=request.project_name,
                    conversation_label=conversation_title,
                    mode=request.mode,
                    prompt_preview=self._sanitize_prompt_preview(
                        request.display_prompt or request.prompt
                    ),
                    status_note=ended_note,
                    interactive=False,
                    header_template="green" if result.ok else "red",
                    title=f"AI-connector · 远程任务{status_label}",
                )
                try:
                    channel.update_raw_card(running_msg_id, ended_running_card)
                except Exception:
                    pass

            if not skip_duplicate_result_card:
                result_card = build_remote_task_result_card_json(
                    task_id=request.task_id,
                    project_name=request.project_name,
                    conversation_id=final_conv_id,
                    mode=request.mode,
                    voice_brief=voice_brief,
                    summary_text=summary_text,
                    success=result.ok,
                    privacy_mode=self._mobile_config.privacy_mode,
                    error_text=err_out,
                    status_label=status_label,
                )
                try:
                    delivery = channel.send_raw_card(
                        result_card,
                        receive_id=target_chat_id,
                        receive_id_type=target_type,
                    )
                    if delivery.ok and delivery.message_id:
                        result_msg_id = delivery.message_id
                        self._remember_card_chat(result_msg_id, target_chat_id)
                    elif not delivery.ok:
                        self._log_stderr(
                            f"[RemoteTaskManager] 发送远程任务结果卡片失败 (task={request.task_id}): {delivery.error}"
                        )
                except Exception as exc:
                    self._log_stderr(
                        f"[RemoteTaskManager] 发送远程任务结果卡片异常 (task={request.task_id}): {exc}"
                    )
            elif hook_card_id and target_chat_id:
                self._remember_card_chat(hook_card_id, target_chat_id)

        self._storage.update_remote_task(
            request.task_id,
            conversation_id=final_conv_id,
            status=final_status,
            result_card_message_id=result_msg_id,
            summary=summary_text,
            error=err_out,
            finished_at=_utc_iso(),
        )
        if result_msg_id:
            self._storage.upsert_card_session(
                {
                    "message_id": result_msg_id,
                    "card_kind": "task_result",
                    "project_id": request.project_id,
                    "project_name": request.project_name,
                    "workspace_path": str(request.workspace_path),
                    "conversation_id": final_conv_id,
                    "conversation_title": conversation_title,
                    "mode": request.mode,
                    "task_id": request.task_id,
                    "operator_id": operator_id,
                    "agent_id": request.agent_id,
                    "channel_account": (
                        (self._mobile_config.feishu_receive_id or "").strip() or None
                    ),
                }
            )

        self._record_antigravity_root_terminal(
            request=request,
            final_status=final_status,
            status_label=status_label,
            voice_brief=voice_brief,
            summary_text=summary_text,
            err_out=err_out,
        )

        with self._lock:
            self._threads.discard(threading.current_thread())

    def _record_antigravity_root_terminal(
        self,
        *,
        request: LaunchRequest,
        final_status: str,
        status_label: str,
        voice_brief: str,
        summary_text: str,
        err_out: str | None,
    ) -> None:
        """把 Antigravity 根任务的终态写回任务总线（卡片由既有推送桥负责）。"""
        if not request.agent_task_id or not request.agent_id:
            return
        manager = self._agent_task_manager
        if manager is None:
            return
        event_type = {
            "completed": "task_completed",
            "cancelled": "task_cancelled",
            "timeout": "task_timeout",
        }.get(final_status, "task_failed")
        payload: dict[str, Any] = {
            "event_id": f"evt_ag_done_{request.task_id}",
            "event_type": event_type,
            "agent_id": request.agent_id,
            "severity": (
                "info"
                if final_status == "completed"
                else "warning"
                if final_status == "cancelled"
                else "error"
            ),
            "voice_brief": voice_brief or f"远程任务{status_label}。",
            "summary": (summary_text or f"远程任务{status_label}")[:500],
            "result_summary": (summary_text or "")[:500],
            "metadata": {
                "remote_task_id": request.task_id,
                "final_status": final_status,
            },
        }
        if final_status != "completed":
            payload["error"] = {
                "code": {
                    "cancelled": "remote_task_cancelled",
                    "timeout": "task_timeout_fail_closed",
                }.get(final_status, "remote_task_failed"),
                "message": (err_out or summary_text or f"远程任务{status_label}")[:400],
                "fail_closed": True,
            }
        try:
            manager.record_event(
                request.agent_task_id, payload, agent_id=request.agent_id
            )
        except Exception as exc:
            self._log_stderr(
                f"[RemoteTaskManager] 记录多 Agent 根任务终态失败 "
                f"(task={request.agent_task_id}): {exc}"
            )

    def shutdown(self) -> None:
        """网关停止时中止所有仍在运行中的远程任务子进程并等待工作线程退出。"""
        with self._lock:
            contexts = list(self._running.values())
            threads = list(self._threads)
        for ctx in contexts:
            try:
                ctx.handle.cancel()
            except Exception:
                pass
        for t in threads:
            if t.is_alive():
                t.join(timeout=2.0)
