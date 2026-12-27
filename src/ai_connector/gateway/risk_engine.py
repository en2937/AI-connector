"""声明式 L1/L2/L3 风险分级引擎。

严格遵循 AGENTS.md 第 3.4 条铁律：所有风险规则完全由 `~/.ai-connector/config.toml`
中的声明式配置驱动，严禁动态加载用户 `.py` 插件。判定遵循“高危优先、只升不降”原则。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_connector.config import ApprovalConfig
from ai_connector.gateway.attachment_guard import _is_sensitive_path
from ai_connector.protocol import DecisionBehavior, DecisionReasonCode, RiskLevel

# 检测复合 Shell 语法与命令拼接（管道、重定向、命令替换、分号、换行等），防止绕过白名单
_SHELL_CHAIN_RE = re.compile(r"[;&|<>()$^%!\x60\r\n]")
# 仅对无需 Shell 展开、转义或引号解释的简单参数自动分级。
_SIMPLE_COMMAND = re.compile(r"[\w./:@=+,~ \t-]+")
_READONLY_OPTIONS = {
    "find": r"-(?:name|iname|path|ipath|type|size|mtime|maxdepth|mindepth|print0?|empty|ls|[oa])",
    "git": (
        r"--(?:short|branch|porcelain|oneline|stat|cached|staged|name-only|name-status|"
        r"no-color|no-patch|no-ext-diff|no-textconv|max-count=\d+)|-[sbpU]|-n\d*|-\d+|--"
    ),
    "rg": r"--(?:files|line-number|ignore-case|fixed-strings|count|type|glob)|-[inFlctg]+|--",
    "nvidia-smi": r"-(?:L|q|i)|--(?:list-gpus|query-gpu=[\w,.-]+|format=[\w,]+)",
}


def _unsafe_arguments(command: str) -> bool:
    """对具备写入或执行能力的命令只放行已知只读选项。"""
    if not _SIMPLE_COMMAND.fullmatch(command):
        return True
    program, *args = command.split()
    if program == "git" and (not args or args[0] not in {"status", "diff", "log"}):
        return True
    options = _READONLY_OPTIONS.get(program)
    if options and any(arg.startswith("-") and not re.fullmatch(options, arg) for arg in args):
        return True
    if program in {"pytest", "python", "uv", "ruff"}:
        unsafe = ("-o", "--override-ini", "--rootdir", "--fix", "--output")
        return any(arg.startswith(unsafe) for arg in args)
    return False


_FILE_WRITE_TOOLS = frozenset(
    {
        "Write",
        "Edit",
        "MultiEdit",
        "NotebookEdit",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
_BASH_LIKE_TOOLS = frozenset({"Bash", "Shell", "Terminal", "RunCommand", "run_command"})


@dataclass(frozen=True)
class RiskAssessment:
    """单次工具调用的风险分级结果。"""

    risk_level: RiskLevel
    matched_rule: str
    reason: str
    requires_human_approval: bool
    auto_behavior: DecisionBehavior | None
    auto_reason_code: DecisionReasonCode | None


def _extract_command_text(tool_input: dict[str, Any]) -> str:
    """从 tool_input 中提取命令行文本（兼容 Claude Code 与 Google Antigravity 参数键）。"""
    for key in ("command", "cmd", "script", "CommandLine", "command_line"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    args = tool_input.get("args")
    if isinstance(args, list):
        parts = [str(item) for item in args if item is not None]
        if parts:
            return " ".join(parts).strip()
    elif isinstance(args, str) and args.strip():
        return args.strip()
    return ""


def _extract_target_paths(tool_input: dict[str, Any]) -> list[str]:
    """从文件操作类 tool_input 中提取受影响路径列表（兼容 Antigravity 参数键）。"""
    paths: list[str] = []
    for key in (
        "file_path",
        "path",
        "target_path",
        "destination",
        "notebook_path",
        "Path",
        "TargetFile",
        "AbsolutePath",
        "target_file",
    ):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict):
                p = item.get("file_path") or item.get("path")
                if isinstance(p, str) and p.strip():
                    paths.append(p.strip())
    return paths


class RiskEngine:
    """纯配置驱动的 L1/L2/L3 风险分级引擎。"""

    def __init__(self, config: ApprovalConfig) -> None:
        self._config = config
        self._l1_tools = frozenset(config.l1_auto_allow_tools)
        self._l2_tools = frozenset(config.l2_log_allow_tools)
        self._l3_tools = frozenset(config.l3_require_approval_tools)

        self._l3_bash_regexes = tuple(
            (pat, re.compile(pat)) for pat in config.l3_bash_patterns
        )
        self._l1_bash_regexes = tuple(
            (pat, re.compile(pat)) for pat in config.l1_bash_patterns
        )
        self._l2_bash_regexes = tuple(
            (pat, re.compile(pat)) for pat in config.l2_bash_patterns
        )
        self._l3_path_regexes = tuple(
            (pat, re.compile(pat)) for pat in config.l3_path_patterns
        )
        self._unknown_risk = (
            RiskLevel.L2 if config.unknown_tool_default_risk == "L2" else RiskLevel.L3
        )

    def evaluate(
        self,
        *,
        tool_name: str,
        tool_input: dict[str, Any],
        context: dict[str, Any] | None = None,
        requested_risk_level: str | None = None,
    ) -> RiskAssessment:
        """按“高危优先、只升不降”顺序评估风险级别。"""
        del context  # 预留上下文扩展参数，当前仅依据不可变意图字段判定

        # 1. 若请求方显式声明 L3，严禁向下降级
        if requested_risk_level == RiskLevel.L3.value:
            return self._make_l3(
                matched_rule="requested_risk_level:L3",
                reason="调用方已显式标记为 L3 高危动作，强制挂起审批",
            )

        command_text = _extract_command_text(tool_input)

        # 2. 命令文本命中高危正则（无论工具名是否为 Bash）直接升为 L3
        if command_text:
            for pat, compiled in self._l3_bash_regexes:
                if compiled.search(command_text):
                    return self._make_l3(
                        matched_rule=f"l3_bash_pattern:{pat}",
                        reason=f"命令命中高危规则 ({pat})",
                    )

        # 3. 文件写入/编辑类工具若命中敏感或核心训练路径，从 L2 升级为 L3
        if tool_name in _FILE_WRITE_TOOLS or tool_name in self._l2_tools:
            for target_path in _extract_target_paths(tool_input):
                for pat, compiled in self._l3_path_regexes:
                    if compiled.search(target_path):
                        return self._make_l3(
                            matched_rule=f"l3_path_pattern:{pat}",
                            reason=f"目标路径命中核心/敏感路径规则 ({pat})",
                        )

        # 4. Bash 类工具仅在单条无拼接命令且命中白名单时允许降为 L1 / L2
        if tool_name in _BASH_LIKE_TOOLS:
            if not command_text:
                return self._make_l3(
                    matched_rule="bash_empty_command",
                    reason="Bash 工具缺少可审计命令文本，按 Fail-Closed 升为 L3",
                )
            if _SHELL_CHAIN_RE.search(command_text):
                return self._make_l3(
                    matched_rule="bash_shell_chaining",
                    reason="检测到复合 Shell 语法（管道/拼接/重定向/子命令），强制 L3 审批",
                )
            if _unsafe_arguments(command_text):
                return self._make_l3(
                    matched_rule="bash_unsafe_arguments",
                    reason="命令包含无法确认只读的参数或复杂语法",
                )
            program, *args = command_text.split()
            for arg in args:
                path = arg.partition("=")[2] if arg.startswith("-") and "=" in arg else arg
                if program == "git" and ":" in path:
                    path = path.split(":", 1)[1]
                if program == "grep" and path.startswith("-f"):
                    path = path[2:]
                if _is_sensitive_path(Path(path)) or (
                    program != "ls" and any(regex.search(path) for _, regex in self._l3_path_regexes)
                ):
                    return self._make_l3(
                        matched_rule="bash_sensitive_path",
                        reason="命令参数命中敏感路径规则",
                    )
            for pat, compiled in self._l1_bash_regexes:
                match = compiled.search(command_text)
                if match and (match.end() == len(command_text) or command_text[match.end()].isspace()):
                    return self._make_l1(
                        matched_rule=f"l1_bash_pattern:{pat}",
                        reason=f"只读命令命中 L1 白名单 ({pat})",
                    )
            for pat, compiled in self._l2_bash_regexes:
                match = compiled.search(command_text)
                if match and (match.end() == len(command_text) or command_text[match.end()].isspace()):
                    return self._make_l2(
                        matched_rule=f"l2_bash_pattern:{pat}",
                        reason=f"测试/只读检查命令命中 L2 规则 ({pat})",
                    )
            return self._make_l3(
                matched_rule=f"l3_tool:{tool_name}",
                reason=f"{tool_name} 命令未命中 L1/L2 白名单，默认需要人工审批",
            )

        # 5. 按工具名归类（L3 > L1 > L2 > 未知默认）
        if tool_name in self._l3_tools:
            return self._make_l3(
                matched_rule=f"l3_tool:{tool_name}",
                reason=f"工具 {tool_name} 属于 L3 强制审批清单",
            )
        if tool_name in self._l1_tools:
            return self._make_l1(
                matched_rule=f"l1_tool:{tool_name}",
                reason=f"工具 {tool_name} 属于 L1 只读自动放行清单",
            )
        if tool_name in self._l2_tools:
            return self._make_l2(
                matched_rule=f"l2_tool:{tool_name}",
                reason=f"工具 {tool_name} 属于 L2 可逆静默记录清单",
            )

        # 6. 未登记工具默认策略（默认为 L3）
        if self._unknown_risk == RiskLevel.L2:
            return self._make_l2(
                matched_rule="unknown_tool_default:L2",
                reason=f"未登记工具 {tool_name} 按默认配置 L2 放行并记录",
            )
        return self._make_l3(
            matched_rule="unknown_tool_default:L3",
            reason=f"未登记工具 {tool_name} 默认按 L3 高危挂起审批",
        )

    @staticmethod
    def _make_l1(*, matched_rule: str, reason: str) -> RiskAssessment:
        return RiskAssessment(
            risk_level=RiskLevel.L1,
            matched_rule=matched_rule,
            reason=reason,
            requires_human_approval=False,
            auto_behavior=DecisionBehavior.ALLOW,
            auto_reason_code=DecisionReasonCode.AUTO_L1,
        )

    @staticmethod
    def _make_l2(*, matched_rule: str, reason: str) -> RiskAssessment:
        return RiskAssessment(
            risk_level=RiskLevel.L2,
            matched_rule=matched_rule,
            reason=reason,
            requires_human_approval=False,
            auto_behavior=DecisionBehavior.ALLOW,
            auto_reason_code=DecisionReasonCode.AUTO_L2,
        )

    @staticmethod
    def _make_l3(*, matched_rule: str, reason: str) -> RiskAssessment:
        return RiskAssessment(
            risk_level=RiskLevel.L3,
            matched_rule=matched_rule,
            reason=reason,
            requires_human_approval=True,
            auto_behavior=None,
            auto_reason_code=None,
        )
