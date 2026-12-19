"""多 Agent 配置模型（[[agents]] / [delegation]）向后兼容与安全基线测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_connector.config import (
    AgentConfig,
    AgentRemoteLaunchConfig,
    ConfigValidationError,
    DelegationConfig,
    DelegationPair,
    config_to_safe_dict,
    load_config,
    render_example_config,
)

BASE = 'config_version = "1.0"\n'


def _load_text(tmp_config_path: Path, text: str):
    """将 TOML 文本写入临时配置并加载。"""
    tmp_config_path.write_text(text, encoding="utf-8")
    return load_config(tmp_config_path)


def test_legacy_config_without_agent_sections_keeps_defaults(tmp_config_path: Path) -> None:
    """旧配置（无 [[agents]] / [delegation]）必须继续可加载，并保持 Fail-Closed 默认值。"""
    legacy = BASE + """
[gateway]
tcp_host = "127.0.0.1"

[approval]
fail_closed = true

[remote_launch]
allowed_operator_ids = []
"""
    cfg = _load_text(tmp_config_path, legacy)
    assert cfg.agents == ()
    assert cfg.delegation == DelegationConfig()
    assert cfg.delegation.enabled is False
    assert cfg.delegation.default_agent == ""
    assert cfg.delegation.max_depth == 1
    assert cfg.delegation.allowed_pairs == ()
    assert cfg.delegation.task_timeout_seconds == 1800
    assert cfg.delegation.max_concurrent_tasks == 2


def test_legacy_config_ignores_unrelated_existing_sections(tmp_config_path: Path) -> None:
    """新增解析器不应破坏旧配置中既有的其他节与未知键容忍行为。"""
    legacy = BASE + """
[approval]
fail_closed = true
unknown_legacy_key = "ignored"

[some_other_tool]
value = 1
"""
    cfg = _load_text(tmp_config_path, legacy)
    assert cfg.approval.fail_closed is True
    assert cfg.agents == ()


def test_example_config_roundtrip_includes_new_sections(tmp_config_path: Path) -> None:
    """示例配置必须包含新节说明、可被 tomllib 解析且默认不预置 Agent。"""
    text = render_example_config(base_dir=tmp_config_path.parent)
    assert "[[agents]]" in text
    assert "[delegation]" in text
    assert "enabled = false" in text
    cfg = _load_text(tmp_config_path, text)
    assert cfg.agents == ()
    assert cfg.delegation.enabled is False
    assert cfg.delegation.max_depth == 1


def test_example_delegation_pair_keeps_limits_in_parent_table(tmp_config_path: Path) -> None:
    """按示例启用两端时，委派上限仍应属于 delegation 主表。"""
    text = render_example_config(base_dir=tmp_config_path.parent)
    start = text.index("# [[agents]]")
    end = text.index("# [agents.remote_launch]", start)
    agents = "".join(line.removeprefix("# ") for line in text[start:end].splitlines(keepends=True))
    pair = "# [[delegation.allowed_pairs]]\n# from_agent = \"antigravity\"\n# to_agent = \"dsh\""
    text = text[:start] + agents + text[end:].replace(pair, pair.replace("# ", ""))
    cfg = _load_text(tmp_config_path, text)
    assert cfg.delegation.allowed_pairs == (DelegationPair("antigravity", "dsh"),)
    assert cfg.delegation.max_children_per_parent == 8


def test_valid_multi_agent_config_parsed(tmp_config_path: Path) -> None:
    """合法多 Agent 配置应完整解析所有新字段并保持默认值正确。"""
    text = BASE + """
[[agents]]
id = "deepseek-harness"
display_name = "DeepSeek Harness"
enabled = true
capabilities = ["code.edit", "shell.exec"]
workspace_roots = ["~/projects/ai"]
allowed_delegators = ["claude-code"]
description = "研究助手"

[agents.remote_launch]
enabled = true
launcher = "claude_code"
binary = "claude"
args = ["--print"]
default_mode = "plan"
task_timeout_seconds = 900
max_concurrent_tasks = 2

[[agents]]
id = "claude-code"
capabilities = ["code.edit"]
workspace_roots = ["~/projects"]
allowed_delegators = ["deepseek-harness"]

[delegation]
enabled = true
default_agent = "deepseek-harness"
max_depth = 2
task_timeout_seconds = 1200
max_concurrent_tasks = 3

