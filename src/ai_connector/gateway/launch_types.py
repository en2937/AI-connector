"""Shared gateway launcher request, result and process interfaces."""

from __future__ import annotations
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LaunchRequest:
    """发起单次远程 Agent 任务的标准化输入契约。"""

    task_id: str
    project_id: str
    project_name: str
    workspace_path: Path
    prompt: str
    conversation_id: str | None = None
    mode: str = "default"
    timeout_seconds: int = 1800
    # 多 Agent 路由附加字段：用于向 Agent 注入任务上下文、环境变量与回传任务状态
    agent_id: str | None = None
    agent_task_id: str | None = None
    operator_id: str | None = None
    display_prompt: str = ""


@dataclass(frozen=True)
class LaunchResult:
    """单次远程 Agent 任务执行结束的结构化回执。"""

    ok: bool
    conversation_id: str | None
    response_text: str
    error: str | None = None
    exit_code: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    hook_already_notified: bool = False


class RunningProcessHandle(ABC):
    """正在后台运行中的任务进程控制句柄。"""

    @property
    def initial_conversation_id(self) -> str | None:
        """启动阶段已确定的原生对话 ID（默认 None，供异步创建型启动器覆写）。"""
        return None

    @abstractmethod
    def wait(self) -> LaunchResult:
        """阻塞等待任务执行完成并解析结果。"""

    @abstractmethod
    def cancel(self) -> None:
        """请求中止正在运行中的任务。"""


class AgentLauncher(ABC):
    """远程 Agent 进程启动器抽象基类（支持扩展 agy / claude / Mock）。"""

    @abstractmethod
    def start(self, request: LaunchRequest) -> RunningProcessHandle:
        """异步启动一次任务执行并返回可控句柄。"""
