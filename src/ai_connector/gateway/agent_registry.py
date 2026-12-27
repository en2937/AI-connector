"""Core Gateway 多 Agent 声明式注册中心。

配置中的 `[[agents]]` 是唯一权威声明来源，本模块将其投影为
`AgentDescriptor`、工作区边界、能力与委派方向校验器；任何未知/禁用 Agent、
越界工作区或未授权方向一律 Fail-Closed 拒绝。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_connector.config import (
    AgentConfig,
    AppConfig,
    DelegationConfig,
)
from ai_connector.protocol import PROTOCOL_VERSION


class AgentPolicyError(Exception):
    """Agent 路由/注册策略拒绝时抛出的结构化异常（Fail-Closed）。"""

    def __init__(self, code: str, message: str, *, http_status: int = 403) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _path_within(candidate: Path, root: Path) -> bool:
    """判断 candidate 是否位于 root 目录边界内（跨平台大小写不敏感归一化）。"""
    try:
        cand_str = os.path.normcase(str(candidate.resolve(strict=False)))
        root_str = os.path.normcase(str(root.resolve(strict=False)))
        return os.path.commonpath([cand_str, root_str]) == root_str
    except (OSError, ValueError):
        return False


@dataclass(frozen=True)
class AgentPolicySnapshot:
    """向外暴露的不可变委派策略摘要（用于状态接口与审计）。"""

    enabled: bool
    default_agent: str
    max_depth: int
    task_timeout_seconds: int
    max_concurrent_tasks: int
    max_children_per_parent: int
    allowed_pairs: tuple[tuple[str, str], ...]


# 兼容历史配置：DSH 新默认 Agent id 为 dsh，旧配置常用 deepseek-harness。
# 仅当精确 id 未声明时才回退到别名，避免覆盖用户显式声明的同名 Agent。
_AGENT_ID_ALIASES: dict[str, str] = {
    "dsh": "deepseek-harness",
    "deepseek-harness": "dsh",
}


class AgentRegistry:
    """不可变配置驱动的 Agent 注册中心与安全边界校验器。"""

    def __init__(self, config: AppConfig) -> None:
        self._agents: dict[str, AgentConfig] = {
            agent.agent_id: agent for agent in config.agents
        }
        self._delegation: DelegationConfig = config.delegation
        self._remote_launch = config.remote_launch
        self._startup_dir = Path.cwd().resolve()
        self._allowed_operator_ids: frozenset[str] = frozenset(
            op.strip() for op in config.remote_launch.allowed_operator_ids if op.strip()
        )

    @staticmethod
    def descriptor_to_dict(agent: AgentConfig) -> dict[str, Any]:
        """将配置对象投影为符合 agent_descriptor.schema.json 的字典。"""
        return {
            "protocol_version": PROTOCOL_VERSION,
            "agent_id": agent.agent_id,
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

    @property
    def delegation(self) -> DelegationConfig:
        """返回多 Agent 委派配置。"""
        return self._delegation

    @property
    def allowed_operator_ids(self) -> frozenset[str]:
        """返回允许发起/取消根任务的人类操作者白名单。"""
        return self._allowed_operator_ids

    def snapshot(self) -> AgentPolicySnapshot:
        """返回当前不可变策略摘要。"""
        return AgentPolicySnapshot(
            enabled=self._delegation.enabled,
            default_agent=self._delegation.default_agent,
            max_depth=self._delegation.max_depth,
            task_timeout_seconds=self._delegation.task_timeout_seconds,
            max_concurrent_tasks=self._delegation.max_concurrent_tasks,
            max_children_per_parent=self._delegation.max_children_per_parent,
            allowed_pairs=tuple(
                (pair.from_agent, pair.to_agent)
                for pair in self._delegation.allowed_pairs
            ),
        )

    def _lookup_agent(self, raw_id: str) -> AgentConfig | None:
        """按精确 id 查找，找不到时按 DSH 兼容别名解析（不绕过启用状态）。"""
        cleaned = (raw_id or "").strip()
        if not cleaned:
            return None
        exact = self._agents.get(cleaned)
        if exact is not None:
            return exact
        alias = _AGENT_ID_ALIASES.get(cleaned)
        if alias:
            return self._agents.get(alias)
        return None

    def get(self, agent_id: str) -> AgentConfig | None:
        """按 agent_id 查询声明式配置。"""
        return self._lookup_agent(agent_id)

    def attachment_roots(self, agent_id: str, source: str) -> list[Path]:
        """根据网关配置限定附件范围，指定 Agent 时不合并其他工作区。"""
        roots: list[Path] = []
        if agent_id and self._agents:
            agent = self.get(agent_id)
            if not agent or not agent.enabled:
                return []
            roots.extend(agent.workspace_roots)
        else:
            for agent in self._agents.values():
                if agent.enabled:
                    roots.extend(agent.workspace_roots)
            if self._remote_launch.enabled:
                roots.append(self._remote_launch.workspace_base_dir)
            elif not self._agents and self._startup_dir.parent != self._startup_dir:
                roots.append(self._startup_dir)

        if source == "antigravity_hook" and agent_id in ("", "antigravity"):
            roots.append(self._remote_launch.desktop_app_data_dir / "brain")
        return roots

    def list_descriptors(self) -> list[dict[str, Any]]:
        """返回全部 AgentDescriptor（包含禁用项，便于审计与展示）。"""
        return [
            self.descriptor_to_dict(agent)
            for agent in sorted(self._agents.values(), key=lambda a: a.agent_id)
        ]

    def require_agent(
        self, agent_id: Any, *, require_enabled: bool = True
    ) -> AgentConfig:
        """校验 Agent 已声明且（按需）启用，否则以结构化策略错误拒绝。"""
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise AgentPolicyError("unknown_agent", "缺少合法的 agent_id")
        cleaned = agent_id.strip()
        agent = self._lookup_agent(cleaned)
        if agent is None:
            raise AgentPolicyError(
                "unknown_agent",
                f"Agent 未在 [[agents]] 中声明，已拒绝: {cleaned!r}",
            )
        if require_enabled and not agent.enabled:
            raise AgentPolicyError(
                "agent_disabled",
                f"Agent 当前已禁用，已拒绝: {cleaned!r}",
            )
        return agent

    def ensure_delegation_enabled(self) -> None:
        """未开启 [delegation].enabled 时拒绝所有任务总线操作。"""
        if not self._delegation.enabled:
            raise AgentPolicyError(
                "delegation_disabled",
                "多 Agent 委派尚未开启（[delegation].enabled=false），已执行 Fail-Closed 拒绝",
            )

    def resolve_target_agent(self, to_agent: Any = None) -> AgentConfig:
        """解析目标 Agent：显式 to_agent 优先，否则取 default_agent。"""
        self.ensure_delegation_enabled()
        target_id = (
            to_agent.strip()
            if isinstance(to_agent, str) and to_agent.strip()
            else self._delegation.default_agent
        )
        if not target_id:
            raise AgentPolicyError(
                "default_agent_missing",
                "未指定 to_agent 且未配置 [delegation].default_agent，已拒绝",
            )
        return self.require_agent(target_id)

    def validate_operator(self, operator_id: Any) -> str:
        """校验人类操作者是否在 [remote_launch].allowed_operator_ids 白名单内。"""
        op = operator_id.strip() if isinstance(operator_id, str) else ""
        if not op:
            raise AgentPolicyError(
                "operator_not_allowed",
                "缺少 operator_id：人工任务必须提供白名单内的人类操作者标识",
            )
        if not self._allowed_operator_ids or op not in self._allowed_operator_ids:
            raise AgentPolicyError(
                "operator_not_allowed",
                "当前操作者不在 [remote_launch].allowed_operator_ids 白名单内，已执行 Fail-Closed 拒绝",
            )
        return op

    def validate_workspace(self, agent: AgentConfig, workspace_path: Any) -> str:
        """校验工作区路径位于目标 Agent 的 workspace_roots 内并返回规范化绝对路径。"""
        if not isinstance(workspace_path, str) or not workspace_path.strip():
            raise AgentPolicyError("workspace_out_of_bounds", "workspace_path 不能为空")
        raw = workspace_path.strip()
        if "\x00" in raw:
            raise AgentPolicyError("workspace_out_of_bounds", "workspace_path 包含非法字符")
        raw_path = Path(raw)
        if ".." in raw_path.parts:
            raise AgentPolicyError(
                "workspace_out_of_bounds",
                "workspace_path 禁止包含 '..' 路径穿越",
            )
        expanded = raw_path.expanduser()
        if not expanded.is_absolute():
            raise AgentPolicyError(
                "workspace_out_of_bounds",
                f"workspace_path 必须为本地绝对路径: {workspace_path!r}",
            )
        resolved = expanded.resolve(strict=False)
        if resolved == resolved.parent:
            raise AgentPolicyError(
                "workspace_out_of_bounds",
                "workspace_path 不能是文件系统根目录",
            )
        if not agent.workspace_roots:
            raise AgentPolicyError(
                "workspace_out_of_bounds",
                f"Agent {agent.agent_id!r} 未声明任何 workspace_roots，已拒绝",
            )
        if not any(_path_within(resolved, root) for root in agent.workspace_roots):
            raise AgentPolicyError(
                "workspace_out_of_bounds",
                f"workspace_path 不在 Agent {agent.agent_id!r} 的 workspace_roots 白名单内",
            )
        if agent.agent_id == "codex" and not _path_within(
            resolved, self._remote_launch.workspace_base_dir
        ):
            raise AgentPolicyError("workspace_out_of_bounds", "Codex 工作区超出 remote_launch.workspace_base_dir")
        return str(resolved)

    def require_codex_launch(self) -> AgentConfig:
        """校验 Codex 执行适配器已显式启用。"""
        agent = self.require_agent("codex")
        if not self._remote_launch.enabled or not agent.remote_launch.enabled or (
            agent.remote_launch.launcher != "codex_app_server"
        ):
            raise AgentPolicyError("codex_launch_disabled", "Codex App Server 远程执行未启用")
        return agent

    def validate_capabilities(
        self, agent: AgentConfig, required_capabilities: Any
    ) -> None:
        """校验目标 Agent 是否声明了任务要求的全部能力标签。"""
        if required_capabilities is None:
            return
        if not isinstance(required_capabilities, list) or not all(
            isinstance(item, str) and item.strip() for item in required_capabilities
        ):
            raise AgentPolicyError(
                "invalid_request",
                "required_capabilities 必须为非空字符串数组",
                http_status=400,
            )
        required = {item.strip() for item in required_capabilities}
        missing = sorted(required - set(agent.capabilities))
        if missing:
            raise AgentPolicyError(
                "capability_mismatch",
                f"目标 Agent {agent.agent_id!r} 缺少所需能力: {', '.join(missing)}",
            )

    def validate_delegation_direction(self, from_agent: str, to_agent: str) -> None:
        """校验 Agent 间委派方向：allowed_pairs 与目标 allowed_delegators 必须同时满足。"""
        self.ensure_delegation_enabled()
        source = self.require_agent(from_agent)
        target = self.require_agent(to_agent)
        if source.agent_id == target.agent_id:
            raise AgentPolicyError("self_delegation", "禁止 Agent 向自身委派任务")
        pair_allowed = any(
            pair.from_agent == source.agent_id and pair.to_agent == target.agent_id
            for pair in self._delegation.allowed_pairs
        )
        if not pair_allowed or source.agent_id not in target.allowed_delegators:
            raise AgentPolicyError(
                "delegation_not_allowed",
                f"未授权的委派方向: {source.agent_id!r} -> {target.agent_id!r}"
                "（需同时命中 allowed_pairs 与目标 allowed_delegators）",
            )

    def validate_max_depth(self, depth: int) -> None:
        """校验委派深度不超过 [delegation].max_depth。"""
        if depth > self._delegation.max_depth:
            raise AgentPolicyError(
                "depth_exceeded",
                f"委派深度 {depth} 超过上限 {self._delegation.max_depth}，已拒绝",
            )

    def validate_children_limit(self, current_children: int) -> None:
        """校验父任务已创建的直接子任务数量未超过上限（阻断无限扇出/重试）。"""
        limit = self._delegation.max_children_per_parent
        if current_children >= limit:
            raise AgentPolicyError(
                "delegation_limit_exceeded",
                f"父任务子任务数量已达上限 {limit}（max_children_per_parent），"
                "已执行 Fail-Closed 拒绝，禁止无限重试",
                http_status=409,
            )

    def effective_timeout_seconds(self, requested: Any) -> int:
        """计算任务超时：请求值不可超过 [delegation].task_timeout_seconds 上限。"""
        default_timeout = self._delegation.task_timeout_seconds
        if requested is None:
            return default_timeout
        if (
            isinstance(requested, bool)
            or not isinstance(requested, int)
            or not (1 <= requested <= 86400)
        ):
            raise AgentPolicyError(
                "invalid_request",
                f"timeout_seconds 必须为 1..86400 整数: {requested!r}",
                http_status=400,
            )
        return min(requested, default_timeout)