[[delegation.allowed_pairs]]
from_agent = "deepseek-harness"
to_agent = "claude-code"
"""
    cfg = _load_text(tmp_config_path, text)
    assert len(cfg.agents) == 2
    first, second = cfg.agents
    assert isinstance(first, AgentConfig)
    assert first.agent_id == "deepseek-harness"
    assert first.display_name == "DeepSeek Harness"
    assert first.enabled is True
    assert first.capabilities == ("code.edit", "shell.exec")
    assert first.workspace_roots == (Path("~/projects/ai").expanduser(),)
    assert first.allowed_delegators == ("claude-code",)
    assert first.description == "研究助手"
    assert first.remote_launch == AgentRemoteLaunchConfig(
        enabled=True,
        launcher="claude_code",
        binary="claude",
        args=("--print",),
        default_mode="plan",
        task_timeout_seconds=900,
        max_concurrent_tasks=2,
    )

    # 省略字段应使用安全默认值
    assert second.agent_id == "claude-code"
    assert second.display_name == "claude-code"
    assert second.enabled is True
    assert second.description == ""
    assert second.remote_launch == AgentRemoteLaunchConfig()

    assert cfg.delegation.enabled is True
    assert cfg.delegation.default_agent == "deepseek-harness"
    assert cfg.delegation.max_depth == 2
    assert cfg.delegation.task_timeout_seconds == 1200
    assert cfg.delegation.max_concurrent_tasks == 3
    assert cfg.delegation.allowed_pairs == (
        DelegationPair(from_agent="deepseek-harness", to_agent="claude-code"),
    )


def test_safe_dict_exposes_agent_and_delegation_without_secrets(
    tmp_config_path: Path,
) -> None:
    """config_to_safe_dict 应展示新节配置，且不泄露任何环境变量密钥值。"""
    text = BASE + """
[[agents]]
id = "a"
display_name = "Agent A"
capabilities = ["code.edit"]
workspace_roots = ["~/projects"]
allowed_delegators = ["b"]

[[agents]]
id = "b"
workspace_roots = ["~/projects"]

[delegation]
enabled = true
default_agent = "a"

[[delegation.allowed_pairs]]
from_agent = "a"
to_agent = "b"
"""
    cfg = _load_text(tmp_config_path, text)
    safe = config_to_safe_dict(cfg)
    assert safe["agents"][0]["id"] == "a"
    assert safe["agents"][0]["display_name"] == "Agent A"
    assert safe["agents"][0]["capabilities"] == ["code.edit"]
    assert safe["agents"][0]["remote_launch"]["enabled"] is False
    assert safe["delegation"]["enabled"] is True
    assert safe["delegation"]["default_agent"] == "a"
    assert safe["delegation"]["allowed_pairs"] == [
        {"from_agent": "a", "to_agent": "b"}
    ]
    # 新节不包含任何密钥类字段
    serialized = str(safe["agents"]) + str(safe["delegation"])
    assert "secret" not in serialized.lower()
    assert "token" not in serialized.lower()


VALID_AGENTS_AB = """
[[agents]]
id = "a"
workspace_roots = ["~/projects"]

