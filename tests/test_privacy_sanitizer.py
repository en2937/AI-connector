"""本地隐私脱敏（strict / blind / debug）、本机详情页及 SQLite 并发锁测试。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ai_connector.channels.feishu import build_feishu_card_json
from ai_connector.config import (
    ApprovalConfig,
    ConfigValidationError,
    GatewayConfig,
    SemanticConfig,
    load_config,
    render_example_config,
)
from ai_connector.gateway.approval_engine import ApprovalEngine
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.gateway.info_generator import DualLayerInfoGenerator
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.gateway.sanitizer import (
    PRIVACY_MODE_BLIND,
    PRIVACY_MODE_DEBUG,
    redact_path,
    redact_secrets,
    sanitize_event_summary_strict,
    summarize_tool_input_strict,
)
from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.protocol import AgentState
from ai_connector.storage import SQLiteStorage


def test_redact_secrets_covers_keys_tokens_pem_urls_and_kv() -> None:
    """强脱敏器必须抹除常见 API Key、Token、PEM 私钥、带密码 URL 与环境变量赋值。"""
    sample = "\n".join(
        [
            "openai=sk-proj1234567890abcdef",
            "anthropic: sk-ant-api03-abcdef1234567890",
            "gh=ghp_1234567890abcdef1234",
            "gh_pat=github_pat_1234567890abcdef",
            "aws=AKIAIOSFODNN7EXAMPLE",
            "gcp=AIzaSyDummyKey1234567890abcd",
            "slack=xoxb-1234567890-abcdef",
            "feishu=cli_a1b2c3d4e5f6",
            "Authorization: Bearer super_secret_bearer_token_123",
            "db=postgres://alice:s3cr3tPass@db.internal:5432/prod",
            "MY_APP_SECRET='very-secret-value'",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----",
        ]
    )
    redacted = redact_secrets(sample)
    for leaked in (
        "sk-proj1234567890abcdef",
        "sk-ant-api03-abcdef1234567890",
        "ghp_1234567890abcdef1234",
        "github_pat_1234567890abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "AIzaSyDummyKey1234567890abcd",
        "xoxb-1234567890-abcdef",
        "cli_a1b2c3d4e5f6",
        "super_secret_bearer_token_123",
        "alice:s3cr3tPass",
        "very-secret-value",
        "MIIEowIBAAKCAQEA",
    ):
        assert leaked not in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted
    assert "[REDACTED_CRED]" in redacted
    assert "Bearer [REDACTED_TOKEN]" in redacted


@pytest.mark.parametrize(("original", "expected"), [
    ("C:/Users/Alice/Desktop/test.txt", "~/Desktop/test.txt"),
    (r"d:/USERS\alice\work", r"~\work"),
    (r"C:\Users/Alice Smith/docs", "~/docs"),
    ("C:/Users/Alice", "~"),
    ("cmd C:/Users/a/x D:/Users/b/y", "cmd ~/x ~/y"),
    ("C:/UsersBackup/Alice/test", "C:/UsersBackup/Alice/test"),
])
def test_windows_home_separators(original: str, expected: str) -> None:
    assert redact_path(original) == expected
    assert redact_path(expected) == expected


def test_sensitive_field_suffixes_and_nested_values() -> None:
    data = {
        "feishu_app_secret": "sample one",
        "providers": [{"openai_api_key": "sample two", "serviceAuthToken": ["sample three"]}],
        "X-ACCESS-KEY": {"value": "sample four"},
        "db.password": "sample five",
        "token_count": 7, "secret_acc": 0.9, "monkey": "ok",
    }
    summary = summarize_tool_input_strict("call_mcp_tool", data)
    parsed = json.loads(summary)
    assert "sample" not in summary
    assert summary.count("[REDACTED_SECRET]") == 5
    assert (parsed["token_count"], parsed["secret_acc"], parsed["monkey"]) == (7, 0.9, "ok")
    assert data["feishu_app_secret"] == "sample one"
    assert "sample" not in sanitize_event_summary_strict(json.dumps(data))
    assert redact_secrets("[INFO] remaining_tokens=42") == "[INFO] remaining_tokens=42"
    assert redact_secrets('{"token_count": 7}') == '{"token_count": 7}'


def test_redact_path_folds_windows_and_posix_home_dirs() -> None:
    """Windows 与 POSIX 用户家目录前缀应折叠为 ~ 隐藏本机用户名。"""
    win = r"C:\Users\alice\codex_projects\secret-paper\train.py"
    mac = "/Users/alice/Documents/paper/main.tex"
    linux = "/home/researcher01/lab/run.sh"
    assert "alice" not in redact_path(win)
    assert redact_path(win).startswith("~\\codex_projects")
    assert "alice" not in redact_path(mac)
    assert redact_path(mac) == "~/Documents/paper/main.tex"
    assert "researcher01" not in redact_path(linux)
    assert redact_path(linux) == "~/lab/run.sh"


def test_strict_mode_hides_code_diff_and_folds_traceback() -> None:
    """strict 模式下代码编辑工具严禁外发正文/Diff，多行 Traceback 仅留首尾关键信息。"""
    edit_summary = summarize_tool_input_strict(
        "edit_file",
        {
            "Path": r"C:\Users\bob\paper\secret_algo.py",
            "Target": "def secret_formula(): return 42",
            "Replacement": "def secret_formula(): return 99 # secret token sk-1234567890abcdef",
        },
    )
    assert "bob" not in edit_summary
    assert "secret_formula" not in edit_summary
    assert "sk-1234567890abcdef" not in edit_summary
    assert "secret_algo.py" in edit_summary
    assert "strict 模式已隐藏源码与 Diff 正文" in edit_summary

    tb = (
        "Traceback (most recent call last):\n"
        '  File "/home/bob/lab/train.py", line 10, in <module>\n'
        "    run()\n"
        '  File "/home/bob/lab/model.py", line 88, in forward\n'
        "    x = self.layer(x)\n"
        "RuntimeError: CUDA out of memory with API_KEY=sk-1234567890abcdef\n"
    )
    evt_summary = sanitize_event_summary_strict(tb)
    assert "bob" not in evt_summary
    assert "sk-1234567890abcdef" not in evt_summary
    assert "中间堆栈已折叠" in evt_summary
    assert "RuntimeError: CUDA out of memory" in evt_summary


def test_blind_and_debug_modes_and_feishu_card_detail_url() -> None:
    """blind 模式零业务明文外泄；debug 模式保留命令但仍强制抹除密钥；卡片渲染 detail_url。"""
    risk = RiskEngine(ApprovalConfig()).evaluate(
        tool_name="run_command",
        tool_input={"CommandLine": "curl -H 'Authorization: Bearer tok_secret_987654' https://internal.lab/api"},
    )
    plan_hash = "sha256:" + ("d" * 64)

    blind_gen = DualLayerInfoGenerator(
        SemanticConfig(),
        privacy_mode=PRIVACY_MODE_BLIND,
        detail_web_base_url="https://lab-node.tailnet.ts.net/",
    )
    blind_dual = blind_gen.generate_for_approval(
        approval_id="apr-blind-1",
        session_id="sess-secret",
        source="antigravity_hook",
        tool_name="run_command",
        tool_input={"CommandLine": "rm -rf /home/alice/secret_paper"},
        plan_hash=plan_hash,
        assessment=risk,
        timeout_seconds=300,
        context={"cwd": "/home/alice/secret_paper", "options": ["删除秘密目录"]},
    )
    assert "secret_paper" not in blind_dual.voice_brief
    assert "rm -rf" not in blind_dual.card_payload.command_or_summary
    assert "alice" not in str(blind_dual.card_payload.detail_fields)
    assert blind_dual.card_payload.options == ()
    assert blind_dual.card_payload.detail_url == "https://lab-node.tailnet.ts.net/ui/approvals/apr-blind-1"

    card_json = build_feishu_card_json(blind_dual, interactive=True)
    card_text = str(card_json)
    assert "secret_paper" not in card_text
    assert "https://lab-node.tailnet.ts.net/ui/approvals/apr-blind-1" in card_text

    blind_evt = blind_gen.generate_for_event(
        event_id="evt-b1",
        session_id="sess-secret",
        source="cli_probe",
        event_type="gpu_oom",
        state=AgentState.ERROR,
        severity="error",
        summary="Confidential model weights OOM",
        metrics={"secret_acc": 0.99},
    )
    assert "Confidential" not in blind_evt.voice_brief
    assert "Confidential" not in blind_evt.card_payload.command_or_summary
    assert "secret_acc" not in str(blind_evt.card_payload.detail_fields)

    debug_gen = DualLayerInfoGenerator(SemanticConfig(), privacy_mode=PRIVACY_MODE_DEBUG)
    debug_dual = debug_gen.generate_for_approval(
        approval_id="apr-dbg-1",
        session_id="sess-1",
        source="antigravity_hook",
        tool_name="run_command",
        tool_input={"CommandLine": "python eval.py --key sk-debug1234567890abcd"},
        plan_hash=plan_hash,
        assessment=risk,
        timeout_seconds=300,
    )
    assert "python eval.py" in debug_dual.card_payload.command_or_summary
    assert "sk-debug1234567890abcd" not in debug_dual.card_payload.command_or_summary


def test_config_privacy_mode_and_detail_url_validation(tmp_config_path: Path) -> None:
    """非法 privacy_mode 或非加密公网 detail_web_base_url 必须被配置校验拦截。"""
    base = render_example_config(base_dir=tmp_config_path.parent)
    assert 'privacy_mode = "strict"' in base

    # 合法回环 http 与合法 Tailscale https 应通过
    valid_local = base.replace(
        'privacy_mode = "strict"', 'privacy_mode = "blind"'
    ).replace(
        'detail_web_base_url = ""',
        'detail_web_base_url = "http://127.0.0.1:19780/"',
    )
    tmp_config_path.write_text(valid_local, encoding="utf-8")
    cfg = load_config(tmp_config_path)
    assert cfg.mobile.privacy_mode == "blind"
    assert cfg.mobile.detail_web_base_url == "http://127.0.0.1:19780"

    # 非法 privacy_mode 必须失败
    bad_mode = base.replace('privacy_mode = "strict"', 'privacy_mode = "leaky"')
    tmp_config_path.write_text(bad_mode, encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_config(tmp_config_path)

    # 非回环明文 http:// 必须失败
    bad_url = base.replace(
        'detail_web_base_url = ""',
        'detail_web_base_url = "http://public.example.com:19780"',
    )
    tmp_config_path.write_text(bad_url, encoding="utf-8")
    with pytest.raises(ConfigValidationError):
        load_config(tmp_config_path)


def test_local_ui_approval_detail_endpoint_requires_auth_and_escapes_html(
    tmp_config_path: Path,
) -> None:
    """GET /ui/approvals/<id> 必须校验 Bearer Token、返回完整本机上下文并转义 XSS。"""
    base_dir = tmp_config_path.parent
    cfg = load_config(
        tmp_config_path
        if tmp_config_path.exists()
        else tmp_config_path.write_text(render_example_config(base_dir=base_dir), encoding="utf-8")
        and tmp_config_path
    )
    from dataclasses import replace

    cfg = replace(
        cfg,
        gateway=GatewayConfig(
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            db_path=base_dir / "ui.db",
            auth_token_path=base_dir / "ui.token",
        ),
    )
    daemon = CoreGatewayDaemon(cfg, channel_mode="mock", auth_token="ui-secret-token")
    with daemon:
        assert daemon.ipc_port is not None
        tool_input = {"CommandLine": "echo <script>alert('xss')</script>"}
        plan_hash = compute_approval_plan_hash(
            session_id="sess-ui",
            tool_name="run_command",
            tool_input=tool_input,
        )
        pending = daemon.approval_engine.submit_approval_request(
            {
                "request_id": "apr-ui-001",
                "session_id": "sess-ui",
                "source": "antigravity_hook",
                "tool_name": "run_command",
                "tool_input": tool_input,
                "plan_hash": plan_hash,
                "timeout_seconds": 60,
            },
            wait=False,
        )
        assert pending["status"] == "pending"

        url = f"http://127.0.0.1:{daemon.ipc_port}/ui/approvals/apr-ui-001"
        # 未带 Token 访问必须返回 401
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(url, timeout=3)
        assert exc_info.value.code == 401

        req = urllib.request.Request(
            url,
            headers={"Authorization": "Bearer ui-secret-token"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            assert resp.status == 200
            html_body = resp.read().decode("utf-8")
        assert "apr-ui-001" in html_body
        assert "<script>alert" not in html_body
        assert "&lt;script&gt;alert" in html_body
        assert "<strong>摘要</strong>" in html_body
        assert "/ui/voice" not in html_body
        assert "vt=" not in html_body


def test_sqlite_storage_thread_safety_under_concurrent_writes_and_sweeps(
    tmp_db_path: Path,
) -> None:
    """验证 SQLiteStorage 在并发提交审批与后台超时扫描下不会出现嵌套事务错误。"""
    storage = SQLiteStorage(tmp_db_path)
    storage.initialize()
    engine = ApprovalEngine(
        storage=storage,
        risk_engine=RiskEngine(ApprovalConfig()),
        info_generator=DualLayerInfoGenerator(SemanticConfig()),
        approval_config=ApprovalConfig(),
        channel=None,
    )
    errors: list[Exception] = []

    def _worker(worker_id: int) -> None:
        try:
            for idx in range(10):
                tool_input = {"CommandLine": f"echo worker-{worker_id}-{idx}"}
                plan_hash = compute_approval_plan_hash(
                    session_id=f"sess-{worker_id}",
                    tool_name="run_command",
                    tool_input=tool_input,
                )
                engine.submit_approval_request(
                    {
                        "request_id": f"apr-conc-{worker_id}-{idx}",
                        "session_id": f"sess-{worker_id}",
                        "source": "antigravity_hook",
                        "tool_name": "run_command",
                        "tool_input": tool_input,
                        "plan_hash": plan_hash,
                        "timeout_seconds": 1,
                    },
                    wait=False,
                )
                engine.sweep_expired()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    storage.close()
    assert errors == []
