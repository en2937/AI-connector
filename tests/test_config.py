"""~/.ai-connector/config.toml 配置生成、加载与安全基线校验测试。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from ai_connector import config as config_mod
from ai_connector.config import (
    CONFIG_ENV_VAR,
    DEFAULT_CONFIG_PATH,
    ConfigError,
    ConfigValidationError,
    config_to_safe_dict,
    ensure_config,
    load_config,
    read_env_var,
    render_example_config,
    resolve_config_path,
    write_example_config,
)


def test_resolve_config_path_priority(monkeypatch, tmp_path: Path) -> None:
    """路径解析优先级：显式参数 > AI_CONNECTOR_CONFIG > 默认路径。"""
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    assert resolve_config_path() == DEFAULT_CONFIG_PATH

    env_cfg = tmp_path / "env.toml"
    monkeypatch.setenv(CONFIG_ENV_VAR, str(env_cfg))
    assert resolve_config_path() == env_cfg

    explicit = tmp_path / "explicit.toml"
    assert resolve_config_path(explicit) == explicit


def test_render_and_roundtrip_example_config(tmp_config_path: Path) -> None:
    """示例配置应能直接被 tomllib 解析并通过全部安全基线校验。"""
    text = render_example_config(base_dir=tmp_config_path.parent)
    parsed = tomllib.loads(text)
    assert parsed["config_version"] == "1.0"
    assert parsed["approval"]["fail_closed"] is True
    assert parsed["semantic"]["max_voice_brief_chars"] == 40

    written = write_example_config(tmp_config_path)
    assert written == tmp_config_path
    cfg = load_config(tmp_config_path)
    assert cfg.gateway.tcp_host == "127.0.0.1"
    assert cfg.gateway.db_path == tmp_config_path.parent / "state.db"
    assert cfg.approval.fail_closed is True
    assert cfg.semantic.max_voice_brief_chars == 40
    assert "codex_projects" not in text
    assert "d:/" not in text.lower()
    assert cfg.remote_launch.workspace_base_dir == Path("~/projects").expanduser()

    # 防误覆盖保护
    with pytest.raises(FileExistsError):
        write_example_config(tmp_config_path, overwrite=False)

    # 显式 overwrite=True 可覆盖
    write_example_config(tmp_config_path, overwrite=True)


def test_ensure_config_creates_when_missing(tmp_config_path: Path) -> None:
    """ensure_config 首次调用创建文件，第二次调用复用现有文件。"""
    cfg1, created1 = ensure_config(tmp_config_path)
    assert created1 is True
    assert tmp_config_path.is_file()

    cfg2, created2 = ensure_config(tmp_config_path)
    assert created2 is False
    assert cfg1.gateway.tcp_port == cfg2.gateway.tcp_port


def test_safe_dict_never_exposes_secret_env_values(monkeypatch, tmp_config_path: Path) -> None:
    """config_to_safe_dict 仅输出环境变量名，绝不读取或暴露真实密钥值。"""
    monkeypatch.setenv("AI_CONNECTOR_LLM_API_KEY", "sk-super-secret-value")
    monkeypatch.setenv("AI_CONNECTOR_E2E_KEY", "e2e-secret-value")
    cfg, _ = ensure_config(tmp_config_path)
    safe = config_to_safe_dict(cfg)
    serialized = str(safe)
    assert "sk-super-secret-value" not in serialized
    assert "e2e-secret-value" not in serialized
    assert safe["semantic"]["api_key_env"] == "AI_CONNECTOR_LLM_API_KEY"
    assert safe["relay"]["e2e_key_env"] == "AI_CONNECTOR_E2E_KEY"


@pytest.mark.parametrize(
    "patch_toml",
    [
        'config_version = "2.0"',
        "[approval]\nfail_closed = false",
        "[approval]\ndefault_timeout_seconds = 0",
        "[semantic]\nmax_voice_brief_chars = 41",
        '[gateway]\ntcp_host = "0.0.0.0"',
        "[gateway]\ntcp_port = 70000",
        '[relay]\nmode = "wss"\nwss_url = "ws://insecure.example/ws"',
        '[relay]\nmode = "wss"\nwss_url = ""',
        "[relay]\nheartbeat_interval_seconds = 2",
        "[approval]\nremote_forward_delay_seconds = -1",
        "[approval]\nremote_forward_delay_seconds = 301",
        '[mobile]\nprovider = "telegram"',
        '[mobile]\nprovider = "ntfy"',
    ],
)
def test_security_invariants_rejected(tmp_config_path: Path, patch_toml: str) -> None:
    """任何破坏 Fail-Closed、回环绑定、40字上限或 wss:// 加密底线的配置必须报错。"""
    base = render_example_config(base_dir=tmp_config_path.parent)
    # 构造仅覆盖待测节的最小非法配置
    if patch_toml.startswith("config_version"):
        content = base.replace('config_version = "1.0"', patch_toml, 1)
    else:
        header, rest = patch_toml.split("\n", 1)
        # 在对应节后追加/替换或直接用独立合法基础拼接
        content = f'config_version = "1.0"\n{header}\n{rest}\n'
    tmp_config_path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_config(tmp_config_path)


