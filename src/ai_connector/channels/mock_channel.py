"""本地离线 Mock 交互通道。

用于在无网络、无飞书凭据环境下完整测试异步挂起、按钮回调、回复文本拒批
与断连 Fail-Closed 全链路。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_connector.channels.base import (
    CardActionAck,
    CardActionCallback,
    ChannelDelivery,
    ChannelHandlers,
    IncomingMessage,
    InteractionChannel,
    LauncherActionCallback,
    MediaUploadResult,
)
from ai_connector.gateway.info_generator import DualLayerPayload


@dataclass(frozen=True)
class MockCardRecord:
    """记录 Mock 通道发送或刷新的卡片快照。"""

    message_id: str
    approval_id: str | None
    plan_hash: str | None
    payload: DualLayerPayload


class MockChannel(InteractionChannel):
    """线程安全的本地内存 Mock 交互通道。"""

    def __init__(self, *, initially_connected: bool = True) -> None:
        self._lock = threading.RLock()
        self._connected = initially_connected
        self._fail_send = False
        self._handlers: ChannelHandlers | None = None
        self.sent_approval_cards: list[MockCardRecord] = []
        self.updated_cards: list[MockCardRecord] = []
        self.sent_event_cards: list[MockCardRecord] = []
        self.uploaded_images: list[dict[str, Any]] = []
        self.sent_images: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.sent_raw_cards: list[tuple[str, dict[str, Any]]] = []
        self.sent_raw_card_targets: list[tuple[str | None, str | None]] = []
        self.updated_raw_cards: list[tuple[str, dict[str, Any]]] = []
        self.sent_text_messages: list[str] = []
        self.sent_text_targets: list[tuple[str | None, str | None]] = []
        self._by_approval_id: dict[str, MockCardRecord] = {}
        self._by_message_id: dict[str, MockCardRecord] = {}

    @property
    def name(self) -> str:
        return "mock"

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def set_send_failure(self, should_fail: bool) -> None:
        """模拟卡片下发接口异常，用于测试下发失败时的 Fail-Closed 拦截。"""
        with self._lock:
            self._fail_send = should_fail

    def start(self, handlers: ChannelHandlers) -> None:
        with self._lock:
            self._handlers = handlers

    def stop(self) -> None:
        with self._lock:
            self._connected = False

    def send_approval_card(self, payload: DualLayerPayload) -> ChannelDelivery:
        with self._lock:
            if not self._connected or self._fail_send:
                return ChannelDelivery(
                    ok=False,
                    error="mock channel unavailable",
                )
            msg_id = f"mock_msg_{uuid.uuid4().hex[:12]}"
            card = payload.card_payload
            rec = MockCardRecord(
                message_id=msg_id,
                approval_id=card.approval_id,
                plan_hash=card.plan_hash,
                payload=payload,
            )
            self.sent_approval_cards.append(rec)
            if card.approval_id:
                self._by_approval_id[card.approval_id] = rec
            self._by_message_id[msg_id] = rec
            return ChannelDelivery(ok=True, message_id=msg_id)

    def update_approval_card(
        self, message_id: str, payload: DualLayerPayload
    ) -> ChannelDelivery:
        with self._lock:
            if not self._connected:
                return ChannelDelivery(ok=False, error="mock channel disconnected")
            card = payload.card_payload
            rec = MockCardRecord(
                message_id=message_id,
                approval_id=card.approval_id,
                plan_hash=card.plan_hash,
                payload=payload,
            )
            self.updated_cards.append(rec)
            self._by_message_id[message_id] = rec
            return ChannelDelivery(ok=True, message_id=message_id)

    def send_event_card(self, payload: DualLayerPayload) -> ChannelDelivery:
        with self._lock:
            if not self._connected or self._fail_send:
                return ChannelDelivery(ok=False, error="mock channel unavailable")
            msg_id = f"mock_evt_{uuid.uuid4().hex[:12]}"
            rec = MockCardRecord(
                message_id=msg_id,
                approval_id=None,
                plan_hash=None,
                payload=payload,
            )
            self.sent_event_cards.append(rec)
            return ChannelDelivery(ok=True, message_id=msg_id)

    def send_raw_card(
        self,
        card_dict: dict[str, Any],
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        with self._lock:
            if not self._connected or self._fail_send:
                return ChannelDelivery(ok=False, error="mock channel unavailable")
            msg_id = f"mock_raw_{uuid.uuid4().hex[:12]}"
            self.sent_raw_cards.append((msg_id, card_dict))
            self.sent_raw_card_targets.append((receive_id, receive_id_type))
            return ChannelDelivery(ok=True, message_id=msg_id)

    def update_raw_card(
        self, message_id: str, card_dict: dict[str, Any]
    ) -> ChannelDelivery:
        with self._lock:
            if not self._connected:
                return ChannelDelivery(ok=False, error="mock channel disconnected")
            self.updated_raw_cards.append((message_id, card_dict))
            return ChannelDelivery(ok=True, message_id=message_id)

    def send_text_message(
        self,
        text: str,
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
    ) -> ChannelDelivery:
        with self._lock:
            if not self._connected or self._fail_send:
                return ChannelDelivery(ok=False, error="mock channel unavailable")
            msg_id = f"mock_txt_{uuid.uuid4().hex[:12]}"
            self.sent_text_messages.append(text)
            self.sent_text_targets.append((receive_id, receive_id_type))
            return ChannelDelivery(ok=True, message_id=msg_id)

    def simulate_incoming_message(
        self,
        text: str,
        *,
        operator_id: str = "mock-user",
        chat_type: str = "p2p",
        chat_id: str = "oc_mock",
        message_id: str | None = None,
    ) -> object:
        """模拟用户在手机端主动发送顶层文本消息（如 /task）。"""
        with self._lock:
            handlers = self._handlers
        if handlers is None:
            raise RuntimeError("MockChannel 尚未调用 start(handlers)")
        if handlers.on_incoming_message is None:
            return None
        return handlers.on_incoming_message(
            IncomingMessage(
                message_id=message_id or f"mock_in_{uuid.uuid4().hex[:10]}",
                chat_id=chat_id,
                chat_type=chat_type,
                text=text,
                operator_id=operator_id,
            )
        )

    def simulate_launcher_action(
        self,
        action: str,
        *,
        message_id: str,
        panel_id: str | None = None,
        task_id: str | None = None,
        selected_option: str | None = None,
        form_value: dict[str, Any] | None = None,
        operator_id: str = "mock-user",
    ) -> CardActionAck:
        """模拟用户在启动器/控制卡片上切换下拉项或点击提交/中止按钮。"""
        with self._lock:
            handlers = self._handlers
        if handlers is None:
            raise RuntimeError("MockChannel 尚未调用 start(handlers)")
        if handlers.on_launcher_action is None:
            raise RuntimeError("MockChannel 未注册 on_launcher_action")
        ack = handlers.on_launcher_action(
            LauncherActionCallback(
                action=action,
                panel_id=panel_id,
                task_id=task_id,
                selected_option=selected_option,
                form_value=dict(form_value or {}),
                operator_id=operator_id,
                open_message_id=message_id,
            )
        )
        if ack.refreshed_raw_card is not None:
            self.update_raw_card(message_id, ack.refreshed_raw_card)
        return ack

    def upload_image(self, image_path: Path) -> MediaUploadResult:
        with self._lock:
            if not self._connected or self._fail_send:
                return MediaUploadResult(ok=False, error="mock channel unavailable")
            key = f"mock_img_{uuid.uuid4().hex[:12]}"
            self.uploaded_images.append({"image_key": key, "path": str(image_path)})
            return MediaUploadResult(ok=True, media_key=key)

    def send_image(
        self, image_path: Path, *, caption: str | None = None
    ) -> ChannelDelivery:
        upload = self.upload_image(image_path)
        if not upload.ok or not upload.media_key:
            return ChannelDelivery(ok=False, error=upload.error)
        with self._lock:
            msg_id = f"mock_img_msg_{uuid.uuid4().hex[:12]}"
            self.sent_images.append(
                {
                    "message_id": msg_id,
                    "image_key": upload.media_key,
                    "path": str(image_path),
                    "caption": caption,
                }
            )
            return ChannelDelivery(ok=True, message_id=msg_id)

    def send_file(
        self, file_path: Path, *, display_name: str | None = None
    ) -> ChannelDelivery:
        with self._lock:
            if not self._connected or self._fail_send:
                return ChannelDelivery(ok=False, error="mock channel unavailable")
            msg_id = f"mock_file_msg_{uuid.uuid4().hex[:12]}"
            file_key = f"mock_file_{uuid.uuid4().hex[:12]}"
            self.sent_files.append(
                {
                    "message_id": msg_id,
                    "file_key": file_key,
                    "path": str(file_path),
                    "display_name": display_name or file_path.name,
                }
            )
            return ChannelDelivery(ok=True, message_id=msg_id)

    def simulate_button_click(
        self,
        approval_id: str,
        *,
        action: str,
        plan_hash: str | None = None,
        instruction: str | None = None,
        selected_option: str | None = None,
        operator_id: str = "mock-user",
    ) -> CardActionAck:
        """模拟用户在手机端点击批准或拒绝按钮。"""
        with self._lock:
            handlers = self._handlers
            rec = self._by_approval_id.get(approval_id)
            effective_hash = plan_hash if plan_hash is not None else (
                rec.plan_hash if rec and rec.plan_hash else ""
            )
            msg_id = rec.message_id if rec else None

        if handlers is None:
            raise RuntimeError("MockChannel 尚未调用 start(handlers)")

        ack = handlers.on_card_action(
            CardActionCallback(
                approval_id=approval_id,
                plan_hash=effective_hash,
                action=action,
                operator_id=operator_id,
                instruction=instruction,
                selected_option=selected_option,
                open_message_id=msg_id,
            )
        )
        if ack.refreshed_payload is not None and msg_id is not None:
            self.update_approval_card(msg_id, ack.refreshed_payload)
        return ack

    def simulate_reply_text(
        self,
        message_id: str,
        text: str,
        *,
        operator_id: str = "mock-user",
        reply_message_id: str | None = None,
    ) -> object:
        """模拟用户在交互卡片下直接回复文本作为拒绝原因。"""
        with self._lock:
            handlers = self._handlers
        if handlers is None:
            raise RuntimeError("MockChannel 尚未调用 start(handlers)")
        if handlers.on_reply_message is not None:
            reply_id = reply_message_id or f"mock_reply_{uuid.uuid4().hex[:10]}"
            return handlers.on_reply_message(message_id, text, operator_id, reply_id)
        return handlers.on_reply_text(message_id, text, operator_id)

    def simulate_disconnect(self, reason: str = "mock_ws_disconnect") -> None:
        """模拟长连接断开并通知网关触发 Fail-Closed。"""
        with self._lock:
            self._connected = False
            handlers = self._handlers
        if handlers is not None and handlers.on_disconnect is not None:
            handlers.on_disconnect(reason)

    def simulate_reconnect(self) -> None:
        """模拟长连接恢复上线。"""
        with self._lock:
            self._connected = True
