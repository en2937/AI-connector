"""Agent 适配器抽象与 Adapter 注册表。

提供 Mock Polling、Antigravity 推送桥及网关托管执行器共用的适配器接口和注册表。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable

from ai_connector.gateway.agent_worker import MockAgentWorker


class AgentTaskAdapter(ABC):
    """Agent 任务适配器协议（拉取型 / 推送型统一抽象）。"""

    @property
    @abstractmethod
    def agent_id(self) -> str:
        """适配器对应的 Agent 标识。"""

    @property
    @abstractmethod
    def transport(self) -> str:
        """返回适配器的传输模式，用于网关状态接口。"""

    @abstractmethod
    def start(self) -> None:
        """启动适配器（幂等）。"""

    @abstractmethod
    def stop(self) -> None:
        """停止适配器（幂等）。"""

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        """返回可安全暴露的状态描述（禁止包含任何密钥/Token）。"""


class MockPollingAdapter(AgentTaskAdapter):
    """Mock 拉取型 Worker 的适配器包装。"""

    def __init__(self, worker: MockAgentWorker) -> None:
        self._worker = worker

    @property
    def agent_id(self) -> str:
        return self._worker.agent_id

    @property
    def transport(self) -> str:
        return "polling"

    def start(self) -> None:
        self._worker.start()

    def stop(self) -> None:
        self._worker.stop()

    def describe(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "transport": self.transport,
            "protocol": "local_loopback_ipc_long_poll",
            "processed_count": self._worker.processed_count,
            "last_error": self._worker.last_error,
        }


class AntigravityPushAdapter(AgentTaskAdapter):
    """Antigravity 既有推送桥的适配器包装（不改变现有远程任务/卡片完成推送行为）。"""

    def __init__(
        self,
        *,
        agent_id: str = "antigravity",
        remote_task_manager: Any | None = None,
    ) -> None:
        self._agent_id = (agent_id or "antigravity").strip() or "antigravity"
        self._remote_task_manager = remote_task_manager

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @property
    def transport(self) -> str:
        return "push"

    def start(self) -> None:
        # 推送桥由 CoreGatewayDaemon 与 RemoteTaskManager 管理，这里保持幂等空操作
        return None

    def stop(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        active = 0
        if self._remote_task_manager is not None:
            try:
                active = int(self._remote_task_manager.active_task_count())
            except Exception:
                active = 0
        return {
            "agent_id": self.agent_id,
            "transport": self.transport,
            "protocol": "existing_antigravity_push_bridge",
            "existing_push_bridge": True,
            "active_remote_tasks": active,
        }


class AgentAdapterRegistry:
    """保存显式注册的适配器工厂与实例。"""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., AgentTaskAdapter]] = {}
        self._instances: dict[str, AgentTaskAdapter] = {}

    def register_factory(
        self, kind: str, factory: Callable[..., AgentTaskAdapter]
    ) -> None:
        """注册适配器工厂（禁止 importlib 动态加载用户代码，仅进程内显式注册）。"""
        key = (kind or "").strip()
        if not key:
            raise ValueError("适配器类型不能为空")
        self._factories[key] = factory

    def create(self, kind: str, **kwargs: Any) -> AgentTaskAdapter:
        """按类型创建适配器并登记实例。"""
        key = (kind or "").strip()
        factory = self._factories.get(key)
        if factory is None:
            raise ValueError(f"未注册的 Agent 适配器类型: {kind!r}")
        adapter = factory(**kwargs)
        self._instances[adapter.agent_id] = adapter
        return adapter

    def add_instance(self, adapter: AgentTaskAdapter) -> None:
        """登记一个已构建的适配器实例。"""
        self._instances[adapter.agent_id] = adapter

    def get(self, agent_id: str) -> AgentTaskAdapter | None:
        return self._instances.get(agent_id)

    def list_descriptions(self) -> list[dict[str, Any]]:
        return [
            adapter.describe()
            for adapter in sorted(self._instances.values(), key=lambda a: a.agent_id)
        ]

    def list_factory_kinds(self) -> list[str]:
        return sorted(self._factories.keys())
