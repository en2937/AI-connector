"""科研实验崩溃自动诊断与修复预案生成引擎（Gateway 侧）。

对探针收集的末尾 50 行日志先执行强正则与路径脱敏，再识别典型科研故障
（CUDA OOM / Loss NaN / SLURM 异常 / 通用非零崩溃），生成 1–2 个可执行修复预案
（`options`）、不超过 40 字的短文本摘要及 RFC 8785 规范化 `PlanHash` 封签，
供 Core Gateway 下发 L3 HITL 审批。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Sequence

from ai_connector.gateway.info_generator import clamp_voice_brief
from ai_connector.gateway.sanitizer import redact_path, redact_secrets
from ai_connector.jcs import compute_approval_plan_hash

_OOM_RE = re.compile(
    r"(?i)(?:cuda\s+out\s+of\s+memory|torch\.cuda\.outofmemoryerror|hip\s+out\s+of\s+memory|out\s+of\s+memory)"
)
_NAN_RE = re.compile(
    r"(?i)(?:\bloss\b\s*[:=]\s*(?:nan|[+-]?inf)\b|\bnan\s+loss\b|\bloss\s+is\s+(?:nan|inf)\b|detected\s+nan\s+in\s+.*loss)"
)
_SLURM_RE = re.compile(
    r"(?i)(?:slurmstepd:\s*error:|due\s+to\s+time\s+limit|due\s+to\s+preemption|\bjob\s+\d+\s+cancelled\b)"
)


@dataclass(frozen=True)
class CrashDiagnosisPlan:
    """单次实验崩溃的脱敏诊断结果与 L3 审批预案载荷。"""

    diagnosis_id: str
    session_id: str
    experiment_name: str
    fatal_reason: str
    exit_code: int
    voice_brief: str
    options: tuple[str, ...]
    tool_name: str
    tool_input: dict[str, Any]
    plan_hash: str
    sanitized_tail_log: str
    command_preview: str
    cwd: str | None = None


class CrashDiagnoser:
    """科研实验崩溃诊断与修复预案生成器。"""

    @staticmethod
    def _infer_fatal_reason(
        explicit_reason: str | None,
        sanitized_log: str,
    ) -> str:
        if isinstance(explicit_reason, str) and explicit_reason.strip():
            return explicit_reason.strip()
        if _OOM_RE.search(sanitized_log):
            return "gpu_oom"
        if _NAN_RE.search(sanitized_log):
            return "loss_nan"
        if _SLURM_RE.search(sanitized_log):
            return "slurm_state_changed"
        return "process_crash"

    @staticmethod
    def _build_options_and_brief(
        *,
        experiment_name: str,
        fatal_reason: str,
        exit_code: int,
    ) -> tuple[tuple[str, ...], str]:
        exp_label = (experiment_name or "experiment").strip() or "experiment"
        if fatal_reason == "gpu_oom":
            options = (
                "批大小减半并开启梯度累积续跑",
                "开启梯度检查点与混合精度续跑",
            )
            brief = clamp_voice_brief(
                f"实验 {exp_label} 显存溢出，建议降批大小续跑，是否批准？"
            )
        elif fatal_reason == "loss_nan":
            options = (
                "学习率减半并回滚最近检查点",
                "启用梯度裁剪 (max_norm=1.0) 重试",
            )
            brief = clamp_voice_brief(
                f"实验 {exp_label} Loss NaN，建议降学习率续跑，是否批准？"
            )
        elif fatal_reason == "slurm_state_changed":
            options = (
                "延长作业时限并重新提交 SLURM",
                "仅保留当前检查点并中止排队",
            )
            brief = clamp_voice_brief(
                f"作业 {exp_label} 被集群中断，是否批准重提交？"
            )
        else:
            options = (
                "清理临时缓存并从最近检查点续跑",
                "生成完整故障排查报告并暂停",
            )
            brief = clamp_voice_brief(
                f"实验 {exp_label} 异常退出(码{exit_code})，是否批准恢复预案？"
            )
        return options, brief

    def diagnose(
        self,
        *,
        session_id: str,
        experiment_name: str,
        exit_code: int,
        tail_lines: Sequence[str],
        fatal_reason: str | None = None,
        command_preview: str = "",
        cwd: str | None = None,
    ) -> CrashDiagnosisPlan:
        """基于末尾日志执行脱敏分析，生成 2 个修复预案与 RFC 8785 PlanHash。"""
        clean_lines = [
            redact_path(redact_secrets(str(line).rstrip("\r\n")))
            for line in list(tail_lines)[-50:]
        ]
        sanitized_tail_log = "\n".join(clean_lines)[-4000:]
        safe_cmd = redact_path(redact_secrets(command_preview or "")).strip()[:300]
        safe_cwd = redact_path(redact_secrets(cwd)).strip()[:1024] if cwd else None

        resolved_reason = self._infer_fatal_reason(fatal_reason, sanitized_tail_log)
        options, voice_brief = self._build_options_and_brief(
            experiment_name=experiment_name,
            fatal_reason=resolved_reason,
            exit_code=exit_code,
        )

        tail_excerpt_lines = [ln for ln in clean_lines if ln.strip()][-6:]
        tail_excerpt = "\n".join(tail_excerpt_lines)[-600:]
        tool_name = "probe_crash_recovery"
        tool_input: dict[str, Any] = {
            "experiment_name": experiment_name,
            "fatal_reason": resolved_reason,
            "exit_code": int(exit_code),
            "command_preview": safe_cmd,
            "tail_excerpt": tail_excerpt,
            "suggested_plans": list(options),
        }

        plan_hash = compute_approval_plan_hash(
            tool_name=tool_name,
            tool_input=tool_input,
            session_id=session_id,
            cwd=safe_cwd,
            options=list(options),
        )

        return CrashDiagnosisPlan(
            diagnosis_id=f"diag_{uuid.uuid4().hex[:14]}",
            session_id=session_id,
            experiment_name=experiment_name,
            fatal_reason=resolved_reason,
            exit_code=int(exit_code),
            voice_brief=voice_brief,
            options=options,
            tool_name=tool_name,
            tool_input=tool_input,
            plan_hash=plan_hash,
            sanitized_tail_log=sanitized_tail_log,
            command_preview=safe_cmd,
            cwd=safe_cwd,
        )
