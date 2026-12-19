"""在原生请求所属连接上桥接审批与提问。"""

from __future__ import annotations

import hmac
import logging
import math
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ai_connector.gateway.approval_engine import ApprovalEngine
from ai_connector.codex.codex_app_server import CodexAppServer
from ai_connector.gateway.sanitizer import redact_secrets
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.protocol import DecisionReasonCode
from ai_connector.storage import AgentTaskRecord, DecisionRecord, SQLiteStorage

_LOG = logging.getLogger(__name__)
_COMMAND = "item/commandExecution/requestApproval"
_QUESTION = "item/tool/requestUserInput"
_HUMAN = {"human_cli", "human_mobile", "human_hardware"}


class CodexInteractions:
    """将精确的命令或原生问题交给既有 L3 决策引擎。"""

    def __init__(self, engine: ApprovalEngine, storage: SQLiteStorage, timeout_seconds: int,
                 stop: threading.Event) -> None:
        self._engine = engine
        self._storage = storage
        self._timeout_seconds = timeout_seconds
        self._stop = stop

    def dispatch(
        self, client: CodexAppServer, frame: dict[str, Any], task: AgentTaskRecord,
        thread_id: str, turn_id: str | None, *, commands: bool, questions: bool,
    ) -> None:
        request_id = frame["id"]
        if not client.has_server_request(request_id):
            return
        try:
            params = frame.get("params")
            if (turn_id and isinstance(params, dict) and params.get("threadId") == thread_id
                    and params.get("turnId") == turn_id and isinstance(params.get("itemId"), str)
                    and params["itemId"]):
                sealed = {**params, "connection_id": client.connection_id, "rpc_id": request_id}
                deadline = time.monotonic() + self._timeout_seconds
                deadline = min(deadline, time.monotonic() + (task.deadline_at_ms / 1000 - time.time()))
                if frame["method"] == _COMMAND and commands:
                    result = self._command(client, task, sealed, deadline)
                elif frame["method"] == _QUESTION and questions:
                    auto_ms = params.get("autoResolutionMs")
                    if type(auto_ms) is int:
                        deadline = min(deadline, time.monotonic() + auto_ms / 1000)
                    result = self._questions(client, task, sealed, deadline)
                else:
                    result = None
                if result is not None and time.monotonic() < deadline and self._engine.channel_connected():
                    current = self._storage.get_agent_task(task.task_id)
                    if current is not None and current.status == "running":
                        client.reply_server_request(request_id, result=result)
                        return
        except Exception as exc:
            _LOG.warning("Codex 原生请求已关闭（%s）", type(exc).__name__)
        client.refuse_server_request(frame)

    def _command(self, client: CodexAppServer, task: AgentTaskRecord, sealed: dict[str, Any], deadline: float) -> dict | None:
        command, cwd, decisions = sealed.get("command"), sealed.get("cwd"), sealed.get("availableDecisions")
        if (sealed.get("kind", "command") != "command" or sealed.get("approvalId") is not None
                or sealed.get("networkApprovalContext") is not None or sealed.get("additionalPermissions") is not None
                or not isinstance(command, str) or not command.strip() or not isinstance(cwd, str)
                or not Path(cwd).is_absolute() or not Path(cwd).resolve().is_relative_to(Path(task.workspace_path))
                or (decisions is not None and (not isinstance(decisions, list) or "accept" not in decisions))):
            return None
        decision = self._ask(client, task, "run_command", sealed, {"cwd": cwd}, deadline)
        if decision is None or decision.fail_closed_triggered or decision.decided_by not in _HUMAN:
            return None
        if decision.behavior == "allow" and decision.reason_code == "human_approved":
            return {"decision": "accept"}
        if decision.behavior == "deny" and decision.reason_code == "human_denied":
            return {"decision": "decline" if decisions is None or "decline" in decisions else "cancel"}
        return None

    def _questions(self, client: CodexAppServer, task: AgentTaskRecord, sealed: dict[str, Any], deadline: float) -> dict | None:
        questions = sealed.get("questions")
        if not isinstance(questions, list) or not 1 <= len(questions) <= 8:
            return None
        prompts = {}
        for question in questions:
            if not isinstance(question, dict):
                return None
            qid, text = question.get("id"), question.get("question")
            if (not isinstance(qid, str) or not qid or qid in prompts or not isinstance(text, str)
                    or not text.strip() or question.get("isSecret") is True):
                return None
            options = question.get("options") or []
            if not isinstance(options, list) or len(options) > 8:
                return None
            labels = [option.get("label") if isinstance(option, dict) else None for option in options]
            if any(not isinstance(label, str) or not label or len(label) > 200 or redact_secrets(label) != label
                   for label in labels) or len(set(labels)) != len(labels):
                return None
            prompts[qid] = text, labels, not labels or question.get("isOther") is True

        answers = {}
        for qid, (text, labels, accepts_text) in prompts.items():
            decision = self._ask(client, task, "ask_user_question", {**sealed, "question_id": qid, "question": text},
                                 {"interaction_kind": "ask_question", "options": labels,
                                  "command_preview": text[:500]}, deadline)
            if (decision is None or decision.fail_closed_triggered or decision.decided_by not in _HUMAN
                    or decision.behavior != "allow" or decision.reason_code != "human_approved"):
                return None
            if decision.selected_option is not None:
                if decision.selected_option not in labels:
                    return None
                answer = decision.selected_option
            else:
                answer = (decision.instruction or "").strip()
                if not answer or (not accepts_text and answer not in labels):
                    return None
            answers[qid] = {"answers": [answer]}
        return {"answers": answers}

    def _ask(self, client: CodexAppServer, task: AgentTaskRecord, name: str, sealed: dict[str, Any],
             context: dict[str, Any], deadline: float) -> DecisionRecord | None:
        timeout = math.ceil(deadline - time.monotonic())
        rpc_id = sealed["rpc_id"]
        if timeout < 1 or not client.has_server_request(rpc_id):
            return None
        context = {"cwd": task.workspace_path, "agent_id": "codex", "task_id": task.task_id,
                   "operator_id": task.operator_id, **context}
        request_id = f"apr_codex_{uuid.uuid4().hex}"
        plan_hash = compute_approval_plan_hash(tool_name=name, tool_input=sealed, session_id=sealed["threadId"],
                                               cwd=context["cwd"], options=context.get("options"))
        self._engine.submit_approval_request({
            "request_id": request_id, "session_id": sealed["threadId"], "source": "codex_app_server",
            "tool_name": name, "tool_input": sealed, "context": context, "risk_level": "L3",
            "timeout_seconds": timeout, "fail_closed": True, "plan_hash": plan_hash,
        }, wait=False)
        while time.monotonic() < deadline and client.has_server_request(rpc_id):
            current = self._storage.get_agent_task(task.task_id)
            if current is None or current.status != "running" or not self._engine.channel_connected():
                break
            stored = self._storage.get_approval(request_id)
            if stored is not None and stored.decision is not None:
                decision = stored.decision
                if decision.request_id == request_id and hmac.compare_digest(plan_hash, decision.plan_hash):
                    return decision
                return None
            self._stop.wait(0.1)
        reason = (DecisionReasonCode.TIMEOUT_FAIL_CLOSED if time.monotonic() >= deadline
                  else DecisionReasonCode.RELAY_DISCONNECTED_FAIL_CLOSED)
        result = self._engine.resolve_decision(request_id, plan_hash=plan_hash, behavior="deny",
                                               reason_code=reason.value, decided_by="fail_closed_guard",
                                               fail_closed_triggered=True)
        self._engine._try_refresh_card(result.card_message_id, result.refreshed_payload)
        return None
