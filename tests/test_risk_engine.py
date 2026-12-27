"""声明式 L1/L2/L3 风险分级引擎单元测试。"""

from __future__ import annotations

import pytest

from ai_connector.config import ApprovalConfig, ConfigValidationError, load_config, render_example_config
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.protocol import DecisionBehavior, DecisionReasonCode, RiskLevel


def test_l1_readonly_tools_and_safe_bash() -> None:
    """L1 只读工具与安全白名单单命令应自动放行。"""
    engine = RiskEngine(ApprovalConfig())

    for tool in ("Read", "Glob", "Grep", "LS", "View"):
        res = engine.evaluate(tool_name=tool, tool_input={"path": "src/main.py"})
        assert res.risk_level == RiskLevel.L1
        assert res.requires_human_approval is False
        assert res.auto_behavior == DecisionBehavior.ALLOW
        assert res.auto_reason_code == DecisionReasonCode.AUTO_L1

    for cmd in ("nvidia-smi", "squeue -u alice", "git status", "ls -la checkpoints"):
        res = engine.evaluate(tool_name="Bash", tool_input={"command": cmd})
        assert res.risk_level == RiskLevel.L1, f"期望 L1: {cmd}"
        assert res.auto_reason_code == DecisionReasonCode.AUTO_L1


def test_l2_reversible_writes_and_test_commands() -> None:
    """L2 普通草稿写入与只读测试命令应自动放行并标记 L2。"""
    engine = RiskEngine(ApprovalConfig())

    res_write = engine.evaluate(
        tool_name="Write",
        tool_input={"file_path": "docs/notes.md", "content": "# Notes"},
    )
    assert res_write.risk_level == RiskLevel.L2
    assert res_write.requires_human_approval is False
    assert res_write.auto_behavior == DecisionBehavior.ALLOW
    assert res_write.auto_reason_code == DecisionReasonCode.AUTO_L2

    res_pytest = engine.evaluate(
        tool_name="Bash",
        tool_input={"command": "uv run pytest -v tests/test_jcs_and_plan_hash.py"},
    )
    assert res_pytest.risk_level == RiskLevel.L2
    assert res_pytest.auto_reason_code == DecisionReasonCode.AUTO_L2


def test_l3_high_risk_patterns_and_shell_chaining_bypass_blocked() -> None:
    """高危命令、复合 Shell 拼接与敏感路径写入必须强制升级为 L3。"""
    engine = RiskEngine(ApprovalConfig())

    # 1. 典型高危 Bash 命令
    for cmd in (
        "rm -rf checkpoints/exp01",
        "git push origin main",
        "scancel 123456",
        "python train.py --lr 1e-4",
    ):
        res = engine.evaluate(tool_name="Bash", tool_input={"command": cmd})
        assert res.risk_level == RiskLevel.L3
        assert res.requires_human_approval is True
        assert res.auto_behavior is None

    # 2. 复合 Shell 命令防绕过（以白名单命令开头但拼接恶意指令）
    for chained in (
        "ls -la && rm -rf /tmp/exp",
        "git status; git push origin main",
        "cat data.txt | sh",
        "ls > /tmp/out",
        "echo $(whoami)",
        "ls\nrm -rf checkpoints",
    ):
        res = engine.evaluate(tool_name="Bash", tool_input={"command": chained})
        assert res.risk_level == RiskLevel.L3, f"复合命令未被拦下: {chained}"
        assert res.requires_human_approval is True

    # 3. 修改敏感配置、环境变量或核心训练文件时，Write/Edit 从 L2 升为 L3
    for path in (
        ".env",
        ".env.production",
        "/home/lab/.ai-connector/config.toml",
        "checkpoints/epoch_10.pt",
        "configs/train_resnet.yaml",
        "train.py",
    ):
        res = engine.evaluate(
            tool_name="Edit",
            tool_input={"file_path": path, "old_string": "a", "new_string": "b"},
        )
        assert res.risk_level == RiskLevel.L3, f"敏感路径未升为 L3: {path}"


def test_unknown_tool_and_non_downgradable_requested_l3() -> None:
    """未登记工具默认按 L3 处理；调用方标记 L3 时绝不可降级。"""
    engine = RiskEngine(ApprovalConfig())

    unknown = engine.evaluate(tool_name="CustomDangerTool", tool_input={"x": 1})
    assert unknown.risk_level == RiskLevel.L3

    forced_l3 = engine.evaluate(
        tool_name="Read",
        tool_input={"path": "README.md"},
        requested_risk_level="L3",
    )
    assert forced_l3.risk_level == RiskLevel.L3


def test_invalid_regex_in_config_rejected(tmp_path) -> None:
    """config.toml 中包含非法正则表达式时必须被配置校验拦截。"""
    cfg_path = tmp_path / "bad_regex.toml"
    content = render_example_config(base_dir=tmp_path) + '\n'
    content = content.replace('"rm\\\\s+-rf"', '"[unclosed_regex"')
    cfg_path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_config(cfg_path)


@pytest.mark.parametrize("command", [
    "git status & del important.txt", "ls & powershell -Command calc",
    "cat < .env", "cat < input.txt", "ls (pwd)", "ls > out", "ls.exe",
    "find . -delete", 'find . -exec python -c "import os" {} +',
    "find . -execdir echo", "find . -ok echo", "find . -okdir echo",
    "find . -fls out", "find . -fprint out", "find . -fprint0 out", "find . -fprintf out",
    "find . '-delete'", "find . -DELETE", "git diff --output=pwned.py",
    "git log --output=.env", "git diff --output out", "git log -o out",
    "git log --ext-diff", "git diff --textconv", "git status -c x=y",
    "git diff --outpu=out", "git log-suffix", "rg --pre tool text",
    "cat .env.", "grep -f.env input", "git log HEAD:.env",
    "cat .env", "cat ~/.ssh/id_rsa", "head .ENV.local", "tail gateway.token",
    "grep word .aws/credentials", "rg word .credentials.yaml", "cat id_ed25519",
    "cat cert.PEM", "cat private.key", "cat config.toml", "cat state.db",
    "cat .e?v", "cat .en''v", "cat train.py", "pytest --rootdir=other",
    "uv run pytest -o x=y", "ruff check --fix", "nvidia-smi -f out",
])
def test_shell_requires_approval_for_unsafe_arguments(command: str) -> None:
    engine = RiskEngine(ApprovalConfig())
    for tool, key in (("Bash", "command"), ("run_command", "CommandLine")):
        result = engine.evaluate(tool_name=tool, tool_input={key: command})
        assert result.risk_level == RiskLevel.L3
        assert result.requires_human_approval is True
        assert result.auto_behavior is None


def test_shell_legacy_patterns_and_readonly_arguments() -> None:
    """旧版配置的单词边界不能放行同名前缀程序。"""
    engine = RiskEngine(ApprovalConfig(l1_bash_patterns=(r"^ls\b",)))
    assert engine.evaluate(tool_name="Bash", tool_input={"command": "ls-other"}).requires_human_approval
    engine = RiskEngine(ApprovalConfig())
    for command in ("find . -type f", "git diff --stat", "git log -n 2", "cat README.md", "rg -n text src"):
        assert engine.evaluate(tool_name="Bash", tool_input={"command": command}).risk_level == RiskLevel.L1
    assert engine.evaluate(tool_name="Shell", tool_input={"args": ["find", ".", "-delete"]}).requires_human_approval
