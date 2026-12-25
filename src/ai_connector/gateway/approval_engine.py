"""异步审批挂起状态机。

负责将 L1/L2/L3 风险分级、RFC 8785 PlanHash 封签、双层信息生成、
SQLite 原子落盘与交互通道回调串联为严格 Fail-Closed 的 HITL 审批闭环。
"""

from __future__ import annotations

import hmac
import json
import threading
import time
import uuid
import unicodedata
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ai_connector.channels.base import (
    CardActionAck,
    CardActionCallback,
    InteractionChannel,
)
from ai_connector.config import ApprovalConfig
from ai_connector.gateway.agent_registry import AgentRegistry
from ai_connector.gateway.attachment_guard import (
    AttachmentAuditResult,
    ValidatedAttachment,
    validate_attachments,
)
from ai_connector.gateway.desktop_prompt import (
    DesktopPromptPresenter,
    DesktopPromptRequest,
    DesktopPromptResponse,
)
from ai_connector.gateway.diagnoser import CrashDiagnoser
from ai_connector.gateway.info_generator import (
    DualLayerInfoGenerator,
    DualLayerPayload,
    clamp_voice_brief,
    format_source_label,
    is_task_result_event,
)
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.gateway.sanitizer import redact_secrets
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.protocol import (
    PROTOCOL_VERSION,
    AgentState,
    DecisionBehavior,
    DecisionReasonCode,
    RiskLevel,
    SourceKind,
)
from ai_connector.storage import (
    ApprovalAlreadyDecidedError,
    ApprovalNotFoundError,
    DecisionRecord,
    EventRecord,
    SQLiteStorage,
)

@dataclass
class _PendingWaiter:
    """单个挂起审批请求的并发等待上下文。"""

    request_id: str
    session_id: str
    plan_hash: str
    original_payload: DualLayerPayload
    trusted_roots: list[Path]
    card_message_id: str | None = None
    event: threading.Event = field(default_factory=threading.Event)
    decision: DecisionRecord | None = None
    forward_timer: threading.Timer | None = None
    forward_cancelled: threading.Event = field(default_factory=threading.Event)
    forwarded: bool = False


@dataclass(frozen=True)
class ApprovalResolution:
    """审批终结后的状态机回执。"""

    decision: DecisionRecord
    refreshed_payload: DualLayerPayload | None
    card_message_id: str | None
    already_decided: bool = False


class EventIngressStoppingError(RuntimeError):
    """网关关闭中，不再接收新的 IPC 事件。"""


