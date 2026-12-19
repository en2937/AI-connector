"""AI-connector 交互通道包。

提供与 Core Gateway 解耦的通道抽象接口、本地离线 MockChannel
以及基于 lark-oapi 的飞书 WebSocket 长连接与交互式卡片适配器。
"""

from ai_connector.channels.base import (
    CardActionAck,
    CardActionCallback,
    ChannelDelivery,
    ChannelHandlers,
    InteractionChannel,
)
from ai_connector.channels.mock_channel import MockChannel

__all__ = [
    "ChannelDelivery",
    "CardActionCallback",
    "CardActionAck",
    "ChannelHandlers",
    "InteractionChannel",
    "MockChannel",
]