def test_invalid_toml_syntax_raises_config_error(tmp_config_path: Path) -> None:
    """非法 TOML 语法应抛出 ConfigError。"""
    tmp_config_path.write_text("gateway = [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(tmp_config_path)


def test_legacy_voice_config_is_ignored(tmp_config_path: Path) -> None:
    """旧语音配置可保留在 TOML 中，安全输出仅包含仍受支持的设置。"""
    base = render_example_config(base_dir=tmp_config_path.parent)
    voice_keys = {"tts_enabled", "tts_command", "language"}
    assert voice_keys.isdisjoint(tomllib.loads(base)["mobile"])

    legacy = (
        '[approval]\nremote_forward_delay_seconds = 12.5\n'
        '[mobile]\nprovider = "feishu"\n'
        'tts_enabled = true\ntts_command = "unused-test-command {text}"\n'
        'language = "en-US"\n'
        'privacy_mode = "blind"\ndetail_web_base_url = "http://127.0.0.1:19780"\n'
    )
    tmp_config_path.write_text(legacy, encoding="utf-8")
    cfg = load_config(tmp_config_path)
    assert cfg.approval.remote_forward_delay_seconds == 12.5
    assert cfg.mobile.provider == "feishu"
    assert cfg.mobile.privacy_mode == "blind"
    assert cfg.mobile.detail_web_base_url == "http://127.0.0.1:19780"
    safe = config_to_safe_dict(cfg)
    assert safe["approval"]["remote_forward_delay_seconds"] == 12.5
    assert voice_keys.isdisjoint(safe["mobile"])
    assert "unused-test-command" not in str(safe)
    assert tmp_config_path.read_text(encoding="utf-8") == legacy


def test_read_env_var_process_priority_and_windows_registry_fallback(monkeypatch) -> None:
    """进程环境变量应优先于 Windows 注册表；非 pytest 测试隔离下进程缺失时应回退注册表。"""
    monkeypatch.setattr(config_mod.sys, "platform", "win32")
    monkeypatch.setattr(
        config_mod,
        "_read_windows_registry_env",
        lambda name: f"reg:{name}",
    )

    # 1) 进程环境变量优先（即使在非测试环境下也不触发注册表）
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("AI_CONNECTOR_TEST_ENV", "  from-process  ")
    assert read_env_var("AI_CONNECTOR_TEST_ENV") == "from-process"

    # 2) 进程缺失时（且非 PYTEST_CURRENT_TEST），应回退到 Windows 注册表持久化变量
    monkeypatch.delenv("AI_CONNECTOR_TEST_ENV", raising=False)
    assert read_env_var("AI_CONNECTOR_TEST_ENV") == "reg:AI_CONNECTOR_TEST_ENV"

    # 3) allow_windows_registry=False 或存在 PYTEST_CURRENT_TEST 时禁止回退宿主机注册表
    assert read_env_var("AI_CONNECTOR_TEST_ENV", allow_windows_registry=False) == ""
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_case")
    assert read_env_var("AI_CONNECTOR_TEST_ENV") == ""
