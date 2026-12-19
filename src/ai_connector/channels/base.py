"""交互通道抽象基类与标准化回调数据模型。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ai_connector.gateway.info_generator import DualLayerPayload


@dataclass(frozen=True)
class ChannelDelivery:
    """通道消息推送回执。"""

    ok: bool
    message_id: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class MediaUploadResult:
    """媒体资源（图片/文件）上传至通道的回执。"""

    ok: bool
    media_key: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class CardActionCallback:
    """交互式卡片按钮回调事件载荷。"""

    approval_id: str
    plan_hash: str
    action: str  # "allow" 或 "deny"
    operator_id: str | None = None
    instruction: str | None = None
    selected_option: str | None = None
    open_message_id: str | None = None


@dataclass(frozen=True)
class IncomingMessage:
    """用户从移动端通道主动发送的顶层文本消息（非卡片回复）。"""

    message_id: str
    chat_id: str | None
    chat_type: str | None
    text: str
    operator_id: str | None = None


@dataclass(frozen=True)
class LauncherActionCallback:
    """远程任务启动器级联卡片或控制按钮的交互回调事件。"""

    action: str
    panel_id: str | None = None
    task_id: str | None = None
    selected_option: str | None = None
    form_value: dict[str, Any] = field(default_factory=dict)
    operator_id: str | None = None
    open_message_id: str | None = None


@dataclass(frozen=True)
class CardActionAck:
    """秒级卡片回调响应（用于飞书 3 秒内 ACK 弹窗提示与原地刷新卡片）。"""

    toast_type: str  # "info" | "success" | "warning" | "error"
    toast_content: str
    refreshed_payload: DualLayerPayload | None = None
    refreshed_raw_card: dict[str, Any] | None = None
    decision_behavior: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True)
class ChannelHandlers:
    """由 Core Gateway 注入给交互通道的回调处理函数集合。"""

    on_card_action: Callable[[CardActionCallback], CardActionAck]
    on_reply_text: Callable[[str, str, str | None], object]
    on_disconnect: Callable[[str], object] | None = None
    on_incoming_message: Callable[[IncomingMessage], object] | None = None
    on_launcher_action: Callable[[LauncherActionCallback], CardActionAck] | None = None
    on_reply_message: Callable[[str, str, str | None, str | None], object] | None = None


class InteractionChannel(ABC):
    """随身交互通道抽象基类（飞书 / Mock / 后续 Telegram / BLE）。"""

    @property
    @abstractmethod
    def name(self) -> str:
        """返回通道名称标识。"""

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """返回当前通道是否处于可触达状态（断连将触发 Fail-Closed）。"""

    @abstractmethod
    def start(self, handlers: ChannelHandlers) -> None:
        """启动通道连接并注册回调处理器。"""

    @abstractmethod
    def stop(self) -> None:
        """优雅关闭通道连接。"""

    @abstractmethod
    def send_approval_card(self, payload: DualLayerPayload) -> ChannelDelivery:
        """发送带交互按钮的 L3 审批卡片。"""

    @abstractmethod
    def update_approval_card(
        self, message_id: str, payload: DualLayerPayload
    ) -> ChannelDelivery:
        """原地刷新既有审批卡片状态（如终结、超时或回复文本拒绝后）。"""

    @abstractmethod
    def send_event_card(self, payload: DualLayerPayload) -> ChannelDelivery:
        """发送非阻塞状态或科研故障事件通知卡片。"""

    def send_raw_card(
        self,
        card_dict: dict[str, Any],
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        """发送原生交互卡片 JSON 结构（供远程任务启动器等自定义面板使用）。"""
        del card_dict, receive_id, receive_id_type
        return ChannelDelivery(ok=False, error="raw card not supported by channel")

    def update_raw_card(
        self, message_id: str, card_dict: dict[str, Any]
    ) -> ChannelDelivery:
        """原地更新既有的原生交互卡片 JSON 结构。"""
        del message_id, card_dict
        return ChannelDelivery(ok=False, error="raw card update not supported by channel")

    def send_text_message(
        self,
        text: str,
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        """发送纯文本提示消息（默认不支持，由具体通道按需覆盖）。"""
        del text, receive_id, receive_id_type
        return ChannelDelivery(ok=False, error="text message not supported by channel")

    def upload_image(self, image_path: Path) -> MediaUploadResult:
        """上传本地图片供卡片内嵌使用（默认不支持，子类按需覆写）。"""
        del image_path
        return MediaUploadResult(ok=False, error="channel does not support image upload")

    def send_image(
        self, image_path: Path, *, caption: str | None = None
    ) -> ChannelDelivery:
        """向通道发送独立图片消息（默认不支持，子类按需覆写）。"""
        del image_path, caption
        return ChannelDelivery(ok=False, error="channel does not support image messages")

    def send_file(
        self, file_path: Path, *, display_name: str | None = None
    ) -> ChannelDelivery:
        """向通道发送独立文件消息（默认不支持，子类按需覆写）。"""
        del file_path, display_name
        return ChannelDelivery(ok=False, error="channel does not support file messages")
