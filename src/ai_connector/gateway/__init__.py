"""AI-connector Core Gateway 中枢包。

包含声明式风险分级引擎、双层信息生成器、异步审批挂起状态机、
本地 IPC HTTP/JSON 服务端及守护进程编排器。
"""

from ai_connector.gateway.info_generator import (
    STATE_TO_CARD_TEMPLATE,
    CardDetailPayload,
    DualLayerInfoGenerator,
    DualLayerPayload,
    clamp_voice_brief,
)
from ai_connector.gateway.risk_engine import RiskAssessment, RiskEngine

__all__ = [
    "RiskAssessment",
    "RiskEngine",
    "STATE_TO_CARD_TEMPLATE",
    "CardDetailPayload",
    "DualLayerPayload",
    "DualLayerInfoGenerator",
    "clamp_voice_brief",
]
