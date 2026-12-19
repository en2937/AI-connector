"""转发已绑定会话及显式启用的授权工作区内的 Codex 桌面异步问题。"""

from __future__ import annotations

import hmac
import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ai_connector.gateway.agent_registry import AgentPolicyError
from ai_connector.gateway.agent_task_manager import AgentTaskError, AgentTaskManager
from ai_connector.gateway.approval_engine import ApprovalEngine
from ai_connector.codex.codex_app_server import CodexAppServer, CodexConnectionLost, CodexRPCError
from ai_connector.gateway.sanitizer import redact_path, redact_secrets
from ai_connector.jcs import compute_approval_plan_hash, compute_plan_hash_hex
from ai_connector.protocol import DecisionReasonCode
from ai_connector.storage import AgentTaskRecord

_LOG = logging.getLogger(__name__)
_POLL_SECONDS = 1.0
# 飞书可能比桌面的下一次工具调用更快。只给仍在运行且外部不可见的轮次留出接收时间。
_WAIT_GRACE_SECONDS = 30.0
_SENSITIVE = re.compile(
    r"密码|口令|验证码|密钥|私钥|助记词|动态码|恢复码|"
    r"\b(?:password|passphrase|passcode|otp|verification code|private key|api[ _-]?key|"
    r"access[ _-]?token|secret|recovery code|seed phrase)\b", re.I,
)


@dataclass(frozen=True)
class Questions:
    thread: str
    turn: str
    item: str
    timestamp_ms: int
    prompts: tuple[tuple[str, tuple[str, ...]], ...]

    @property
    def key(self) -> str:
        """绑定整组问题，桌面更换题目后，旧答案不可用于新题。"""
        payload = [self.thread, self.turn, self.item, [[q, list(opts)] for q, opts in self.prompts]]
        return compute_plan_hash_hex(payload)


@dataclass(frozen=True)
class _Target:
    """只在内存中绑定问题的归属，发现桌面问题时不创建任务或登记结果卡。"""

    session_id: str
    operator_id: str
    workspace_path: str
    discovered: bool = False


@dataclass
class _Pending:
    batch: Questions
    target: _Target
    deadline: float
    unfinished: bool
    answers: list[str] = field(default_factory=list)
    request_id: str = ""
    plan_hash: str = ""
    waiting: bool = False
    delivered: bool = False
    ready_at: float | None = None


def _safe_text(value: Any, limit: int) -> bool:
    """不把密钥、口令类问题或可能截断的选项作为可点击答案。"""
    return (isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip()) and "```" not in value
            and "\x00" not in value and not _SENSITIVE.search(value)
            and redact_path(redact_secrets(value)) == value)


def latest_questions(thread_id: str, turn: dict[str, Any]) -> Questions | None:
    """异步消息不是待答的 RPC。后续真人输入、取消、失败和新问题均覆盖先前的问题。"""
    status = turn.get("status")
    if status not in {"completed", "inProgress", "interrupted"}:
        return None
    if status == "interrupted" and turn.get("completedAt") is not None:
        return None
    turn_id = turn.get("id")
    if not isinstance(turn_id, str) or not turn_id:
        return None
    for item in reversed(turn.get("items") or []):
        if not isinstance(item, dict) or item.get("type") == "userMessage":
            return None
        if item.get("type") != "agentMessage" or item.get("delivery") != "async" or not item.get("questions"):
            continue
        questions, item_id = item["questions"], item.get("id")
        stamp = item.get("completedAtMs") or item.get("startedAtMs")
        if (not isinstance(item_id, str) or not item_id or len(item_id) > 256
                or type(stamp) is not int or not isinstance(questions, list) or not 1 <= len(questions) <= 8):
            return None
        prompts = []
        for q in questions:
            if not isinstance(q, dict) or q.get("isSecret") or q.get("is_secret") or q.get("secret"):
                return None
            title, options = q.get("title"), q.get("options", [])
            if (not _safe_text(title, 350) or not isinstance(options, list) or len(options) > 8
                    or not all(_safe_text(opt, 200) for opt in options)
                    or len({opt.strip() for opt in options}) != len(options)):
                return None
            prompts.append((title, tuple(options)))
        return Questions(thread_id, turn_id, item_id, stamp, tuple(prompts))
    return None


