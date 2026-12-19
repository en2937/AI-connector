"""AI-connector 协议常量、统一状态机定义与 Schema 加载器。

本模块仅依赖 Python 标准库，确保所有接入层（Hook、MCP、CLI）均可快速导入。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "1.0"
MAX_VOICE_BRIEF_CHARS = 40

# Phase 2 预留 BLE GATT Service UUID
DEFAULT_BLE_SERVICE_UUID = "a1c00001-7f2e-4d1a-9b8c-2026a1c00000"


class AgentState(StrEnum):
    """统一状态机 4 种核心离散状态。"""

    RUNNING = "Running"
    DONE = "Done"
    NEED_APPROVAL = "NeedApproval"
    ERROR = "Error"


class BreathMode(StrEnum):
    """LED 灯语闪烁或呼吸模式。"""

    OFF = "off"
    SOLID = "solid"
    SLOW_BREATH = "slow_breath"
    FAST_BLINK = "fast_blink"
    DOUBLE_FLASH = "double_flash"


class HapticPattern(StrEnum):
    """线性马达（LRA）震动指纹波形。"""

    NONE = "none"
    DOUBLE_SHORT = "double_short"
    RHYTHMIC_LONG = "rhythmic_long"
    TRIPLE_URGENT = "triple_urgent"


class RiskLevel(StrEnum):
    """风险分级引擎三档级别。"""

    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class DecisionBehavior(StrEnum):
    """审批决策动作。"""

    ALLOW = "allow"
    DENY = "deny"


class DecisionReasonCode(StrEnum):
    """结构化决策原因码，区分正常放行/拒批与 Fail-Closed。"""

    AUTO_L1 = "auto_l1"
    AUTO_L2 = "auto_l2"
    HUMAN_APPROVED = "human_approved"
    HUMAN_DENIED = "human_denied"
    TIMEOUT_FAIL_CLOSED = "timeout_fail_closed"
    RELAY_DISCONNECTED_FAIL_CLOSED = "relay_disconnected_fail_closed"
    PLAN_HASH_MISMATCH_FAIL_CLOSED = "plan_hash_mismatch_fail_closed"
    POLICY_DENIED = "policy_denied"
    GATEWAY_ERROR_FAIL_CLOSED = "gateway_error_fail_closed"


class SourceKind(StrEnum):
    """消息产生或转发的组件来源标识。"""

    CLAUDE_CODE_HOOK = "claude_code_hook"
    ANTIGRAVITY_HOOK = "antigravity_hook"
    DEEPSEEK_HARNESS_HOOK = "deepseek_harness_hook"
    CODEX_HOOK = "codex_hook"
    CODEX_APP_SERVER = "codex_app_server"
    MCP_SERVER = "mcp_server"
    CLI_PROBE = "cli_probe"
    PYTORCH_SDK = "pytorch_sdk"
    GATEWAY = "gateway"
    RELAY = "relay"
    HARDWARE = "hardware"
    AGENT_DELEGATION = "agent_delegation"


class AgentTaskStatus(StrEnum):
    """Agent 任务总线生命周期状态（与既有远程任务状态命名保持一致）。"""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"


class AgentTaskEventType(StrEnum):
    """Agent 任务生命周期事件类型。"""

    TASK_CREATED = "task_created"
    TASK_STARTED = "task_started"
    TASK_PROGRESS = "task_progress"
    TASK_WAITING_APPROVAL = "task_waiting_approval"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_CANCELLED = "task_cancelled"
    TASK_TIMEOUT = "task_timeout"


# 任务生命周期状态到统一 4 态状态机的权威映射（与 agent_task_record/event schema 保持同步）
AGENT_TASK_STATUS_TO_STATE: dict[AgentTaskStatus, AgentState] = {
    AgentTaskStatus.QUEUED: AgentState.RUNNING,
    AgentTaskStatus.RUNNING: AgentState.RUNNING,
    AgentTaskStatus.WAITING_APPROVAL: AgentState.NEED_APPROVAL,
    AgentTaskStatus.COMPLETED: AgentState.DONE,
    AgentTaskStatus.FAILED: AgentState.ERROR,
    AgentTaskStatus.CANCELLED: AgentState.ERROR,
    AgentTaskStatus.TIMEOUT: AgentState.ERROR,
}


@dataclass(frozen=True)
class StateProfile:
    """单个状态对应的紧凑编码、灯语及震动指纹配置。"""

    state: AgentState
    state_code: int
    color_rgb: tuple[int, int, int]
    breath_mode: BreathMode
    duration_ms: int
    haptic_pattern: HapticPattern

    def to_dict(self) -> dict[str, Any]:
        """转换为符合 state_machine.schema.json 的字典结构。"""
        return {
            "state": self.state.value,
            "state_code": self.state_code,
            "color_rgb": list(self.color_rgb),
            "breath_mode": self.breath_mode.value,
            "duration_ms": self.duration_ms,
            "haptic_pattern": self.haptic_pattern.value,
        }


# 四种离散状态的权威冻结映射表
STATE_PROFILES: dict[AgentState, StateProfile] = {
    AgentState.RUNNING: StateProfile(
        state=AgentState.RUNNING,
        state_code=0,
        color_rgb=(0, 122, 255),
        breath_mode=BreathMode.SLOW_BREATH,
        duration_ms=0,
        haptic_pattern=HapticPattern.NONE,
    ),
    AgentState.DONE: StateProfile(
        state=AgentState.DONE,
        state_code=1,
        color_rgb=(34, 197, 94),
        breath_mode=BreathMode.SOLID,
        duration_ms=3000,
        haptic_pattern=HapticPattern.DOUBLE_SHORT,
    ),
    AgentState.NEED_APPROVAL: StateProfile(
        state=AgentState.NEED_APPROVAL,
        state_code=2,
        color_rgb=(245, 158, 11),
        breath_mode=BreathMode.FAST_BLINK,
        duration_ms=0,
        haptic_pattern=HapticPattern.RHYTHMIC_LONG,
    ),
    AgentState.ERROR: StateProfile(
        state=AgentState.ERROR,
        state_code=3,
        color_rgb=(239, 68, 68),
        breath_mode=BreathMode.DOUBLE_FLASH,
        duration_ms=0,
        haptic_pattern=HapticPattern.TRIPLE_URGENT,
    ),
}


def get_protocol_root() -> Path:
    """定位协议契约根目录。

    开发态优先返回仓库根目录下的 `protocol/`，在通过 wheel 隔离安装
    （`uv tool install` / `pipx install`）时自动回退到打包内嵌的 `_protocol` 目录。
    """
    repo_candidate = Path(__file__).resolve().parents[2] / "protocol"
    if (repo_candidate / "schemas").is_dir():
        return repo_candidate

    pkg_candidate = Path(str(resources.files("ai_connector") / "_protocol"))
    if (pkg_candidate / "schemas").is_dir():
        return pkg_candidate

    raise FileNotFoundError(
        "未能定位 AI-connector 协议目录（既未找到仓库 protocol/，也未找到包内 _protocol/）。"
    )


def load_schema(name: str) -> dict[str, Any]:
    """按文件名加载 `protocol/schemas/` 下的 JSON Schema。"""
    filename = name if name.endswith(".json") else f"{name}.schema.json"
    schema_path = get_protocol_root() / "schemas" / filename
    if not schema_path.is_file():
        raise FileNotFoundError(f"协议 Schema 文件不存在: {schema_path}")
    return json.loads(schema_path.read_text(encoding="utf-8"))
