"""LLM 语义压缩器（ollama / openai_compatible）与安全回退边界单元测试。"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ai_connector.config import ApprovalConfig, SemanticConfig
from ai_connector.gateway.info_generator import DualLayerInfoGenerator
from ai_connector.gateway.risk_engine import RiskEngine
from ai_connector.gateway.sanitizer import PRIVACY_MODE_BLIND, PRIVACY_MODE_STRICT
from ai_connector.protocol import MAX_VOICE_BRIEF_CHARS, AgentState


class _MockLLMState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status_code: int = 200
        self.delay_seconds: float = 0.0
        self.raw_body: bytes | None = None
        self.reply_text: str = "显存溢出导致中断，建议开启梯度检查点续跑。"
        self.lock = threading.Lock()


def _start_mock_llm_server(state: _MockLLMState) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or 0)
            body_bytes = self.rfile.read(length) if length > 0 else b""
            try:
                body_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except json.JSONDecodeError:
                body_json = {"_raw": body_bytes.decode("utf-8", errors="replace")}

            with state.lock:
                state.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body_json,
                        "raw": body_bytes.decode("utf-8", errors="replace"),
                    }
                )
                delay = state.delay_seconds
                status = state.status_code
                custom_raw = state.raw_body
                reply_text = state.reply_text

            if delay > 0:
                time.sleep(delay)

            if custom_raw is not None:
                payload = custom_raw
            elif self.path.endswith("/api/chat"):
                payload = json.dumps(
                    {"message": {"role": "assistant", "content": reply_text}},
                    ensure_ascii=False,
                ).encode("utf-8")
            elif self.path.endswith("/api/generate"):
                payload = json.dumps({"response": reply_text}, ensure_ascii=False).encode("utf-8")
            else:
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": reply_text,
                                }
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8")

            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass

        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, thread, f"http://{host}:{port}"


def test_ollama_native_and_v1_compression(monkeypatch) -> None:
    """ollama 原生 /api/chat 与 /v1 端点均可正常将长堆栈与命令压缩为 <=40 字短文本摘要。"""
    state = _MockLLMState()
    server, thread, base_url = _start_mock_llm_server(state)
    try:
        # 1) Ollama 原生 /api/chat
        state.reply_text = "GPU 显存溢出，建议降 batch_size 并续跑。"
        gen_native = DualLayerInfoGenerator(
            SemanticConfig(
                provider="ollama",
                endpoint=base_url,
                model="qwen2.5:3b",
                timeout_seconds=3.0,
            ),
            privacy_mode=PRIVACY_MODE_STRICT,
        )
        evt = gen_native.generate_for_event(
            event_id="evt-oom-1",
            session_id="sess-gpu",
            source="cli_probe",
            event_type="gpu_oom",
            state=AgentState.ERROR,
            severity="error",
            summary=(
                "Traceback (most recent call last):\n"
                '  File "/home/alice/proj/train.py", line 188, in <module>\n'
                "torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 4.00 GiB"
            ),
        )
        assert evt.voice_brief == "GPU 显存溢出，建议降 batch_size 并续跑。"
        assert len(evt.voice_brief) <= MAX_VOICE_BRIEF_CHARS
        assert state.requests[-1]["path"] == "/api/chat"

        # 2) Ollama /v1 OpenAI 兼容端点
        state.reply_text = "即将清理 checkpoints 目录并强制推送代码，是否批准？"
        gen_v1 = DualLayerInfoGenerator(
            SemanticConfig(
                provider="ollama",
                endpoint=f"{base_url}/v1",
                model="qwen2.5:3b",
                timeout_seconds=3.0,
            ),
            privacy_mode=PRIVACY_MODE_STRICT,
        )
        assessment = RiskEngine(ApprovalConfig()).evaluate(
            tool_name="Bash",
            tool_input={"command": "rm -rf checkpoints/exp1 && git push origin main --force"},
        )
        apr = gen_v1.generate_for_approval(
            approval_id="apr-llm-1",
            session_id="sess-gpu",
            source="claude_code_hook",
            tool_name="Bash",
            tool_input={"command": "rm -rf checkpoints/exp1 && git push origin main --force"},
            plan_hash="sha256:" + ("a" * 64),
            assessment=assessment,
            timeout_seconds=300,
        )
        assert apr.voice_brief == "即将清理 checkpoints 目录并强制推送代码，是否批准？"
        assert len(apr.voice_brief) <= MAX_VOICE_BRIEF_CHARS
        assert state.requests[-1]["path"] == "/v1/chat/completions"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_openai_compatible_auth_think_strip_and_clamp(monkeypatch) -> None:
    """openai_compatible 必须仅从 api_key_env 读取 Key，清洗 <think> 与引号并严格截断至 <=40 字。"""
    state = _MockLLMState()
    state.reply_text = (
        '<think>正在分析用户命令与高危影响...</think>\n'
        '“**即将推送实验代码并覆盖远程主分支，请立即确认是否继续执行本高危操作，超时将默认拒绝并中止！**”'
    )
    server, thread, base_url = _start_mock_llm_server(state)
    monkeypatch.setenv("AI_CONNECTOR_TEST_LLM_KEY", "sk-test-openai-compat-999")
    try:
        gen = DualLayerInfoGenerator(
            SemanticConfig(
                provider="openai_compatible",
                endpoint=f"{base_url}/v1",
                model="gpt-4o-mini",
                api_key_env="AI_CONNECTOR_TEST_LLM_KEY",
                timeout_seconds=3.0,
            ),
            privacy_mode=PRIVACY_MODE_STRICT,
        )
        assessment = RiskEngine(ApprovalConfig()).evaluate(
            tool_name="Bash",
            tool_input={"command": "git push -f origin main"},
        )
        dual = gen.generate_for_approval(
            approval_id="apr-oa-1",
            session_id="sess-1",
            source="claude_code_hook",
            tool_name="Bash",
            tool_input={"command": "git push -f origin main"},
            plan_hash="sha256:" + ("b" * 64),
            assessment=assessment,
            timeout_seconds=300,
        )
        assert len(state.requests) == 1
        req = state.requests[0]
        assert req["path"] == "/v1/chat/completions"
        assert req["headers"].get("authorization") == "Bearer sk-test-openai-compat-999"
        assert "<think>" not in dual.voice_brief
        assert "**" not in dual.voice_brief
        assert len(dual.voice_brief) == MAX_VOICE_BRIEF_CHARS
        assert dual.voice_brief.endswith("…")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_llm_timeout_http_error_invalid_json_and_unreachable_fallback() -> None:
    """超时、非 200、非法 JSON 与端口不可达均必须无缝回退至 rule_based，绝不抛出异常。"""
    state = _MockLLMState()
    server, thread, base_url = _start_mock_llm_server(state)
    assessment = RiskEngine(ApprovalConfig()).evaluate(
        tool_name="Bash",
        tool_input={"command": "git push origin main"},
    )
    expected_rule_brief = DualLayerInfoGenerator(SemanticConfig(provider="rule_based")).generate_for_approval(
        approval_id="apr-ref",
        session_id="sess-1",
        source="claude_code_hook",
        tool_name="Bash",
        tool_input={"command": "git push origin main"},
        plan_hash="sha256:" + ("c" * 64),
        assessment=assessment,
        timeout_seconds=300,
    ).voice_brief

    try:
        # 1) 超时回退
        state.delay_seconds = 0.6
        gen_timeout = DualLayerInfoGenerator(
            SemanticConfig(provider="ollama", endpoint=base_url, timeout_seconds=0.15)
        )
        t0 = time.monotonic()
        res_timeout = gen_timeout.generate_for_approval(
            approval_id="apr-to",
            session_id="sess-1",
            source="claude_code_hook",
            tool_name="Bash",
            tool_input={"command": "git push origin main"},
            plan_hash="sha256:" + ("c" * 64),
            assessment=assessment,
            timeout_seconds=300,
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.55
        assert res_timeout.voice_brief == expected_rule_brief

        # 2) HTTP 500 回退
        state.delay_seconds = 0.0
        state.status_code = 500
        res_500 = gen_timeout.generate_for_approval(
            approval_id="apr-500",
            session_id="sess-1",
            source="claude_code_hook",
            tool_name="Bash",
            tool_input={"command": "git push origin main"},
            plan_hash="sha256:" + ("c" * 64),
            assessment=assessment,
            timeout_seconds=300,
        )
        assert res_500.voice_brief == expected_rule_brief

        # 3) 非法 JSON 回退
        state.status_code = 200
        state.raw_body = b"{not-valid-json"
        res_bad_json = gen_timeout.generate_for_approval(
            approval_id="apr-bad",
            session_id="sess-1",
            source="claude_code_hook",
            tool_name="Bash",
            tool_input={"command": "git push origin main"},
            plan_hash="sha256:" + ("c" * 64),
            assessment=assessment,
            timeout_seconds=300,
        )
        assert res_bad_json.voice_brief == expected_rule_brief
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    # 4) 端口不可达回退
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
    gen_down = DualLayerInfoGenerator(
        SemanticConfig(
            provider="openai_compatible",
            endpoint=f"http://127.0.0.1:{closed_port}/v1",
            timeout_seconds=0.5,
        )
    )
    res_down = gen_down.generate_for_approval(
        approval_id="apr-down",
        session_id="sess-1",
        source="claude_code_hook",
        tool_name="Bash",
        tool_input={"command": "git push origin main"},
        plan_hash="sha256:" + ("c" * 64),
        assessment=assessment,
        timeout_seconds=300,
    )
    assert res_down.voice_brief == expected_rule_brief


def test_blind_mode_never_calls_external_llm() -> None:
    """privacy_mode='blind' 严禁任何外部 LLM 调用，直接返回盲推文案。"""
    state = _MockLLMState()
    server, thread, base_url = _start_mock_llm_server(state)
    try:
        gen = DualLayerInfoGenerator(
            SemanticConfig(provider="openai_compatible", endpoint=f"{base_url}/v1", timeout_seconds=2.0),
            privacy_mode=PRIVACY_MODE_BLIND,
        )
        assessment = RiskEngine(ApprovalConfig()).evaluate(
            tool_name="Bash",
            tool_input={"command": "rm -rf /tmp/secret"},
        )
        apr = gen.generate_for_approval(
            approval_id="apr-blind",
            session_id="sess-1",
            source="claude_code_hook",
            tool_name="Bash",
            tool_input={"command": "rm -rf /tmp/secret"},
            plan_hash="sha256:" + ("d" * 64),
            assessment=assessment,
            timeout_seconds=300,
        )
        evt = gen.generate_for_event(
            event_id="evt-blind",
            session_id="sess-1",
            source="cli_probe",
            event_type="gpu_oom",
            state=AgentState.ERROR,
            severity="error",
            summary="secret error details",
        )
        assert "blind" in apr.card_payload.command_or_summary.lower()
        assert "blind" in evt.card_payload.command_or_summary.lower()
        assert len(state.requests) == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_secrets_and_source_code_redacted_before_sending_to_llm() -> None:
    """所有密钥、私钥、凭据 URL、家目录及代码正文必须在传入 LLM 前完成脱敏与屏蔽。"""
    state = _MockLLMState()
    state.reply_text = "请求修改训练脚本，是否批准？"
    server, thread, base_url = _start_mock_llm_server(state)
    try:
        gen = DualLayerInfoGenerator(
            SemanticConfig(provider="openai_compatible", endpoint=f"{base_url}/v1", timeout_seconds=3.0),
            privacy_mode=PRIVACY_MODE_STRICT,
        )

        secret_values = [
            "sk-ant-api03-very-secret-key-987654",
            "ghp_1234567890abcdef1234567890abcdef",
            "MY_SUPER_PASS_9988",
            "alice_secret_user",
            "https://bob:pass1234@git.example.com/org/repo.git",
            "-----BEGIN RSA PRIVATE KEY-----",
            "def confidential_algorithm_never_leak(): return 42",
        ]

        # 1) 审批场景（含 Write 源码正文与敏感凭据）
        assessment = RiskEngine(ApprovalConfig()).evaluate(
            tool_name="Write",
            tool_input={
                "file_path": "/home/alice_secret_user/lab/train_secret.py",
                "content": (
                    f"{secret_values[6]}\n"
                    f"API_KEY={secret_values[0]}\n"
                    f"PASSWORD={secret_values[2]}\n"
                ),
            },
        )
        gen.generate_for_approval(
            approval_id="apr-sec-1",
            session_id="sess-sec",
            source="claude_code_hook",
            tool_name="Write",
            tool_input={
                "file_path": "/home/alice_secret_user/lab/train_secret.py",
                "content": (
                    f"{secret_values[6]}\n"
                    f"API_KEY={secret_values[0]}\n"
                    f"PASSWORD={secret_values[2]}\n"
                ),
            },
            plan_hash="sha256:" + ("e" * 64),
            assessment=assessment,
            timeout_seconds=300,
        )

        # 2) 事件场景（含 PEM 私钥、ghp Token 与带密码 URL）
        gen.generate_for_event(
            event_id="evt-sec-1",
            session_id="sess-sec",
            source="cli_probe",
            event_type="agent_error",
            state=AgentState.ERROR,
            severity="error",
            summary=(
                f"Failed cloning {secret_values[4]} with token {secret_values[1]}\n"
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----"
            ),
        )

        assert len(state.requests) == 2
        combined_outbound = "\n".join(req["raw"] for req in state.requests)
        for leak in secret_values:
            assert leak not in combined_outbound, f"敏感内容泄露至 LLM 请求: {leak}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
