"""将任务总线工作交给 Windows Codex App Server 并核对轮次。"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ai_connector.config import AgentConfig
from ai_connector.gateway.agent_adapters import AgentTaskAdapter
from ai_connector.gateway.agent_registry import AgentPolicyError
from ai_connector.gateway.agent_task_manager import AgentTaskError, AgentTaskManager
from ai_connector.gateway.approval_engine import ApprovalEngine
from ai_connector.codex.codex_app_server import CodexAppServer, CodexConnectionLost, CodexRPCError
from ai_connector.codex.codex_desktop_questions import DesktopQuestions
from ai_connector.codex.codex_interactions import CodexInteractions
from ai_connector.codex.codex_results import result_content, turn_event_id
from ai_connector.storage import AgentTaskRecord, CodexTaskDelivery, DuplicateRecordError


_LOG = logging.getLogger(__name__)
_TERMINAL_TURNS = {"completed", "failed", "interrupted"}
_SANDBOX = {"sandbox": "read-only", "approvalPolicy": "never"}
_DESKTOP_OPEN = getattr(os, "startfile", None)


def _message_id(task_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ai-connector:codex:{task_id}"))


def _can_continue(thread: dict[str, Any]) -> bool:
    """归档会话和后台子代理不提供远程续聊。"""
    source = thread.get("source")
    return not thread.get("archived") and not (isinstance(source, dict) and "subAgent" in source)


def _is_finished(client: CodexAppServer, thread_id: str, turn: dict[str, Any]) -> bool:
    """历史可把仍在执行的轮次临时显示为 interrupted，需核对完成凭据。"""
    return turn.get("status") in _TERMINAL_TURNS and (
        turn.get("completedAt") is not None or client.saw_completion(thread_id, turn["id"], turn["status"])
    )


def _answer(turn: dict[str, Any]) -> str:
    items = [item for item in turn.get("items", []) if item.get("type") == "agentMessage"
             and item.get("delivery") != "async"]
    final = [item for item in items if item.get("phase") == "final_answer"]
    return str((final or items or [{}])[-1].get("text") or "Codex 任务已完成。")


class CodexAppServerAdapter(AgentTaskAdapter):
    """由 Core Gateway 托管的 Codex 执行器，任务、回执与旧卡均可跨重启核对。"""

    def __init__(self, manager: AgentTaskManager, agent: AgentConfig, approval_engine: ApprovalEngine,
                 approval_timeout: int) -> None:
        self._manager = manager
        self._storage = manager.storage
        self._command = [agent.remote_launch.binary or "codex", *agent.remote_launch.args,
                         "app-server", "--listen", "stdio://"]
        self._parallelism = min(agent.remote_launch.max_concurrent_tasks, manager.delegation.max_concurrent_tasks)
        self._workspaces = [
            {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, path.as_uri())), "path": str(path), "title": path.name}
            for path in agent.workspace_roots
        ]
        self._stop = threading.Event()
        self._approval_engine = approval_engine
        self._interactions = CodexInteractions(approval_engine, self._storage, approval_timeout, self._stop)
        self._approve_commands = "codex_command_approval" in agent.capabilities
        self._plan_mode = "codex_plan" in agent.capabilities
        self._watch_questions = ("codex_desktop_questions" in agent.capabilities
                                 and not self._approve_commands and not self._plan_mode)
        self._approval_timeout = approval_timeout
        self._questions: DesktopQuestions | None = None
        self._hints: queue.Queue[tuple[str, str, str]] = queue.Queue(maxsize=32)
        self._hint_worker: threading.Thread | None = None
        self._supervisor: threading.Thread | None = None
        self._workers: dict[str, threading.Thread] = {}

    @property
    def agent_id(self) -> str:
        return "codex"

    @property
    def transport(self) -> str:
        return "app_server_stdio"

    def describe(self) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "transport": self.transport,
                "running": self._supervisor is not None and self._supervisor.is_alive(),
                "desktop_questions": self._questions is not None and self._questions.worker.is_alive()}

    def start(self) -> None:
        if self._supervisor is not None and self._supervisor.is_alive():
            return
        self._stop.clear()
        self._manager.register_agent(self.agent_id, metadata={"workspaces": self._workspaces})
        self._supervisor = threading.Thread(target=self._run, name="codex-task-supervisor", daemon=True)
        self._supervisor.start()
        self._hint_worker = threading.Thread(target=self._check_hints, name="codex-turn-hints", daemon=True)
        self._hint_worker.start()
        if self._watch_questions:
            self._questions = DesktopQuestions(self._manager, self._approval_engine, self._approval_timeout,
                                               self._command, self._stop, self._verify_workspace)
            self._manager.codex_question_wait_handler = self._questions.wait_for_answer
            self._questions.worker.start()

    def stop(self) -> None:
        self._manager.codex_question_wait_handler = None
        self._stop.set()
        if self._questions is not None:
            self._questions.worker.join()
        if self._supervisor is not None:
            self._supervisor.join()
        if self._hint_worker is not None:
            self._hint_worker.join()
        for worker in self._workers.values():
            worker.join()
        self._workers.clear()

    def accept_turn_hint(self, body: dict[str, Any]) -> None:
        """接受有界的桌面终态提示，实际状态由后台 App Server 查询确认。"""
        try:
            if set(body) != {"thread_id", "turn_id", "workspace_path"}:
                raise ValueError
            thread_id, turn_id = (str(uuid.UUID(body[key])) for key in ("thread_id", "turn_id"))
            if (thread_id, turn_id) != (body["thread_id"], body["turn_id"]):
                raise ValueError
        except (TypeError, ValueError, AttributeError) as exc:
            raise AgentTaskError("invalid_codex_turn_hint", "需要原生线程、轮次 UUID 和工作区", http_status=400) from exc
        agent = self._manager.registry.require_codex_launch()
        workspace = self._manager.registry.validate_workspace(agent, body["workspace_path"])
        try:
            self._hints.put_nowait((thread_id, turn_id, workspace))
        except queue.Full as exc:
            raise AgentTaskError("codex_turn_hint_busy", "Codex 终态核对队列已满", http_status=503) from exc

    def _check_hints(self) -> None:
        """独立核对 Stop 早于终态写入的短暂窗口。"""
        while not self._stop.is_set():
            try:
                thread_id, turn_id, workspace = self._hints.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                with CodexAppServer(self._command, Path(workspace), self._stop) as client:
                    thread = client.call("thread/read", {"threadId": thread_id})["thread"]
                    self._verify_workspace(workspace, thread, thread_id)
                    if not _can_continue(thread):
                        continue
                    for _ in range(16):
                        turn = next((item for item in self._turns(client, thread_id) if item.get("id") == turn_id), None)
                        if turn is not None and _is_finished(client, thread_id, turn):
                            self._project_desktop_turn(thread_id, turn, workspace)
                            break
                        if self._stop.wait(0.25):
                            break
            except DuplicateRecordError:
                continue
            except (CodexConnectionLost, CodexRPCError, OSError, AgentPolicyError, ValueError, KeyError) as exc:
                _LOG.info("Codex 桌面轮次未能核对（%s）", type(exc).__name__)

    def _project_desktop_turn(self, thread_id: str, turn: dict[str, Any], workspace: str) -> None:
        clients = {item.get("clientId") for item in turn.get("items", []) if item.get("type") == "userMessage"}
        # 投递意图先于原生请求持久化，即使轮次回执丢失也由任务总线负责结果卡。
        for delivery in self._storage.list_codex_thread_deliveries(thread_id):
            if delivery.turn_id == turn["id"] or _message_id(delivery.task_id) in clients:
                return
        status = turn["status"]
        event_type, state, severity = {
            "completed": ("task_completed", "Done", "info"),
            "interrupted": ("task_cancelled", "Error", "warning"),
            "failed": ("task_failed", "Error", "error"),
        }[status]
        reply = _answer(turn) if status == "completed" else (
            "Codex 轮次已中断。" if status == "interrupted" else "Codex 轮次执行失败。"
        )
        summary, brief, attachments = result_content(reply, workspace)
        owner = self._storage.codex_result_owner(thread_id, self._manager.registry.allowed_operator_ids)
        event, message_id = self._approval_engine.submit_event_with_receipt({
            "event_id": turn_event_id(thread_id, turn["id"]), "session_id": thread_id,
            "source": "codex_hook", "event_type": event_type, "state": state, "severity": severity,
            "summary": summary, "voice_brief": brief, "attachments": attachments,
            "metadata": {"codex_turn_id": turn["id"], "allowed_roots": [workspace]},
        }, verified_codex_result=owner is not None)
        if not message_id or not owner:
            return
        # 桌面自发轮次没有任务总线投递记录。直接绑定真实回执，避免额外登记和重复推卡。
        try:
            self._storage.upsert_card_session({
                "message_id": message_id, "card_kind": "task_result", "harness": "codex",
                "agent_id": "codex", "task_id": event.event_id, "conversation_id": thread_id,
                "workspace_path": workspace, "project_name": Path(workspace).name,
                "operator_id": owner, "channel_account": self._manager.channel_account,
            })
        except Exception as exc:
            _LOG.warning("Codex 终态卡续聊映射保存失败（%s）", type(exc).__name__)

    def _run(self) -> None:
        heartbeat_at = 0.0
        cleanup_at = 0.0
        cleanup_index = 0
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                if now >= heartbeat_at:
                    self._manager.heartbeat_agent(self.agent_id, metadata={"workspaces": self._workspaces})
                    heartbeat_at = now + 10.0
                self._workers = {key: worker for key, worker in self._workers.items() if worker.is_alive()}
                running = self._storage.list_agent_tasks(to_agent=self.agent_id, status="running")
                for task in reversed(running):
                    if len(self._workers) >= self._parallelism:
                        break
                    if task.task_id not in self._workers:
                        self._start_worker(task.task_id)
                remaining = self._parallelism - len(self._workers)
                if remaining > 0:
                    claimed = self._manager.pull_tasks(self.agent_id, max_tasks=remaining, internal=True)
                    for task in claimed["tasks"]:
                        self._start_worker(task["task_id"])
                if now >= cleanup_at:
                    pending = [item for item in self._storage.list_terminal_codex_deliveries()
                               if item.task_id not in self._workers]
                    if pending:
                        delivery = pending[cleanup_index % len(pending)]
                        self._start_worker(delivery.task_id, cleanup=True)
                        cleanup_index += 1
                    cleanup_at = now + 2.0
            except Exception:
                _LOG.exception("Codex 任务调度出现异常")
            self._stop.wait(0.25)

    def _start_worker(self, task_id: str, *, cleanup: bool = False) -> None:
        worker = threading.Thread(target=self._execute, args=(task_id, cleanup), daemon=True,
                                  name=f"codex-{task_id}")
        self._workers[task_id] = worker
        worker.start()

    def _use_desktop(self, task: AgentTaskRecord) -> bool:
        """仅人工普通聊天交由桌面，原生审批和提问仍由发起连接处理。"""
        return (_DESKTOP_OPEN is not None and task.from_agent == "operator"
                and not self._approve_commands and not self._plan_mode)

    def _execute(self, task_id: str, cleanup: bool) -> None:
        while not self._stop.is_set():
            task = self._storage.get_agent_task(task_id)
            if task is None or (task.status != "running" and not cleanup):
                return
            delivery = self._storage.get_codex_delivery(task_id)
            prepare_desktop = (
                not cleanup and delivery is None and self._use_desktop(task)
                and not task.metadata.get("codex_requested_thread")
            )
            try:
                agent = self._manager.registry.require_codex_launch()
                cwd = Path(self._manager.registry.validate_workspace(agent, task.workspace_path))
                if prepare_desktop:
                    self._prepare_desktop_thread(task, cwd)
                    delivery = self._storage.get_codex_delivery(task_id)
                    assert delivery is not None
                with CodexAppServer(self._command, cwd, self._stop) as client:
                    if cleanup:
                        if delivery is not None and delivery.phase == "sent":
                            self._verify_thread(client, task, delivery.thread_id)
                            self._cancel_delivery(client, delivery)
                        return
                    finished = self._run_task(client, task, delivery)
                    if finished is None:
                        return
                    thread_id, turn = finished
                    open_desktop = (
                        _DESKTOP_OPEN is not None
                        and not task.metadata.get("codex_requested_thread")
                        and not self._storage.codex_thread_runs_on_desktop(thread_id)
                        and self._wait_for_desktop_index(client, thread_id)
                    )
                # 索引可见只代表历史可读。须等独立 App Server 退出并释放写入权，桌面才能接管。
                if open_desktop and not self._stop.is_set():
                    self._open_desktop(thread_id)
                self._finish(task_id, turn)
                self._storage.update_codex_delivery(task_id, settled=True)
                return
            except (CodexConnectionLost, CodexRPCError, OSError, AgentPolicyError, ValueError, KeyError):
                if self._stop.is_set() or cleanup:
                    return
                delivery = self._storage.get_codex_delivery(task_id)
                if delivery is not None and delivery.phase == "sent":
                    # 只重新连接和核对。发送前已留下意图，即使历史暂不可读也禁止重投。
                    self._stop.wait(1.0)
                    continue
                if prepare_desktop:
                    self._fail(task_id, "codex_desktop_prepare_failed", "无法为 Codex 桌面准备可恢复的只读会话。")
                    return
                self._fail(task_id, "codex_app_server_failed", "Codex App Server 启动、读取线程或准备轮次失败。")
                return
            except Exception:
                _LOG.exception("Codex 任务处理异常，保留已有投递凭据")
                self._fail(task_id, "codex_adapter_failed", "Codex 适配器处理失败。")
                return

    def _prepare_desktop_thread(self, task: AgentTaskRecord, cwd: Path) -> None:
        """持久化会话与只读权限。提交实际指令前释放短生命周期进程的写入权。"""
        with CodexAppServer(self._command, cwd, self._stop, prepare_desktop=True) as client:
            thread_id = self._start_thread(client, task)
            title = task.instruction.splitlines()[0][:64]
            client.call("thread/name/set", {"threadId": thread_id, "name": title})
            # 空线程无法恢复。写入一条固定上下文以提交会话文件及当前权限，实际指令稍后由桌面执行。
            client.call("thread/inject_items", {"threadId": thread_id, "items": [
                {"type": "message", "role": "developer", "content": [
                    {"type": "input_text", "text": "本会话由 AI-connector 创建，用于接收远程任务。"},
                ]},
            ]})
        # 使用与桌面打开会话相同的无覆盖恢复方式，检验存储中的权限，而非创建进程的内存配置。
        with CodexAppServer(self._command, cwd, self._stop, prepare_desktop=True) as client:
            restored = client.call("thread/resume", {"threadId": thread_id, "excludeTurns": True})
            self._verify_workspace(task.workspace_path, restored["thread"], thread_id)
            sandbox = restored.get("sandbox", {})
            if sandbox.get("type") != "readOnly" or sandbox.get("networkAccess") is not False or (
                restored.get("approvalPolicy") != "never"
            ):
                raise ValueError("Codex 恢复会话时未保留只读权限")
        self._storage.bind_codex_delivery(task.task_id, thread_id, run_on_desktop=True)

    def _start_thread(self, client: CodexAppServer, task: AgentTaskRecord) -> str:
        """创建持久化线程并验证线程实际工作区。"""
        thread = client.call("thread/start", {"cwd": task.workspace_path, "ephemeral": False, **_SANDBOX})["thread"]
        thread_id = str(uuid.UUID(thread["id"]))
        self._verify_workspace(task.workspace_path, thread, thread_id)
        return thread_id

    def _verify_thread(self, client: CodexAppServer, task: AgentTaskRecord, thread_id: str) -> dict[str, Any]:
        thread = client.call("thread/read", {"threadId": thread_id})["thread"]
        self._verify_workspace(task.workspace_path, thread, thread_id)
        return thread

    def _verify_workspace(self, workspace: str, thread: dict[str, Any], thread_id: str) -> None:
        agent = self._manager.registry.require_codex_launch()
        cwd = self._manager.registry.validate_workspace(agent, thread.get("cwd"))
        if thread.get("id") != thread_id or Path(cwd) != Path(workspace) or thread.get("ephemeral"):
            raise ValueError("Codex 线程与持久化工作区不一致")

    def _run_task(
        self, client: CodexAppServer, task: AgentTaskRecord, delivery: CodexTaskDelivery | None,
    ) -> tuple[str, dict[str, Any]] | None:
        task_id = task.task_id
        requested = task.metadata.get("codex_requested_thread")
        if task.metadata.get("codex_register"):
            if not _can_continue(self._verify_thread(client, task, requested)):
                self._fail(task_id, "codex_thread_unavailable", "无法登记已归档的对话或后台子代理。")
                return
            turn = next((turn for turn in self._turns(client, requested)
                         if turn.get("status") == "completed" and _is_finished(client, requested, turn)
                         and (delivery is None or not delivery.turn_id or turn["id"] == delivery.turn_id)), None)
            if turn is None:
                self._fail(task_id, "codex_no_completed_turn", "该 Codex 线程尚无已完成轮次，请在桌面完成一轮后重新登记。")
                return
            self._storage.bind_codex_delivery(task_id, requested)
            self._storage.update_codex_delivery(task_id, turn_id=turn["id"], settled=True)
            self._finish(task_id, turn)
            return

        created_here = delivery is None and not requested
        owns_thread = created_here
        thread_id = (delivery.thread_id if delivery else requested)
        if owns_thread:
            thread_id = self._start_thread(client, task)
        else:
            thread = self._verify_thread(client, task, thread_id)
            if (delivery is None or delivery.phase == "ready") and not _can_continue(thread):
                if delivery is not None:
                    self._storage.update_codex_delivery(task_id, settled=True)
                if task.metadata.get("codex_answer_to"):
                    self._fail(task_id, "codex_question_stale", "原问题已失效，未投递旧答案。")
                else:
                    self._fail(task_id, "codex_thread_unavailable", "无法在已归档的对话或后台子代理中续聊。")
                return
        if delivery is None:
            # 旧版结果卡和手动登记的会话没有桌面标记。核对原线程后直接入队，避免抢占写入权。
            self._storage.bind_codex_delivery(
                task_id, thread_id, run_on_desktop=bool(requested) and self._use_desktop(task),
            )
            delivery = self._storage.get_codex_delivery(task_id)
        assert delivery is not None
        run_on_desktop = self._storage.codex_thread_runs_on_desktop(thread_id)
        if delivery.phase == "ready":
            if not owns_thread and not run_on_desktop:
                owns_thread = self._resume(client, task, thread_id)
            if not owns_thread and (self._approve_commands or self._plan_mode):
                self._storage.update_codex_delivery(task_id, settled=True)
                self._fail(task_id, "codex_desktop_interaction_unavailable", "桌面持有此线程，网关无法接管其原生审批或提问。")
                return
            if owns_thread and not created_here and not self._wait_idle(client, task, thread_id):
                return
            answer_to = task.metadata.get("codex_answer_to")
            if answer_to and (not self._questions or not self._questions.still_current(
                    client, task, thread_id, answer_to)):
                self._storage.update_codex_delivery(task_id, settled=True)
                self._fail(task_id, "codex_question_stale", "原问题已失效或桌面已有新输入，未投递旧答案。")
                return
            if not self._storage.mark_codex_sent(task_id):
                self._fail(task_id, "codex_delivery_blocked", "当前任务已终止或同线程的上一笔投递仍待核实。")
                return
            try:
                self._send_turn(client, task, thread_id, owns_thread)
            except CodexRPCError as exc:
                if exc.code not in {-32601, -32602}:
                    raise
                # 方法不存在或参数无效时，服务端在执行前拒绝该消息。
                self._storage.update_codex_delivery(task_id, settled=True)
                self._fail(task_id, "codex_request_rejected", "Codex App Server 拒绝了轮次请求，请检查版本和协议。")
                return
        turn = self._monitor(client, task_id, owns_thread=owns_thread, run_on_desktop=run_on_desktop)
        if turn is not None:
            return thread_id, turn
        return None

    def _resume(self, client: CodexAppServer, task: AgentTaskRecord, thread_id: str) -> bool:
        try:
            result = client.call("thread/resume", {"threadId": thread_id, "excludeTurns": True, **_SANDBOX})
        except CodexRPCError as exc:
            if "already has an active writer" in str(exc).lower():
                return False
            raise
        self._verify_workspace(task.workspace_path, result["thread"], thread_id)
        return True

    def _wait_idle(self, client: CodexAppServer, task: AgentTaskRecord, thread_id: str) -> bool:
        while not self._stop.is_set():
            current = self._storage.get_agent_task(task.task_id)
            if current is None or current.status != "running":
                return False
            if self._verify_thread(client, task, thread_id).get("status", {}).get("type") == "idle":
                return True
            self._stop.wait(0.5)
        return False

    def _send_turn(self, client: CodexAppServer, task: AgentTaskRecord, thread_id: str, owns_thread: bool) -> None:
        self._event(task.task_id, "task_started", "Codex 正在执行任务。")
        current = self._storage.get_agent_task(task.task_id)
        if current is None or current.status != "running":
            self._storage.update_codex_delivery(task.task_id, settled=True)
            return
        params = {"threadId": thread_id, "clientUserMessageId": _message_id(task.task_id),
                  "input": [{"type": "text", "text": task.instruction, "text_elements": []}]}
        if owns_thread:
            params.update(approvalPolicy="on-request" if self._approve_commands else "never",
                          sandboxPolicy={"type": "readOnly", "networkAccess": False})
            if self._approve_commands:
                params["approvalsReviewer"] = "user"
            if self._plan_mode:
                modes = client.call("collaborationMode/list", {})["data"]
                plan = next(mode for mode in modes if mode.get("mode") == "plan")
                model = plan.get("model")
                if not model:
                    models = client.call("model/list", {})["data"]
                    model = next(item["model"] for item in models if item.get("isDefault"))
                params["collaborationMode"] = {"mode": "plan", "settings": {"model": model}}
            reply = client.call("turn/start", params)
            self._storage.update_codex_delivery(task.task_id, turn_id=reply["turn"]["id"])
        else:
            client.call("thread/queue/add", params)

    def _turns(self, client: CodexAppServer, thread_id: str) -> Iterator[dict[str, Any]]:
        params = {"threadId": thread_id, "itemsView": "full", "limit": 20}
        cursor = None
        # 轮次列表可能分页。限制一次核对的读量，避免历史很长时拖住其他任务。
        for _ in range(5):
            response = client.call("thread/turns/list", {**params, **({"cursor": cursor} if cursor else {})})
            yield from response["data"]
            next_cursor = response.get("nextCursor")
            if not next_cursor or next_cursor == cursor:
                return
            cursor = next_cursor

    def _find_turn(self, client: CodexAppServer, delivery: CodexTaskDelivery) -> dict[str, Any] | None:
        client_id = _message_id(delivery.task_id)
        for turn in self._turns(client, delivery.thread_id):
            if delivery.turn_id == turn.get("id") or any(
                item.get("type") == "userMessage" and item.get("clientId") == client_id
                for item in turn.get("items", [])
            ):
                return turn
        return None

    def _queued(self, client: CodexAppServer, delivery: CodexTaskDelivery) -> list[dict[str, Any]]:
        return client.call("thread/queue/list", {"threadId": delivery.thread_id})["data"]

    def _wait_for_desktop_index(self, client: CodexAppServer, thread_id: str) -> bool:
        """首轮结束后短暂等候新线程进入桌面可读的本地索引。"""
        deadline = time.monotonic() + 5.0
        while not self._stop.is_set() and time.monotonic() < deadline:
            try:
                listed = client.call("thread/list", {
                    "includedThreadIds": [thread_id], "useStateDbOnly": True,
                })
            except (CodexConnectionLost, CodexRPCError) as exc:
                _LOG.info("无法核对 Codex 桌面线程索引（%s）", type(exc).__name__)
                return False
            data = listed.get("data")
            if isinstance(data, list) and any(
                isinstance(thread, dict) and thread.get("id") == thread_id for thread in data
            ):
                return True
            self._stop.wait(0.25)
        return False

    def _open_desktop(self, thread_id: str) -> bool:
        """通过 Windows 注册的 Codex 链接打开原生会话。"""
        if _DESKTOP_OPEN is None:
            return False
        try:
            _DESKTOP_OPEN(f"codex://threads/{thread_id}")
        except OSError as exc:
            _LOG.info("无法打开 Codex 桌面链接（%s）", type(exc).__name__)
            return False
        return True

    def _monitor(
        self, client: CodexAppServer, task_id: str, *, owns_thread: bool, run_on_desktop: bool,
    ) -> dict[str, Any] | None:
        desktop_opened = False
        while not self._stop.is_set():
            task = self._storage.get_agent_task(task_id)
            delivery = self._storage.get_codex_delivery(task_id)
            if task is None or delivery is None or delivery.phase == "settled":
                return
            if task.status != "running":
                self._cancel_delivery(client, delivery)
                return
            while (frame := client.take_server_request()) is not None:
                allowed = owns_thread and task.operator_id in self._manager.registry.allowed_operator_ids
                self._interactions.dispatch(client, frame, task, delivery.thread_id, delivery.turn_id,
                                            commands=allowed and self._approve_commands,
                                            questions=allowed and self._plan_mode)
            turn = self._find_turn(client, delivery)
            if turn is not None:
                self._storage.update_codex_delivery(task_id, turn_id=turn["id"])
                if run_on_desktop and not desktop_opened and not self._stop.is_set():
                    # 桌面可能在第一次查询队列前已取走消息。仍定位原会话，开窗失败也不打断已启动的轮次。
                    self._open_desktop(delivery.thread_id)
                    desktop_opened = True
                if _is_finished(client, delivery.thread_id, turn):
                    return turn
            elif delivery.turn_id is None:
                queued = self._queued(client, delivery)
                if run_on_desktop:
                    if not desktop_opened and any(item.get("clientUserMessageId") == _message_id(task_id) for item in queued):
                        if self._stop.is_set():
                            return None
                        if not self._open_desktop(delivery.thread_id):
                            self._cancel_delivery(client, delivery)
                            self._fail(task_id, "codex_desktop_open_failed", "无法打开 Codex 桌面会话。")
                            return None
                        desktop_opened = True
                elif queued and queued[0].get("clientUserMessageId") == _message_id(task_id):
                    thread = self._verify_thread(client, task, delivery.thread_id)
                    if thread.get("status", {}).get("type") == "notLoaded":
                        # 恢复已存在的队列项。加载可能自动取走它，因此重新查询再触发。
                        if self._resume(client, task, delivery.thread_id):
                            thread = self._verify_thread(client, task, delivery.thread_id)
                            current_queue = self._queued(client, delivery)
                            if (thread.get("status", {}).get("type") == "idle" and current_queue
                                    and current_queue[0]["id"] == queued[0]["id"]):
                                client.call("thread/queue/start", {"threadId": delivery.thread_id,
                                                                   "queuedSubmissionId": queued[0]["id"]})
            self._stop.wait(0.5)
        return None

    def _cancel_delivery(self, client: CodexAppServer, delivery: CodexTaskDelivery) -> None:
        """只删除本任务的队列项或中断已核对的轮次。"""
        turn = self._find_turn(client, delivery)
        thread_params = {"threadId": delivery.thread_id}
        if turn is not None and _is_finished(client, delivery.thread_id, turn):
            self._storage.update_codex_delivery(delivery.task_id, turn_id=turn["id"], settled=True)
            return
        turn_id = turn["id"] if turn is not None else delivery.turn_id
        if turn_id:
            client.call("turn/interrupt", {**thread_params, "turnId": turn_id})
            # 中断回执只确认请求已受理，后续用轮次终态结清。
            return
        for item in self._queued(client, delivery):
            if item.get("clientUserMessageId") == _message_id(delivery.task_id):
                reply = client.call("thread/queue/delete", {**thread_params, "queuedSubmissionId": item["id"]})
                if reply.get("deleted") is True:
                    self._storage.update_codex_delivery(delivery.task_id, settled=True)
                return

    def _event(self, task_id: str, event_type: str, summary: str, **fields: Any) -> None:
        try:
            self._manager.record_event(task_id, {"event_id": f"evt_codex_{event_type}_{task_id}",
                                                 "event_type": event_type, "summary": summary[:500], **fields},
                                       agent_id=self.agent_id, internal=True)
        except AgentTaskError as exc:
            if exc.code != "task_already_terminal":
                raise

    def _fail(self, task_id: str, code: str, message: str) -> None:
        self._event(task_id, "task_failed", message,
                    error={"code": code, "message": message, "fail_closed": True})

    def _finish(self, task_id: str, turn: dict[str, Any]) -> None:
        task = self._storage.get_agent_task(task_id)
        delivery = self._storage.get_codex_delivery(task_id)
        if task is None or delivery is None:
            return
        # 显式登记生成独立结果卡，并保留登记所绑定的操作者和续聊映射。
        event_metadata = {} if task.metadata.get("codex_register") else {"codex_turn_id": turn["id"]}
        status = turn["status"]
        if status == "completed":
            summary, brief, attachments = result_content(_answer(turn), task.workspace_path)
            self._event(task_id, "task_completed", summary, result_summary=summary, voice_brief=brief,
                        metadata={**event_metadata, "codex_attachments": attachments})
        elif status == "interrupted":
            self._event(task_id, "task_cancelled", "Codex 轮次已中断。", metadata=event_metadata)
        else:
            message = "Codex 轮次执行失败，可在桌面查看该线程。"
            self._event(task_id, "task_failed", message, metadata=event_metadata,
                        error={"code": "codex_turn_failed", "message": message, "fail_closed": True})
