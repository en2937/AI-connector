"""Core Gateway 常驻守护进程编排器。

统一组装 SQLite 持久化层、声明式风险分级引擎、双层信息生成器、
交互通道（Mock / Feishu）、异步审批状态机、超时扫描器与本地 IPC 服务端。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any

from ai_connector.channels.base import ChannelHandlers, InteractionChannel
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import AppConfig
from ai_connector.gateway.agent_adapters import (
    AgentAdapterRegistry,
    AntigravityPushAdapter,
    MockPollingAdapter,
)
from ai_connector.gateway.agent_registry import AgentRegistry
from ai_connector.gateway.agent_task_manager import AgentTaskManager
from ai_connector.gateway.agent_worker import MockAgentWorker
from ai_connector.gateway.approval_engine import ApprovalEngine
from ai_connector.gateway.desktop_prompt import (
    DesktopPromptPresenter,
    SubprocessDesktopPromptPresenter,
    is_desktop_gui_available,
)
from ai_connector.codex.codex_adapter import CodexAppServerAdapter
from ai_connector.antigravity.desktop_bridge import (
    AntigravityDesktopClient,
    DesktopBridgeRegistry,
)
from ai_connector.gateway.info_generator import DualLayerInfoGenerator
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.gateway.server import (
    BaseLocalIPCServer,
    LoopbackHTTPIPCServer,
    create_ipc_server,
    resolve_or_create_ipc_token,
)
from ai_connector.gateway.task_launcher import (
    AgentLauncher,
    AntigravityCLILauncher,
    AntigravityDesktopLauncher,
    HybridAgentLauncher,
    RemoteTaskManager,
)
from ai_connector.antigravity.workspace_registry import WorkspaceRegistry
from ai_connector.protocol import PROTOCOL_VERSION, DecisionReasonCode
from ai_connector.storage import SQLiteStorage


class CoreGatewayDaemon:
    """AI-connector 本地优先 Core Gateway 守护进程。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        channel: InteractionChannel | None = None,
        auth_token: str | None = None,
        channel_mode: str = "auto",
        task_launcher: AgentLauncher | None = None,
        desktop_presenter: DesktopPromptPresenter | None = None,
    ) -> None:
        self._config = config
        self._storage = SQLiteStorage(config.gateway.db_path)
        self._risk_engine = RiskEngine(config.approval)
        self._info_generator = DualLayerInfoGenerator(
            config.semantic,
            privacy_mode=config.mobile.privacy_mode,
            detail_web_base_url=config.mobile.detail_web_base_url,
        )

        self._channel: InteractionChannel | None = channel
        if self._channel is None:
            self._channel = self._build_channel(channel_mode)

        self._desktop_bridge_registry = DesktopBridgeRegistry(
            default_app_data_dir=config.remote_launch.desktop_app_data_dir,
        )
        if desktop_presenter is not None:
            self._desktop_presenter: DesktopPromptPresenter | None = desktop_presenter
        elif config.approval.desktop_prompt_enabled and is_desktop_gui_available():
            self._desktop_presenter = SubprocessDesktopPromptPresenter()
        else:
            self._desktop_presenter = None

        self._agent_registry = AgentRegistry(config)
        self._approval_engine = ApprovalEngine(
            agent_registry=self._agent_registry,
            storage=self._storage,
            risk_engine=self._risk_engine,
            info_generator=self._info_generator,
            approval_config=config.approval,
            channel=self._channel,
            desktop_presenter=self._desktop_presenter,
        )
        self._workspace_registry = WorkspaceRegistry(
            workspace_base_dir=config.remote_launch.workspace_base_dir,
            projects_dir=config.remote_launch.projects_dir,
            conversation_db_paths=config.remote_launch.conversation_db_paths,
        )
        desktop_launcher: AntigravityDesktopLauncher | None = None
        if task_launcher is not None:
            self._task_launcher = task_launcher
        elif config.remote_launch.launcher == "antigravity_desktop":
            desktop_launcher = AntigravityDesktopLauncher(
                bridge_registry=self._desktop_bridge_registry,
                default_model=config.remote_launch.desktop_model,
                default_app_data_dir=config.remote_launch.desktop_app_data_dir,
                poll_interval_seconds=config.remote_launch.desktop_poll_interval_seconds,
            )
            self._task_launcher = desktop_launcher
        elif config.remote_launch.launcher == "auto":
            desktop_launcher = AntigravityDesktopLauncher(
                bridge_registry=self._desktop_bridge_registry,
                default_model=config.remote_launch.desktop_model,
                default_app_data_dir=config.remote_launch.desktop_app_data_dir,
                poll_interval_seconds=config.remote_launch.desktop_poll_interval_seconds,
            )
            self._task_launcher = HybridAgentLauncher(
                desktop_launcher=desktop_launcher,
                cli_launcher=AntigravityCLILauncher(
                    agy_binary=config.remote_launch.agy_binary
                ),
                bridge_registry=self._desktop_bridge_registry,
            )
        else:
            self._task_launcher = AntigravityCLILauncher(
                agy_binary=config.remote_launch.agy_binary
            )

        self._remote_task_manager = RemoteTaskManager(
            config=config.remote_launch,
            mobile_config=config.mobile,
            storage=self._storage,
            registry=self._workspace_registry,
            info_generator=self._info_generator,
            launcher=self._task_launcher,
            channel_getter=lambda: self._channel,
        )

        # 多 Agent 任务总线：配置声明的注册表 + Gateway 任务队列 + Mock/推送适配器
        self._agent_task_manager = AgentTaskManager(
            storage=self._storage,
            registry=self._agent_registry,
            channel_account=config.mobile.feishu_receive_id,
        )
        # DSH 完成卡片回复续聊：把远程任务管理器接入任务总线。
        self._remote_task_manager.set_agent_task_manager(self._agent_task_manager)
        self._agent_task_manager.set_event_projector(self._project_agent_task_event)
        self._agent_adapter_registry = AgentAdapterRegistry()
        self._agent_adapter_registry.register_factory(
            "antigravity_push", lambda **kwargs: AntigravityPushAdapter(**kwargs)
        )
        self._agent_adapter_registry.register_factory(
            "mock_polling",
            lambda **kwargs: MockPollingAdapter(MockAgentWorker(**kwargs)),
        )
        self._antigravity_adapter = AntigravityPushAdapter(
            remote_task_manager=self._remote_task_manager
        )
        self._agent_adapter_registry.add_instance(self._antigravity_adapter)
        self._agent_adapter_registry.register_factory("codex_app_server", CodexAppServerAdapter)
        codex = self._agent_registry.get("codex")
        self._codex_adapter = None
        if (config.delegation.enabled and config.remote_launch.enabled and codex is not None
                and codex.enabled and codex.remote_launch.enabled
                and codex.remote_launch.launcher == "codex_app_server"):
            self._codex_adapter = self._agent_adapter_registry.create(
                "codex_app_server", manager=self._agent_task_manager, agent=codex,
                approval_engine=self._approval_engine, approval_timeout=config.approval.default_timeout_seconds,
            )
            self._agent_task_manager.codex_turn_hint_handler = self._codex_adapter.accept_turn_hint

        if desktop_launcher is not None:
            desktop_launcher.set_hook_notified_checker(
                self._remote_task_manager.is_hook_notified_since
            )
            desktop_launcher.set_hook_inflight_checker(
                self._remote_task_manager.is_hook_inflight_since
            )
            desktop_launcher.set_pending_approval_checker(
                self._approval_engine.has_pending_approval
            )
        self._approval_engine._on_task_followup_dispatched = (
            self._remote_task_manager.mark_conversation_hook_notified
        )
        self._approval_engine._on_task_event_starting = (
            self._remote_task_manager.mark_conversation_hook_inflight
        )
        self._approval_engine._on_task_event_dispatched = (
            self._remote_task_manager.handle_hook_task_event_dispatched
        )
        self._approval_engine._is_subagent_session = self._is_antigravity_subagent_session

        self._auth_token = resolve_or_create_ipc_token(
            config.gateway, explicit_token=auth_token
        )
        self._ipc_server: BaseLocalIPCServer = create_ipc_server(
            config.gateway,
            auth_token=self._auth_token,
            approval_engine=self._approval_engine,
            storage=self._storage,
            status_provider=self.get_status,
            desktop_bridge_registry=self._desktop_bridge_registry,
            agent_task_manager=self._agent_task_manager,
        )

        self._stop_event = threading.Event()
        self._sweeper_thread: threading.Thread | None = None
        self._started = False
        self._started_at: str | None = None

    def _is_antigravity_subagent_session(self, session_id: str) -> bool:
        """通过在线桌面端 LS 查询判断会话是否属于后台子代理，避免子代理触发完成误报。"""
        cid = (session_id or "").strip()
        if not cid or cid == "default":
            return False
        ep = self._desktop_bridge_registry.get_active_endpoint()
        if ep is None:
            return False
        try:
            conv = AntigravityDesktopClient().get_conversation(ep, cid, timeout=1.0)
        except Exception:
            return False
        meta = conv.get("metadata") if isinstance(conv, dict) else None
        if not isinstance(meta, dict):
            return False
        parent_id = str(meta.get("parentConversationId") or "").strip()
        root_id = str(meta.get("rootConversationId") or "").strip()
        if parent_id:
            return True
        if root_id and root_id != cid:
            return True
        return False

    def _build_channel(self, channel_mode: str) -> InteractionChannel | None:
        selected = (
            self._config.mobile.provider
            if channel_mode == "auto"
            else channel_mode
        )
        if selected == "none":
            return None
        if selected == "mock":
            return MockChannel(initially_connected=True)
        if selected == "feishu":
            from ai_connector.channels.feishu import FeishuChannel

            return FeishuChannel.from_config(self._config.mobile)
        raise ValueError(f"当前阶段尚未实现的交互通道类型: {selected!r}")

    def _project_agent_task_event(self, event_frame: dict[str, Any]) -> str | None:
        """把 Agent 任务事件投影到既有事件/卡片流水，并返回卡片消息 ID。"""
        _, message_id = self._approval_engine.submit_event_with_receipt(event_frame)
        return message_id

    @property
    def auth_token(self) -> str:
        """返回当前网关实例使用的本地 IPC Bearer Token。"""
        return self._auth_token

    @property
    def ipc_address(self) -> str:
        """返回本地 IPC 服务监听地址。"""
        return self._ipc_server.address_str

    @property
    def ipc_port(self) -> int | None:
        """当使用回环 TCP 时返回实际监听端口（支持 port=0 动态端口）。"""
        if isinstance(self._ipc_server, LoopbackHTTPIPCServer):
            return self._ipc_server.port
        return None

    @property
    def channel(self) -> InteractionChannel | None:
        """返回当前绑定的交互通道实例。"""
        return self._channel

    @property
    def approval_engine(self) -> ApprovalEngine:
        """返回审批挂起状态机实例（供服务端内部或测试观测）。"""
        return self._approval_engine

    @property
    def storage(self) -> SQLiteStorage:
        """返回底层 SQLiteStorage 实例。"""
        return self._storage

    @property
    def workspace_registry(self) -> WorkspaceRegistry:
        """返回本地工作区与对话发现服务实例。"""
        return self._workspace_registry

    @property
    def remote_task_manager(self) -> RemoteTaskManager:
        """返回飞书远程任务发起与续聊编排实例。"""
        return self._remote_task_manager

    @property
    def desktop_bridge_registry(self) -> DesktopBridgeRegistry:
        """返回 Antigravity 桌面端桥接端点内存注册表。"""
        return self._desktop_bridge_registry

    @property
    def agent_registry(self) -> AgentRegistry:
        """返回多 Agent 声明式注册中心。"""
        return self._agent_registry

    @property
    def agent_task_manager(self) -> AgentTaskManager:
        """返回 Agent 任务总线管理器。"""
        return self._agent_task_manager

    @property
    def agent_adapter_registry(self) -> AgentAdapterRegistry:
        """返回 Agent 适配器注册表（未来第三个 Agent 的扩展入口）。"""
        return self._agent_adapter_registry

    @property
    def antigravity_adapter(self) -> AntigravityPushAdapter:
        """返回包装既有 Antigravity 推送桥的适配器。"""
        return self._antigravity_adapter

    def get_status(self) -> dict[str, Any]:
        """返回网关运行状态摘要（供 /v1/status 接口调用）。"""
        return {
            "status": "running" if self._started else "stopped",
            "protocol_version": PROTOCOL_VERSION,
            "ipc_transport": self._ipc_server.transport_kind,
            "ipc_address": self._ipc_server.address_str,
            "channel_name": self._channel.name if self._channel else "none",
            "channel_connected": (
                self._channel.is_connected if self._channel else False
            ),
            "privacy_mode": self._config.mobile.privacy_mode,
            # 兼容仍读取旧状态键的客户端。
            "tts_enabled": False,
            "tts_language": "zh-CN",
            "remote_forward_delay_seconds": self._config.approval.remote_forward_delay_seconds,
            "desktop_prompt_enabled": self._desktop_presenter is not None,
            "pending_approvals": self._approval_engine.pending_count(),
            "remote_launch_enabled": self._config.remote_launch.enabled,
            "remote_launcher": self._config.remote_launch.launcher,
            "active_remote_tasks": self._remote_task_manager.active_task_count(),
            "desktop_bridge": self._desktop_bridge_registry.get_status_summary(),
            "delegation_enabled": self._config.delegation.enabled,
            "declared_agents": [agent.agent_id for agent in self._config.agents],
            "active_agent_tasks": self._active_agent_task_count(),
            "agent_adapters": self._agent_adapter_registry.list_descriptions(),
            "started_at": self._started_at,
        }

    def _active_agent_task_count(self) -> int:
        """读取活跃任务数量；未初始化数据库时返回 0。"""
        try:
            return self._agent_task_manager.storage.count_active_agent_tasks()
        except Exception:
            return 0

    def _route_reply_text(
        self,
        parent_message_id: str,
        reply_text: str,
        operator_id: str | None = None,
        reply_message_id: str | None = None,
    ) -> object:
        res = self._approval_engine.handle_channel_reply_text(
            parent_message_id, reply_text, operator_id
        )
        if res is not None:
            return res
        return self._remote_task_manager.handle_reply_text(
            parent_message_id, reply_text, operator_id, reply_message_id=reply_message_id
        )

    def start(self) -> None:
        """初始化存储、启动交互通道、后台超时扫描线程及本地 IPC 服务端。"""
        if self._started:
            return
        self._stop_event.clear()
        self._storage.initialize()
        self._approval_engine.set_ipc_events_stopping(False)
        self._agent_task_manager.set_pulls_stopping(False)
        # 幂等同步声明式 Agent 注册表（配置是唯一权威来源）
        self._agent_task_manager.bootstrap()

        if self._desktop_presenter is not None:
            self._desktop_presenter.set_decision_handler(
                self._approval_engine.handle_desktop_prompt_decision
            )

        if self._channel is not None:
            handlers = ChannelHandlers(
                on_card_action=self._approval_engine.handle_channel_card_action,
                on_reply_text=self._route_reply_text,
                on_reply_message=self._route_reply_text if self._codex_adapter is not None else None,
                on_disconnect=self._approval_engine.on_channel_disconnected,
                on_incoming_message=self._remote_task_manager.handle_incoming_message,
                on_launcher_action=self._remote_task_manager.handle_launcher_action,
            )
            self._channel.start(handlers)

        self._sweeper_thread = threading.Thread(
            target=self._sweep_loop,
            name="ai-connector-timeout-sweeper",
            daemon=True,
        )
        self._sweeper_thread.start()
        self._ipc_server.start_background()
        if self._codex_adapter is not None:
            self._codex_adapter.start()
        self._started = True
        self._started_at = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )

    def _sweep_loop(self) -> None:
        interval = self._config.gateway.sweep_interval_seconds
        while not self._stop_event.wait(interval):
            try:
                self._approval_engine.sweep_expired()
                self._agent_task_manager.sweep_expired()
                if self._codex_adapter is not None:
                    self._remote_task_manager.refresh_finished_codex_cards()
            except Exception:
                # 守护扫描循环不能因单次瞬时异常退出
                pass

    def stop(self) -> None:
        """优雅关闭网关：对残留挂起审批执行 Fail-Closed 拒绝后释放资源。"""
        if not self._started:
            return
        self._stop_event.set()
        self._approval_engine.set_ipc_events_stopping(True)
        self._agent_task_manager.set_pulls_stopping(True)
        if self._codex_adapter is not None:
            self._codex_adapter.stop()

        try:
            decisions = self._storage.fail_close_pending_approvals(
                DecisionReasonCode.GATEWAY_ERROR_FAIL_CLOSED.value
            )
            if decisions:
                self._approval_engine._wake_waiters_with_decisions(
                    decisions, refresh_cards=False
                )
        except Exception:
            pass

        self._approval_engine.drain_ipc_events()

        try:
            self._remote_task_manager.shutdown()
        except Exception:
            pass

        try:
            self._ipc_server.shutdown()
        finally:
            if self._desktop_presenter is not None:
                try:
                    self._desktop_presenter.stop()
                except Exception:
                    pass
            if self._channel is not None:
                try:
                    self._channel.stop()
                except Exception:
                    pass
            if self._sweeper_thread is not None and self._sweeper_thread.is_alive():
                self._sweeper_thread.join(timeout=2.0)
            self._storage.close()
            self._started = False

    def serve_forever(self) -> None:
        """阻塞运行直到收到 KeyboardInterrupt 或外部停止信号。"""
        self.start()
        try:
            while not self._stop_event.is_set():
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def __enter__(self) -> CoreGatewayDaemon:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()