[[agents]]
id = "b"
workspace_roots = ["~/projects"]
"""


@pytest.mark.parametrize(
    ("snippet", "expect_message"),
    [
        # [agents] 必须是 [[agents]] 数组表
        ('[agents]\nid = "a"\n', "数组表"),
        ('agents = "bad"\n', "数组表"),
        # 单条 Agent 基本字段与类型
        ('[[agents]]\ndisplay_name = "x"\n', "id"),
        ('[[agents]]\nid = "bad id"\n', None),
        ('[[agents]]\nid = "a"\n[[agents]]\nid = "a"\n', "重复"),
        ('[[agents]]\nid = "a"\ndisplay_name = 123\n', None),
        ('[[agents]]\nid = "a"\nenabled = "yes"\n', None),
        ('[[agents]]\nid = "a"\ncapabilities = "code.edit"\n', None),
        ('[[agents]]\nid = "a"\ncapabilities = ["Code.Edit"]\n', None),
        ('[[agents]]\nid = "a"\ncapabilities = ["code.edit", "code.edit"]\n', None),
        # 工作区根目录安全基线
        ('[[agents]]\nid = "a"\nworkspace_roots = ["relative/path"]\n', None),
        ('[[agents]]\nid = "a"\nworkspace_roots = ["../escape"]\n', ".."),
        ('[[agents]]\nid = "a"\nworkspace_roots = ["~/a", "~/a"]\n', None),
        # allowed_delegators 只能引用已声明 Agent
        ('[[agents]]\nid = "a"\nallowed_delegators = ["ghost"]\n', "ghost"),
        # 禁止未知键与密钥/Token/私钥
        ('[[agents]]\nid = "a"\nunknown_field = 1\n', "未知键"),
        ('[[agents]]\nid = "a"\ntoken = "plain-text"\n', "密钥"),
        ('[[agents]]\nid = "a"\napi_key = "sk-xxx"\n', "密钥"),
        ('[[agents]]\nid = "a"\npassword = "p@ss"\n', "密钥"),
        ('[[agents]]\nid = "a"\ndescription = "-----BEGIN PRIVATE KEY-----"\n', "私钥"),
        # per-agent remote_launch 校验
        ('[[agents]]\nid = "a"\n[agents.remote_launch]\nenabled = true\nlauncher = "bogus"\n', None),
        ('[[agents]]\nid = "a"\n[agents.remote_launch]\ndefault_mode = "bogus"\n', None),
        ('[[agents]]\nid = "a"\n[agents.remote_launch]\ntask_timeout_seconds = 10\n', None),
        ('[[agents]]\nid = "a"\n[agents.remote_launch]\nmax_concurrent_tasks = 11\n', None),
        ('[[agents]]\nid = "a"\n[agents.remote_launch]\ntoken = "x"\n', "密钥"),
        ('[[agents]]\nid = "a"\n[agents.remote_launch]\napi_key_env = "X"\n', "未知键"),
        # [delegation] 校验
        ('[delegation]\nunknown = 1\n', "未知键"),
        ('[delegation]\ntoken = "x"\n', "密钥"),
        ('[delegation]\nenabled = true\n', "default_agent"),
        ('[delegation]\nmax_depth = -1\n', None),
        ('[delegation]\nmax_depth = 9\n', None),
        ('[delegation]\ntask_timeout_seconds = 10\n', None),
        ('[delegation]\ntask_timeout_seconds = 86401\n', None),
        ('[delegation]\nmax_concurrent_tasks = 0\n', None),
        ('[delegation]\nmax_concurrent_tasks = 11\n', None),
        ('[delegation]\ndefault_agent = "ghost"\n', "ghost"),
        ('[delegation]\nallowed_pairs = "bad"\n', "allowed_pairs"),
        # allowed_pairs 结构、引用与自委派校验
        (VALID_AGENTS_AB + '[delegation]\n[[delegation.allowed_pairs]]\nfrom_agent = "a"\nto_agent = "a"\n', "自委派"),
        (VALID_AGENTS_AB + '[delegation]\n[[delegation.allowed_pairs]]\nfrom_agent = "a"\nto_agent = "ghost"\n', "ghost"),
        (VALID_AGENTS_AB + '[delegation]\n[[delegation.allowed_pairs]]\nfrom_agent = "a"\n', "to_agent"),
        (VALID_AGENTS_AB + '[delegation]\n[[delegation.allowed_pairs]]\nfrom_agent = "a"\nto_agent = "b"\nextra = 1\n', "未知键"),
        (VALID_AGENTS_AB + '[delegation]\n[[delegation.allowed_pairs]]\nfrom_agent = "a"\nto_agent = "b"\n[[delegation.allowed_pairs]]\nfrom_agent = "a"\nto_agent = "b"\n', "重复"),
        (VALID_AGENTS_AB + '[delegation]\nallowed_pairs = ["a->b"]\n', "表结构"),
        # default_agent 必须指向已启用 Agent
        ('[[agents]]\nid = "a"\nenabled = false\n[delegation]\ndefault_agent = "a"\n', "未启用"),
    ],
)
def test_invalid_multi_agent_config_rejected(
    tmp_config_path: Path, snippet: str, expect_message: str | None
) -> None:
    """非法多 Agent 配置必须抛出 ConfigValidationError，并给出可定位的错误提示。"""
    with pytest.raises(ConfigValidationError) as exc_info:
        _load_text(tmp_config_path, BASE + snippet)
    if expect_message is not None:
        assert expect_message in str(exc_info.value)


def test_default_agent_enabled_but_agent_section_missing_rejected(tmp_config_path: Path) -> None:
    """启用委派但未声明任何 Agent 时必须 Fail-Closed 拒绝。"""
    with pytest.raises(ConfigValidationError):
        _load_text(
            tmp_config_path,
            BASE + '[delegation]\nenabled = true\ndefault_agent = "ghost"\n',
        )


def test_delegation_disabled_with_valid_default_agent_allowed(tmp_config_path: Path) -> None:
    """delegation.enabled=false 时允许预先声明合法 default_agent 与委派方向，便于灰度配置。"""
    text = BASE + VALID_AGENTS_AB + """
[delegation]
enabled = false
default_agent = "a"
max_depth = 3

[[delegation.allowed_pairs]]
from_agent = "a"
to_agent = "b"
"""
    cfg = _load_text(tmp_config_path, text)
    assert cfg.delegation.enabled is False
    assert cfg.delegation.default_agent == "a"
    assert cfg.delegation.allowed_pairs == (
        DelegationPair(from_agent="a", to_agent="b"),
    )