class ApprovalEngine:
    """线程安全的异步审批挂起状态机，全场景坚守 Fail-Closed。"""

    def __init__(
        self,
        *,
        storage: SQLiteStorage,
        risk_engine: RiskEngine,
        info_generator: DualLayerInfoGenerator,
        approval_config: ApprovalConfig,
        agent_registry: AgentRegistry | None = None,
        channel: InteractionChannel | None = None,
        desktop_presenter: DesktopPromptPresenter | None = None,
        on_task_followup_dispatched: Callable[[str, str | None], None] | None = None,
        on_task_event_starting: Callable[[str], None] | None = None,
        on_task_event_dispatched: Callable[[EventRecord, str | None], None] | None = None,
        is_subagent_session: Callable[[str], bool] | None = None,
    ) -> None:
        self._storage = storage
        self._risk_engine = risk_engine
        self._info_generator = info_generator
        self._approval_config = approval_config
        self._agent_registry = agent_registry
        self._channel = channel
        self._desktop_presenter = desktop_presenter
        self._on_task_followup_dispatched = on_task_followup_dispatched
        self._on_task_event_starting = on_task_event_starting
        self._on_task_event_dispatched = on_task_event_dispatched
        self._is_subagent_session = is_subagent_session

        self._ipc_events = threading.Condition()
        self._ipc_event_count = 0
        self._ipc_events_stopping = False
        self._lock = threading.RLock()
        self._pending: dict[str, _PendingWaiter] = {}
        self._original_payloads: dict[str, DualLayerPayload] = {}
        self._message_to_approval: dict[str, str] = {}
        self._approval_to_message: dict[str, str] = {}
        # 短时间窗幂等去重表：防止全局与工作区 Hook 双重触发同一条 Antigravity 终态事件导致重复发卡
        self._recent_ag_stop_events: dict[
            tuple[str, str, str, str, str], tuple[float, EventRecord | None, str | None]
        ] = {}
        self._ag_stop_dedupe_window_seconds = 10.0

    def set_channel(self, channel: InteractionChannel | None) -> None:
        """动态绑定或替换交互通道。"""
        with self._lock:
            self._channel = channel

    def set_desktop_presenter(
        self, presenter: DesktopPromptPresenter | None
    ) -> None:
        """动态绑定或替换本机电脑端双端竞速弹窗展示器。"""
        with self._lock:
            self._desktop_presenter = presenter

    def _should_show_desktop_prompt(
        self, *, request_id: str, source: str, interaction_kind: str
    ) -> bool:
        if not getattr(self._approval_config, "desktop_prompt_enabled", True):
            return False
        if interaction_kind not in {"tool_approval", "ask_question"}:
            return False
        if request_id.startswith("apr_codex_"):
            return False
        allowed_sources = getattr(
            self._approval_config,
            "desktop_prompt_sources",
            ("antigravity_hook", "claude_code_hook", "deepseek_harness_hook", "mcp_server"),
        )
        return source in allowed_sources

    @staticmethod
    def _build_local_detail_text(
        *,
        tool_name: str,
        tool_input: dict[str, Any],
        context: dict[str, Any],
        fallback: str,
    ) -> str:
        """构造供本机桌面弹窗展示的可读详情（保留本地路径，但始终脱敏密钥）。"""
        cmd_preview = context.get("command_preview")
        if isinstance(cmd_preview, str) and cmd_preview.strip():
            raw = cmd_preview.strip()
        elif isinstance(tool_input.get("CommandLine"), str) and tool_input["CommandLine"].strip():
            raw = tool_input["CommandLine"].strip()
        elif isinstance(tool_input.get("command"), str) and tool_input["command"].strip():
            raw = tool_input["command"].strip()
        elif tool_input:
            raw = json.dumps(tool_input, ensure_ascii=False, indent=2)
        else:
            raw = fallback
        cleaned = redact_secrets(raw)
        if len(cleaned) > 1800:
            return cleaned[:1776] + "\n...（内容过长已截断）"
        return cleaned

    def _maybe_show_desktop_prompt(
        self,
        *,
        request_id: str,
        plan_hash: str,
        source: str,
        tool_name: str,
        tool_input: dict[str, Any],
        context: dict[str, Any],
        dual_payload: DualLayerPayload,
        timeout_seconds: int,
        feishu_synced: bool,
    ) -> None:
        interaction_kind = dual_payload.card_payload.interaction_kind
        if not self._should_show_desktop_prompt(
            request_id=request_id,
            source=source,
            interaction_kind=interaction_kind,
        ):
            return
        with self._lock:
            presenter = self._desktop_presenter
            still_pending = request_id in self._pending
        if presenter is None or not still_pending:
            return

        raw_options = context.get("options")
        local_options = (
            tuple(
                redact_secrets(str(item)).strip()
                for item in raw_options
                if isinstance(item, str) and item.strip()
            )
            if isinstance(raw_options, list)
            else dual_payload.card_payload.options
        )
        cwd_raw = context.get("cwd")
        cwd_text = redact_secrets(cwd_raw.strip()) if isinstance(cwd_raw, str) and cwd_raw.strip() else ""
        prompt = DesktopPromptRequest(
            request_id=request_id,
            plan_hash=plan_hash,
            interaction_kind=interaction_kind,
            source_label=format_source_label(source),
            title=dual_payload.card_payload.title,
            voice_brief=dual_payload.voice_brief,
            detail_text=self._build_local_detail_text(
                tool_name=tool_name,
                tool_input=tool_input,
                context=context,
                fallback=dual_payload.card_payload.command_or_summary,
            ),
            cwd=cwd_text,
            tool_name=tool_name,
            options=local_options,
            timeout_seconds=timeout_seconds,
            risk_reason=dual_payload.card_payload.risk_reason or "",
            feishu_synced=feishu_synced,
        )
        try:
            presenter.show(prompt)
        except Exception:
            return
        # 若展示瞬间审批已被飞书端抢先终结，立即关闭刚弹出的桌面窗，避免残留
        with self._lock:
            still_pending_after = request_id in self._pending
        if not still_pending_after:
            self._try_close_desktop_prompt(request_id)

    def _try_close_desktop_prompt(self, request_id: str) -> None:
        with self._lock:
            presenter = self._desktop_presenter
        if presenter is None:
            return
        try:
            presenter.close(request_id)
        except Exception:
            pass

    def pending_count(self) -> int:
        """返回当前正在挂起等待审批的请求数量。"""
        with self._lock:
            return len(self._pending)

    def channel_connected(self) -> bool:
        """读取人工交互通道当前是否可用。"""
        with self._lock:
            channel = self._channel
        return channel is not None and channel.is_connected

    def can_display_questions(self) -> bool:
        """盲推模式不展示题目和选项，桌面端仍可照常作答。"""
        return self._info_generator._privacy_mode != "blind" and self.channel_connected()

    def has_pending_approval(self, session_id: str) -> bool:
        """判断指定会话当前是否仍有挂起的人类审批单在等待决策。"""
        sid = (session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            return any(waiter.session_id == sid for waiter in self._pending.values())

    @staticmethod
    def decision_record_to_ipc_frame(record: DecisionRecord) -> dict[str, Any]:
        """将持久化的 DecisionRecord 转换为严格符合协议 Schema 的 IPC 响应帧。"""
        frame: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "frame_type": "approval_decision",
            "request_id": record.request_id,
            "session_id": record.session_id,
            "plan_hash": record.plan_hash,
            "behavior": record.behavior,
            "reason_code": record.reason_code,
            "decided_by": record.decided_by,
            "timestamp": record.decided_at,
            "fail_closed_triggered": record.fail_closed_triggered,
        }
        if record.instruction is not None:
            frame["instruction"] = record.instruction
        if record.selected_option is not None:
            frame["selected_option"] = record.selected_option
        return frame

    @staticmethod
    def _is_rejection_option(label: str) -> bool:
        normalized = unicodedata.normalize("NFKC", label).casefold()
        # Strip only trailing explanations. Text after a parenthetical can
        # still describe a legitimate alternative action.
        while True:
            core = normalized.rstrip()
            while core and unicodedata.category(core[-1]).startswith("P") and core[-1] != ")":
                core = core[:-1].rstrip()
            trimmed = re.sub(r"\([^()]*\)$", "", core)
            if trimmed == core:
                break
            normalized = trimmed
        label = "".join(ch for ch in normalized
                        if not ch.isspace() and not unicodedata.category(ch).startswith("P"))
        return label in {"拒绝执行", "拒絕執行", "取消执行", "取消執行",
                         "拒绝", "取消", "deny", "reject", "不同意", "不允许", "放弃", "暂不执行",
                         "拒絕", "不允許", "放棄", "暫不執行", "cancel"}

    def submit_approval_request(
        self,
        raw_request: dict[str, Any],
        *,
        wait: bool = True,
    ) -> dict[str, Any]:
        """受理工具审批请求：L1/L2 自动放行，L3 推送交互卡片并挂起等待人类决策。"""
        if not isinstance(raw_request, dict):
            raise ValueError("审批请求体必须为 JSON 对象")

        if raw_request.get("fail_closed") is False:
            raise ValueError("安全底线拒绝：严禁关闭 fail_closed")

        request_id = str(
            raw_request.get("request_id")
            or raw_request.get("approval_id")
            or f"apr_{uuid.uuid4().hex[:16]}"
        ).strip()
        session_id = str(raw_request.get("session_id") or "default").strip()
        source = str(raw_request.get("source") or SourceKind.CLI_PROBE.value).strip()
        tool_name = raw_request.get("tool_name")
        tool_input = raw_request.get("tool_input")
        context = raw_request.get("context") or {}

        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError("tool_name 必须为非空字符串")
        if not isinstance(tool_input, dict):
            raise ValueError("tool_input 必须为 JSON 对象")
        if not isinstance(context, dict):
            raise ValueError("context 必须为 JSON 对象")

        timeout_seconds = raw_request.get("timeout_seconds")
        if timeout_seconds is None:
            timeout_seconds = self._approval_config.default_timeout_seconds
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not (1 <= timeout_seconds <= 86400)
        ):
            raise ValueError(f"timeout_seconds 必须为 1..86400 整数: {timeout_seconds!r}")

        cwd = context.get("cwd") if isinstance(context.get("cwd"), str) else None
        # 仅 context.options 参与封签与发卡，拒绝错位或有歧义的预案。
        if "options" in raw_request:
            raise ValueError("审批预案必须放在 context.options 中")
        raw_options = context.get("options")
        options = (
            [str(item) for item in raw_options]
            if isinstance(raw_options, list)
            else None
        )

        interaction_kind = str(context.get("interaction_kind") or "tool_approval").strip()
        if interaction_kind not in {"ask_question", "task_followup"} and any(
            self._is_rejection_option(label) for label in (options or ())
        ):
            raise ValueError("options 是批准后执行的预案，不用于表达拒绝；请使用独立的拒绝执行按钮。")

        # 独立按 RFC 8785 重算权威 PlanHash，防止调用方传入被篡改的摘要
        server_plan_hash = compute_approval_plan_hash(
            tool_name=tool_name,
            tool_input=tool_input,
            session_id=session_id,
            cwd=cwd,
            options=options,
        )
        client_plan_hash = raw_request.get("plan_hash")
        hash_mismatch = isinstance(client_plan_hash, str) and (
            not hmac.compare_digest(client_plan_hash, server_plan_hash)
        )

        assessment = self._risk_engine.evaluate(
            tool_name=tool_name,
            tool_input=tool_input,
            context=context,
            requested_risk_level=raw_request.get("risk_level"),
        )

        existing_brief = raw_request.get("voice_brief")
        dual_payload = self._info_generator.generate_for_approval(
            approval_id=request_id,
            session_id=session_id,
            source=source,
            tool_name=tool_name,
            tool_input=tool_input,
            plan_hash=server_plan_hash,
            assessment=assessment,
            timeout_seconds=timeout_seconds,
            context=context,
            existing_voice_brief=existing_brief if isinstance(existing_brief, str) else None,
        )

        req_record = self._storage.create_approval_request(
            {
                "request_id": request_id,
                "session_id": session_id,
                "source": source,
                "tool_name": tool_name,
                "tool_input": tool_input,
                "plan_hash": server_plan_hash,
                "risk_level": assessment.risk_level.value,
                "timeout_seconds": timeout_seconds,
                "fail_closed": True,
                "voice_brief": dual_payload.voice_brief,
                "context": context,
            }
        )

        with self._lock:
            self._original_payloads[request_id] = dual_payload

        # 入口即发现 PlanHash 篡改/不一致：立即 Fail-Closed 落盘并返回 deny
        if hash_mismatch:
            res = self.resolve_decision(
                request_id,
                plan_hash=client_plan_hash,
                behavior=DecisionBehavior.DENY.value,
                reason_code=DecisionReasonCode.PLAN_HASH_MISMATCH_FAIL_CLOSED.value,
                decided_by="fail_closed_guard",
                fail_closed_triggered=True,
            )
            return self.decision_record_to_ipc_frame(res.decision)

        # L1 / L2 自动放行（L2 同步写入后台状态流水）
        if assessment.risk_level in (RiskLevel.L1, RiskLevel.L2):
            assert assessment.auto_behavior is not None
            assert assessment.auto_reason_code is not None
            res = self.resolve_decision(
                request_id,
                plan_hash=server_plan_hash,
                behavior=assessment.auto_behavior.value,
                reason_code=assessment.auto_reason_code.value,
                decided_by="policy_engine",
                fail_closed_triggered=False,
            )
            if assessment.risk_level == RiskLevel.L2:
                self._storage.append_event(
                    {
                        "event_id": f"evt_l2_{uuid.uuid4().hex[:12]}",
                        "session_id": session_id,
                        "source": source,
                        "event_type": "progress_update",
                        "state": AgentState.RUNNING.value,
                        "severity": "info",
                        "voice_brief": dual_payload.voice_brief,
                        "summary": f"L2 可逆操作已自动放行并审计记录：{tool_name}",
                        "metadata": {"request_id": request_id, "risk_level": "L2"},
                    }
                )
            return self.decision_record_to_ipc_frame(res.decision)

        # L3 高危：必须经过活跃通道人工审批，通道不可用一律 Fail-Closed
        delay_seconds = max(
            0.0, float(getattr(self._approval_config, "remote_forward_delay_seconds", 0.0))
        )
        with self._lock:
            channel = self._channel
            waiter = _PendingWaiter(
                request_id=request_id,
                session_id=session_id,
                plan_hash=server_plan_hash,
                original_payload=dual_payload,
                trusted_roots=self._trusted_roots(raw_request, context, source),
            )
            self._pending[request_id] = waiter

        if delay_seconds > 0.0:
            timer = threading.Timer(
                delay_seconds,
                self._run_delayed_forward,
                kwargs={
                    "request_id": request_id,
                    "session_id": session_id,
                    "server_plan_hash": server_plan_hash,
                    "tool_name": tool_name,
                    "context": context,
                    "waiter": waiter,
                },
            )
            timer.daemon = True
            with self._lock:
                waiter.forward_timer = timer
            timer.start()

            # 延迟转发窗口内立即弹出本机桌面窗，用户在电脑确认即可避免打扰飞书
            self._maybe_show_desktop_prompt(
                request_id=request_id,
                plan_hash=server_plan_hash,
                source=source,
                tool_name=tool_name,
                tool_input=tool_input,
                context=context,
                dual_payload=dual_payload,
                timeout_seconds=timeout_seconds,
                feishu_synced=False,
            )

            if not wait:
                return {
                    "protocol_version": PROTOCOL_VERSION,
                    "frame_type": "approval_pending",
                    "request_id": request_id,
                    "approval_id": request_id,
                    "session_id": session_id,
                    "plan_hash": server_plan_hash,
                    "risk_level": assessment.risk_level.value,
                    "status": "pending",
                    "voice_brief": dual_payload.voice_brief,
                    "card_message_id": None,
                    "forward_delayed": True,
                    "forward_delay_seconds": delay_seconds,
                    "expires_at": req_record.expires_at,
                }

            signaled = waiter.event.wait(timeout=timeout_seconds)
            if not signaled:
                self._resolve_timeout_single(request_id)

            decision = waiter.decision
            if decision is None:
                stored = self._storage.get_approval(request_id)
                if stored is not None and stored.decision is not None:
                    decision = stored.decision
                else:
                    res = self.resolve_decision(
                        request_id,
                        plan_hash=server_plan_hash,
                        behavior=DecisionBehavior.DENY.value,
                        reason_code=DecisionReasonCode.GATEWAY_ERROR_FAIL_CLOSED.value,
                        decided_by="fail_closed_guard",
                        fail_closed_triggered=True,
                    )
                    decision = res.decision
            return self.decision_record_to_ipc_frame(decision)

        if channel is None or not channel.is_connected:
            self._remove_waiter(request_id)
            res = self.resolve_decision(
                request_id,
                plan_hash=server_plan_hash,
                behavior=DecisionBehavior.DENY.value,
                reason_code=DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED.value,
                decided_by="fail_closed_guard",
                instruction="交互通道未连接，已执行 Fail-Closed 拒绝",
                fail_closed_triggered=True,
            )
            return self.decision_record_to_ipc_frame(res.decision)

        ok, message_id, error_note, final_payload = self._dispatch_l3_card_now(
            request_id=request_id,
            context=context,
            dual_payload=dual_payload,
            channel=channel,
            waiter=waiter,
        )
        if not ok:
            self._remove_waiter(request_id)
            res = self.resolve_decision(
                request_id,
                plan_hash=server_plan_hash,
                behavior=DecisionBehavior.DENY.value,
                reason_code=DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED.value,
                decided_by="fail_closed_guard",
                instruction=(error_note or "下发交互卡片失败")[:500],
                fail_closed_triggered=True,
            )
            return self.decision_record_to_ipc_frame(res.decision)

        dual_payload = final_payload
        with self._lock:
            waiter.card_message_id = message_id
            waiter.forwarded = True
            if message_id:
                self._message_to_approval[message_id] = request_id
                self._approval_to_message[request_id] = message_id
            followup_cb = self._on_task_followup_dispatched

        if tool_name == "task_completion_followup" and followup_cb is not None:
            try:
                followup_cb(session_id, message_id)
            except Exception:
                pass

        # 双端竞速（Race Mode）：飞书发卡后同步在电脑端展示确认窗口，任一端操作立即同步另一端
        self._maybe_show_desktop_prompt(
            request_id=request_id,
            plan_hash=server_plan_hash,
            source=source,
            tool_name=tool_name,
            tool_input=tool_input,
            context=context,
            dual_payload=dual_payload,
            timeout_seconds=timeout_seconds,
            feishu_synced=True,
        )

        if not wait:
            return {
                "protocol_version": PROTOCOL_VERSION,
                "frame_type": "approval_pending",
                "request_id": request_id,
                "approval_id": request_id,
                "session_id": session_id,
                "plan_hash": server_plan_hash,
                "risk_level": assessment.risk_level.value,
                "status": "pending",
                "voice_brief": dual_payload.voice_brief,
                "card_message_id": message_id,
                "expires_at": req_record.expires_at,
            }

        # 挂起等待审批或超时/断连唤醒（绝不持锁阻塞）
        signaled = waiter.event.wait(timeout=timeout_seconds)
        if not signaled:
            self._resolve_timeout_single(request_id)

        decision = waiter.decision
        if decision is None:
            stored = self._storage.get_approval(request_id)
            if stored is not None and stored.decision is not None:
                decision = stored.decision
            else:
                res = self.resolve_decision(
                    request_id,
                    plan_hash=server_plan_hash,
                    behavior=DecisionBehavior.DENY.value,
                    reason_code=DecisionReasonCode.GATEWAY_ERROR_FAIL_CLOSED.value,
                    decided_by="fail_closed_guard",
                    fail_closed_triggered=True,
                )
                decision = res.decision

        return self.decision_record_to_ipc_frame(decision)

    def _cancel_pending_forward(self, waiter: _PendingWaiter | None) -> None:
        if waiter is None:
            return
        waiter.forward_cancelled.set()
        timer = waiter.forward_timer
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _dispatch_l3_card_now(
        self,
        *,
        request_id: str,
        context: dict[str, Any],
        dual_payload: DualLayerPayload,
        channel: InteractionChannel,
        waiter: _PendingWaiter,
    ) -> tuple[bool, str | None, str | None, DualLayerPayload]:
        try:
            raw_attachments = context.get("attachments")
            pending_files: list[ValidatedAttachment] = []
            if isinstance(raw_attachments, list) and raw_attachments:
                (
                    embedded_images,
                    attachment_notes,
                    pending_files,
                    _,
                ) = self._prepare_card_attachments(
                    raw_attachments,
                    allowed_roots=self._extract_allowed_roots(context),
                    trusted_roots=waiter.trusted_roots,
                    channel=channel,
                )
                if embedded_images or attachment_notes:
                    dual_payload = self._with_card_attachments(
                        dual_payload,
                        embedded_images=embedded_images,
                        attachment_notes=attachment_notes,
                    )
                    with self._lock:
                        self._original_payloads[request_id] = dual_payload
                        waiter.original_payload = dual_payload

            delivery = channel.send_approval_card(dual_payload)
        except Exception as exc:
            return False, None, f"下发交互卡片异常: {exc}", dual_payload

        if not delivery.ok:
            return False, None, f"下发交互卡片失败: {delivery.error}", dual_payload

        if pending_files:
            self._dispatch_pending_files(pending_files, channel)

        return True, delivery.message_id, None, dual_payload

    def _run_delayed_forward(
        self,
        *,
        request_id: str,
        session_id: str,
        server_plan_hash: str,
        tool_name: str,
        context: dict[str, Any],
        waiter: _PendingWaiter,
    ) -> None:
        """延迟转发定时器回调：若倒计时内尚未被本机处理，再向飞书推卡。"""
        with self._lock:
            if waiter.forward_cancelled.is_set() or request_id not in self._pending:
                return
            channel = self._channel
            dual_payload = waiter.original_payload

        if channel is None or not channel.is_connected:
            self._remove_waiter(request_id)
            self.resolve_decision(
                request_id,
                plan_hash=server_plan_hash,
                behavior=DecisionBehavior.DENY.value,
                reason_code=DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED.value,
                decided_by="fail_closed_guard",
                instruction="交互通道未连接，已执行 Fail-Closed 拒绝",
                fail_closed_triggered=True,
            )
            return

        ok, message_id, error_note, _ = self._dispatch_l3_card_now(
            request_id=request_id,
            context=context,
            dual_payload=dual_payload,
            channel=channel,
            waiter=waiter,
        )
        if not ok:
            self._remove_waiter(request_id)
            self.resolve_decision(
                request_id,
                plan_hash=server_plan_hash,
                behavior=DecisionBehavior.DENY.value,
                reason_code=DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED.value,
                decided_by="fail_closed_guard",
                instruction=(error_note or "下发交互卡片失败")[:500],
                fail_closed_triggered=True,
            )
            return

        raced_decision: DecisionRecord | None = None
        orig_payload_for_race: DualLayerPayload | None = None
        followup_cb: Callable[[str, str | None], None] | None = None
        with self._lock:
            if request_id in self._pending and not waiter.forward_cancelled.is_set():
                waiter.card_message_id = message_id
                waiter.forwarded = True
                if message_id:
                    self._message_to_approval[message_id] = request_id
                    self._approval_to_message[request_id] = message_id
                followup_cb = self._on_task_followup_dispatched
            else:
                orig_payload_for_race = self._original_payloads.get(request_id)

        if orig_payload_for_race is not None and message_id:
            stored = self._storage.get_approval(request_id)
            if stored is not None and stored.decision is not None:
                raced_decision = stored.decision
                refreshed = self._info_generator.generate_for_decision(
                    orig_payload_for_race, raced_decision
                )
                self._try_refresh_card(message_id, refreshed)
            return

        if tool_name == "task_completion_followup" and followup_cb is not None:
            try:
                followup_cb(session_id, message_id)
            except Exception:
                pass

    def cancel_pending_approval(
        self,
        request_id: str,
        *,
        reason: str = "本机已取消，未打扰远程通道",
        decided_by: str = "human_cli",
    ) -> ApprovalResolution:
        """由本机侧显式取消或驳回挂起审批（常用于延迟转发窗口内防打扰拦截）。"""
        with self._lock:
            waiter = self._pending.get(request_id)
            plan_hash = waiter.plan_hash if waiter else None
        if plan_hash is None:
            stored = self._storage.get_approval(request_id)
            if stored is None:
                raise ApprovalNotFoundError(f"审批请求不存在: {request_id!r}")
            plan_hash = stored.request.plan_hash

        return self.resolve_decision(
            request_id,
            plan_hash=plan_hash,
            behavior=DecisionBehavior.DENY.value,
            reason_code=DecisionReasonCode.HUMAN_DENIED.value,
            decided_by=decided_by,
            instruction=reason[:500] if reason else None,
            fail_closed_triggered=False,
        )

    def _remove_waiter(self, request_id: str) -> _PendingWaiter | None:
        with self._lock:
            waiter = self._pending.pop(request_id, None)
        self._cancel_pending_forward(waiter)
        return waiter

    def _resolve_timeout_single(self, request_id: str) -> None:
        """单个等待超时后的 Fail-Closed 处理。"""
        with self._lock:
            waiter = self._pending.get(request_id)
            plan_hash = waiter.plan_hash if waiter else None
        if plan_hash is None:
            stored = self._storage.get_approval(request_id)
            if stored is None:
                return
            plan_hash = stored.request.plan_hash

        res = self.resolve_decision(
            request_id,
            plan_hash=plan_hash,
            behavior=DecisionBehavior.DENY.value,
            reason_code=DecisionReasonCode.TIMEOUT_FAIL_CLOSED.value,
            decided_by="timeout_guard",
            instruction="审批超时，已触发 Fail-Closed 自动拒绝",
            fail_closed_triggered=True,
        )
        self._try_refresh_card(res.card_message_id, res.refreshed_payload)

    def resolve_decision(
        self,
        approval_id: str,
        *,
        plan_hash: str,
        behavior: str,
        reason_code: str,
        decided_by: str,
        instruction: str | None = None,
        selected_option: str | None = None,
        fail_closed_triggered: bool = False,
        now_utc: datetime | None = None,
    ) -> ApprovalResolution:
        """原子记录决策并唤醒挂起的调用方，生成刷新卡片负载。"""
        try:
            decision = self._storage.record_approval_decision(
                {
                    "request_id": approval_id,
                    "plan_hash": plan_hash,
                    "behavior": behavior,
                    "reason_code": reason_code,
                    "decided_by": decided_by,
                    "instruction": instruction,
                    "selected_option": selected_option,
                    "fail_closed_triggered": fail_closed_triggered,
                },
                now_utc=now_utc,
            )
            already_decided = False
        except ApprovalAlreadyDecidedError:
            stored = self._storage.get_approval(approval_id)
            if stored is None or stored.decision is None:
                raise
            decision = stored.decision
            already_decided = True

        with self._lock:
            waiter = self._pending.pop(approval_id, None)
            orig_payload = self._original_payloads.get(approval_id)
            msg_id = (
                waiter.card_message_id
                if waiter and waiter.card_message_id
                else self._approval_to_message.get(approval_id)
            )
            if msg_id:
                self._message_to_approval.pop(msg_id, None)

        self._cancel_pending_forward(waiter)

        refreshed_payload: DualLayerPayload | None = None
        if orig_payload is not None:
            refreshed_payload = self._info_generator.generate_for_decision(
                orig_payload, decision
            )

        if waiter is not None:
            waiter.decision = decision
            waiter.event.set()

        self._try_close_desktop_prompt(approval_id)

        return ApprovalResolution(
            decision=decision,
            refreshed_payload=refreshed_payload,
            card_message_id=msg_id,
            already_decided=already_decided,
        )

    def handle_desktop_prompt_decision(
        self, response: DesktopPromptResponse
    ) -> ApprovalResolution | None:
        """处理本机电脑端桌面弹窗提交的审批或回答，原子落库并立即同步刷新飞书卡片。"""
        if response.behavior == DecisionBehavior.ALLOW.value:
            reason_code = DecisionReasonCode.HUMAN_APPROVED.value
        elif response.behavior == DecisionBehavior.DENY.value:
            reason_code = DecisionReasonCode.HUMAN_DENIED.value
        else:
            return None

        try:
            res = self.resolve_decision(
                response.request_id,
                plan_hash=response.plan_hash,
                behavior=response.behavior,
                reason_code=reason_code,
                decided_by="human_cli",
                instruction=response.instruction,
                selected_option=response.selected_option,
                fail_closed_triggered=False,
            )
        except (ApprovalNotFoundError, ValueError):
            return None

        if not res.already_decided:
            self._try_refresh_card(res.card_message_id, res.refreshed_payload)
        return res

    def _get_interaction_kind(self, approval_id: str) -> str:
        """获取指定审批单的交互类型（tool_approval / ask_question / task_followup）。"""
        with self._lock:
            orig_payload = self._original_payloads.get(approval_id)
        if orig_payload is not None:
            return orig_payload.card_payload.interaction_kind
        stored = self._storage.get_approval(approval_id)
        if stored is not None and isinstance(stored.request.context, dict):
            raw = str(stored.request.context.get("interaction_kind") or "").strip()
            if raw in {"tool_approval", "ask_question", "task_followup"}:
                return raw
        return "tool_approval"

    def handle_channel_card_action(
        self, callback: CardActionCallback
    ) -> CardActionAck:
        """处理飞书 / Mock 通道的交互按钮回调并在毫秒级内返回 ACK。"""
        if not self._can_answer_codex(callback.approval_id, callback.operator_id):
            return CardActionAck(toast_type="error", toast_content="该 Codex 请求只接受发起人的决定")
        if callback.approval_id.startswith("apr_codex_async_") and callback.action == "allow":
            stored = self._storage.get_approval(callback.approval_id)
            if not stored or callback.selected_option not in stored.request.context.get("options", []):
                return CardActionAck(toast_type="error", toast_content="请点选原题选项或直接回复问题卡")
        if callback.action == DecisionBehavior.ALLOW.value:
            reason_code = DecisionReasonCode.HUMAN_APPROVED.value
        elif callback.action == DecisionBehavior.DENY.value:
            reason_code = DecisionReasonCode.HUMAN_DENIED.value
        else:
            return CardActionAck(
                toast_type="error",
                toast_content=f"不支持的按钮动作: {callback.action}",
            )

        try:
            res = self.resolve_decision(
                callback.approval_id,
                plan_hash=callback.plan_hash,
                behavior=callback.action,
                reason_code=reason_code,
                decided_by=f"human_{self._channel.name}"
                if self._channel and self._channel.name == "hardware"
                else "human_mobile",
                instruction=callback.instruction,
                selected_option=callback.selected_option,
            )
        except ApprovalNotFoundError:
            return CardActionAck(
                toast_type="error",
                toast_content="审批请求不存在或已失效",
            )
        except ValueError as exc:
            return CardActionAck(
                toast_type="error",
                toast_content=f"审批参数无效: {exc}",
            )

        dec = res.decision
        if res.already_decided:
            return CardActionAck(
                toast_type="warning",
                toast_content=f"该审批已处理（{dec.behavior.upper()} / {dec.reason_code}）",
                refreshed_payload=res.refreshed_payload,
                decision_behavior=dec.behavior,
                reason_code=dec.reason_code,
            )

        if dec.fail_closed_triggered:
            if dec.reason_code == DecisionReasonCode.PLAN_HASH_MISMATCH_FAIL_CLOSED.value:
                msg = "PlanHash 校验不一致，已执行 Fail-Closed 拒绝！"
            elif dec.reason_code == DecisionReasonCode.TIMEOUT_FAIL_CLOSED.value:
                msg = "审批已超时，已触发 Fail-Closed 拒绝！"
            else:
                msg = f"触发安全拒绝 ({dec.reason_code})"
            return CardActionAck(
                toast_type="error",
                toast_content=msg,
                refreshed_payload=res.refreshed_payload,
                decision_behavior=dec.behavior,
                reason_code=dec.reason_code,
            )

        kind = self._get_interaction_kind(dec.request_id)
        if dec.behavior == DecisionBehavior.ALLOW.value:
            toast_msg = (
                "已收到你的选择，Agent 将继续执行"
                if kind == "ask_question"
                else "已批准执行，Agent 将继续运行"
            )
            if dec.request_id.startswith("apr_codex_async_"):
                toast_msg = "已收到回答，收齐后将提交至原 Codex 对话"
            return CardActionAck(
                toast_type="success",
                toast_content=toast_msg,
                refreshed_payload=res.refreshed_payload,
                decision_behavior=dec.behavior,
                reason_code=dec.reason_code,
            )

        if kind == "task_followup" and not dec.fail_closed_triggered:
            return CardActionAck(
                toast_type="success",
                toast_content="已确认结束本轮任务",
                refreshed_payload=res.refreshed_payload,
                decision_behavior=dec.behavior,
                reason_code=dec.reason_code,
            )

        return CardActionAck(
            toast_type="info",
            toast_content="已拒绝本次操作",
            refreshed_payload=res.refreshed_payload,
            decision_behavior=dec.behavior,
            reason_code=dec.reason_code,
        )

    def handle_channel_reply_text(
        self,
        parent_message_id: str,
        reply_text: str,
        operator_id: str | None = None,
    ) -> ApprovalResolution | None:
        """处理用户在卡片下的回复文本：普通审批记为拒绝纠偏，问答/完成反馈记为允许并回传指令。"""
        cleaned = reply_text.strip()
        if not cleaned:
            return None

        with self._lock:
            approval_id = self._message_to_approval.get(parent_message_id)
            if approval_id is None:
                return None
            waiter = self._pending.get(approval_id)
            plan_hash = waiter.plan_hash if waiter else None

        if not self._can_answer_codex(approval_id, operator_id):
            return None

        if plan_hash is None:
            stored = self._storage.get_approval(approval_id)
            if stored is None or stored.request.status != "pending":
                return None
            plan_hash = stored.request.plan_hash

        kind = self._get_interaction_kind(approval_id)
        if kind in {"ask_question", "task_followup"}:
            behavior = DecisionBehavior.ALLOW.value
            reason_code = DecisionReasonCode.HUMAN_APPROVED.value
        else:
            behavior = DecisionBehavior.DENY.value
            reason_code = DecisionReasonCode.HUMAN_DENIED.value

        res = self.resolve_decision(
            approval_id,
            plan_hash=plan_hash,
            behavior=behavior,
            reason_code=reason_code,
            decided_by="human_mobile",
            instruction=cleaned[:500],
            fail_closed_triggered=False,
        )
        self._try_refresh_card(parent_message_id, res.refreshed_payload)
        return res

    def _can_answer_codex(self, request_id: str, operator_id: str | None) -> bool:
        """飞书上的 Codex 决策只由该任务的授权操作者给出。"""
        if not request_id.startswith("apr_codex_"):
            return True
        stored = self._storage.get_approval(request_id)
        return bool(operator_id and stored and stored.request.context.get("operator_id") == operator_id)

    def on_channel_disconnected(
        self, reason: str = "channel_disconnected"
    ) -> list[DecisionRecord]:
        """通道断连回调：对所有挂起审批立即执行 Fail-Closed 拒绝并唤醒等待方。"""
        del reason
        decisions = self._storage.fail_close_pending_approvals(
            DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED.value
        )
        self._wake_waiters_with_decisions(decisions, refresh_cards=False)
        return decisions

    def sweep_expired(
        self, *, now_utc: datetime | None = None
    ) -> list[DecisionRecord]:
        """后台定时扫描并拒绝所有超时的 pending 审批请求。"""
        decisions = self._storage.expire_pending_approvals(
            now_utc=now_utc or datetime.now(timezone.utc)
        )
        if decisions:
            self._wake_waiters_with_decisions(decisions, refresh_cards=True)
        return decisions

    def _wake_waiters_with_decisions(
        self,
        decisions: list[DecisionRecord],
        *,
        refresh_cards: bool,
    ) -> None:
        to_refresh: list[tuple[str | None, DualLayerPayload | None]] = []
        cancelled_waiters: list[_PendingWaiter] = []
        with self._lock:
            for dec in decisions:
                waiter = self._pending.pop(dec.request_id, None)
                orig_payload = self._original_payloads.get(dec.request_id)
                msg_id = (
                    waiter.card_message_id
                    if waiter and waiter.card_message_id
                    else self._approval_to_message.get(dec.request_id)
                )
                if msg_id:
                    self._message_to_approval.pop(msg_id, None)
                if waiter is not None:
                    cancelled_waiters.append(waiter)
                    waiter.decision = dec
                    waiter.event.set()
                if refresh_cards and orig_payload is not None and msg_id is not None:
                    refreshed = self._info_generator.generate_for_decision(
                        orig_payload, dec
                    )
                    to_refresh.append((msg_id, refreshed))

        for w in cancelled_waiters:
            self._cancel_pending_forward(w)

        for dec in decisions:
            self._try_close_desktop_prompt(dec.request_id)

        for msg_id, refreshed in to_refresh:
            self._try_refresh_card(msg_id, refreshed)

    def _try_refresh_card(
        self,
        message_id: str | None,
        payload: DualLayerPayload | None,
    ) -> None:
        if not message_id or payload is None:
            return
        with self._lock:
            channel = self._channel
        if channel is not None and channel.is_connected:
            try:
                channel.update_approval_card(message_id, payload)
            except Exception:
                pass

    def set_ipc_events_stopping(self, stopping: bool) -> None:
        with self._ipc_events:
            self._ipc_events_stopping = stopping

    def drain_ipc_events(self) -> None:
        """等已接收的事件完成落库和结果卡登记，之后才能关闭 SQLite。"""
        with self._ipc_events:
            self._ipc_events.wait_for(lambda: self._ipc_event_count == 0)

    def submit_ipc_event(self, raw_event: dict[str, Any]) -> EventRecord:
        with self._ipc_events:
            if self._ipc_events_stopping:
                raise EventIngressStoppingError
            self._ipc_event_count += 1
        try:
            return self.submit_event(raw_event)
        finally:
            with self._ipc_events:
                self._ipc_event_count -= 1
                self._ipc_events.notify_all()

    def submit_event(self, raw_event: dict[str, Any]) -> EventRecord:
        """生成双层摘要、持久化事件通知并尝试异步推送到交互通道。"""
        record, _ = self._submit_event_impl(raw_event)
        return record

    def submit_event_with_receipt(
        self, raw_event: dict[str, Any], *, verified_codex_result: bool = False,
    ) -> tuple[EventRecord, str | None]:
        """与 submit_event 相同，但额外返回成功推送后的卡片消息 ID（供任务映射）。"""
        return self._submit_event_impl(raw_event, verified_codex_result=verified_codex_result)

    def _submit_event_impl(
        self, raw_event: dict[str, Any], *, verified_codex_result: bool = False,
    ) -> tuple[EventRecord, str | None]:
        if not isinstance(raw_event, dict):
            raise ValueError("事件通知体必须为 JSON 对象")

        event_id = str(raw_event.get("event_id") or f"evt_{uuid.uuid4().hex[:16]}").strip()
        session_id = str(raw_event.get("session_id") or "default").strip()
        source = str(raw_event.get("source") or SourceKind.CLI_PROBE.value).strip()
        event_type = str(raw_event.get("event_type") or "progress_update").strip()
        raw_state = raw_event.get("state") or AgentState.RUNNING.value
        state = AgentState(raw_state)
        severity = str(raw_event.get("severity") or "info").strip()
        summary = raw_event.get("summary")
        metrics = raw_event.get("metrics") or {}
        metadata = raw_event.get("metadata") or {}
        voice_brief_in = raw_event.get("voice_brief")

        # 防止子代理结束或会话仍处于挂起权限审批期间，误把完成状态推送到飞书
        if source == SourceKind.ANTIGRAVITY_HOOK.value and event_type == "task_completed":
            is_subagent = False
            subagent_checker = self._is_subagent_session
            if subagent_checker is not None:
                try:
                    is_subagent = bool(subagent_checker(session_id))
                except Exception:
                    is_subagent = False
            if is_subagent or self.has_pending_approval(session_id):
                return (
                    EventRecord(
                        id=0,
                        event_id=event_id,
                        session_id=session_id,
                        source=source,
                        event_type=event_type,
                        state=AgentState.RUNNING.value,
                        severity=severity,
                        voice_brief=voice_brief_in if isinstance(voice_brief_in, str) else "",
                        summary=summary if isinstance(summary, str) else None,
                        metrics=metrics if isinstance(metrics, dict) else {},
                        metadata=metadata if isinstance(metadata, dict) else {},
                        created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        created_at_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
                    ),
                    None,
                )

        # 对短时间窗内完全相同的 Antigravity 终态事件做幂等去重（兜底防范全局+工作区 Hook 双挂重复发卡）
        ag_dedupe_key: tuple[str, str, str, str, str] | None = None
        ag_dedupe_ts: float | None = None
        if (
            source == SourceKind.ANTIGRAVITY_HOOK.value
            and event_type in {"task_completed", "agent_error"}
            and not verified_codex_result
        ):
            ag_dedupe_key = (
                source,
                session_id,
                event_type,
                state.value,
                str(summary or "").strip(),
            )
            now_mono = time.monotonic()
            with self._lock:
                expired_keys = [
                    k
                    for k, (ts, _, _) in self._recent_ag_stop_events.items()
                    if now_mono - ts > self._ag_stop_dedupe_window_seconds
                ]
                for k in expired_keys:
                    self._recent_ag_stop_events.pop(k, None)
                cached = self._recent_ag_stop_events.get(ag_dedupe_key)
                if cached is not None:
                    _, prev_record, prev_msg_id = cached
                    if prev_record is not None:
                        return prev_record, prev_msg_id
                    return (
                        EventRecord(
                            id=0,
                            event_id=event_id,
                            session_id=session_id,
                            source=source,
                            event_type=event_type,
                            state=state.value,
                            severity=severity,
                            voice_brief=voice_brief_in if isinstance(voice_brief_in, str) else "",
                            summary=summary if isinstance(summary, str) else None,
                            metrics=metrics if isinstance(metrics, dict) else {},
                            metadata=metadata if isinstance(metadata, dict) else {},
                            created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            created_at_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
                        ),
                        None,
                    )
                self._recent_ag_stop_events[ag_dedupe_key] = (now_mono, None, None)
                ag_dedupe_ts = now_mono

        try:
            dual_payload = self._info_generator.generate_for_event(
                event_id=event_id,
                session_id=session_id,
                source=source,
                event_type=event_type,
                state=state,
                severity=severity,
                voice_brief=voice_brief_in if isinstance(voice_brief_in, str) else None,
                summary=summary if isinstance(summary, str) else None,
                metrics=metrics if isinstance(metrics, dict) else None,
                metadata=metadata if isinstance(metadata, dict) else None,
                verified_codex_result=verified_codex_result,
            )

            record = self._storage.append_event(
                {
                    "event_id": event_id,
                    "session_id": session_id,
                    "source": source,
                    "event_type": event_type,
                    "state": state.value,
                    "severity": severity,
                    "voice_brief": dual_payload.voice_brief,
                    "summary": summary,
                    "metrics": metrics,
                    "metadata": metadata,
                }
            )
        except Exception:
            if ag_dedupe_key is not None and ag_dedupe_ts is not None:
                with self._lock:
                    cur = self._recent_ag_stop_events.get(ag_dedupe_key)
                    if cur is not None and cur[0] == ag_dedupe_ts and cur[1] is None:
                        self._recent_ag_stop_events.pop(ag_dedupe_key, None)
            raise

        with self._lock:
            channel = self._channel
            event_starting_cb = self._on_task_event_starting
            event_dispatched_cb = self._on_task_event_dispatched

        # 允许接入层显式声明“只落盘审计、不推送卡片”的中间态事件
        # （例如 DeepSeek Harness adapter 的 session_started / progress 事件），
        # 避免与任务总线或原生完成监听产生重复推卡；终态事件默认不携带此标记。
        suppress_event_card = isinstance(metadata, dict) and metadata.get("suppress_card") is True
        # Antigravity 与 DeepSeek Harness 的任务终态事件统一走 task_result 交互，
        # 并在成功后调用 task_launcher 登记持久化续聊映射（feishu_card_sessions）。
        is_task_lifecycle_event = is_task_result_event(source, event_type)
        if is_task_lifecycle_event and event_starting_cb is not None:
            try:
                event_starting_cb(session_id)
            except Exception:
                pass

        sent_message_id: str | None = None
        if not suppress_event_card and channel is not None and channel.is_connected:
            try:
                raw_attachments = raw_event.get("attachments")
                pending_files: list[ValidatedAttachment] = []
                if isinstance(raw_attachments, list) and raw_attachments:
                    meta_dict = metadata if isinstance(metadata, dict) else {}
                    (
                        embedded_images,
                        attachment_notes,
                        pending_files,
                        _,
                    ) = self._prepare_card_attachments(
                        raw_attachments,
                        allowed_roots=self._extract_allowed_roots(meta_dict),
                        trusted_roots=self._trusted_roots(raw_event, meta_dict, source),
                        channel=channel,
                    )
                    if embedded_images or attachment_notes:
                        dual_payload = self._with_card_attachments(
                            dual_payload,
                            embedded_images=embedded_images,
                            attachment_notes=attachment_notes,
                        )
                if pending_files:
                    self._dispatch_pending_files(pending_files, channel)
                delivery = channel.send_event_card(dual_payload)
                if delivery.ok and delivery.message_id:
                    sent_message_id = delivery.message_id
            except Exception:
                pass

        if ag_dedupe_key is not None and ag_dedupe_ts is not None:
            with self._lock:
                cur = self._recent_ag_stop_events.get(ag_dedupe_key)
                if cur is not None and cur[0] == ag_dedupe_ts:
                    self._recent_ag_stop_events[ag_dedupe_key] = (
                        ag_dedupe_ts,
                        record,
                        sent_message_id,
                    )

        if is_task_lifecycle_event and event_dispatched_cb is not None:
            try:
                event_dispatched_cb(record, sent_message_id)
            except Exception:
                pass

        return record, sent_message_id

    def _trusted_roots(
        self, frame: dict[str, Any], details: dict[str, Any], source: str,
    ) -> list[Path]:
        """身份冲突或缺少网关策略时禁止上传。"""
        if self._agent_registry is None:
            return []
        outer = frame.get("agent_id", "")
        inner = details.get("agent_id", "")
        if not isinstance(outer, str) or not isinstance(inner, str):
            return []
        if outer and inner and outer.strip() != inner.strip():
            return []
        return self._agent_registry.attachment_roots((outer or inner).strip(), source)

    @staticmethod
    def _extract_allowed_roots(payload: dict[str, Any]) -> list[str]:
        """从 context / metadata / 请求体中提取去重后的合法根目录白名单。"""
        roots: list[str] = []
        raw_roots = payload.get("allowed_roots")
        if isinstance(raw_roots, list):
            for item in raw_roots:
                if isinstance(item, str) and item.strip() and item.strip() not in roots:
                    roots.append(item.strip())
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip() and cwd.strip() not in roots:
            roots.append(cwd.strip())
        return roots

    @staticmethod
    def _with_card_attachments(
        payload: DualLayerPayload,
        *,
        embedded_images: tuple[tuple[str, str], ...],
        attachment_notes: tuple[str, ...],
    ) -> DualLayerPayload:
        if not embedded_images and not attachment_notes:
            return payload
        new_card = replace(
            payload.card_payload,
            embedded_images=embedded_images,
            attachment_notes=attachment_notes,
        )
        return replace(payload, card_payload=new_card)

    def _prepare_card_attachments(
        self,
        raw_attachments: Any,
        *,
        allowed_roots: list[str],
        trusted_roots: list[Path],
        channel: InteractionChannel | None,
    ) -> tuple[
        tuple[tuple[str, str], ...],
        tuple[str, ...],
        list[ValidatedAttachment],
        AttachmentAuditResult | None,
    ]:
        if not isinstance(raw_attachments, list) or not raw_attachments:
            return (), (), [], None

        audit = validate_attachments(
            raw_attachments,
            privacy_mode=self._info_generator._privacy_mode,
            allowed_roots=allowed_roots,
            trusted_roots=trusted_roots,
        )
        embedded_images: list[tuple[str, str]] = []
        notes: list[str] = []
        pending_files: list[ValidatedAttachment] = []

        for att in audit.accepted:
            if att.kind == "image" and channel is not None and channel.is_connected:
                upload = channel.upload_image(att.path)
                if upload.ok and upload.media_key:
                    alt = att.caption or att.display_name
                    embedded_images.append((upload.media_key, alt))
                    notes.append(f"🖼️ 已附带图片：{att.display_name}")
                else:
                    notes.append(
                        f"⚠️ 图片 {att.display_name} 上传失败：{upload.error or '未知错误'}"
                    )
            elif att.kind == "file":
                pending_files.append(att)
                notes.append(f"📎 附带文件：{att.display_name}")

        for rej in audit.rejected:
            notes.append(f"🛡️ 已拦截附件 {rej.display_name}：{rej.reason}")

        return tuple(embedded_images), tuple(notes), pending_files, audit

    @staticmethod
    def _dispatch_pending_files(
        pending_files: list[ValidatedAttachment],
        channel: InteractionChannel | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        sent: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        if channel is None or not channel.is_connected:
            for att in pending_files:
                failed.append(
                    {
                        "name": att.display_name,
                        "kind": att.kind,
                        "error": "channel_disconnected",
                    }
                )
            return sent, failed

        for att in pending_files:
            delivery = channel.send_file(att.path, display_name=att.display_name)
            if delivery.ok:
                sent.append(
                    {
                        "name": att.display_name,
                        "kind": att.kind,
                        "size_bytes": att.size_bytes,
                        "message_id": delivery.message_id,
                    }
                )
            else:
                failed.append(
                    {
                        "name": att.display_name,
                        "kind": att.kind,
                        "error": delivery.error or "send_file_failed",
                    }
                )
        return sent, failed

    def send_artifacts(self, raw_payload: dict[str, Any]) -> dict[str, Any]:
        """主动向移动通道推送经过安全审计的图片与文件结果。"""
        if not isinstance(raw_payload, dict):
            raise ValueError("附件推送请求体必须为 JSON 对象")

        raw_attachments = raw_payload.get("attachments")
        if raw_attachments is None:
            raw_attachments = raw_payload.get("paths")
        if not isinstance(raw_attachments, list) or not raw_attachments:
            raise ValueError("attachments 必须为非空列表")

        session_id = str(raw_payload.get("session_id") or "default").strip() or "default"
        source = str(raw_payload.get("source") or SourceKind.MCP_SERVER.value).strip()
        raw_caption = raw_payload.get("caption")
        caption = (
            raw_caption.strip()[:200]
            if isinstance(raw_caption, str) and raw_caption.strip()
            else None
        )
        allowed_roots = self._extract_allowed_roots(raw_payload)

        audit = validate_attachments(
            raw_attachments,
            privacy_mode=self._info_generator._privacy_mode,
            allowed_roots=allowed_roots,
            trusted_roots=self._trusted_roots(raw_payload, raw_payload, source),
        )
        rejected_list = [
            {
                "name": rej.display_name,
                "reason_code": rej.reason_code,
                "reason": rej.reason,
            }
            for rej in audit.rejected
        ]

        with self._lock:
            channel = self._channel

        sent_list: list[dict[str, Any]] = []
        failed_list: list[dict[str, Any]] = []

        if channel is None or not channel.is_connected:
            for att in audit.accepted:
                failed_list.append(
                    {
                        "name": att.display_name,
                        "kind": att.kind,
                        "error": "channel_disconnected",
                    }
                )
        else:
            for att in audit.accepted:
                if att.kind == "image":
                    delivery = channel.send_image(
                        att.path, caption=att.caption or caption
                    )
                else:
                    delivery = channel.send_file(
                        att.path, display_name=att.display_name
                    )

                if delivery.ok:
                    sent_list.append(
                        {
                            "name": att.display_name,
                            "kind": att.kind,
                            "size_bytes": att.size_bytes,
                            "message_id": delivery.message_id,
                        }
                    )
                else:
                    failed_list.append(
                        {
                            "name": att.display_name,
                            "kind": att.kind,
                            "error": delivery.error or "artifact_send_failed",
                        }
                    )

        brief_raw = (
            f"已推送 {len(sent_list)} 个结果附件"
            + (f"（拦截 {len(rejected_list)} 个）" if rejected_list else "。")
            if sent_list
            else f"附件推送未发出（拦截 {len(rejected_list)}，失败 {len(failed_list)}）。"
        )
        voice_brief = clamp_voice_brief(
            brief_raw, self._info_generator._max_chars
        )
        audit_summary = (
            f"主动附件推送：成功 {[s['name'] for s in sent_list]}，"
            f"拦截 {[r['name'] for r in rejected_list]}，"
            f"失败 {[f['name'] for f in failed_list]}"
        )[:500]
        artifact_metadata: dict[str, Any] = {
            "sent_count": len(sent_list),
            "rejected_count": len(rejected_list),
            "failed_count": len(failed_list),
        }
        raw_agent_id = raw_payload.get("agent_id")
        if isinstance(raw_agent_id, str) and raw_agent_id.strip():
            artifact_metadata["agent_id"] = raw_agent_id.strip()
        self._storage.append_event(
            {
                "event_id": f"evt_art_{uuid.uuid4().hex[:12]}",
                "session_id": session_id,
                "source": source,
                "event_type": "progress_update",
                "state": AgentState.RUNNING.value,
                "severity": "info" if not failed_list else "warning",
                "voice_brief": voice_brief,
                "summary": audit_summary,
                "metadata": artifact_metadata,
            }
        )

        return {
            "ok": len(sent_list) > 0 and len(failed_list) == 0,
            "sent": sent_list,
            "rejected": rejected_list,
            "failed": failed_list,
        }

    def diagnose_and_request_approval(
        self,
        raw_payload: dict[str, Any],
        *,
        submit_approval: bool = True,
        wait: bool = True,
    ) -> dict[str, Any]:
        """对探针崩溃日志执行脱敏诊断、生成修复预案与 PlanHash，并发起 L3 审批。"""
        if not isinstance(raw_payload, dict):
            raise ValueError("诊断请求体必须为 JSON 对象")

        session_id = str(raw_payload.get("session_id") or "default").strip() or "default"
        source = str(raw_payload.get("source") or SourceKind.CLI_PROBE.value).strip()
        experiment_name = (
            str(raw_payload.get("experiment_name") or "experiment").strip() or "experiment"
        )
        raw_exit_code = raw_payload.get("exit_code", 1)
        if isinstance(raw_exit_code, bool) or not isinstance(raw_exit_code, int):
            raise ValueError(f"exit_code 必须为整数: {raw_exit_code!r}")

        raw_tail = raw_payload.get("tail_lines")
        if raw_tail is None:
            tail_lines: list[str] = []
        elif isinstance(raw_tail, list):
            tail_lines = [str(item) for item in raw_tail][-50:]
        else:
            raise ValueError("tail_lines 必须为字符串数组")

        fatal_reason = raw_payload.get("fatal_reason")
        if fatal_reason is not None and not isinstance(fatal_reason, str):
            raise ValueError("fatal_reason 必须为字符串或 null")

        command_preview = str(raw_payload.get("command_preview") or "")
        cwd = raw_payload.get("cwd") if isinstance(raw_payload.get("cwd"), str) else None
        host = raw_payload.get("host") if isinstance(raw_payload.get("host"), str) else None

        timeout_seconds = raw_payload.get("timeout_seconds")
        if timeout_seconds is None:
            timeout_seconds = self._approval_config.default_timeout_seconds
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not (1 <= timeout_seconds <= 86400)
        ):
            raise ValueError(f"timeout_seconds 必须为 1..86400 整数: {timeout_seconds!r}")

        plan = CrashDiagnoser().diagnose(
            session_id=session_id,
            experiment_name=experiment_name,
            exit_code=raw_exit_code,
            tail_lines=tail_lines,
            fatal_reason=fatal_reason,
            command_preview=command_preview,
            cwd=cwd,
        )

        response: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "diagnosis_id": plan.diagnosis_id,
            "session_id": plan.session_id,
            "experiment_name": plan.experiment_name,
            "fatal_reason": plan.fatal_reason,
            "exit_code": plan.exit_code,
            "voice_brief": plan.voice_brief,
            "options": list(plan.options),
            "plan_hash": plan.plan_hash,
            "sanitized_tail_log": plan.sanitized_tail_log,
        }

        if not submit_approval:
            return response

        approval_request_id = f"apr_{plan.diagnosis_id}"
        preview_tail = "\n".join(
            ln for ln in plan.sanitized_tail_log.splitlines() if ln.strip()
        )[-350:]
        command_summary = (
            f"[{plan.fatal_reason}] 实验 {plan.experiment_name} 异常退出 (exit_code={plan.exit_code})\n"
            f"{preview_tail}"
        ).strip()[:500]
        context: dict[str, Any] = {
            "command_preview": command_summary,
            "options": list(plan.options),
        }
        if plan.cwd:
            context["cwd"] = plan.cwd
        if host and host.strip():
            context["host"] = host.strip()[:255]

        decision = self.submit_approval_request(
            {
                "request_id": approval_request_id,
                "session_id": plan.session_id,
                "source": source,
                "tool_name": plan.tool_name,
                "tool_input": plan.tool_input,
                "plan_hash": plan.plan_hash,
                "risk_level": RiskLevel.L3.value,
                "timeout_seconds": timeout_seconds,
                "fail_closed": True,
                "voice_brief": plan.voice_brief,
                "context": context,
            },
            wait=wait,
        )
        response["approval_request_id"] = approval_request_id
        response["decision"] = decision
        return response
