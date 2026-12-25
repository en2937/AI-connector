"""AI-connector 本地配置加载、安全基线校验与示例 TOML 生成模块。

默认配置文件路径为 `~/.ai-connector/config.toml`，支持通过环境变量
`AI_CONNECTOR_CONFIG` 或显式参数覆盖。全程仅依赖 Python 3.11+ 标准库。
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ai_connector.protocol import DEFAULT_BLE_SERVICE_UUID, MAX_VOICE_BRIEF_CHARS

DEFAULT_CONFIG_DIR = Path.home() / ".ai-connector"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.toml"
CONFIG_ENV_VAR = "AI_CONNECTOR_CONFIG"
CONFIG_VERSION = "1.0"
DEFAULT_WORKSPACE_BASE_DIR_TEXT = "~/projects"

_ALLOWED_IPC_MODES = frozenset({"auto", "unix_socket", "tcp_loopback"})
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_ALLOWED_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})
_ALLOWED_SEMANTIC_PROVIDERS = frozenset({"rule_based", "openai_compatible", "ollama"})
_ALLOWED_RELAY_MODES = frozenset({"disabled", "wss", "tailscale", "cloudflare_tunnel"})
_ALLOWED_MOBILE_PROVIDERS = frozenset({"none", "mock", "feishu"})
_ALLOWED_UNKNOWN_RISK = frozenset({"L2", "L3"})
_ALLOWED_FEISHU_RECEIVE_ID_TYPES = frozenset({"chat_id", "open_id", "user_id"})
_ALLOWED_PRIVACY_MODES = frozenset({"strict", "blind", "debug"})
_ALLOWED_REMOTE_LAUNCHERS = frozenset({"agy", "antigravity_desktop", "auto"})
_ALLOWED_REMOTE_MODES = frozenset({"default", "plan", "accept-edits", "auto"})
_ALLOWED_AGENT_LAUNCHERS = frozenset(
    {"auto", "antigravity_desktop", "agy", "claude_code", "deepseek_harness", "codex_app_server"}
)
_MAX_AGENTS = 16
_MAX_AGENT_CAPABILITIES = 32
_MAX_AGENT_WORKSPACE_ROOTS = 16
_MAX_AGENT_DELEGATORS = 16
_MAX_DELEGATION_PAIRS = 32
_MAX_AGENT_DEPTH = 8
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_AGENT_CAPABILITY_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
# 疑似密钥/Token 的配置键标记：仅用于新增多 Agent 配置节的 Fail-Closed 扫描
_SECRET_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "credential",
    "authorization",
)


class ConfigError(Exception):
    """配置读取或解析基础异常。"""


class ConfigValidationError(ConfigError):
    """配置项违反安全基线或格式校验时抛出。"""


@dataclass(frozen=True)
class GatewayConfig:
    """Core Gateway 守护进程本地绑定、鉴权与存储配置。"""

    ipc_mode: str = "auto"
    unix_socket_path: Path = Path("~/.ai-connector/gateway.sock").expanduser()
    tcp_host: str = "127.0.0.1"
    tcp_port: int = 19780
    db_path: Path = Path("~/.ai-connector/state.db").expanduser()
    log_level: str = "INFO"
    auth_token_path: Path = Path("~/.ai-connector/gateway.token").expanduser()
    auth_token_env: str = "AI_CONNECTOR_IPC_TOKEN"
    sweep_interval_seconds: float = 1.0


@dataclass(frozen=True)
class ApprovalConfig:
    """风险分级与 HITL Fail-Closed 审批策略配置（纯声明式，严禁动态插件）。"""

    default_timeout_seconds: int = 300
    fail_closed: bool = True
    remote_forward_delay_seconds: float = 0.0
    desktop_prompt_enabled: bool = True
    desktop_prompt_sources: tuple[str, ...] = (
        "antigravity_hook",
        "claude_code_hook",
        "deepseek_harness_hook",
        "mcp_server",
    )
    l1_auto_allow_tools: tuple[str, ...] = (
        "Read",
        "Glob",
        "Grep",
        "LS",
        "View",
        "read_file",
        "view_file",
        "list_dir",
        "find_by_name",
        "grep_search",
    )
    l2_log_allow_tools: tuple[str, ...] = (
        "Write",
        "Edit",
        "MultiEdit",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    )
    l3_require_approval_tools: tuple[str, ...] = (
        "Bash",
        "run_command",
        "request_human_decision",
        "request_remote_decision",
        "slurm_submit",
    )
    l3_bash_patterns: tuple[str, ...] = (
        r"rm\s+-rf",
        r"git\s+push",
        r"mkfs",
        r"dd\s+if=",
        r"chmod\s+-R\s+777",
        r"scancel",
    )
    l1_bash_patterns: tuple[str, ...] = (
        r"^\s*(ls|pwd|cat|head|tail|grep|rg|find|git\s+status|git\s+log|git\s+diff|nvidia-smi|squeue|sacct|whoami|uname)(?=\s|$)",
    )
    l2_bash_patterns: tuple[str, ...] = (
        r"^\s*(pytest|uv\s+run\s+pytest|python\s+-m\s+pytest|ruff\s+check)(?=\s|$)",
    )
    l3_path_patterns: tuple[str, ...] = (
        r"(^|[/\\])\.env(\.|$)",
        r"config\.toml$",
        r"(^|[/\\])checkpoints?([/\\]|$)",
        r"train[\w-]*\.(py|ya?ml|json)$",
    )
    unknown_tool_default_risk: str = "L3"


@dataclass(frozen=True)
class SemanticConfig:
    """语义压缩器配置，短文本摘要最多 40 字。"""

    max_voice_brief_chars: int = MAX_VOICE_BRIEF_CHARS
    provider: str = "rule_based"
    endpoint: str = "http://127.0.0.1:11434/v1"
    model: str = "qwen2.5:3b"
    api_key_env: str = "AI_CONNECTOR_LLM_API_KEY"
    timeout_seconds: float = 4.0


@dataclass(frozen=True)
class RelayConfig:
    """纯出站加密中继配置（明文代码与日志永不落盘第三方中继）。"""

    mode: str = "disabled"
    wss_url: str = ""
    e2e_key_env: str = "AI_CONNECTOR_E2E_KEY"
    heartbeat_interval_seconds: int = 20


@dataclass(frozen=True)
class MobileConfig:
    """移动端交互通道配置。"""

    provider: str = "none"
    webhook_url_env: str = "AI_CONNECTOR_MOBILE_WEBHOOK"
    feishu_app_id_env: str = "AI_CONNECTOR_FEISHU_APP_ID"
    feishu_app_secret_env: str = "AI_CONNECTOR_FEISHU_APP_SECRET"
    feishu_receive_id: str = ""
    feishu_receive_id_type: str = "chat_id"
    feishu_domain: str = "https://open.feishu.cn"
    privacy_mode: str = "strict"
    detail_web_base_url: str = ""


@dataclass(frozen=True)
class HardwareConfig:
    """Phase 2 BLE 随身微硬件适配器配置。"""

    enabled: bool = False
    device_name_prefix: str = "AI-Conn"
    ble_service_uuid: str = DEFAULT_BLE_SERVICE_UUID


@dataclass(frozen=True)
class RemoteLaunchConfig:
    """从手机飞书主动发起本地远程任务及新建工作区的安全配置。"""

    enabled: bool = False
    allowed_operator_ids: tuple[str, ...] = ()
    workspace_base_dir: Path = Path(DEFAULT_WORKSPACE_BASE_DIR_TEXT).expanduser()
    projects_dir: Path = Path("~/.gemini/config/projects").expanduser()
    conversation_db_paths: tuple[Path, ...] = (
        Path("~/.gemini/antigravity-cli/conversation_summaries.db").expanduser(),
        Path("~/.gemini/antigravity/conversation_summaries.db").expanduser(),
    )
    launcher: str = "agy"
    agy_binary: str = "agy"
    desktop_model: str = ""
    desktop_app_data_dir: Path = Path("~/.gemini/antigravity").expanduser()
    desktop_poll_interval_seconds: float = 1.5
    default_mode: str = "default"
    task_timeout_seconds: int = 1800
    max_concurrent_tasks: int = 2


@dataclass(frozen=True)
class AgentRemoteLaunchConfig:
    """单个 Agent 的可选远程启动声明（仅声明启动方式，严禁保存任何密钥或 Token）。"""

    enabled: bool = False
    launcher: str = "auto"
    binary: str = ""
    args: tuple[str, ...] = ()
    default_mode: str = "default"
    task_timeout_seconds: int = 1800
    max_concurrent_tasks: int = 1


@dataclass(frozen=True)
class AgentConfig:
    """`[[agents]]` 数组表声明的单个 Agent 注册配置。"""

    agent_id: str
    display_name: str
    enabled: bool = True
    capabilities: tuple[str, ...] = ()
    workspace_roots: tuple[Path, ...] = ()
    allowed_delegators: tuple[str, ...] = ()
    description: str = ""
    remote_launch: AgentRemoteLaunchConfig = AgentRemoteLaunchConfig()


@dataclass(frozen=True)
class DelegationPair:
    """`[[delegation.allowed_pairs]]` 声明的单条 Agent 间委派方向白名单。"""

    from_agent: str
    to_agent: str


@dataclass(frozen=True)
class DelegationConfig:
    """`[delegation]` 多 Agent 委派总开关、深度、超时与并发限制配置。"""

    enabled: bool = False
    default_agent: str = ""
    max_depth: int = 1
    allowed_pairs: tuple[DelegationPair, ...] = ()
    task_timeout_seconds: int = 1800
    max_concurrent_tasks: int = 2
    # 单个父任务允许创建的直接子任务数量上限（默认 8），用于阻断无限重试/扇出
    max_children_per_parent: int = 8


@dataclass(frozen=True)
class ProbeConfig:
    """科研实验探针（`ai-conn run`）默认行为配置。"""

    auto_diagnose: bool = False
    diagnose_timeout_seconds: int = 300
    diagnose_tail_lines: int = 50


@dataclass(frozen=True)
class AppConfig:
    """AI-connector 完整顶层配置。"""

    config_version: str = CONFIG_VERSION
    gateway: GatewayConfig = GatewayConfig()
    approval: ApprovalConfig = ApprovalConfig()
    semantic: SemanticConfig = SemanticConfig()
    relay: RelayConfig = RelayConfig()
    mobile: MobileConfig = MobileConfig()
    hardware: HardwareConfig = HardwareConfig()
    remote_launch: RemoteLaunchConfig = RemoteLaunchConfig()
    agents: tuple[AgentConfig, ...] = ()
    delegation: DelegationConfig = DelegationConfig()
    probe: ProbeConfig = ProbeConfig()
    source_path: Path | None = None


def resolve_config_path(config_path: Path | str | None = None) -> Path:
    """按优先级解析配置文件路径：显式参数 > 环境变量 > 默认 ~/.ai-connector/config.toml。"""
    if config_path is not None:
        return Path(config_path).expanduser()

    env_path = os.environ.get(CONFIG_ENV_VAR, "").strip()
    if env_path:
        return Path(env_path).expanduser()

    return DEFAULT_CONFIG_PATH


def _toml_escape_string(value: str) -> str:
    """转义 TOML 基本字符串内的反斜杠与双引号。"""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def render_example_config(*, base_dir: Path | str | None = None) -> str:
    """生成带简体中文注释的标准 `~/.ai-connector/config.toml` 示例内容。"""
    if base_dir is None:
        socket_str = "~/.ai-connector/gateway.sock"
        db_str = "~/.ai-connector/state.db"
        token_str = "~/.ai-connector/gateway.token"
    else:
        base_posix = Path(base_dir).expanduser().as_posix().rstrip("/")
        socket_str = f"{base_posix}/gateway.sock"
        db_str = f"{base_posix}/state.db"
        token_str = f"{base_posix}/gateway.token"

    socket_escaped = _toml_escape_string(socket_str)
    db_escaped = _toml_escape_string(db_str)
    token_escaped = _toml_escape_string(token_str)

    return f'''# AI-connector 配置文件（Local-First 异步科研与 AI Agent 中枢网关）
# 说明：本系统严守零强制 OAuth 登录与明文代码永不落盘第三方中继原则。
# 所有敏感密钥均通过环境变量名间接引用，切勿将真实密钥明文写入本文件。

config_version = "{CONFIG_VERSION}"

[gateway]
# IPC 通信模式："auto"（POSIX 用 Unix Socket，Windows 用 127.0.0.1 回环）、"unix_socket" 或 "tcp_loopback"
ipc_mode = "auto"
unix_socket_path = "{socket_escaped}"
# 安全铁律：仅允许绑定本地回环地址（"127.0.0.1" / "::1" / "localhost"）
tcp_host = "127.0.0.1"
tcp_port = 19780
db_path = "{db_escaped}"
log_level = "INFO"
# 本地 IPC 鉴权 Token 文件与环境变量名
auth_token_path = "{token_escaped}"
auth_token_env = "AI_CONNECTOR_IPC_TOKEN"
sweep_interval_seconds = 1.0

[approval]
# L3 高危审批超时窗口（秒），默认 300 秒（5 分钟）
default_timeout_seconds = 300
# 安全底线：网络断联、PlanHash 不一致或超时一律 Fail-Closed 拒绝执行，不可关闭
fail_closed = true
# 可选防打扰延迟转发（秒）：大于 0 时若在倒计时内已由本机处理，则不再向飞书发卡打扰手机
remote_forward_delay_seconds = 0.0
# 是否在电脑桌面同步弹出轻量原生确认窗（与飞书卡片双端竞速显示，任一端操作后另一端自动关闭/刷新；无图形环境自动跳过）
desktop_prompt_enabled = true
# 允许弹出本机桌面确认窗的来源列表（默认排除 Codex 等桌面端原生已有 UI 的来源）
desktop_prompt_sources = ["antigravity_hook", "claude_code_hook", "deepseek_harness_hook", "mcp_server"]
l1_auto_allow_tools = ["Read", "Glob", "Grep", "LS", "View", "read_file", "view_file", "list_dir", "find_by_name", "grep_search"]
l2_log_allow_tools = ["Write", "Edit", "MultiEdit", "write_file", "edit_file", "replace_file_content", "multi_replace_file_content"]
l3_require_approval_tools = ["Bash", "run_command", "request_human_decision", "request_remote_decision", "slurm_submit"]
l3_bash_patterns = [
  "rm\\\\s+-rf",
  "git\\\\s+push",
  "mkfs",
  "dd\\\\s+if=",
  "chmod\\\\s+-R\\\\s+777",
  "scancel",
]
l1_bash_patterns = [
  "^\\\\s*(ls|pwd|cat|head|tail|grep|rg|find|git\\\\s+status|git\\\\s+log|git\\\\s+diff|nvidia-smi|squeue|sacct|whoami|uname)(?=\\\\s|$)",
]
l2_bash_patterns = [
  "^\\\\s*(pytest|uv\\\\s+run\\\\s+pytest|python\\\\s+-m\\\\s+pytest|ruff\\\\s+check)(?=\\\\s|$)",
]
l3_path_patterns = [
  "(^|[/\\\\\\\\])\\\\.env(\\\\.|$)",
  "config\\\\.toml$",
  "(^|[/\\\\\\\\])checkpoints?([/\\\\\\\\]|$)",
  "train[\\\\w-]*\\\\.(py|ya?ml|json)$",
]
# 未知工具默认风险级别（"L2" 或 "L3"，默认严格 L3）
unknown_tool_default_risk = "L3"

[semantic]
# 短文本摘要硬性上限（<= 40 字）
max_voice_brief_chars = {MAX_VOICE_BRIEF_CHARS}
# 可选："rule_based"（零外部依赖规则压缩）、"ollama"（本地模型）、"openai_compatible"
provider = "rule_based"
endpoint = "http://127.0.0.1:11434/v1"
model = "qwen2.5:3b"
api_key_env = "AI_CONNECTOR_LLM_API_KEY"
# LLM 语义压缩请求超时（秒，建议 3.0-5.0；超时或失败自动无缝回退至 rule_based）
timeout_seconds = 4.0

[relay]
# 内网穿透模式："disabled"、"wss"（纯出站加密 WebSocket）、"tailscale"、"cloudflare_tunnel"
mode = "disabled"
# 当 mode = "wss" 时必须使用 wss:// 加密协议，严禁使用明文 ws://
wss_url = ""
e2e_key_env = "AI_CONNECTOR_E2E_KEY"
heartbeat_interval_seconds = 20

[mobile]
# 唯一移动端交互通道："feishu"（飞书，或 "none" / "mock" 用于离线调试）
provider = "none"
webhook_url_env = "AI_CONNECTOR_MOBILE_WEBHOOK"
# 飞书自建应用 WebSocket 长连接配置（建议单独注册个人独立测试团队，避免挂靠学校/公司企业组织）
feishu_app_id_env = "AI_CONNECTOR_FEISHU_APP_ID"
feishu_app_secret_env = "AI_CONNECTOR_FEISHU_APP_SECRET"
feishu_receive_id = ""
feishu_receive_id_type = "chat_id"
feishu_domain = "https://open.feishu.cn"
# 外发隐私分级："strict"（默认强脱敏，隐藏代码 Diff 与密钥）、"blind"（盲推，只发编号与哈希）、"debug"（调试-仍脱敏密钥）
privacy_mode = "strict"
# 可选本机/Tailscale 详情页基础 URL（例如 "http://127.0.0.1:19780" 或 "https://my-mac.tailnet.ts.net"）
detail_web_base_url = ""

[hardware]
# Phase 2 随身微硬件 BLE GATT 预留配置
enabled = false
device_name_prefix = "AI-Conn"
ble_service_uuid = "{DEFAULT_BLE_SERVICE_UUID}"

[remote_launch]
# 从飞书主动发起远程任务并新建工作区（默认关闭，需配合 allowed_operator_ids 白名单）
enabled = false
# 仅允许白名单内的飞书 open_id 触发任务或新建工作区（Fail-Closed）
allowed_operator_ids = []
# 新建工作区默认父目录（严格防路径穿越，禁止跳出此目录）
workspace_base_dir = "~/projects"
projects_dir = "~/.gemini/config/projects"
conversation_db_paths = [
  "~/.gemini/antigravity-cli/conversation_summaries.db",
  "~/.gemini/antigravity/conversation_summaries.db",
]
# 远程任务执行器："agy"（后台 CLI）、"antigravity_desktop"（桌面端原生对话）或 "auto"（桌面端优先，离线回退 CLI）
launcher = "agy"
agy_binary = "agy"
# 桌面端原生对话可选默认模型（空字符串表示沿用 Antigravity 默认模型；支持 "flash"、"pro" 等）
desktop_model = ""
desktop_app_data_dir = "~/.gemini/antigravity"
desktop_poll_interval_seconds = 1.5
# 默认执行模式："default"、"plan"、"accept-edits" 或 "auto"
default_mode = "default"
task_timeout_seconds = 1800
max_concurrent_tasks = 2

# ===== 多 Agent 路由与委派（默认关闭）=====
# 使用 [[agents]] 数组表声明参与委派的 Agent（默认不预置任何 Agent）
# [[agents]]
# id = "antigravity"
# display_name = "Google Antigravity"
# enabled = true
# capabilities = ["code.edit", "shell.exec"]
# workspace_roots = ["~/projects"]
# allowed_delegators = []
#
# [[agents]]
# id = "dsh"                             # Agent 唯一标识（仅字母数字及 . _ : -）；DSH 默认 id 为 dsh
# display_name = "DeepSeek Harness"      # 显示名，缺省沿用 id
# enabled = true                         # 禁用后网关必须拒绝向其派发任何任务
# capabilities = ["code.edit", "shell.exec"]
# workspace_roots = ["~/projects"]       # 允许该 Agent 操作的本地绝对工作区根目录白名单
# allowed_delegators = ["antigravity"]   # 允许向本 Agent 委派任务的来源 Agent 白名单
#
# [agents.remote_launch]                 # 可选的 per-agent 远程启动声明（严禁写入密钥/Token）
# enabled = false
# launcher = "auto"                      # 可选 "auto" | "antigravity_desktop" | "agy" | "claude_code" | "deepseek_harness"
# launcher = "codex_app_server"          # 用于 id = "codex" 的声明
# binary = ""
# args = []
# default_mode = "default"
# task_timeout_seconds = 1800
# max_concurrent_tasks = 1
#
[delegation]
# 多 Agent 委派总开关：默认 false（Fail-Closed），未显式开启前不会路由任何 Agent 间任务
enabled = false
# 未显式指定目标 Agent 时的默认执行 Agent；启用时必填，且必须为已定义并启用的 Agent id
default_agent = ""
# 最大委派深度（0..8）：根任务深度为 0，每向下一层委派 +1，超过即拒绝
max_depth = 1
# 单个父任务允许创建的直接子任务数量上限（1..64，默认 8，超出即 Fail-Closed 拒绝，阻断无限重试）
max_children_per_parent = 8
# 单个委派任务超时窗口（秒，30..86400），超时一律 Fail-Closed
task_timeout_seconds = 1800
# 同一时刻允许运行的委派任务并发上限（1..10）
max_concurrent_tasks = 2

# 允许的委派方向白名单（from -> to），默认空表示禁止任何 Agent 间委派
# [[delegation.allowed_pairs]]
# from_agent = "antigravity"
# to_agent = "dsh"

[probe]
# 实验崩溃（OOM / Loss NaN / 非零退出码）时是否自动请求诊断并下发 L3 修复预案审批
auto_diagnose = false
diagnose_timeout_seconds = 300
diagnose_tail_lines = 50
'''


def write_example_config(
    config_path: Path | str | None = None,
    *,
    overwrite: bool = False,
) -> Path:
    """将示例配置写入磁盘并创建必要父目录。"""
    target = resolve_config_path(config_path)
    if target.exists() and not overwrite:
        raise FileExistsError(f"配置文件已存在（若需覆盖请传入 overwrite=True）: {target}")

    target.parent.mkdir(parents=True, exist_ok=True)
    use_custom_base = target != DEFAULT_CONFIG_PATH
    content = render_example_config(base_dir=target.parent if use_custom_base else None)
    target.write_text(content, encoding="utf-8")

    # POSIX 下收敛目录和配置文件权限，防止同机多用户实验室服务器越权读取
    if os.name == "posix":
        try:
            os.chmod(target.parent, 0o700)
            os.chmod(target, 0o600)
        except OSError:
            pass

    return target


def _expect_section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    val = raw.get(name)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ConfigValidationError(f"配置节 [{name}] 必须为表结构")
    return val


def _expect_str(
    data: dict[str, Any], key: str, default: str, *, label: str | None = None
) -> str:
    name = label or key
    val = data.get(key, default)
    if not isinstance(val, str):
        raise ConfigValidationError(f"配置项 {name} 必须为字符串")
    return val


def _expect_bool(
    data: dict[str, Any], key: str, default: bool, *, label: str | None = None
) -> bool:
    name = label or key
    val = data.get(key, default)
    if not isinstance(val, bool):
        raise ConfigValidationError(f"配置项 {name} 必须为布尔值")
    return val


def _expect_int(
    data: dict[str, Any], key: str, default: int, *, label: str | None = None
) -> int:
    name = label or key
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigValidationError(f"配置项 {name} 必须为整数")
    return val


def _expect_float(
    data: dict[str, Any], key: str, default: float, *, label: str | None = None
) -> float:
    name = label or key
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigValidationError(f"配置项 {name} 必须为数值")
    return float(val)


def _compile_patterns(key: str, patterns: tuple[str, ...]) -> None:
    for pat in patterns:
        try:
            re.compile(pat)
        except re.error as exc:
            raise ConfigValidationError(
                f"配置项 {key} 包含非法正则表达式 {pat!r}: {exc}"
            ) from exc


def _expect_str_tuple(
    data: dict[str, Any],
    key: str,
    default: tuple[str, ...],
    *,
    label: str | None = None,
) -> tuple[str, ...]:
    name = label or key
    val = data.get(key)
    if val is None:
        return default
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ConfigValidationError(f"配置项 {name} 必须为字符串数组")
    return tuple(val)


def _is_secret_like_key(key: str) -> bool:
    """判断配置键是否疑似明文密钥/Token 字段（`*_env` 形式仅引用环境变量名，不视为密钥值）。"""
    normalized = key.strip().lower()
    if normalized.endswith("_env"):
        return False
    return any(marker in normalized for marker in _SECRET_KEY_MARKERS)


def _assert_no_secret_literals(value: Any, path: str) -> None:
    """递归拒绝新增多 Agent 配置节中的密钥/Token 字段与明文私钥（Fail-Closed 安全基线）。"""
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            if _is_secret_like_key(key_text):
                raise ConfigValidationError(
                    f"配置项 {path}.{key_text} 疑似密钥/Token 字段：安全基线禁止在 config.toml 中保存明文密钥或 Token，请通过环境变量注入凭据"
                )
            _assert_no_secret_literals(child, f"{path}.{key_text}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _assert_no_secret_literals(child, f"{path}[{index}]")
    elif isinstance(value, str):
        upper_value = value.upper()
        if "-----BEGIN" in upper_value and "PRIVATE KEY-----" in upper_value:
            raise ConfigValidationError(
                f"配置项 {path} 疑似包含明文私钥：安全基线禁止在 config.toml 中保存密钥"
            )


def _validate_agent_id(value: str, label: str) -> str:
    """校验 Agent 唯一标识，规则与 common.schema.json 的 agent_id 保持一致。"""
    cleaned = value.strip()
    if not cleaned:
        raise ConfigValidationError(f"配置项 {label} 不能为空")
    if not _AGENT_ID_RE.match(cleaned):
        raise ConfigValidationError(
            f"配置项 {label} 非法: {cleaned!r}（仅允许字母数字及 . _ : -，首字符须为字母或数字，最长 64 字符）"
        )
    return cleaned


def _parse_workspace_root(value: str, label: str) -> Path:
    """校验并展开工作区根目录：必须是本地绝对路径、禁止路径穿越、禁止文件系统根目录。"""
    text = value.strip()
    if not text:
        raise ConfigValidationError(f"配置项 {label} 不能为空")
    raw_path = Path(text)
    if ".." in raw_path.parts:
        raise ConfigValidationError(f"配置项 {label} 禁止包含 '..' 路径穿越: {text!r}")
    expanded = raw_path.expanduser()
    if ".." in expanded.parts:
        raise ConfigValidationError(f"配置项 {label} 禁止包含 '..' 路径穿越: {text!r}")
    if not expanded.is_absolute():
        raise ConfigValidationError(
            f"配置项 {label} 必须为本地绝对路径（支持 ~ 展开）: {text!r}"
        )
    if expanded == expanded.parent:
        raise ConfigValidationError(f"配置项 {label} 不能是文件系统根目录: {text!r}")
    return expanded


def _parse_agent_remote_launch(raw: Any, path: str) -> AgentRemoteLaunchConfig:
    """解析单个 Agent 的可选远程启动声明，禁止任何密钥/Token 键。"""
    if raw is None:
        return AgentRemoteLaunchConfig()
    if not isinstance(raw, dict):
        raise ConfigValidationError(f"配置项 {path} 必须为表结构")
    _assert_no_secret_literals(raw, path)
    allowed_keys = {
        "enabled",
        "launcher",
        "binary",
        "args",
        "default_mode",
        "task_timeout_seconds",
        "max_concurrent_tasks",
    }
    unknown = sorted(set(raw) - allowed_keys)
    if unknown:
        raise ConfigValidationError(
            f"配置项 {path} 包含未知键: {', '.join(unknown)}（允许的键: {', '.join(sorted(allowed_keys))}）"
        )

    enabled = _expect_bool(raw, "enabled", False, label=f"{path}.enabled")
    launcher = _expect_str(raw, "launcher", "auto", label=f"{path}.launcher").strip()
    if launcher not in _ALLOWED_AGENT_LAUNCHERS:
        raise ConfigValidationError(
            f"配置项 {path}.launcher 非法: {launcher!r}（允许: {', '.join(sorted(_ALLOWED_AGENT_LAUNCHERS))}）"
        )
    binary = _expect_str(raw, "binary", "", label=f"{path}.binary").strip()
    if len(binary) > 260:
        raise ConfigValidationError(f"配置项 {path}.binary 最长 260 字符")
    raw_args = _expect_str_tuple(raw, "args", (), label=f"{path}.args")
    if len(raw_args) > 16:
        raise ConfigValidationError(f"配置项 {path}.args 最多允许 16 项")
    if any(len(item) > 500 for item in raw_args):
        raise ConfigValidationError(f"配置项 {path}.args 单项最长 500 字符")
    default_mode = _expect_str(
        raw, "default_mode", "default", label=f"{path}.default_mode"
    ).strip()
    if default_mode not in _ALLOWED_REMOTE_MODES:
        raise ConfigValidationError(
            f"配置项 {path}.default_mode 非法: {default_mode!r}"
        )
    task_timeout_seconds = _expect_int(
        raw, "task_timeout_seconds", 1800, label=f"{path}.task_timeout_seconds"
    )
    if not (30 <= task_timeout_seconds <= 86400):
        raise ConfigValidationError(
            f"配置项 {path}.task_timeout_seconds 必须在 30..86400 之间: {task_timeout_seconds}"
        )
    max_concurrent_tasks = _expect_int(
        raw, "max_concurrent_tasks", 1, label=f"{path}.max_concurrent_tasks"
    )
    if not (1 <= max_concurrent_tasks <= 10):
        raise ConfigValidationError(
            f"配置项 {path}.max_concurrent_tasks 必须在 1..10 之间: {max_concurrent_tasks}"
        )
    return AgentRemoteLaunchConfig(
        enabled=enabled,
        launcher=launcher,
        binary=binary,
        args=raw_args,
        default_mode=default_mode,
        task_timeout_seconds=task_timeout_seconds,
        max_concurrent_tasks=max_concurrent_tasks,
    )


def _parse_agent_entry(raw: Any, index: int) -> AgentConfig:
    """解析单个 `[[agents]]` 条目并执行安全基线校验。"""
    path = f"agents[{index}]"
    if not isinstance(raw, dict):
        raise ConfigValidationError(f"配置项 {path} 必须为表结构")
    _assert_no_secret_literals(raw, path)
    allowed_keys = {
        "id",
        "display_name",
        "enabled",
        "capabilities",
        "workspace_roots",
        "allowed_delegators",
        "description",
        "remote_launch",
    }
    unknown = sorted(set(raw) - allowed_keys)
    if unknown:
        raise ConfigValidationError(
            f"配置项 {path} 包含未知键: {', '.join(unknown)}（允许的键: {', '.join(sorted(allowed_keys))}）"
        )
    if "id" not in raw:
        raise ConfigValidationError(
            f"配置项 {path}.id 缺失：每个 [[agents]] 条目必须声明唯一的 Agent id"
        )
    agent_id = _validate_agent_id(
        _expect_str(raw, "id", "", label=f"{path}.id"), f"{path}.id"
    )
    display_name = _expect_str(
        raw, "display_name", agent_id, label=f"{path}.display_name"
    ).strip()
    if not display_name:
        display_name = agent_id
    if len(display_name) > 80:
        raise ConfigValidationError(f"配置项 {path}.display_name 最长 80 字符")
    enabled = _expect_bool(raw, "enabled", True, label=f"{path}.enabled")

    raw_capabilities = _expect_str_tuple(
        raw, "capabilities", (), label=f"{path}.capabilities"
    )
    if len(raw_capabilities) > _MAX_AGENT_CAPABILITIES:
        raise ConfigValidationError(
            f"配置项 {path}.capabilities 最多允许 {_MAX_AGENT_CAPABILITIES} 项"
        )
    capabilities: list[str] = []
    for capability in raw_capabilities:
        cleaned_capability = capability.strip()
        if not _AGENT_CAPABILITY_RE.match(cleaned_capability):
            raise ConfigValidationError(
                f"配置项 {path}.capabilities 包含非法能力标签: {capability!r}（须为小写字母数字及 . _ : -，最长 64 字符）"
            )
        capabilities.append(cleaned_capability)
    if len(set(capabilities)) != len(capabilities):
        raise ConfigValidationError(f"配置项 {path}.capabilities 包含重复项")

    raw_roots = _expect_str_tuple(
        raw, "workspace_roots", (), label=f"{path}.workspace_roots"
    )
    if len(raw_roots) > _MAX_AGENT_WORKSPACE_ROOTS:
        raise ConfigValidationError(
            f"配置项 {path}.workspace_roots 最多允许 {_MAX_AGENT_WORKSPACE_ROOTS} 项"
        )
    workspace_roots: list[Path] = []
    for root_index, root_text in enumerate(raw_roots):
        workspace_roots.append(
            _parse_workspace_root(
                root_text, f"{path}.workspace_roots[{root_index}]"
            )
        )
    if len({str(root) for root in workspace_roots}) != len(workspace_roots):
        raise ConfigValidationError(f"配置项 {path}.workspace_roots 包含重复路径")

    raw_delegators = _expect_str_tuple(
        raw, "allowed_delegators", (), label=f"{path}.allowed_delegators"
    )
    if len(raw_delegators) > _MAX_AGENT_DELEGATORS:
        raise ConfigValidationError(
            f"配置项 {path}.allowed_delegators 最多允许 {_MAX_AGENT_DELEGATORS} 项"
        )
    allowed_delegators = [
        _validate_agent_id(item, f"{path}.allowed_delegators")
        for item in raw_delegators
    ]
    if len(set(allowed_delegators)) != len(allowed_delegators):
        raise ConfigValidationError(f"配置项 {path}.allowed_delegators 包含重复项")

    description = _expect_str(
        raw, "description", "", label=f"{path}.description"
    ).strip()
    if len(description) > 300:
        raise ConfigValidationError(f"配置项 {path}.description 最长 300 字符")

    remote_launch = (
        _parse_agent_remote_launch(raw.get("remote_launch"), f"{path}.remote_launch")
        if "remote_launch" in raw
        else AgentRemoteLaunchConfig()
    )
    if remote_launch.launcher == "codex_app_server" and agent_id != "codex":
        raise ConfigValidationError(f"配置项 {path}.remote_launch.launcher=codex_app_server 要求 id=codex")
    return AgentConfig(
        agent_id=agent_id,
        display_name=display_name,
        enabled=enabled,
        capabilities=tuple(capabilities),
        workspace_roots=tuple(workspace_roots),
        allowed_delegators=tuple(allowed_delegators),
        description=description,
        remote_launch=remote_launch,
    )


def _parse_agents_section(raw: dict[str, Any]) -> tuple[AgentConfig, ...]:
    """解析顶层 `[[agents]]` 数组表；缺省返回空元组以保持旧配置向后兼容。"""
    raw_agents = raw.get("agents")
    if raw_agents is None:
        return ()
    if not isinstance(raw_agents, list):
        raise ConfigValidationError(
            "配置节 [agents] 必须使用 [[agents]] 数组表形式声明多个 Agent（不能写成 [agents] 普通表）"
        )
    if len(raw_agents) > _MAX_AGENTS:
        raise ConfigValidationError(f"[[agents]] 最多允许 {_MAX_AGENTS} 个 Agent")
    agents = tuple(
        _parse_agent_entry(item, index) for index, item in enumerate(raw_agents)
    )
    agent_ids = [agent.agent_id for agent in agents]
    if len(set(agent_ids)) != len(agent_ids):
        duplicates = sorted({item for item in agent_ids if agent_ids.count(item) > 1})
        raise ConfigValidationError(
            f"[[agents]] 存在重复的 Agent id: {', '.join(duplicates)}"
        )
    known_ids = set(agent_ids)
    for agent in agents:
        missing = sorted(
            item for item in agent.allowed_delegators if item not in known_ids
        )
        if missing:
            raise ConfigValidationError(
                f"Agent {agent.agent_id!r} 的 allowed_delegators 引用了未定义的 Agent: {', '.join(missing)}"
            )
    return agents


def _parse_delegation_pair(raw: Any, path: str, known_ids: set[str]) -> DelegationPair:
    """解析单条 `[[delegation.allowed_pairs]]` 委派方向白名单。"""
    if not isinstance(raw, dict):
        raise ConfigValidationError(
            f"配置项 {path} 必须为包含 from_agent 与 to_agent 的表结构"
        )
    _assert_no_secret_literals(raw, path)
    required_keys = {"from_agent", "to_agent"}
    missing = sorted(required_keys - set(raw))
    if missing:
        raise ConfigValidationError(
            f"配置项 {path} 缺少字段: {', '.join(missing)}"
        )
    extra = sorted(set(raw) - required_keys)
    if extra:
        raise ConfigValidationError(f"配置项 {path} 包含未知键: {', '.join(extra)}")
    from_agent = _validate_agent_id(
        _expect_str(raw, "from_agent", "", label=f"{path}.from_agent"),
        f"{path}.from_agent",
    )
    to_agent = _validate_agent_id(
        _expect_str(raw, "to_agent", "", label=f"{path}.to_agent"),
        f"{path}.to_agent",
    )
    if from_agent == to_agent:
        raise ConfigValidationError(
            f"配置项 {path} 禁止自委派: {from_agent!r} -> {to_agent!r}"
        )
    if from_agent not in known_ids:
        raise ConfigValidationError(
            f"配置项 {path}.from_agent 引用了未定义的 Agent: {from_agent!r}"
        )
    if to_agent not in known_ids:
        raise ConfigValidationError(
            f"配置项 {path}.to_agent 引用了未定义的 Agent: {to_agent!r}"
        )
    return DelegationPair(from_agent=from_agent, to_agent=to_agent)


def _parse_delegation_section(
    raw: dict[str, Any], agents: tuple[AgentConfig, ...]
) -> DelegationConfig:
    """解析 `[delegation]` 节；缺省返回 Fail-Closed 默认值以保持旧配置向后兼容。"""
    raw_delegation = raw.get("delegation")
    if raw_delegation is None:
        return DelegationConfig()
    if not isinstance(raw_delegation, dict):
        raise ConfigValidationError("配置节 [delegation] 必须为表结构")
    path = "delegation"
    _assert_no_secret_literals(raw_delegation, path)
    allowed_keys = {
        "enabled",
        "default_agent",
        "max_depth",
        "allowed_pairs",
        "task_timeout_seconds",
        "max_concurrent_tasks",
        "max_children_per_parent",
    }
    unknown = sorted(set(raw_delegation) - allowed_keys)
    if unknown:
        raise ConfigValidationError(
            f"配置项 {path} 包含未知键: {', '.join(unknown)}（允许的键: {', '.join(sorted(allowed_keys))}）"
        )

    enabled = _expect_bool(raw_delegation, "enabled", False, label=f"{path}.enabled")
    default_agent = _expect_str(
        raw_delegation, "default_agent", "", label=f"{path}.default_agent"
    ).strip()
    known_agents = {agent.agent_id: agent for agent in agents}
    if default_agent:
        _validate_agent_id(default_agent, f"{path}.default_agent")
        target = known_agents.get(default_agent)
        if target is None:
            raise ConfigValidationError(
                f"配置项 {path}.default_agent 引用了未定义的 Agent: {default_agent!r}"
            )
        if not target.enabled:
            raise ConfigValidationError(
                f"配置项 {path}.default_agent 指向的 Agent 未启用: {default_agent!r}"
            )
    if enabled and not default_agent:
        raise ConfigValidationError(
            f"配置项 {path}.enabled=true 时必须显式设置 default_agent（Fail-Closed：不允许无默认目标 Agent）"
        )

    max_depth = _expect_int(
        raw_delegation, "max_depth", 1, label=f"{path}.max_depth"
    )
    if not (0 <= max_depth <= _MAX_AGENT_DEPTH):
        raise ConfigValidationError(
            f"配置项 {path}.max_depth 必须在 0..{_MAX_AGENT_DEPTH} 之间: {max_depth}"
        )
    task_timeout_seconds = _expect_int(
        raw_delegation,
        "task_timeout_seconds",
        1800,
        label=f"{path}.task_timeout_seconds",
    )
    if not (30 <= task_timeout_seconds <= 86400):
        raise ConfigValidationError(
            f"配置项 {path}.task_timeout_seconds 必须在 30..86400 之间: {task_timeout_seconds}"
        )
    max_concurrent_tasks = _expect_int(
        raw_delegation,
        "max_concurrent_tasks",
        2,
        label=f"{path}.max_concurrent_tasks",
    )
    if not (1 <= max_concurrent_tasks <= 10):
        raise ConfigValidationError(
            f"配置项 {path}.max_concurrent_tasks 必须在 1..10 之间: {max_concurrent_tasks}"
        )
    max_children_per_parent = _expect_int(
        raw_delegation,
        "max_children_per_parent",
        8,
        label=f"{path}.max_children_per_parent",
    )
    if not (1 <= max_children_per_parent <= 64):
        raise ConfigValidationError(
            f"配置项 {path}.max_children_per_parent 必须在 1..64 之间: {max_children_per_parent}"
        )

    raw_pairs = raw_delegation.get("allowed_pairs")
    pairs: list[DelegationPair] = []
    if raw_pairs is not None:
        if not isinstance(raw_pairs, list):
            raise ConfigValidationError(
                "配置项 delegation.allowed_pairs 必须使用 [[delegation.allowed_pairs]] 数组表声明"
            )
        if len(raw_pairs) > _MAX_DELEGATION_PAIRS:
            raise ConfigValidationError(
                f"配置项 {path}.allowed_pairs 最多允许 {_MAX_DELEGATION_PAIRS} 项"
            )
        known_ids = set(known_agents.keys())
        seen_pairs: set[tuple[str, str]] = set()
        for index, item in enumerate(raw_pairs):
            pair = _parse_delegation_pair(
                item, f"{path}.allowed_pairs[{index}]", known_ids
            )
            key = (pair.from_agent, pair.to_agent)
            if key in seen_pairs:
                raise ConfigValidationError(
                    f"配置项 {path}.allowed_pairs 存在重复委派方向: {pair.from_agent!r} -> {pair.to_agent!r}"
                )
            seen_pairs.add(key)
            pairs.append(pair)

    return DelegationConfig(
        enabled=enabled,
        default_agent=default_agent,
        max_depth=max_depth,
        allowed_pairs=tuple(pairs),
        task_timeout_seconds=task_timeout_seconds,
        max_concurrent_tasks=max_concurrent_tasks,
        max_children_per_parent=max_children_per_parent,
    )


def _validate_and_build(raw: dict[str, Any], source_path: Path | None) -> AppConfig:
    """校验 TOML 字典并构造不可变 AppConfig 对象。"""
    config_version = _expect_str(raw, "config_version", CONFIG_VERSION)
    if config_version != CONFIG_VERSION:
        raise ConfigValidationError(
            f"不支持的 config_version: {config_version!r}，当前仅支持 {CONFIG_VERSION!r}"
        )

    gw_raw = _expect_section(raw, "gateway")
    ipc_mode = _expect_str(gw_raw, "ipc_mode", "auto")
    if ipc_mode not in _ALLOWED_IPC_MODES:
        raise ConfigValidationError(f"gateway.ipc_mode 非法: {ipc_mode!r}")

    tcp_host = _expect_str(gw_raw, "tcp_host", "127.0.0.1")
    if tcp_host not in _ALLOWED_LOOPBACK_HOSTS:
        raise ConfigValidationError(
            f"gateway.tcp_host 仅允许本地回环地址 {_ALLOWED_LOOPBACK_HOSTS}，拒绝: {tcp_host!r}"
        )

    tcp_port = _expect_int(gw_raw, "tcp_port", 19780)
    if not (1 <= tcp_port <= 65535):
        raise ConfigValidationError(f"gateway.tcp_port 必须在 1..65535 之间: {tcp_port}")

    log_level = _expect_str(gw_raw, "log_level", "INFO").upper()
    if log_level not in _ALLOWED_LOG_LEVELS:
        raise ConfigValidationError(f"gateway.log_level 非法: {log_level!r}")

    unix_socket_path = Path(
        _expect_str(gw_raw, "unix_socket_path", "~/.ai-connector/gateway.sock")
    ).expanduser()
    db_path = Path(
        _expect_str(gw_raw, "db_path", "~/.ai-connector/state.db")
    ).expanduser()
    auth_token_path = Path(
        _expect_str(gw_raw, "auth_token_path", "~/.ai-connector/gateway.token")
    ).expanduser()
    auth_token_env = _expect_str(gw_raw, "auth_token_env", "AI_CONNECTOR_IPC_TOKEN")
    sweep_interval = _expect_float(gw_raw, "sweep_interval_seconds", 1.0)
    if not (0.05 <= sweep_interval <= 60.0):
        raise ConfigValidationError(
            f"gateway.sweep_interval_seconds 必须在 0.05..60.0 之间: {sweep_interval}"
        )

    gateway = GatewayConfig(
        ipc_mode=ipc_mode,
        unix_socket_path=unix_socket_path,
        tcp_host=tcp_host,
        tcp_port=tcp_port,
        db_path=db_path,
        log_level=log_level,
        auth_token_path=auth_token_path,
        auth_token_env=auth_token_env,
        sweep_interval_seconds=sweep_interval,
    )

    ap_raw = _expect_section(raw, "approval")
    fail_closed = _expect_bool(ap_raw, "fail_closed", True)
    if fail_closed is not True:
        raise ConfigValidationError(
            "安全底线 violation：approval.fail_closed 必须为 true，严禁关闭 Fail-Closed"
        )

    timeout_sec = _expect_int(ap_raw, "default_timeout_seconds", 300)
    if not (1 <= timeout_sec <= 86400):
        raise ConfigValidationError(
            f"approval.default_timeout_seconds 必须在 1..86400 之间: {timeout_sec}"
        )

    remote_forward_delay = _expect_float(ap_raw, "remote_forward_delay_seconds", 0.0)
    if not (0.0 <= remote_forward_delay <= 300.0):
        raise ConfigValidationError(
            f"approval.remote_forward_delay_seconds 必须在 0.0..300.0 之间: {remote_forward_delay}"
        )

    defaults_ap = ApprovalConfig()
    desktop_prompt_enabled = _expect_bool(
        ap_raw, "desktop_prompt_enabled", defaults_ap.desktop_prompt_enabled
    )
    desktop_prompt_sources = _expect_str_tuple(
        ap_raw, "desktop_prompt_sources", defaults_ap.desktop_prompt_sources
    )
    l3_bash_patterns = _expect_str_tuple(
        ap_raw, "l3_bash_patterns", defaults_ap.l3_bash_patterns
    )
    l1_bash_patterns = _expect_str_tuple(
        ap_raw, "l1_bash_patterns", defaults_ap.l1_bash_patterns
    )
    l2_bash_patterns = _expect_str_tuple(
        ap_raw, "l2_bash_patterns", defaults_ap.l2_bash_patterns
    )
    l3_path_patterns = _expect_str_tuple(
        ap_raw, "l3_path_patterns", defaults_ap.l3_path_patterns
    )
    _compile_patterns("approval.l3_bash_patterns", l3_bash_patterns)
    _compile_patterns("approval.l1_bash_patterns", l1_bash_patterns)
    _compile_patterns("approval.l2_bash_patterns", l2_bash_patterns)
    _compile_patterns("approval.l3_path_patterns", l3_path_patterns)

    unknown_risk = _expect_str(ap_raw, "unknown_tool_default_risk", "L3")
    if unknown_risk not in _ALLOWED_UNKNOWN_RISK:
        raise ConfigValidationError(
            f"approval.unknown_tool_default_risk 仅允许 L2 或 L3: {unknown_risk!r}"
        )

    approval = ApprovalConfig(
        default_timeout_seconds=timeout_sec,
        fail_closed=True,
        remote_forward_delay_seconds=remote_forward_delay,
        desktop_prompt_enabled=desktop_prompt_enabled,
        desktop_prompt_sources=desktop_prompt_sources,
        l1_auto_allow_tools=_expect_str_tuple(
            ap_raw, "l1_auto_allow_tools", defaults_ap.l1_auto_allow_tools
        ),
        l2_log_allow_tools=_expect_str_tuple(
            ap_raw, "l2_log_allow_tools", defaults_ap.l2_log_allow_tools
        ),
        l3_require_approval_tools=_expect_str_tuple(
            ap_raw, "l3_require_approval_tools", defaults_ap.l3_require_approval_tools
        ),
        l3_bash_patterns=l3_bash_patterns,
        l1_bash_patterns=l1_bash_patterns,
        l2_bash_patterns=l2_bash_patterns,
        l3_path_patterns=l3_path_patterns,
        unknown_tool_default_risk=unknown_risk,
    )

    sem_raw = _expect_section(raw, "semantic")
    max_brief = _expect_int(sem_raw, "max_voice_brief_chars", MAX_VOICE_BRIEF_CHARS)
    if not (1 <= max_brief <= MAX_VOICE_BRIEF_CHARS):
        raise ConfigValidationError(
            f"semantic.max_voice_brief_chars 必须在 1..{MAX_VOICE_BRIEF_CHARS} 之间: {max_brief}"
        )

    sem_provider = _expect_str(sem_raw, "provider", "rule_based")
    if sem_provider not in _ALLOWED_SEMANTIC_PROVIDERS:
        raise ConfigValidationError(f"semantic.provider 非法: {sem_provider!r}")

    sem_endpoint = _expect_str(sem_raw, "endpoint", "http://127.0.0.1:11434/v1").strip()
    if sem_provider in {"ollama", "openai_compatible"}:
        parsed_sem_ep = urlparse(sem_endpoint)
        if parsed_sem_ep.scheme not in {"http", "https"} or not parsed_sem_ep.netloc:
            raise ConfigValidationError(
                f"当 semantic.provider={sem_provider!r} 时，semantic.endpoint 必须为合法的 http:// 或 https:// 地址: {sem_endpoint!r}"
            )

    sem_timeout = _expect_float(sem_raw, "timeout_seconds", 4.0)
    if not (0.1 <= sem_timeout <= 30.0):
        raise ConfigValidationError(
            f"semantic.timeout_seconds 必须在 0.1..30.0 之间: {sem_timeout}"
        )

    semantic = SemanticConfig(
        max_voice_brief_chars=max_brief,
        provider=sem_provider,
        endpoint=sem_endpoint,
        model=_expect_str(sem_raw, "model", "qwen2.5:3b"),
        api_key_env=_expect_str(sem_raw, "api_key_env", "AI_CONNECTOR_LLM_API_KEY"),
        timeout_seconds=sem_timeout,
    )

    rel_raw = _expect_section(raw, "relay")
    relay_mode = _expect_str(rel_raw, "mode", "disabled")
    if relay_mode not in _ALLOWED_RELAY_MODES:
        raise ConfigValidationError(f"relay.mode 非法: {relay_mode!r}")

    wss_url = _expect_str(rel_raw, "wss_url", "").strip()
    if relay_mode == "wss":
        parsed = urlparse(wss_url)
        if parsed.scheme != "wss" or not parsed.netloc:
            raise ConfigValidationError(
                f"当 relay.mode='wss' 时，relay.wss_url 必须为合法的 wss:// 加密地址: {wss_url!r}"
            )

    heartbeat = _expect_int(rel_raw, "heartbeat_interval_seconds", 20)
    if heartbeat < 5:
        raise ConfigValidationError(
            f"relay.heartbeat_interval_seconds 不能小于 5 秒: {heartbeat}"
        )

    relay = RelayConfig(
        mode=relay_mode,
        wss_url=wss_url,
        e2e_key_env=_expect_str(rel_raw, "e2e_key_env", "AI_CONNECTOR_E2E_KEY"),
        heartbeat_interval_seconds=heartbeat,
    )

    mob_raw = _expect_section(raw, "mobile")
    mob_provider = _expect_str(mob_raw, "provider", "none")
    if mob_provider not in _ALLOWED_MOBILE_PROVIDERS:
        raise ConfigValidationError(f"mobile.provider 非法: {mob_provider!r}")

    feishu_receive_id_type = _expect_str(mob_raw, "feishu_receive_id_type", "chat_id")
    if feishu_receive_id_type not in _ALLOWED_FEISHU_RECEIVE_ID_TYPES:
        raise ConfigValidationError(
            f"mobile.feishu_receive_id_type 非法: {feishu_receive_id_type!r}"
        )

    feishu_domain = _expect_str(mob_raw, "feishu_domain", "https://open.feishu.cn").strip()
    parsed_feishu_domain = urlparse(feishu_domain)
    if parsed_feishu_domain.scheme != "https" or not parsed_feishu_domain.netloc:
        raise ConfigValidationError(
            f"mobile.feishu_domain 必须为合法的 https:// 地址: {feishu_domain!r}"
        )

    privacy_mode = _expect_str(mob_raw, "privacy_mode", "strict").strip()
    if privacy_mode not in _ALLOWED_PRIVACY_MODES:
        raise ConfigValidationError(f"mobile.privacy_mode 非法: {privacy_mode!r}")

    detail_web_base_url = _expect_str(mob_raw, "detail_web_base_url", "").strip()
    if detail_web_base_url:
        parsed_detail = urlparse(detail_web_base_url)
        detail_host = (parsed_detail.hostname or "").lower()
        is_valid_https = parsed_detail.scheme == "https" and bool(parsed_detail.netloc)
        is_valid_local_http = (
            parsed_detail.scheme == "http" and detail_host in _ALLOWED_LOOPBACK_HOSTS
        )
        if not (is_valid_https or is_valid_local_http):
            raise ConfigValidationError(
                "mobile.detail_web_base_url 必须为 https:// 或本地回环 http:// 地址: "
                f"{detail_web_base_url!r}"
            )

    mobile = MobileConfig(
        provider=mob_provider,
        webhook_url_env=_expect_str(
            mob_raw, "webhook_url_env", "AI_CONNECTOR_MOBILE_WEBHOOK"
        ),
        feishu_app_id_env=_expect_str(
            mob_raw, "feishu_app_id_env", "AI_CONNECTOR_FEISHU_APP_ID"
        ),
        feishu_app_secret_env=_expect_str(
            mob_raw, "feishu_app_secret_env", "AI_CONNECTOR_FEISHU_APP_SECRET"
        ),
        feishu_receive_id=_expect_str(mob_raw, "feishu_receive_id", "").strip(),
        feishu_receive_id_type=feishu_receive_id_type,
        feishu_domain=feishu_domain,
        privacy_mode=privacy_mode,
        detail_web_base_url=detail_web_base_url.rstrip("/"),
    )

    hw_raw = _expect_section(raw, "hardware")
    hardware = HardwareConfig(
        enabled=_expect_bool(hw_raw, "enabled", False),
        device_name_prefix=_expect_str(hw_raw, "device_name_prefix", "AI-Conn"),
        ble_service_uuid=_expect_str(
            hw_raw, "ble_service_uuid", DEFAULT_BLE_SERVICE_UUID
        ),
    )

    rl_raw = _expect_section(raw, "remote_launch")
    defaults_rl = RemoteLaunchConfig()
    rl_enabled = _expect_bool(rl_raw, "enabled", False)
    raw_ops = _expect_str_tuple(rl_raw, "allowed_operator_ids", ())
    allowed_operator_ids = tuple(item.strip() for item in raw_ops if item.strip())

    raw_base_dir = _expect_str(
        rl_raw, "workspace_base_dir", str(defaults_rl.workspace_base_dir)
    ).strip()
    if not raw_base_dir:
        raise ConfigValidationError("remote_launch.workspace_base_dir 不能为空")

    if rl_enabled:
        base_path = Path(raw_base_dir).expanduser()
        if "workspace_base_dir" not in rl_raw or not base_path.is_absolute() or ".." in base_path.parts:
            raise ConfigValidationError("启用远程执行必须显式配置绝对项目根目录")
        resolved_base = base_path.resolve()
        if resolved_base.parent == resolved_base or resolved_base == Path.home().resolve() or resolved_base != base_path:
            raise ConfigValidationError("远程项目根不能是磁盘根、用户目录或链接")

    raw_projects_dir = _expect_str(
        rl_raw, "projects_dir", "~/.gemini/config/projects"
    ).strip()
    if not raw_projects_dir:
        raise ConfigValidationError("remote_launch.projects_dir 不能为空")

    raw_db_paths = _expect_str_tuple(
        rl_raw,
        "conversation_db_paths",
        (
            "~/.gemini/antigravity-cli/conversation_summaries.db",
            "~/.gemini/antigravity/conversation_summaries.db",
        ),
    )
    conversation_db_paths = tuple(
        Path(item.strip()).expanduser() for item in raw_db_paths if item.strip()
    )

    rl_launcher = _expect_str(rl_raw, "launcher", "agy").strip()
    if rl_launcher not in _ALLOWED_REMOTE_LAUNCHERS:
        raise ConfigValidationError(f"remote_launch.launcher 非法: {rl_launcher!r}")

    agy_binary = _expect_str(rl_raw, "agy_binary", "agy").strip()
    if not agy_binary:
        raise ConfigValidationError("remote_launch.agy_binary 不能为空")

    desktop_model = _expect_str(rl_raw, "desktop_model", "").strip()

    raw_desktop_app_data = _expect_str(
        rl_raw, "desktop_app_data_dir", "~/.gemini/antigravity"
    ).strip()
    if not raw_desktop_app_data:
        raise ConfigValidationError("remote_launch.desktop_app_data_dir 不能为空")

    desktop_poll_interval_seconds = _expect_float(
        rl_raw, "desktop_poll_interval_seconds", 1.5
    )
    if not (0.2 <= desktop_poll_interval_seconds <= 30.0):
        raise ConfigValidationError(
            "remote_launch.desktop_poll_interval_seconds 必须在 0.2..30.0 之间: "
            f"{desktop_poll_interval_seconds}"
        )

    default_mode = _expect_str(rl_raw, "default_mode", "default").strip()
    if default_mode not in _ALLOWED_REMOTE_MODES:
        raise ConfigValidationError(f"remote_launch.default_mode 非法: {default_mode!r}")

    task_timeout_seconds = _expect_int(rl_raw, "task_timeout_seconds", 1800)
    if not (30 <= task_timeout_seconds <= 86400):
        raise ConfigValidationError(
            f"remote_launch.task_timeout_seconds 必须在 30..86400 之间: {task_timeout_seconds}"
        )

    max_concurrent_tasks = _expect_int(rl_raw, "max_concurrent_tasks", 2)
    if not (1 <= max_concurrent_tasks <= 10):
        raise ConfigValidationError(
            f"remote_launch.max_concurrent_tasks 必须在 1..10 之间: {max_concurrent_tasks}"
        )

    remote_launch = RemoteLaunchConfig(
        enabled=rl_enabled,
        allowed_operator_ids=allowed_operator_ids,
        workspace_base_dir=Path(raw_base_dir).expanduser(),
        projects_dir=Path(raw_projects_dir).expanduser(),
        conversation_db_paths=conversation_db_paths,
        launcher=rl_launcher,
        agy_binary=agy_binary,
        desktop_model=desktop_model,
        desktop_app_data_dir=Path(raw_desktop_app_data).expanduser(),
        desktop_poll_interval_seconds=desktop_poll_interval_seconds,
        default_mode=default_mode,
        task_timeout_seconds=task_timeout_seconds,
        max_concurrent_tasks=max_concurrent_tasks,
    )

    # 多 Agent 注册与委派配置（缺省均为空/Fail-Closed 默认值，兼容旧配置）
    agents = _parse_agents_section(raw)
    delegation = _parse_delegation_section(raw, agents)

    probe_raw = _expect_section(raw, "probe")
    probe_auto_diagnose = _expect_bool(probe_raw, "auto_diagnose", False)
    probe_diagnose_timeout = _expect_int(probe_raw, "diagnose_timeout_seconds", 300)
    if not (1 <= probe_diagnose_timeout <= 86400):
        raise ConfigValidationError(
            f"probe.diagnose_timeout_seconds 必须在 1..86400 之间: {probe_diagnose_timeout}"
        )
    probe_tail_lines = _expect_int(probe_raw, "diagnose_tail_lines", 50)
    if not (1 <= probe_tail_lines <= 200):
        raise ConfigValidationError(
            f"probe.diagnose_tail_lines 必须在 1..200 之间: {probe_tail_lines}"
        )
    probe = ProbeConfig(
        auto_diagnose=probe_auto_diagnose,
        diagnose_timeout_seconds=probe_diagnose_timeout,
        diagnose_tail_lines=probe_tail_lines,
    )

    return AppConfig(
        config_version=config_version,
        gateway=gateway,
        approval=approval,
        semantic=semantic,
        relay=relay,
        mobile=mobile,
        hardware=hardware,
        remote_launch=remote_launch,
        agents=agents,
        delegation=delegation,
        probe=probe,
        source_path=source_path,
    )


def load_config(config_path: Path | str | None = None) -> AppConfig:
    """加载并校验指定路径（或默认路径）的 TOML 配置文件。"""
    target = resolve_config_path(config_path)
    if not target.is_file():
        raise FileNotFoundError(f"配置文件不存在: {target}")

    try:
        raw_bytes = target.read_bytes()
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"读取或解析配置文件失败 ({target}): {exc}") from exc

    return _validate_and_build(parsed, target)


def ensure_config(config_path: Path | str | None = None) -> tuple[AppConfig, bool]:
    """确保配置文件存在；若不存在则自动写入默认示例配置并加载。

    返回 `(AppConfig, created)`，其中 `created` 表示本次是否新建了配置文件。
    """
    target = resolve_config_path(config_path)
    created = False
    if not target.exists():
        write_example_config(target, overwrite=False)
        created = True
    return load_config(target), created


def config_to_safe_dict(config: AppConfig) -> dict[str, Any]:
    """导出脱敏后的配置字典（仅包含环境变量名，绝不读取或暴露真实密钥值）。"""
    return {
        "config_version": config.config_version,
        "source_path": str(config.source_path) if config.source_path else None,
        "gateway": {
            "ipc_mode": config.gateway.ipc_mode,
            "unix_socket_path": str(config.gateway.unix_socket_path),
            "tcp_host": config.gateway.tcp_host,
            "tcp_port": config.gateway.tcp_port,
            "db_path": str(config.gateway.db_path),
            "log_level": config.gateway.log_level,
            "auth_token_path": str(config.gateway.auth_token_path),
            "auth_token_env": config.gateway.auth_token_env,
            "sweep_interval_seconds": config.gateway.sweep_interval_seconds,
        },
        "approval": {
            "default_timeout_seconds": config.approval.default_timeout_seconds,
            "fail_closed": config.approval.fail_closed,
            "remote_forward_delay_seconds": config.approval.remote_forward_delay_seconds,
            "desktop_prompt_enabled": config.approval.desktop_prompt_enabled,
            "desktop_prompt_sources": list(config.approval.desktop_prompt_sources),
            "l1_auto_allow_tools": list(config.approval.l1_auto_allow_tools),
            "l2_log_allow_tools": list(config.approval.l2_log_allow_tools),
            "l3_require_approval_tools": list(config.approval.l3_require_approval_tools),
            "l3_bash_patterns": list(config.approval.l3_bash_patterns),
            "l1_bash_patterns": list(config.approval.l1_bash_patterns),
            "l2_bash_patterns": list(config.approval.l2_bash_patterns),
            "l3_path_patterns": list(config.approval.l3_path_patterns),
            "unknown_tool_default_risk": config.approval.unknown_tool_default_risk,
        },
        "semantic": {
            "max_voice_brief_chars": config.semantic.max_voice_brief_chars,
            "provider": config.semantic.provider,
            "endpoint": config.semantic.endpoint,
            "model": config.semantic.model,
            "api_key_env": config.semantic.api_key_env,
            "timeout_seconds": config.semantic.timeout_seconds,
        },
        "relay": {
            "mode": config.relay.mode,
            "wss_url": config.relay.wss_url,
            "e2e_key_env": config.relay.e2e_key_env,
            "heartbeat_interval_seconds": config.relay.heartbeat_interval_seconds,
        },
        "mobile": {
            "provider": config.mobile.provider,
            "webhook_url_env": config.mobile.webhook_url_env,
            "feishu_app_id_env": config.mobile.feishu_app_id_env,
            "feishu_app_secret_env": config.mobile.feishu_app_secret_env,
            "feishu_receive_id": config.mobile.feishu_receive_id,
            "feishu_receive_id_type": config.mobile.feishu_receive_id_type,
            "feishu_domain": config.mobile.feishu_domain,
            "privacy_mode": config.mobile.privacy_mode,
            "detail_web_base_url": config.mobile.detail_web_base_url,
        },
        "hardware": {
            "enabled": config.hardware.enabled,
            "device_name_prefix": config.hardware.device_name_prefix,
            "ble_service_uuid": config.hardware.ble_service_uuid,
        },
        "remote_launch": {
            "enabled": config.remote_launch.enabled,
            "allowed_operator_ids": list(config.remote_launch.allowed_operator_ids),
            "workspace_base_dir": str(config.remote_launch.workspace_base_dir),
            "projects_dir": str(config.remote_launch.projects_dir),
            "conversation_db_paths": [
                str(p) for p in config.remote_launch.conversation_db_paths
            ],
            "launcher": config.remote_launch.launcher,
            "agy_binary": config.remote_launch.agy_binary,
            "desktop_model": config.remote_launch.desktop_model,
            "desktop_app_data_dir": str(config.remote_launch.desktop_app_data_dir),
            "desktop_poll_interval_seconds": config.remote_launch.desktop_poll_interval_seconds,
            "default_mode": config.remote_launch.default_mode,
            "task_timeout_seconds": config.remote_launch.task_timeout_seconds,
            "max_concurrent_tasks": config.remote_launch.max_concurrent_tasks,
        },
        "agents": [
            {
                "id": agent.agent_id,
                "display_name": agent.display_name,
                "enabled": agent.enabled,
                "capabilities": list(agent.capabilities),
                "workspace_roots": [str(root) for root in agent.workspace_roots],
                "allowed_delegators": list(agent.allowed_delegators),
                "description": agent.description,
                "remote_launch": {
                    "enabled": agent.remote_launch.enabled,
                    "launcher": agent.remote_launch.launcher,
                    "binary": agent.remote_launch.binary,
                    "args": list(agent.remote_launch.args),
                    "default_mode": agent.remote_launch.default_mode,
                    "task_timeout_seconds": agent.remote_launch.task_timeout_seconds,
                    "max_concurrent_tasks": agent.remote_launch.max_concurrent_tasks,
                },
            }
            for agent in config.agents
        ],
        "delegation": {
            "enabled": config.delegation.enabled,
            "default_agent": config.delegation.default_agent,
            "max_depth": config.delegation.max_depth,
            "max_children_per_parent": config.delegation.max_children_per_parent,
            "allowed_pairs": [
                {
                    "from_agent": pair.from_agent,
                    "to_agent": pair.to_agent,
                }
                for pair in config.delegation.allowed_pairs
            ],
            "task_timeout_seconds": config.delegation.task_timeout_seconds,
            "max_concurrent_tasks": config.delegation.max_concurrent_tasks,
        },
        "probe": {
            "auto_diagnose": config.probe.auto_diagnose,
            "diagnose_timeout_seconds": config.probe.diagnose_timeout_seconds,
            "diagnose_tail_lines": config.probe.diagnose_tail_lines,
        },
    }


def _read_windows_registry_env(name: str) -> str:
    """在 Windows 上只读查询用户级与系统级持久化环境变量，绝不打印或落盘明文。"""
    if sys.platform != "win32":
        return ""
    try:
        import winreg
    except ImportError:
        return ""

    locations = (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
    )
    for root_key, sub_key in locations:
        try:
            with winreg.OpenKey(root_key, sub_key) as key:
                value, reg_type = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        if isinstance(value, str):
            expanded = (
                os.path.expandvars(value)
                if reg_type == getattr(winreg, "REG_EXPAND_SZ", -1)
                else value
            )
            cleaned = expanded.strip()
            if cleaned:
                return cleaned
    return ""


def read_env_var(name: str, *, allow_windows_registry: bool = True) -> str:
    """读取环境变量；Windows 进程环境缺失时自动回退读取持久化用户/系统环境变量。"""
    var_name = (name or "").strip()
    if not var_name:
        return ""
    direct = os.environ.get(var_name, "").strip()
    if direct:
        return direct
    if (
        allow_windows_registry
        and sys.platform == "win32"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        return _read_windows_registry_env(var_name)
    return ""
