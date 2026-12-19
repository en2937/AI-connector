"""Agent Worker 协议与 Mock Worker 实现。

协议流程（全部经本地回环 IPC + 现有 Bearer Token）：
1. `register_agent` 注册/心跳；
2. `pull_tasks` 长轮询领取 queued 任务；
3. `ack_task` 确认接收；
4. 执行任务后通过 `submit_task_event` 幂等回传 started/progress/completed/failed 事件。

MockWorker 仅用于本地演示与自动化测试，不实现真实 DeepSeek Harness adapter。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from ai_connector.ipc_client import IPCClientError, LocalIPCClient


@dataclass
class WorkerTaskResult:
    """Worker 执行任务后的结果（供事件回传使用）。"""

    status: str = "completed"
    summary: str = ""
    result_summary: str = ""
    voice_brief: str = ""
    error: dict[str, Any] | None = None


def default_mock_handler(task: dict[str, Any]) -> WorkerTaskResult:
    """Mock worker 默认处理器：指令包含 FAIL 时模拟失败，其余模拟成功。"""
    instruction = str(task.get("instruction") or "")
    task_id = str(task.get("task_id") or "")
    if "FAIL" in instruction.upper():
        return WorkerTaskResult(
            status="failed",
            summary="Mock worker 模拟任务失败",
            voice_brief="Mock 任务执行失败。",
            error={
                "code": "mock_task_failed",
                "message": "Mock worker 按指令关键字 FAIL 模拟任务失败",
                "fail_closed": True,
            },
        )
    return WorkerTaskResult(
        status="completed",
        summary=f"Mock worker 已完成任务 {task_id}",
        result_summary=f"Mock worker 已完成任务 {task_id}",
        voice_brief="Mock worker 已完成委派任务。",
    )


class MockAgentWorker:
    """通过本地回环 IPC 拉取并执行任务的 Mock Agent Worker。"""

    def __init__(
        self,
        ipc_client: LocalIPCClient,
        agent_id: str,
        *,
        handler: Callable[[dict[str, Any]], WorkerTaskResult | dict[str, Any]] | None = None,
        poll_wait_seconds: float = 1.0,
        heartbeat_interval_seconds: float = 10.0,
        work_delay_seconds: float = 0.0,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._ipc = ipc_client
        self._agent_id = (agent_id or "").strip()
        self._handler = handler or default_mock_handler
        self._poll_wait_seconds = max(0.0, min(float(poll_wait_seconds), 30.0))
        self._heartbeat_interval = max(0.1, float(heartbeat_interval_seconds))
        self._work_delay_seconds = max(0.0, float(work_delay_seconds))
        self._metadata = dict(metadata or {})
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_heartbeat_mono = 0.0
        self._processed = 0
        self.last_error: str | None = None
        if not self._agent_id:
            raise ValueError("MockAgentWorker 需要非空 agent_id")

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @property
    def processed_count(self) -> int:
        return self._processed

    def register(self) -> dict[str, Any]:
        """向网关注册并刷新心跳。"""
        response = self._ipc.register_agent(
            {"agent_id": self._agent_id, "metadata": self._metadata},
            timeout=5.0,
        )
        self._last_heartbeat_mono = time.monotonic()
        return response

    def heartbeat(self) -> dict[str, Any]:
        """刷新一次 Agent 心跳。"""
        response = self._ipc.heartbeat_agent(
            {"agent_id": self._agent_id, "metadata": self._metadata},
            timeout=5.0,
        )
        self._last_heartbeat_mono = time.monotonic()
        return response

    def _maybe_heartbeat(self) -> None:
        if time.monotonic() - self._last_heartbeat_mono >= self._heartbeat_interval:
            self.heartbeat()

    def _emit(self, task_id: str, event: dict[str, Any]) -> dict[str, Any]:
        payload = dict(event)
        payload.setdefault("event_id", f"evt_{uuid.uuid4().hex[:16]}")
        payload.setdefault("agent_id", self._agent_id)
        return self._ipc.submit_task_event(task_id, payload, timeout=10.0)

    def _execute(self, task: dict[str, Any]) -> WorkerTaskResult:
        raw = self._handler(task)
        if isinstance(raw, WorkerTaskResult):
            result = raw
        elif isinstance(raw, dict):
            result = WorkerTaskResult(
                status=str(raw.get("status") or "completed"),
                summary=str(raw.get("summary") or ""),
                result_summary=str(raw.get("result_summary") or ""),
                voice_brief=str(raw.get("voice_brief") or ""),
                error=raw.get("error") if isinstance(raw.get("error"), dict) else None,
            )
        else:
            result = WorkerTaskResult(status="completed", result_summary=str(raw))
        if result.status not in {"completed", "failed"}:
            return WorkerTaskResult(
                status="failed",
                summary=f"Mock worker 不支持的结果状态: {result.status!r}",
                voice_brief="Mock 任务结果非法。",
                error={
                    "code": "mock_invalid_result",
                    "message": f"不支持的结果状态: {result.status!r}",
                    "fail_closed": True,
                },
            )
        return result

    def process_task(self, task: dict[str, Any]) -> dict[str, Any]:
        """确认、执行并回传一个任务的完整生命周期事件。"""
        task_id = str(task.get("task_id") or "")
        if not task_id:
            raise ValueError("任务缺少 task_id")
        self._ipc.ack_task(task_id, self._agent_id, timeout=5.0)
        self._emit(
            task_id,
            {
                "event_type": "task_started",
                "severity": "info",
                "voice_brief": "Mock worker 开始执行任务。",
                "summary": f"Mock worker 已接收任务 {task_id}",
            },
        )
        if self._work_delay_seconds > 0:
            self._stop.wait(self._work_delay_seconds)
        try:
            result = self._execute(task)
        except Exception as exc:  # handler 异常按失败上报，不静默丢弃
            result = WorkerTaskResult(
                status="failed",
                summary="Mock worker 处理任务异常",
                voice_brief="Mock 任务执行异常。",
                error={
                    "code": "mock_handler_error",
                    "message": f"Mock worker handler 异常: {exc}"[:1000],
                    "fail_closed": True,
                },
            )
        if result.status == "failed":
            event: dict[str, Any] = {
                "event_type": "task_failed",
                "severity": "error",
                "voice_brief": result.voice_brief or "Mock 任务执行失败。",
                "summary": result.summary or "Mock worker 任务失败",
                "error": result.error
                or {
                    "code": "mock_task_failed",
                    "message": "Mock worker 任务失败",
                    "fail_closed": True,
                },
            }
            if result.result_summary:
                event["result_summary"] = result.result_summary
        else:
            event = {
                "event_type": "task_completed",
                "severity": "info",
                "voice_brief": result.voice_brief or "Mock worker 已完成委派任务。",
                "summary": result.summary or "Mock worker 任务已完成",
                "result_summary": result.result_summary or result.summary or "任务已完成",
            }
        response = self._emit(task_id, event)
        self._processed += 1
        return response

    def run_once(self, *, wait_seconds: float | None = None) -> bool:
        """注册后同步拉取并处理一个任务；无任务返回 False。"""
        self.register()
        wait = self._poll_wait_seconds if wait_seconds is None else max(0.0, float(wait_seconds))
        response = self._ipc.pull_tasks(
            self._agent_id,
            wait_seconds=wait,
            max_tasks=1,
            timeout=wait + 5.0,
        )
        tasks = response.get("tasks") or []
        if not tasks:
            return False
        self.process_task(tasks[0])
        return True

    def _loop(self, max_tasks: int | None) -> None:
        try:
            self.register()
        except IPCClientError as exc:
            self.last_error = str(exc)
            return
        while not self._stop.is_set():
            if max_tasks is not None and self._processed >= max_tasks:
                break
            try:
                self._maybe_heartbeat()
                response = self._ipc.pull_tasks(
                    self._agent_id,
                    wait_seconds=self._poll_wait_seconds,
                    max_tasks=1,
                    timeout=self._poll_wait_seconds + 5.0,
                )
                tasks = response.get("tasks") or []
                if not tasks:
                    if self._poll_wait_seconds <= 0:
                        self._stop.wait(0.05)
                    continue
                self.process_task(tasks[0])
            except IPCClientError as exc:
                self.last_error = str(exc)
                # 网关暂不可达/任务已终结等瞬时错误：等待后重试，不丢注册身份
                self._stop.wait(0.2)

    def start(self, *, max_tasks: int | None = None) -> None:
        """在后台线程中启动 Worker 循环。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            kwargs={"max_tasks": max_tasks},
            name=f"ai-connector-mock-worker-{self._agent_id}",
            daemon=True,
        )
        self._thread.start()

    def run_forever(self, *, max_tasks: int | None = None) -> None:
        """在当前线程阻塞运行 Worker 循环（供 CLI 演示或独立进程使用）。"""
        self._loop(max_tasks)

    def stop(self, *, timeout: float = 3.0) -> None:
        """请求 Worker 停止并等待后台线程退出。"""
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