def _latest(client: CodexAppServer, thread: str) -> dict[str, Any]:
    """摘要视图会丢失 questions，只读取最后一轮并延迟读取图片。"""
    turns = client.call("thread/turns/list", {
        "threadId": thread, "itemsView": "full", "limit": 1, "deferImages": True,
    })["data"]
    return turns[0] if turns else {}


def _desktop_main(meta: dict[str, Any]) -> bool:
    """只识别桌面主会话，索引可能不含 threadSource，读取详情时另行核对。"""
    return (meta.get("source") == "vscode" and meta.get("originator") == "Codex Desktop"
            and not meta.get("ephemeral") and not meta.get("archived")
            and not meta.get("parentThreadId") and not meta.get("attachedToThreadId")
            and meta.get("threadSource") in (None, "user"))


class DesktopQuestions:
    """独立只读观察连接，等待飞书时不占用任务 Worker，也不接管线程。"""

    def __init__(self, manager: AgentTaskManager, engine: ApprovalEngine, timeout: int,
                 command: list[str], stop: threading.Event, verify: Callable[..., None]) -> None:
        self._manager = manager
        self._storage = manager.storage
        self._engine = engine
        self._timeout = timeout
        self._command = command
        self._stop = stop
        self._verify = verify
        agent = manager.registry.require_codex_launch()
        operators = manager.registry.allowed_operator_ids
        self._workspace_owner = (next(iter(operators)) if len(operators) == 1
                                 and "codex_workspace_questions" in agent.capabilities else None)
        self._pending: dict[str, _Pending] = {}
        self._changed = threading.Condition()
        self._last_update: dict[str, float] = {}
        self._started_ms = int(time.time() * 1000)
        self.worker = threading.Thread(target=self._run, name="codex-desktop-questions", daemon=True)

    def wait_for_answer(self, body: dict[str, Any]) -> dict[str, Any]:
        """只等待监听器已核验的当前题组，不占用任务 Worker，不从历史决策重放。"""
        thread, title = body.get("thread_id"), body.get("question")
        if (set(body) != {"thread_id", "workspace_path", "question"}
                or not isinstance(thread, str) or str(uuid.UUID(thread)) != thread
                or not _safe_text(title, 350) or not isinstance(body["workspace_path"], str)
                or len(body["workspace_path"]) > 1024):
            raise AgentTaskError("invalid_request", "需要当前线程、工作区和第一题完整标题")
        registry = self._manager.registry
        workspace = registry.validate_workspace(registry.require_codex_launch(), body["workspace_path"])
        with self._changed:
            # 工具调用可能早于首次扫描。绑定对象后，即使同一线程再次提出相同问题也不能换组。
            self._changed.wait_for(lambda: thread in self._pending or self._stop.is_set(), timeout=10)
            pending = self._pending.get(thread)
            if (not pending or not pending.unfinished or self._stop.is_set()
                    or Path(workspace) != Path(pending.target.workspace_path)
                    or title != pending.batch.prompts[0][0]):
                raise AgentTaskError("codex_question_unavailable", "未匹配当前轮次的飞书问题", http_status=409)
            if pending.waiting:
                raise AgentTaskError("codex_question_busy", "已有等待者", http_status=409)
            pending.waiting = True
            try:
                self._changed.wait_for(
                    lambda: self._pending.get(thread) is not pending or not pending.unfinished or self._stop.is_set(),
                    timeout=max(0, pending.deadline - time.time()),
                )
                if not pending.delivered:
                    raise AgentTaskError("codex_question_closed", "等待结束，未取得有效回答", http_status=409)
                return {"thread_id": thread, "turn_id": pending.batch.turn, "answers": list(pending.answers)}
            finally:
                pending.waiting = False

    def _run(self) -> None:
        """连接丢失时作废在途题目，重连不重复发卡。"""
        while not self._stop.is_set():
            try:
                if not self._engine.can_display_questions() or (
                    not self._workspace_owner and not self._storage.codex_question_owners()
                ):
                    self._stop.wait(_POLL_SECONDS)
                    continue
                with CodexAppServer(self._command, Path.cwd(), self._stop) as client:
                    while not self._stop.is_set() and self._engine.can_display_questions():
                        self._poll(client)
                        self._stop.wait(_POLL_SECONDS)
            except Exception as exc:
                if not self._stop.is_set():
                    _LOG.warning("Codex 桌面问题监听重新连接（%s）", type(exc).__name__)
            finally:
                for thread in list(self._pending):
                    self._cancel(thread)
            self._stop.wait(2)

    def _workspace_targets(self, client: CodexAppServer) -> Iterator[tuple[_Target, float]]:
        """按更新时间分页，只检查仍可能有新问题的桌面索引，先过滤目录再读会话。"""
        if not self._workspace_owner:
            return
        agent = self._manager.registry.require_codex_launch()
        cutoff = max(self._started_ms / 1000, time.time() - self._timeout) - 1
        params = {"sourceKinds": ["vscode"], "sortKey": "updated_at", "useStateDbOnly": True,
                  "archived": False, "limit": 50}
        cursors = set()
        while not self._stop.is_set():
            result = client.call("thread/list", params)
            for meta in result["data"]:
                updated = meta.get("updatedAt")
                if type(updated) not in (int, float) or not math.isfinite(updated):
                    continue
                if updated < cutoff:
                    return
                thread = meta.get("id")
                if not isinstance(thread, str) or not _desktop_main(meta):
                    continue
                try:
                    if str(uuid.UUID(thread)) != thread or not self._storage.codex_workspace_question_allowed(
                        thread, self._workspace_owner
                    ):
                        continue
                    workspace = self._manager.registry.validate_workspace(agent, meta.get("cwd"))
                except (ValueError, OSError, AgentPolicyError):
                    continue
                yield _Target(thread, self._workspace_owner, workspace, discovered=True), updated
            cursor = result.get("nextCursor")
            if not cursor or cursor in cursors:
                return
            cursors.add(cursor)
            params = {**params, "cursor": cursor}

    def _targets(self, client: CodexAppServer) -> Iterator[tuple[_Target, float | None]]:
        """既有绑定拥有优先权，归属冲突或已失效的绑定不可经工作区发现绕过。"""
        owners = self._storage.codex_question_owners()
        ids = [sid for sid, task in owners.items()
               if task.operator_id in self._manager.registry.allowed_operator_ids]
        for offset in range(0, len(ids), 50):
            batch = ids[offset:offset + 50]
            threads = client.call("thread/list", {
                "includedThreadIds": batch, "useStateDbOnly": True, "limit": len(batch),
            })["data"]
            for meta in threads:
                thread = meta.get("id")
                if thread in batch:
                    owner = owners[thread]
                    yield _Target(thread, owner.operator_id, owner.workspace_path), meta.get("updatedAt")
        yield from self._workspace_targets(client)

    def _poll(self, client: CodexAppServer) -> None:
        seen = set()
        for target, updated in self._targets(client):
            thread = target.session_id
            if thread in seen:
                continue
            seen.add(thread)
            # 旧的空闲会话只核对索引，不反复读取整轮工具输出。
            if isinstance(updated, (int, float)) and thread not in self._pending:
                if updated + 1 < self._started_ms / 1000:
                    continue
                if self._last_update.get(thread) == updated and updated < time.time() - 4:
                    continue
            try:
                self._visit(client, target)
                if updated is not None:
                    self._last_update[thread] = updated
            except CodexConnectionLost:
                raise
            except Exception as exc:
                self._cancel(thread)
                _LOG.warning("跳过未核实的 Codex 桌面问题（%s）", type(exc).__name__)
        for thread in self._last_update.keys() - seen:
            self._last_update.pop(thread)
        for thread in self._pending.keys() - seen:
            self._cancel(thread)

    def _read(self, client: CodexAppServer, target: _Target) -> tuple[Questions | None, bool, bool]:
        """按注册表及当前真实工作区复核，拒绝子代理与已归档会话。"""
        thread = target.session_id
        self._manager.registry.validate_operator(target.operator_id)
        meta = client.call("thread/read", {"threadId": thread})["thread"]
        self._verify(target.workspace_path, meta, thread)
        if target.discovered and (not _desktop_main(meta) or meta.get("threadSource") != "user"):
            return None, False, False
        if meta.get("archived") or (isinstance(meta.get("source"), dict) and "subAgent" in meta["source"]):
            return None, False, False
        turn = _latest(client, thread)
        batch = latest_questions(thread, turn)
        if batch is None or batch.timestamp_ms > time.time() * 1000 + 1000:
            return None, False, False
        if client.call("thread/queue/list", {"threadId": thread})["data"]:
            return None, False, False
        # 独立连接常将桌面正在执行的轮次显示为 interrupted 且无完成时间。
        unfinished = turn.get("completedAt") is None and turn.get("status") in {"inProgress", "interrupted"}
        active = meta.get("status", {}).get("type") == "active" and unfinished
        return batch, active, unfinished

    def still_current(self, client: CodexAppServer, task: AgentTaskRecord, thread: str, key: str) -> bool:
        """排队期间可能已有桌面回答，真正写入前再核对一次。"""
        owner = self._storage.codex_question_owners().get(thread)
        if not self._engine.can_display_questions():
            return False
        if owner:
            if owner.operator_id != task.operator_id or owner.workspace_path != task.workspace_path:
                return False
        elif (task.operator_id != self._workspace_owner
              or not self._storage.codex_workspace_question_allowed(thread, task.operator_id)):
            return False
        target = _Target(thread, task.operator_id, task.workspace_path, discovered=owner is None)
        batch, _, _ = self._read(client, target)
        return bool(batch and batch.key == key)

    def _visit(self, client: CodexAppServer, target: _Target) -> None:
        thread = target.session_id
        batch, active, unfinished = self._read(client, target)
        pending = self._pending.get(thread)
        if pending and (batch != pending.batch or pending.target != target):
            self._cancel(thread)
            pending = None
        if batch is None or batch.timestamp_ms < self._started_ms:
            return
        if pending is None:
            deadline = batch.timestamp_ms / 1000 + self._timeout
            if time.time() >= deadline:
                return
            pending = _Pending(batch, target, deadline, unfinished)
            self._ask(pending)
            return
        if pending.unfinished and not unfinished:
            with self._changed:
                pending.unfinished = False
                self._changed.notify_all()
        if time.time() >= pending.deadline:
            self._cancel(thread, expired=True)
            return
        if pending.ready_at is not None:
            self._deliver(client, pending, active)
            return
        stored = self._storage.get_approval(pending.request_id)
        if not stored or not stored.decision:
            return
        decision = stored.decision
        if (decision.fail_closed_triggered or decision.decided_by != "human_mobile"
                or decision.behavior != "allow" or decision.reason_code != "human_approved"
                or decision.request_id != pending.request_id or decision.session_id != thread
                or not hmac.compare_digest(decision.plan_hash, pending.plan_hash)):
            self._cancel(thread)
            return
        options = batch.prompts[len(pending.answers)][1]
        answer = decision.selected_option
        if answer is not None and answer not in options:
            self._cancel(thread)
            return
        if answer is None:
            answer = (decision.instruction or "").strip()
        if not answer or len(answer) > 500 or redact_secrets(answer) != answer:
            self._cancel(thread)
            return
        pending.answers.append(answer)
        if len(pending.answers) < len(batch.prompts):
            self._ask(pending)
            return
        pending.ready_at = time.monotonic()
        self._deliver(client, pending, active)

    def _deliver(self, client: CodexAppServer, pending: _Pending, active: bool) -> None:
        """在同一把锁下选择唯一收件方，网络写入时不持锁。"""
        thread = pending.batch.thread
        if self._stop.is_set() or not self._engine.can_display_questions():
            self._cancel(thread)
            return
        with self._changed:
            if pending.waiting and pending.unfinished:
                pending.delivered = True
            elif (pending.unfinished and not active and pending.ready_at is not None
                  and time.monotonic() - pending.ready_at < _WAIT_GRACE_SECONDS):
                return
            self._pending.pop(thread)
            self._changed.notify_all()
        if not pending.delivered:
            self._submit(client, pending, active)

    def _ask(self, pending: _Pending) -> None:
        """复用已鉴权的问题卡及封签。逐题确认，单次超时窗口不因题数延长。"""
        target = pending.target
        batch, index = pending.batch, len(pending.answers)
        request_id = f"apr_codex_async_{batch.key}_{index}"
        if self._storage.get_approval(request_id):
            if index:
                self._cancel(batch.thread)
            return
        title, labels = batch.prompts[index]
        options = list(labels)
        preview = f"（{index + 1}/{len(batch.prompts)}）{title}" if len(batch.prompts) > 1 else title
        sealed = {"threadId": batch.thread, "turnId": batch.turn, "itemId": batch.item,
                  "question_id": str(index), "question": title, "batch": batch.key, "operator_id": target.operator_id}
        pending.request_id = request_id
        pending.plan_hash = compute_approval_plan_hash(
            tool_name="ask_user_question", tool_input=sealed, session_id=batch.thread,
            cwd=target.workspace_path, options=options,
        )
        timeout = math.ceil(pending.deadline - time.time())
        if timeout < 1:
            self._cancel(batch.thread, expired=True)
            return
        with self._changed:
            self._pending[batch.thread] = pending
            self._changed.notify_all()
        project = Path(target.workspace_path).name
        brief = f"【{project}】需要你选择" if _safe_text(project, 30) else "Codex 需要你回答问题"
        self._engine.submit_approval_request({
            "request_id": request_id, "session_id": batch.thread, "source": "codex_app_server",
            "tool_name": "ask_user_question", "tool_input": sealed, "risk_level": "L3",
            "voice_brief": brief,
            "context": {"agent_id": "codex", "operator_id": target.operator_id, "cwd": target.workspace_path,
                        "interaction_kind": "ask_question", "options": options, "command_preview": preview},
            "timeout_seconds": min(timeout, self._timeout), "plan_hash": pending.plan_hash, "fail_closed": True,
        }, wait=False)

    def _cancel(self, thread: str, *, expired: bool = False) -> None:
        """已有本地输入或连接丢失时，撤销尚未回答的远程卡片。"""
        with self._changed:
            pending = self._pending.pop(thread, None)
            self._changed.notify_all()
        if not pending:
            return
        stored = self._storage.get_approval(pending.request_id)
        if stored and not stored.decision:
            reason = (DecisionReasonCode.TIMEOUT_FAIL_CLOSED if expired
                      else DecisionReasonCode.GATEWAY_ERROR_FAIL_CLOSED)
            result = self._engine.resolve_decision(
                pending.request_id, plan_hash=pending.plan_hash, behavior="deny", reason_code=reason.value,
                decided_by="fail_closed_guard", fail_closed_triggered=True,
            )
            self._engine._try_refresh_card(result.card_message_id, result.refreshed_payload)

    def _submit(self, client: CodexAppServer, pending: _Pending, active: bool) -> None:
        """只提交真人选中的内容。已受理或回执不明时不改道重发。"""
        batch = pending.batch
        text = "飞书对上一组问题的回答：\n" + "\n".join(
            f"{i}. {answer}" for i, answer in enumerate(pending.answers, 1)
        )
        if len(text) > 4000:
            _LOG.warning("Codex 多题回答超出续聊长度上限，未发送截断答案")
            return
        if active:
            try:
                response = client.call("turn/steer", {
                    "threadId": batch.thread, "expectedTurnId": batch.turn,
                    "clientUserMessageId": str(uuid.uuid5(uuid.NAMESPACE_URL, batch.key)),
                    "input": [{"type": "text", "text": text, "text_elements": []}],
                })
            except CodexRPCError as exc:
                if exc.code != -32600 or "thread not found" not in str(exc).lower():
                    raise
            else:
                if response.get("turnId") != batch.turn:
                    _LOG.warning("Codex 桌面答复的轮次回执不明，已停止重投")
                return
        # 独立 stdio 连接通常只看得到 notLoaded。复用现有任务的持久化、串行与结果投影。
        self._manager.delegate_task({
            "to_agent": "codex", "operator_id": pending.target.operator_id,
            "workspace_path": pending.target.workspace_path,
            "instruction": text, "client_request_id": f"codex-answer:{batch.key}",
            "metadata": {"suppress_created_card": True},
        }, codex_thread=batch.thread, codex_answer_to=batch.key)
