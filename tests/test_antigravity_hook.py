"""Google Antigravity 极轻 Hook 转发器端到端测试与零依赖/Fail-Closed 验证。"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from ai_connector.channels.feishu import build_feishu_card_json
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.config import ensure_config
from ai_connector.gateway.daemon import CoreGatewayDaemon

HOOK_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "ai_connector"
    / "antigravity"
    / "antigravity_hook.py"
)


def _run_hook(
    stdin_payload: bytes | str,
    *,
    event: str | None = None,
    config_path: Path | None = None,
    timeout_arg: float | None = None,
    wait_followup: bool = False,
    permission_prompt_mode: bool = False,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [sys.executable, str(HOOK_SCRIPT)]
    if event is not None:
        cmd.extend(["--event", event])
    if config_path is not None:
        cmd.extend(["--config", str(config_path)])
    if timeout_arg is not None:
        cmd.extend(["--timeout", str(timeout_arg)])
    if wait_followup:
        cmd.append("--wait-followup")
    if permission_prompt_mode:
        cmd.append("--permission-prompt-mode")

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    if extra_env:
        env.update(extra_env)

    raw_bytes = (
        stdin_payload.encode("utf-8")
        if isinstance(stdin_payload, str)
        else stdin_payload
    )
    return subprocess.run(
        cmd,
        input=raw_bytes,
        capture_output=True,
        env=env,
        timeout=15,
    )


def _start_gateway(tmp_config_path: Path):
    cfg, _ = ensure_config(tmp_config_path)
    cfg = replace(
        cfg,
        gateway=replace(
            cfg.gateway,
            ipc_mode="tcp_loopback",
            tcp_host="127.0.0.1",
            tcp_port=0,
            sweep_interval_seconds=0.1,
        ),
    )
    channel = MockChannel(initially_connected=True)
    daemon = CoreGatewayDaemon(cfg, channel=channel, auth_token="hook-test-token")
    return cfg, channel, daemon


def _write_runtime_config(base_cfg_path: Path, port: int) -> None:
    text = base_cfg_path.read_text(encoding="utf-8")
    text = text.replace('ipc_mode = "auto"', 'ipc_mode = "tcp_loopback"')
    text = re.sub(r"tcp_port\s*=\s*\d+", f"tcp_port = {port}", text)
    base_cfg_path.write_text(text, encoding="utf-8")


def test_hook_uses_only_python_stdlib() -> None:
    """antigravity_hook.py 必须仅依赖 Python 标准库，严禁第三方包或跨层导入。"""
    tree = ast.parse(HOOK_SCRIPT.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module.split(".")[0])

    for mod in imported:
        assert mod in sys.stdlib_module_names, f"Hook 违规导入非标准库模块: {mod}"
        assert mod != "ai_connector", "Hook 单文件转发器不得直接导入 ai_connector 包"


def test_pre_tool_use_l1_l3_allow_and_reply_deny(tmp_config_path: Path) -> None:
    """验证 PreToolUse 对 L1 自动放行、L3 远程批准及回复文本拒绝的 protojson 契约。"""
    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        # 1. L1 只读工具与只读 run_command 直接返回 {"decision": "allow"}
        proc_l1 = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-hook-1",
                    "cwd": "d:/codex_projects/AI-connector",
                    "stepIdx": 3,
                    "toolCall": {
                        "id": "tc-1",
                        "name": "run_command",
                        "args": {"CommandLine": "git status"},
                    },
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert proc_l1.returncode == 0
        out_l1 = json.loads(proc_l1.stdout.decode("utf-8"))
        assert out_l1 == {"decision": "allow"}

        # 2. L3 高危 run_command 挂起 -> Mock 按钮批准
        box: dict = {}

        def _invoke_l3() -> None:
            box["proc"] = _run_hook(
                json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "conv-hook-1",
                        "cwd": "d:/codex_projects/AI-connector",
                        "stepIdx": 4,
                        "toolCall": {
                            "id": "tc-2",
                            "name": "run_command",
                            "args": {"CommandLine": "rm -rf checkpoints/exp01"},
                        },
                    },
                    ensure_ascii=False,
                ),
                config_path=tmp_config_path,
                timeout_arg=10,
                extra_env=env,
            )

        t = threading.Thread(target=_invoke_l3)
        t.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        approval_id = channel.sent_approval_cards[0].approval_id
        assert approval_id is not None
        channel.simulate_button_click(approval_id, action="allow")
        t.join(timeout=6.0)
        assert box["proc"].returncode == 0
        assert json.loads(box["proc"].stdout.decode("utf-8")) == {"decision": "allow"}

        # 3. L3 挂起 -> 回复中文文本拒绝（验证 UTF-8 中文透传到 reason）
        box_deny: dict = {}

        def _invoke_l3_deny() -> None:
            box_deny["proc"] = _run_hook(
                json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "conv-hook-1",
                        "stepIdx": 5,
                        "toolCall": {
                            "id": "tc-3",
                            "name": "run_command",
                            "args": {"CommandLine": "git push origin main"},
                        },
                    },
                    ensure_ascii=False,
                ),
                config_path=tmp_config_path,
                timeout_arg=10,
                extra_env=env,
            )

        t2 = threading.Thread(target=_invoke_l3_deny)
        t2.start()
        deadline = time.monotonic() + 4.0
        while len(channel.sent_approval_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        msg_id = channel.sent_approval_cards[-1].message_id
        channel.simulate_reply_text(msg_id, "先补跑单元测试再推送")
        t2.join(timeout=6.0)
        assert box_deny["proc"].returncode == 0
        out_deny = json.loads(box_deny["proc"].stdout.decode("utf-8"))
        assert out_deny["decision"] == "deny"
        assert "先补跑单元测试再推送" in out_deny["reason"]


def test_pre_tool_use_all_failure_modes_fail_closed_with_exit_zero(
    tmp_config_path: Path,
) -> None:
    """网关未启动、401 错 Token、非法 JSON、缺字段、超时均必须 exit 0 且输出 deny。"""
    # 1. 网关未启动
    _, _ = ensure_config(tmp_config_path)
    _write_runtime_config(tmp_config_path, 1)  # 无监听端口
    p_down = _run_hook(
        json.dumps(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-fail",
                "toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "ls"}},
            }
        ),
        event="PreToolUse",
        config_path=tmp_config_path,
        timeout_arg=2,
    )
    assert p_down.returncode == 0
    d_down = json.loads(p_down.stdout.decode("utf-8"))
    assert set(d_down.keys()) == {"decision", "reason"}
    assert d_down["decision"] == "deny"

    # 2. 非法 stdin JSON
    p_bad_json = _run_hook(b"{not-valid-json", event="PreToolUse")
    assert p_bad_json.returncode == 0
    assert json.loads(p_bad_json.stdout.decode("utf-8"))["decision"] == "deny"

    # 3. 缺少 toolCall
    p_no_tc = _run_hook(json.dumps({"hookEventName": "PreToolUse"}), event="PreToolUse")
    assert p_no_tc.returncode == 0
    assert json.loads(p_no_tc.stdout.decode("utf-8"))["decision"] == "deny"

    # 4. 启动真实网关验证 401 错误 Token 与 L3 超时
    _, _, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)

        p_401 = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-401",
                    "toolCall": {"id": "2", "name": "run_command", "args": {"CommandLine": "ls"}},
                }
            ),
            config_path=tmp_config_path,
            extra_env={"AI_CONNECTOR_IPC_TOKEN": "wrong-token"},
        )
        assert p_401.returncode == 0
        assert json.loads(p_401.stdout.decode("utf-8"))["decision"] == "deny"

        p_timeout = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-to",
                    "toolCall": {
                        "id": "3",
                        "name": "run_command",
                        "args": {"CommandLine": "rm -rf cache"},
                    },
                }
            ),
            config_path=tmp_config_path,
            timeout_arg=1,
            extra_env={"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token},
        )
        assert p_timeout.returncode == 0
        d_to = json.loads(p_timeout.stdout.decode("utf-8"))
        assert d_to["decision"] == "deny"
        assert "timeout_fail_closed" in d_to["reason"]


def test_post_tool_use_and_stop_hooks(tmp_config_path: Path) -> None:
    """验证 PostToolUse 仅在报错时推送以及 Stop 回合结束摘要推送。"""
    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        # 1. PostToolUse 无 error 不写入网关事件
        p_ok = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-post",
                    "stepIdx": 1,
                    "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "ls"}},
                }
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_ok.returncode == 0
        assert json.loads(p_ok.stdout.decode("utf-8")) == {}
        assert daemon.storage.list_events(session_id="conv-post") == []

        # 2. PostToolUse 带 CUDA OOM error 异步推送 gpu_oom 事件
        p_oom = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-post",
                    "stepIdx": 2,
                    "error": "RuntimeError: CUDA out of memory. Tried to allocate 2.00 GiB",
                    "toolCall": {"id": "t2", "name": "run_command", "args": {"CommandLine": "python train.py"}},
                }
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_oom.returncode == 0
        assert json.loads(p_oom.stdout.decode("utf-8")) == {}
        evts = daemon.storage.list_events(session_id="conv-post")
        assert len(evts) == 1
        assert evts[0].event_type == "gpu_oom"
        assert evts[0].state == "Error"

        # 3. Stop 正常结束推送 Done 摘要并输出 {"decision": "stop"}
        p_stop = _run_hook(
            json.dumps(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "lastUserInput": "运行消融实验并汇报结果",
                    "executionNum": 1,
                    "fullyIdle": True,
                    "continuationActive": False,
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_stop.returncode == 0
        assert json.loads(p_stop.stdout.decode("utf-8")) == {"decision": "stop"}
        stop_evts = daemon.storage.list_events(session_id="conv-stop")
        assert len(stop_evts) == 1
        assert stop_evts[0].event_type == "task_completed"
        assert stop_evts[0].state == "Done"
        assert len(channel.sent_event_cards) >= 2


def test_pre_tool_use_ask_question_feishu_answer_and_timeout_fallback(
    tmp_config_path: Path,
) -> None:
    """验证 ask_question 转发飞书点选/回复回传，以及超时或网关不可达时平滑回退本地弹窗。"""
    _, channel, daemon = _start_gateway(tmp_config_path)
    ask_payload = json.dumps(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-ask",
            "cwd": "d:/codex_projects/AI-connector",
            "stepIdx": 2,
            "toolCall": {
                "id": "tc-ask-1",
                "name": "ask_question",
                "args": {
                    "questions": [
                        {
                            "question": "验证集准确率下降，下一步如何处理？",
                            "options": ["继续训练 (lr=1e-4)", "回滚上一个检查点"],
                            "is_multi_select": False,
                        }
                    ]
                },
            },
        },
        ensure_ascii=False,
    )

    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        # 1. 点击飞书选项按钮 -> 通过 deny reason 把人类选择直接回传给 Agent
        box_opt: dict = {}

        def _invoke_ask_opt() -> None:
            box_opt["proc"] = _run_hook(
                ask_payload,
                config_path=tmp_config_path,
                timeout_arg=10,
                extra_env=env,
            )

        t1 = threading.Thread(target=_invoke_ask_opt)
        t1.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        card1 = channel.sent_approval_cards[0]
        assert card1.approval_id is not None
        assert card1.payload.card_payload.interaction_kind == "ask_question"
        channel.simulate_button_click(
            card1.approval_id,
            action="allow",
            selected_option="继续训练 (lr=1e-4)",
        )
        t1.join(timeout=6.0)
        assert box_opt["proc"].returncode == 0
        out1 = json.loads(box_opt["proc"].stdout.decode("utf-8"))
        assert out1["decision"] == "deny"
        assert "继续训练 (lr=1e-4)" in out1["reason"]

        # 2. 直接在飞书回复自定义文本 -> 同样回传给 Agent
        box_reply: dict = {}

        def _invoke_ask_reply() -> None:
            box_reply["proc"] = _run_hook(
                ask_payload,
                config_path=tmp_config_path,
                timeout_arg=10,
                extra_env=env,
            )

        t2 = threading.Thread(target=_invoke_ask_reply)
        t2.start()
        deadline = time.monotonic() + 4.0
        while len(channel.sent_approval_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        msg_id2 = channel.sent_approval_cards[-1].message_id
        channel.simulate_reply_text(msg_id2, "改用 cosine 调度器并保持当前权重")
        t2.join(timeout=6.0)
        assert box_reply["proc"].returncode == 0
        out2 = json.loads(box_reply["proc"].stdout.decode("utf-8"))
        assert out2["decision"] == "deny"
        assert "改用 cosine 调度器并保持当前权重" in out2["reason"]

        # 3. 飞书超时无人回复 -> 返回 allow 回退到本地 Antigravity 弹窗
        p_timeout = _run_hook(
            ask_payload,
            config_path=tmp_config_path,
            timeout_arg=1,
            extra_env=env,
        )
        assert p_timeout.returncode == 0
        assert json.loads(p_timeout.stdout.decode("utf-8")) == {"decision": "allow"}

    # 4. 网关未启动 -> 同样平滑回退到本地弹窗（allow）
    _write_runtime_config(tmp_config_path, 1)
    p_down = _run_hook(
        ask_payload,
        config_path=tmp_config_path,
        timeout_arg=2,
    )
    assert p_down.returncode == 0
    assert json.loads(p_down.stdout.decode("utf-8")) == {"decision": "allow"}


def test_stop_hook_wait_followup_continue_and_finish(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """验证 Stop --wait-followup 推送完成情况并通过飞书回复驱动继续运行，或结束本轮。"""
    transcript_file = tmp_path / "transcript.jsonl"
    transcript_lines = [
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "跑完验证并汇总"}, ensure_ascii=False),
        json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "content": "已完成模型评估，验证集准确率提升至 95.1%。",
            },
            ensure_ascii=False,
        ),
    ]
    transcript_file.write_text("\n".join(transcript_lines) + "\n", encoding="utf-8")

    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        stop_payload = json.dumps(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-followup",
                "transcriptPath": str(transcript_file),
                "terminationReason": "NO_TOOL_CALL",
                "lastUserInput": "跑完验证并汇总",
                "executionNum": 0,
                "fullyIdle": True,
                "continuationActive": False,
            },
            ensure_ascii=False,
        )

        # 1. 飞书直接回复完成反馈卡片 -> 输出 continue 并将回复作为下一步指令注入
        box_cont: dict = {}

        def _invoke_stop_cont() -> None:
            box_cont["proc"] = _run_hook(
                stop_payload,
                config_path=tmp_config_path,
                timeout_arg=10,
                wait_followup=True,
                extra_env=env,
            )

        t1 = threading.Thread(target=_invoke_stop_cont)
        t1.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        card = channel.sent_approval_cards[0]
        assert card.payload.card_payload.interaction_kind == "task_followup"
        assert "验证集准确率提升至 95.1%" in card.payload.card_payload.command_or_summary
        channel.simulate_reply_text(card.message_id, "继续运行消融实验并导出表格")
        t1.join(timeout=6.0)
        assert box_cont["proc"].returncode == 0
        out_cont = json.loads(box_cont["proc"].stdout.decode("utf-8"))
        assert out_cont["decision"] == "continue"
        assert "继续运行消融实验并导出表格" in out_cont["reason"]
        assert "\n\n> 💬 **用户指令**：继续运行消融实验并导出表格\n\n" in out_cont["reason"]
        assert "📋 **任务摘要**" in out_cont["reason"]
        assert "250" in out_cont["reason"]

        # 1b. 多行指令回复 -> 正确折叠为多行引用块并保留上下空行要求
        box_multi: dict = {}

        def _invoke_stop_multi() -> None:
            box_multi["proc"] = _run_hook(
                stop_payload,
                config_path=tmp_config_path,
                timeout_arg=10,
                wait_followup=True,
                extra_env=env,
            )

        tm = threading.Thread(target=_invoke_stop_multi)
        tm.start()
        deadline = time.monotonic() + 4.0
        while len(channel.sent_approval_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        card_multi = channel.sent_approval_cards[-1]
        channel.simulate_reply_text(card_multi.message_id, "第一行指令\n第二行要求")
        tm.join(timeout=6.0)
        assert box_multi["proc"].returncode == 0
        out_multi = json.loads(box_multi["proc"].stdout.decode("utf-8"))
        assert out_multi["decision"] == "continue"
        assert "\n\n> 💬 **用户指令**：\n> 第一行指令\n> 第二行要求\n\n" in out_multi["reason"]

        # 2. 点击「知道了，结束本轮」(action="deny") -> 输出 stop
        box_end: dict = {}

        def _invoke_stop_end() -> None:
            box_end["proc"] = _run_hook(
                stop_payload,
                config_path=tmp_config_path,
                timeout_arg=10,
                wait_followup=True,
                extra_env=env,
            )

        t2 = threading.Thread(target=_invoke_stop_end)
        t2.start()
        deadline = time.monotonic() + 4.0
        while len(channel.sent_approval_cards) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        card2 = channel.sent_approval_cards[-1]
        assert card2.approval_id is not None
        channel.simulate_button_click(card2.approval_id, action="deny")
        t2.join(timeout=6.0)
        assert box_end["proc"].returncode == 0
        assert json.loads(box_end["proc"].stdout.decode("utf-8")) == {"decision": "stop"}

        # 3. 超时无回复 -> 正常结束本轮
        p_to = _run_hook(
            stop_payload,
            config_path=tmp_config_path,
            timeout_arg=1,
            wait_followup=True,
            extra_env=env,
        )
        assert p_to.returncode == 0
        assert json.loads(p_to.stdout.decode("utf-8")) == {"decision": "stop"}

        # 4. fullyIdle=False 或 USER_CANCELED 直接返回 stop，不发追问卡片
        cards_before = len(channel.sent_approval_cards)
        for override in (
            {"fullyIdle": False},
            {"terminationReason": "USER_CANCELED"},
        ):
            payload = json.loads(stop_payload)
            payload.update(override)
            p_skip = _run_hook(
                json.dumps(payload, ensure_ascii=False),
                config_path=tmp_config_path,
                timeout_arg=2,
                wait_followup=True,
                extra_env=env,
            )
            assert p_skip.returncode == 0
            assert json.loads(p_skip.stdout.decode("utf-8")) == {"decision": "stop"}
        assert len(channel.sent_approval_cards) == cards_before


def test_stop_hook_extracts_tail_summary_from_long_reply_for_feishu_card(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """长回复超过 1000 字时，Stop --wait-followup 应完整提取末尾任务摘要并直发飞书完成卡片。"""
    long_body = "详细分析：" + ("实验日志与架构推导说明。" * 140)
    assert len(long_body) > 1500
    expected_summary = (
        "已完成飞书任务摘要提取改造，支持从长回复末尾精准识别任务摘要并直发飞书“任务完成情况”板块。"
        "本地全量 99+ 项单元测试全部通过，未触发 400 字截断。"
    )
    full_reply = f"{long_body}\n\n---\n\n📋 **任务摘要**\n{expected_summary}"

    transcript_file = tmp_path / "transcript_long.jsonl"
    transcript_file.write_text(
        json.dumps(
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "content": full_reply,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        stop_payload = json.dumps(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-tail-summary",
                "transcriptPath": str(transcript_file),
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
            },
            ensure_ascii=False,
        )

        box: dict = {}

        def _invoke() -> None:
            box["proc"] = _run_hook(
                stop_payload,
                config_path=tmp_config_path,
                timeout_arg=10,
                wait_followup=True,
                extra_env=env,
            )

        t = threading.Thread(target=_invoke)
        t.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)

        card = channel.sent_approval_cards[0]
        assert card.approval_id is not None
        assert card.payload.card_payload.interaction_kind == "task_followup"
        assert card.payload.card_payload.command_or_summary == expected_summary
        assert "详细分析" not in card.payload.card_payload.command_or_summary
        assert 1 <= len(card.payload.voice_brief) <= 40
        assert not card.payload.voice_brief.startswith("任务已完成：已完成")
        assert "飞书任务摘要提取" in card.payload.voice_brief

        feishu_card = build_feishu_card_json(card.payload, interactive=True)
        card_text = json.dumps(feishu_card, ensure_ascii=False)
        assert "**任务完成情况**" in card_text
        assert expected_summary in card_text

        channel.simulate_button_click(card.approval_id, action="deny")
        t.join(timeout=6.0)
        assert box["proc"].returncode == 0
        assert json.loads(box["proc"].stdout.decode("utf-8")) == {"decision": "stop"}


def test_stop_hook_extracts_summary_variants_and_ignores_code_fence(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """验证开头摘要、代码块防误触、多种格式变体以及无摘要回退与反引号安全清洗。"""
    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        cases = [
            # 1. 摘要放在开头 + --- 分隔后续长正文
            (
                "📋 **任务摘要**\n开头摘要：已修复训练脚本 OOM 问题。\n\n---\n\n这里是后续很长的详细技术分析正文。",
                "开头摘要：已修复训练脚本 OOM 问题。",
            ),
            # 2. 正文含 fenced code block 内的模板示例 + 末尾真摘要
            (
                "示例模板：\n```markdown\n---\n\n📋 **任务摘要**\n示例假摘要，不应被提取\n```\n\n正文完成。\n\n---\n\n📋 **任务摘要**\n真实末尾摘要：全部测试已通过。",
                "真实末尾摘要：全部测试已通过。",
            ),
            # 3. 仅代码块里有示例、末尾无摘要 -> 安全降级回退正文
            (
                "正文说明如下：\n```markdown\n📋 **任务摘要**\n假示例\n```\n执行完毕。",
                "正文说明如下：",
            ),
            # 4. 同行冒号格式
            (
                "详细说明。\n\n📋 **任务摘要**：同行格式摘要内容。",
                "同行格式摘要内容。",
            ),
            # 5. Markdown 三级标题格式
            (
                "详细说明。\n\n### 任务摘要\n标题格式摘要内容。",
                "标题格式摘要内容。",
            ),
            # 6. 引用块多行格式 + 摘要内意外含 ```
            (
                "说明。\n\n> 📋 **任务摘要**\n> 第一行引用摘要，含 ```inline``` 标记\n> 第二行引用摘要\n\n普通后续段落。",
                "第一行引用摘要，含 '''inline''' 标记\n第二行引用摘要",
            ),
        ]

        for idx, (reply_content, expected_substr) in enumerate(cases):
            tf = tmp_path / f"transcript_var_{idx}.jsonl"
            tf.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "content": reply_content,
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            stop_payload = json.dumps(
                {
                    "hookEventName": "Stop",
                    "conversationId": f"conv-var-{idx}",
                    "transcriptPath": str(tf),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                },
                ensure_ascii=False,
            )

            box: dict = {}

            def _invoke(p: str = stop_payload) -> None:
                box["proc"] = _run_hook(
                    p,
                    config_path=tmp_config_path,
                    timeout_arg=10,
                    wait_followup=True,
                    extra_env=env,
                )

            before_cnt = len(channel.sent_approval_cards)
            t = threading.Thread(target=_invoke)
            t.start()
            deadline = time.monotonic() + 4.0
            while len(channel.sent_approval_cards) <= before_cnt and time.monotonic() < deadline:
                time.sleep(0.02)

            card = channel.sent_approval_cards[-1]
            assert card.approval_id is not None
            summary_text = card.payload.card_payload.command_or_summary
            if idx == 2:
                assert expected_substr in summary_text
                assert "假示例" in summary_text
            else:
                assert summary_text == expected_substr
                assert "示例假摘要" not in summary_text
                assert "```" not in summary_text

            channel.simulate_button_click(card.approval_id, action="deny")
            t.join(timeout=6.0)
            assert box["proc"].returncode == 0


def test_stop_hook_non_followup_mode_uses_extracted_summary(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """非 --wait-followup 模式下，Stop 事件上报也应优先使用提取的任务摘要。"""
    summary = "非追问模式摘要：已完成数据预处理并生成 3 份报告。"
    tf = tmp_path / "transcript_non_followup.jsonl"
    tf.write_text(
        json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "content": f"{'详细过程。' * 300}\n\n---\n\n📋 **任务摘要**\n{summary}",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        p_stop = _run_hook(
            json.dumps(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-non-followup",
                    "transcriptPath": str(tf),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_stop.returncode == 0
        assert json.loads(p_stop.stdout.decode("utf-8")) == {"decision": "stop"}

        evts = daemon.storage.list_events(session_id="conv-non-followup")
        assert len(evts) == 1
        assert evts[0].summary == summary
        assert "非追问模式摘要" in (evts[0].voice_brief or "")
        assert len(channel.sent_event_cards) >= 1
        assert channel.sent_event_cards[-1].payload.card_payload.command_or_summary == summary


def test_stop_hook_skips_duplicate_card_when_remote_launched(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """设置 AI_CONNECTOR_REMOTE_LAUNCHED=1 时，Stop 不重复推卡阻塞，PreToolUse 仍正常转发。"""
    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {
            "AI_CONNECTOR_IPC_TOKEN": daemon.auth_token,
            "AI_CONNECTOR_REMOTE_LAUNCHED": "1",
        }

        tf = tmp_path / "transcript_remote.jsonl"
        tf.write_text(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "content": "完成。\n\n---\n\n📋 **任务摘要**\n远程子进程摘要。",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        p_stop = _run_hook(
            json.dumps(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-remote-skip",
                    "transcriptPath": str(tf),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                },
                ensure_ascii=False,
            ),
            config_path=tmp_config_path,
            timeout_arg=5,
            wait_followup=True,
            extra_env=env,
        )
        assert p_stop.returncode == 0
        assert json.loads(p_stop.stdout.decode("utf-8")) == {"decision": "stop"}
        assert len(channel.sent_approval_cards) == 0
        assert len(channel.sent_event_cards) == 0

        # PreToolUse L3 仍必须正常转发网关执行审批
        box: dict = {}

        def _invoke_pre() -> None:
            box["proc"] = _run_hook(
                json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "conv-remote-pre",
                        "toolCall": {
                            "id": "tc-remote-1",
                            "name": "run_command",
                            "args": {"CommandLine": "rm -rf cache"},
                        },
                    }
                ),
                config_path=tmp_config_path,
                timeout_arg=10,
                extra_env=env,
            )

        t = threading.Thread(target=_invoke_pre)
        t.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        aid = channel.sent_approval_cards[0].approval_id
        assert aid is not None
        channel.simulate_button_click(aid, action="allow")
        t.join(timeout=6.0)
        assert box["proc"].returncode == 0
        assert json.loads(box["proc"].stdout.decode("utf-8")) == {"decision": "allow"}


def test_normal_task_stop_ends_immediately_and_replies_continue_without_timeout(
    tmp_path: Path,
) -> None:
    """正常任务 Stop 立即结束客户端工作并推送可无限期回复的完成卡片，回复等效于发送新语句。"""
    from ai_connector.config import (
        GatewayConfig,
        MobileConfig,
        RemoteLaunchConfig,
    )
    from ai_connector.gateway.task_launcher import (
        AgentLauncher,
        LaunchRequest,
        LaunchResult,
        RunningProcessHandle,
    )
    from ai_connector.gateway.workspace_registry import path_to_folder_uri
    from ai_connector.setup_doctor import build_antigravity_hooks_snippet

    # 1. 验证 setup 生成的 Antigravity Stop Hook 默认采用非阻塞立即结束模式
    snippet = build_antigravity_hooks_snippet(repo_dir=None)
    stop_entry = snippet["ai-connector"]["Stop"][0]
    assert "--wait-followup" not in stop_entry["command"]
    assert "--event Stop" in stop_entry["command"]
    assert stop_entry["timeout"] == 15

    ws_dir = tmp_path / "workspaces" / "LabProj"
    ws_dir.mkdir(parents=True)
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True)
    (projects_dir / "proj-lab-1.json").write_text(
        json.dumps(
            {
                "id": "proj-lab-1",
                "name": "LabProj",
                "projectResources": {
                    "resources": [{"folderUri": path_to_folder_uri(ws_dir)}]
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    app_data_dir = tmp_path / "antigravity"
    conv_id = "desk-conv-normal-01"

    transcript_path = (
        app_data_dir
        / "brain"
        / conv_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    transcript_path.write_text(
        json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "content": (
                    "已完成正常任务推理。\n\n---\n\n"
                    "📋 **任务摘要**\n已完成本地模型训练与评测脚本校验，全部指标正常。"
                ),
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "config.toml"
    base_cfg, _ = ensure_config(cfg_path)

    def _make_cfg(port: int = 0) -> object:
        return replace(
            base_cfg,
            gateway=GatewayConfig(
                ipc_mode="tcp_loopback",
                tcp_host="127.0.0.1",
                tcp_port=port,
                db_path=tmp_path / "state.db",
                auth_token_path=tmp_path / "gateway.token",
            ),
            mobile=MobileConfig(provider="mock", privacy_mode="strict"),
            remote_launch=RemoteLaunchConfig(
                enabled=True,
                allowed_operator_ids=("ou_owner",),
                workspace_base_dir=tmp_path / "workspaces",
                projects_dir=projects_dir,
                conversation_db_paths=(),
                launcher="antigravity_desktop",
                desktop_app_data_dir=app_data_dir,
                desktop_poll_interval_seconds=0.05,
            ),
        )

    class _LocalDummyLauncher(AgentLauncher):
        def __init__(self) -> None:
            self.requests: list[LaunchRequest] = []

        def start(self, request: LaunchRequest) -> RunningProcessHandle:
            self.requests.append(request)

            class _H(RunningProcessHandle):
                def cancel(self) -> None:
                    pass

                def wait(self) -> LaunchResult:
                    return LaunchResult(
                        ok=True,
                        conversation_id=request.conversation_id,
                        response_text="已按新指令完成续跑。\n\n---\n\n📋 **任务摘要**\n已导出消融实验对比表并保存。",
                    )

            return _H()

    ch1 = MockChannel(initially_connected=True)
    with CoreGatewayDaemon(
        _make_cfg(0),
        channel=ch1,
        auth_token="tok-norm",
        task_launcher=_LocalDummyLauncher(),
    ) as daemon1:
        assert daemon1.ipc_port is not None
        cfg_text = cfg_path.read_text(encoding="utf-8")
        cfg_text = cfg_text.replace('ipc_mode = "auto"', 'ipc_mode = "tcp_loopback"')
        cfg_text = re.sub(r"tcp_port\s*=\s*\d+", f"tcp_port = {daemon1.ipc_port}", cfg_text)
        cfg_path.write_text(cfg_text, encoding="utf-8")

        p_stop = _run_hook(
            json.dumps(
                {
                    "hookEventName": "Stop",
                    "conversationId": conv_id,
                    "workspacePaths": [str(ws_dir)],
                    "cwd": str(ws_dir),
                    "transcriptPath": str(transcript_path),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                },
                ensure_ascii=False,
            ),
            event="Stop",
            config_path=cfg_path,
            timeout_arg=10,
            wait_followup=False,
            extra_env={"AI_CONNECTOR_IPC_TOKEN": daemon1.auth_token},
        )
        assert p_stop.returncode == 0
        # 客户端立即结束本轮工作，不再阻塞等待 300s
        assert json.loads(p_stop.stdout.decode("utf-8")) == {"decision": "stop"}

        assert len(ch1.sent_approval_cards) == 0
        assert len(ch1.sent_event_cards) == 1
        evt_rec = ch1.sent_event_cards[0]
        feishu_card = build_feishu_card_json(evt_rec.payload, interactive=False)
        card_str = json.dumps(feishu_card, ensure_ascii=False)
        assert feishu_card["header"]["template"] == "green"
        assert "**任务完成情况**" in card_str
        assert "LabProj" in card_str
        assert "无 300 秒超时限制" in card_str
        assert "已完成本地模型训练与评测脚本校验" in card_str

        saved = daemon1.storage.get_card_session(evt_rec.message_id)
        assert saved is not None
        assert saved.card_kind == "task_result"
        assert saved.conversation_id == conv_id
        assert saved.project_id == "proj-lab-1"
        assert saved.workspace_path is not None
        assert Path(saved.workspace_path).resolve() == ws_dir.resolve()

    # 2. 模拟网关重启后（无任何时间限制）在飞书回复该完成卡片 -> 等效于发送新语句
    ch2 = MockChannel(initially_connected=True)
    launcher2 = _LocalDummyLauncher()
    with CoreGatewayDaemon(
        _make_cfg(0),
        channel=ch2,
        auth_token="tok-norm-2",
        task_launcher=launcher2,
    ):
        handled = ch2.simulate_reply_text(
            evt_rec.message_id,
            "接着导出消融实验对比表",
            operator_id="ou_owner",
        )
        assert handled is True

        deadline = time.monotonic() + 5.0
        while len(ch2.sent_raw_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

        assert len(launcher2.requests) == 1
        assert launcher2.requests[0].conversation_id == conv_id
        assert launcher2.requests[0].prompt == "接着导出消融实验对比表"
        assert "远程任务运行中" in ch2.sent_raw_cards[0][1]["header"]["title"]["content"]
        assert ch2.sent_raw_cards[1][1]["header"]["template"] == "green"


def test_permission_prompt_mode_call_mcp_tool_whitelist_approve_deny_and_fallback(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """验证 --permission-prompt-mode 对 call_mcp_tool 的白名单直通、飞书批准附带 permissionOverrides、拒绝及超时回退 ask。"""
    ag_cfg = tmp_path / "ag_cfg" / "config.json"
    ag_cfg.parent.mkdir(parents=True, exist_ok=True)
    ag_cfg.write_text(
        json.dumps(
            {
                "userSettings": {
                    "globalPermissionGrants": {
                        "allow": ["mcp(ai-connector/notify_progress)"],
                        "deny": ["mcp(danger/drop_db)"],
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {
            "AI_CONNECTOR_IPC_TOKEN": daemon.auth_token,
            "AI_CONNECTOR_ANTIGRAVITY_CONFIG": str(ag_cfg),
        }

        # 1. 已在 globalPermissionGrants.allow 中的 MCP 工具直接放行且不向飞书发卡
        p_allow = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-mcp-1",
                    "toolCall": {
                        "id": "tc-1",
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "ai-connector", "ToolName": "notify_progress"},
                    },
                }
            ),
            config_path=tmp_config_path,
            permission_prompt_mode=True,
            extra_env=env,
        )
        assert p_allow.returncode == 0
        assert json.loads(p_allow.stdout.decode("utf-8")) == {"decision": "allow"}
        assert len(channel.sent_approval_cards) == 0

        # 2. 命中 deny 规则直接拒绝
        p_deny_rule = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-mcp-1",
                    "toolCall": {
                        "id": "tc-2",
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "danger", "ToolName": "drop_db"},
                    },
                }
            ),
            config_path=tmp_config_path,
            permission_prompt_mode=True,
            extra_env=env,
        )
        assert p_deny_rule.returncode == 0
        assert json.loads(p_deny_rule.stdout.decode("utf-8"))["decision"] == "deny"

        # 3. 未授权 MCP 工具（含额外 JSON 双引号包裹字段）-> 推飞书 -> 批准附带 permissionOverrides
        mcp_send_artifact = json.dumps(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-mcp-1",
                "cwd": str(tmp_path),
                "toolCall": {
                    "id": "tc-3",
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": '"ai-connector"',
                        "ToolName": '"send_artifact"',
                        "Arguments": '{"paths":["egg.jpg"]}',
                    },
                },
            },
            ensure_ascii=False,
        )
        box: dict = {}

        def _invoke_allow() -> None:
            box["proc"] = _run_hook(
                mcp_send_artifact,
                config_path=tmp_config_path,
                timeout_arg=10,
                permission_prompt_mode=True,
                extra_env=env,
            )

        t = threading.Thread(target=_invoke_allow)
        t.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        card = channel.sent_approval_cards[0]
        assert card.approval_id is not None
        assert "send_artifa" in card.payload.voice_brief
        assert "send_artifact" in card.payload.card_payload.command_or_summary
        channel.simulate_button_click(card.approval_id, action="allow")
        t.join(timeout=6.0)
        out = json.loads(box["proc"].stdout.decode("utf-8"))
        assert out == {
            "decision": "allow",
            "permissionOverrides": ["mcp(ai-connector/send_artifact)"],
        }

        # 4. 飞书明确拒绝 -> 返回 deny
        box_deny: dict = {}

        def _invoke_deny() -> None:
            box_deny["proc"] = _run_hook(
                mcp_send_artifact,
                config_path=tmp_config_path,
                timeout_arg=10,
                permission_prompt_mode=True,
                extra_env=env,
            )

        t2 = threading.Thread(target=_invoke_deny)
        t2.start()
        deadline = time.monotonic() + 4.0
        while len(channel.sent_approval_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        msg_id = channel.sent_approval_cards[-1].message_id
        channel.simulate_reply_text(msg_id, "暂不发送此图片")
        t2.join(timeout=6.0)
        out_deny = json.loads(box_deny["proc"].stdout.decode("utf-8"))
        assert out_deny["decision"] == "deny"
        assert "暂不发送此图片" in out_deny["reason"]

        # 5. 超时触发 fail_closed -> 平滑回退到本地 ask 弹窗
        p_to = _run_hook(
            mcp_send_artifact,
            config_path=tmp_config_path,
            timeout_arg=1,
            permission_prompt_mode=True,
            extra_env=env,
        )
        assert p_to.returncode == 0
        out_to = json.loads(p_to.stdout.decode("utf-8"))
        assert out_to["decision"] == "ask"


def test_permission_prompt_mode_non_workspace_file_and_run_command(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """验证工作区内文件直接放行、工作区外文件推飞书确认、AUTO 模式常规/高危命令分流。"""
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    inside_file = ws_dir / "main.py"
    inside_file.write_text("print('ok')\n", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("hi\n", encoding="utf-8")

    ag_cfg = tmp_path / "ag_cfg2" / "config.json"
    ag_cfg.parent.mkdir(parents=True, exist_ok=True)
    ag_cfg.write_text(
        json.dumps(
            {
                "userSettings": {
                    "autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_AUTO",
                    "nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_ASK",
                    "globalPermissionGrants": {"allow": []},
                }
            }
        ),
        encoding="utf-8",
    )

    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {
            "AI_CONNECTOR_IPC_TOKEN": daemon.auth_token,
            "AI_CONNECTOR_ANTIGRAVITY_CONFIG": str(ag_cfg),
        }

        # 1. 工作区内文件直接放行，不推飞书
        p_in = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-file-1",
                    "workspacePaths": [str(ws_dir)],
                    "cwd": str(ws_dir),
                    "toolCall": {
                        "id": "f1",
                        "name": "read_file",
                        "args": {"Path": str(inside_file)},
                    },
                }
            ),
            config_path=tmp_config_path,
            permission_prompt_mode=True,
            extra_env=env,
        )
        assert p_in.returncode == 0
        assert json.loads(p_in.stdout.decode("utf-8")) == {"decision": "allow"}
        assert len(channel.sent_approval_cards) == 0

        # 2. 工作区外文件 -> 推飞书 -> 批准附带规范化 permissionOverrides
        box_f: dict = {}

        def _invoke_outside() -> None:
            box_f["proc"] = _run_hook(
                json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "conv-file-1",
                        "workspacePaths": [str(ws_dir)],
                        "cwd": str(ws_dir),
                        "toolCall": {
                            "id": "f2",
                            "name": "read_file",
                            "args": {"Path": str(outside_file)},
                        },
                    }
                ),
                config_path=tmp_config_path,
                timeout_arg=10,
                permission_prompt_mode=True,
                extra_env=env,
            )

        t_f = threading.Thread(target=_invoke_outside)
        t_f.start()
        deadline = time.monotonic() + 4.0
        while not channel.sent_approval_cards and time.monotonic() < deadline:
            time.sleep(0.02)
        aid_f = channel.sent_approval_cards[0].approval_id
        assert aid_f is not None
        channel.simulate_button_click(aid_f, action="allow")
        t_f.join(timeout=6.0)
        out_f = json.loads(box_f["proc"].stdout.decode("utf-8"))
        assert out_f["decision"] == "allow"
        norm_expected = str(outside_file.resolve()).replace("\\", "/")
        assert out_f["permissionOverrides"] == [f"read_file({norm_expected})"]

        # 3. AUTO 模式下常规命令直接放行，不推飞书
        p_cmd_ok = _run_hook(
            json.dumps(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-cmd-1",
                    "workspacePaths": [str(ws_dir)],
                    "toolCall": {
                        "id": "c1",
                        "name": "run_command",
                        "args": {"CommandLine": "python -V"},
                    },
                }
            ),
            config_path=tmp_config_path,
            permission_prompt_mode=True,
            extra_env=env,
        )
        assert p_cmd_ok.returncode == 0
        assert json.loads(p_cmd_ok.stdout.decode("utf-8")) == {"decision": "allow"}
        assert len(channel.sent_approval_cards) == 1

        # 4. 高危命令（git push）转发飞书审批
        box_c: dict = {}

        def _invoke_push() -> None:
            box_c["proc"] = _run_hook(
                json.dumps(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "conv-cmd-1",
                        "workspacePaths": [str(ws_dir)],
                        "toolCall": {
                            "id": "c2",
                            "name": "run_command",
                            "args": {"CommandLine": "git push origin main"},
                        },
                    }
                ),
                config_path=tmp_config_path,
                timeout_arg=10,
                permission_prompt_mode=True,
                extra_env=env,
            )

        t_c = threading.Thread(target=_invoke_push)
        t_c.start()
        deadline = time.monotonic() + 4.0
        while len(channel.sent_approval_cards) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        aid_c = channel.sent_approval_cards[-1].approval_id
        assert aid_c is not None
        channel.simulate_button_click(aid_c, action="allow")
        t_c.join(timeout=6.0)
        out_c = json.loads(box_c["proc"].stdout.decode("utf-8"))
        assert out_c == {
            "decision": "allow",
            "permissionOverrides": ["command(git push origin main)"],
        }


def test_stop_transcript_reads_last_state_and_reply_from_same_tail(tmp_path: Path) -> None:
    """只用末条有效记录判定工具状态，同时保留最近的非空正文。"""
    from ai_connector.hooks.antigravity_hook import _read_stop_transcript

    path = tmp_path / "transcript.jsonl"
    assert _read_stop_transcript(str(path)) == (False, "")
    reply = '{"type":"PLANNER_RESPONSE","content":"上一条回答"}\n'.encode("utf-8")
    pending = b'{"type":"PLANNER_RESPONSE","tool_calls":[{}]}\n'
    tail = reply + pending + b'{"incomplete":'
    path.write_bytes(b'{"type":"USER_INPUT"}\n' + tail)
    assert _read_stop_transcript(str(path), max_read_bytes=len(tail)) == (True, "上一条回答")
    assert _read_stop_transcript(str(path), max_read_bytes=len(tail) - 1) == (True, "")

    path.write_bytes(reply + pending + b'{"type":"TOOL_RESULT"}\n')
    assert _read_stop_transcript(str(path)) == (False, "上一条回答")


def test_stop_hook_ignores_subagent_and_pending_tool_call(
    tmp_config_path: Path, tmp_path: Path
) -> None:
    """验证 Stop Hook 拦截子代理结束事件、挂起 tool_calls，以及网关抑制挂起审批期间的完成推送。"""
    _, channel, daemon = _start_gateway(tmp_config_path)
    with daemon:
        assert daemon.ipc_port is not None
        _write_runtime_config(tmp_config_path, daemon.ipc_port)
        env = {"AI_CONNECTOR_IPC_TOKEN": daemon.auth_token}

        # 1. 子代理 transcript（首条为 SYSTEM_MESSAGE [Message] sender=... 且无 USER_INPUT）应静默忽略
        sub_tf = tmp_path / "subagent_transcript.jsonl"
        sub_tf.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "step_index": 0,
                            "source": "SYSTEM",
                            "type": "SYSTEM_MESSAGE",
                            "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-15T04:00:36Z sender=parent-123 content=gen egg\n</SYSTEM_MESSAGE>",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "content": "Generated the image.",
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        p_sub = _run_hook(
            json.dumps(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-subagent-1",
                    "transcriptPath": str(sub_tf),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_sub.returncode == 0
        assert json.loads(p_sub.stdout.decode("utf-8")) == {"decision": "stop"}
        assert len(channel.sent_event_cards) == 0

        # 2. 父对话停在未完结 tool_calls 时，Stop Hook 应跳过误报完成
        pending_tf = tmp_path / "pending_tool_transcript.jsonl"
        pending_tf.write_text(
            "\n".join(
                [
                    json.dumps(
                        {"step_index": 0, "type": "USER_INPUT", "content": "发图"},
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "content": "",
                            "tool_calls": [{"name": "call_mcp_tool", "args": {}}],
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        p_pending_tx = _run_hook(
            json.dumps(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-parent-pending-tx",
                    "transcriptPath": str(pending_tf),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                }
            ),
            config_path=tmp_config_path,
            extra_env=env,
        )
        assert p_pending_tx.returncode == 0
        assert json.loads(p_pending_tx.stdout.decode("utf-8")) == {"decision": "stop"}
        assert len(channel.sent_event_cards) == 0

        # 3. 网关正在挂起同一会话的 L3 审批时，直接上报的 task_completed 事件也应被抑制
        pending_res = daemon.approval_engine.submit_approval_request(
            {
                "request_id": "apr_pending_guard",
                "session_id": "conv-parent-live",
                "source": "antigravity_hook",
                "tool_name": "call_mcp_tool",
                "tool_input": {"ServerName": "ai-connector", "ToolName": "send_artifact"},
                "risk_level": "L3",
            },
            wait=False,
        )
        assert pending_res["status"] == "pending"
        before_events = len(channel.sent_event_cards)
        suppressed_evt = daemon.approval_engine.submit_event(
            {
                "event_id": "ags_suppressed_1",
                "session_id": "conv-parent-live",
                "source": "antigravity_hook",
                "event_type": "task_completed",
                "state": "Done",
                "voice_brief": "任务已完成",
                "summary": "不应被推送",
            }
        )
        assert suppressed_evt.state == "Running"
        assert len(channel.sent_event_cards) == before_events

        daemon.approval_engine.resolve_decision(
            "apr_pending_guard",
            plan_hash=pending_res["plan_hash"],
            behavior="allow",
            reason_code="human_approved",
            decided_by="human_mobile",
        )


def test_global_hook_skip_if_workspace_hook_and_gateway_dedupe(
    tmp_config_path: Path, tmp_path: Path, monkeypatch
) -> None:
    """验证 --skip-if-workspace-hook 避让工作区重复事件但保留权限审查，且网关对短窗重复终态事件幂等去重。"""
    import importlib.util

    hook_script = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "ai_connector"
        / "antigravity"
        / "antigravity_hook.py"
    )
    spec = importlib.util.spec_from_file_location("_ag_hook_skip_test", hook_script)
    assert spec is not None and spec.loader is not None
    hook_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_mod)

    # 构造模拟全局目录 ~/.gemini/config 与带本地模板 hooks.json 的工作区
    fake_home = tmp_path / "home"
    global_cfg_dir = fake_home / ".gemini" / "config"
    global_cfg_dir.mkdir(parents=True)
    (global_cfg_dir / "hooks.json").write_text(
        json.dumps(
            {
                "ai-connector": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": "echo global"}],
                        }
                    ],
                    "Stop": [{"type": "command", "command": "echo global"}],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    ws = tmp_path / "ws_with_hook"
    (ws / ".git").mkdir(parents=True)
    (ws / ".agents").mkdir(parents=True)
    ws_hooks_path = ws / ".agents" / "hooks.json"
    ws_hooks_path.write_text(
        json.dumps(
            {
                "ai-connector": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "ask_question",
                            "hooks": [{"type": "command", "command": "echo ws-ask"}],
                        }
                    ],
                    "Stop": [{"type": "command", "command": "echo ws-stop"}],
                }
            }
        ),
        encoding="utf-8",
    )

    # 1. 工作区已覆盖 Stop 与 ask_question -> 全局 Hook 直接避让；未覆盖的 run_command -> 不避让
    assert hook_mod._workspace_hook_covers_event(
        {"workspacePaths": [str(ws)], "cwd": str(ws)},
        event_name="Stop",
    )
    assert hook_mod._workspace_hook_covers_event(
        {"workspacePaths": [str(ws)], "cwd": str(ws)},
        event_name="PreToolUse",
        tool_name="ask_question",
    )
    assert not hook_mod._workspace_hook_covers_event(
        {"workspacePaths": [str(ws)], "cwd": str(ws)},
        event_name="PreToolUse",
        tool_name="run_command",
    )

    # 2. 在 ~/.gemini/config 自身目录下不得误判为工作区 Hook
    assert not hook_mod._workspace_hook_covers_event(
        {"workspacePaths": [str(global_cfg_dir)], "cwd": str(global_cfg_dir)},
        event_name="Stop",
    )

    # 3. 工作区 hooks.json 为 enabled=false 时不得避让
    ws_hooks_path.write_text(
        json.dumps(
            {
                "ai-connector": {
                    "enabled": False,
                    "Stop": [{"type": "command", "command": "echo ws-stop"}],
                }
            }
        ),
        encoding="utf-8",
    )
    assert not hook_mod._workspace_hook_covers_event(
        {"workspacePaths": [str(ws)], "cwd": str(ws)},
        event_name="Stop",
    )

    # 4. 启用工作区 Hook 后，实际走 _handle_stop / _handle_pre_tool_use 验证不请求网关
    ws_hooks_path.write_text(
        json.dumps(
            {
                "ai-connector": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "ask_question",
                            "hooks": [{"type": "command", "command": "echo ws-ask"}],
                        }
                    ],
                    "Stop": [{"type": "command", "command": "echo ws-stop"}],
                }
            }
        ),
        encoding="utf-8",
    )
    assert hook_mod._handle_stop(
        {
            "hookEventName": "Stop",
            "conversationId": "conv-skip-1",
            "workspacePaths": [str(ws)],
            "cwd": str(ws),
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
        },
        config_path=tmp_config_path,
        timeout_override=1,
        skip_if_workspace_hook=True,
    ) == {"decision": "stop"}
    assert hook_mod._handle_pre_tool_use(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "conv-skip-1",
            "workspacePaths": [str(ws)],
            "cwd": str(ws),
            "toolCall": {"id": "c1", "name": "ask_question", "args": {}},
        },
        config_path=tmp_config_path,
        timeout_override=1,
        permission_prompt_mode=True,
        skip_if_workspace_hook=True,
    ) == {"decision": "allow"}

    # 5. 网关短时间窗幂等去重兜底：10s 内同会话同摘要的 2 条不同 event_id 仅落盘并推送 1 次
    from ai_connector.config import load_config

    ensure_config(tmp_config_path)
    cfg = load_config(tmp_config_path)
    channel = MockChannel(initially_connected=True)
    with CoreGatewayDaemon(cfg, channel=channel) as daemon:
        ev1, msg1 = daemon.approval_engine.submit_event_with_receipt(
            {
                "event_id": "ags_dup_1",
                "session_id": "conv-dup",
                "source": "antigravity_hook",
                "event_type": "task_completed",
                "state": "Done",
                "voice_brief": "任务已完成",
                "summary": "同一轮重复上报摘要",
            }
        )
        ev2, msg2 = daemon.approval_engine.submit_event_with_receipt(
            {
                "event_id": "ags_dup_2",
                "session_id": "conv-dup",
                "source": "antigravity_hook",
                "event_type": "task_completed",
                "state": "Done",
                "voice_brief": "任务已完成",
                "summary": "同一轮重复上报摘要",
            }
        )
        assert ev2.event_id == ev1.event_id
        assert msg2 == msg1
        assert len(channel.sent_event_cards) == 1

        # 不同摘要应正常推送第 2 张卡片
        ev3, _ = daemon.approval_engine.submit_event_with_receipt(
            {
                "event_id": "ags_dup_3",
                "session_id": "conv-dup",
                "source": "antigravity_hook",
                "event_type": "task_completed",
                "state": "Done",
                "voice_brief": "新任务已完成",
                "summary": "另一轮不同摘要",
            }
        )
        assert ev3.event_id == "ags_dup_3"
        assert len(channel.sent_event_cards) == 2


def test_permission_prompt_mode_v2_auto_turbo_and_relative_paths(
    tmp_config_path: Path, tmp_path: Path, monkeypatch
) -> None:
    """验证 V2 Auto/Turbo 预设、内置只读目录自动放行、敏感文件仍拦及相对路径按 stdin.cwd 解析。"""
    import importlib.util

    hook_script = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "ai_connector"
        / "antigravity"
        / "antigravity_hook.py"
    )
    spec = importlib.util.spec_from_file_location("_ag_hook_v2_perm", hook_script)
    assert spec is not None and spec.loader is not None
    hook_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_mod)

    fake_home = tmp_path / "home"
    builtin_skill = fake_home / ".gemini" / "antigravity" / "builtin" / "skills" / "demo" / "SKILL.md"
    builtin_skill.parent.mkdir(parents=True)
    builtin_skill.write_text("# skill\n", encoding="utf-8")

    brain_out = fake_home / ".gemini" / "antigravity" / "brain" / "conv-123" / ".system_generated" / "out.txt"
    brain_out.parent.mkdir(parents=True)
    brain_out.write_text("ok\n", encoding="utf-8")

    ws_dir = tmp_path / "ws_other"
    ws_dir.mkdir(parents=True)
    (ws_dir / "notes.md").write_text("hi\n", encoding="utf-8")
    ws_sibling = tmp_path / "ws_sibling"
    ws_sibling.mkdir(parents=True)
    (ws_sibling / "lib.py").write_text("x = 1\n", encoding="utf-8")

    outside_dir = tmp_path / "external_dir"
    outside_dir.mkdir(parents=True)
    outside_doc = outside_dir / "readme.txt"
    outside_doc.write_text("doc\n", encoding="utf-8")
    outside_env = outside_dir / ".env"
    outside_env.write_text("SECRET=1\n", encoding="utf-8")

    # 构造 projects/*.json：同一项目同时绑定 ws_dir 与 ws_sibling
    ag_cfg_dir = fake_home / ".gemini" / "config"
    ag_cfg_dir.mkdir(parents=True, exist_ok=True)
    projects_dir = ag_cfg_dir / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    (projects_dir / "proj-1.json").write_text(
        json.dumps(
            {
                "projectResources": {
                    "resources": [
                        {"folderUri": ws_dir.resolve().as_uri()},
                        {"folderUri": ws_sibling.resolve().as_uri()},
                    ]
                },
                "permissionGrants": {
                    "permissionGrants": [
                        {"grant": "mcp(demo/safe_tool)", "decision": "allow"},
                        {"grant": "mcp(demo/ask_tool)", "decision": "ask"},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    ag_cfg = ag_cfg_dir / "config.json"
    ag_cfg.write_text(
        json.dumps(
            {
                "userSettings": {
                    "permissionPreset": "AGENT_PERMISSION_PRESET_AUTO",
                    "autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_AUTO",
                    "nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_ASK",
                    "enableTerminalSandbox": True,
                    "globalPermissionGrants": {
                        "allow": ["mcp(demo/ask_tool)"],
                        "deny": ["mcp(demo/blocked)"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("AI_CONNECTOR_ANTIGRAVITY_CONFIG", str(ag_cfg))
    # 模拟 Antigravity 运行全局 hooks.json 时将进程 cwd 设为 ~/.gemini/config
    monkeypatch.chdir(ag_cfg_dir)

    forwarded: list[dict] = []

    def _fake_forward(**kwargs):
        forwarded.append(kwargs)
        return {"decision": "allow", "permissionOverrides": [kwargs["permission_grant"]]}

    monkeypatch.setattr(hook_mod, "_forward_permission_prompt_to_gateway", _fake_forward)

    base_stdin = {
        "hookEventName": "PreToolUse",
        "conversationId": "conv-123",
        "workspacePaths": [str(ws_dir)],
        "cwd": str(ws_dir),
    }

    # 1. 工作区内相对路径（即使进程 cwd 为 ~/.gemini/config）应直接放行
    assert hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="edit_file",
        tool_input={"Path": "notes.md"},
        config_path=tmp_config_path,
        timeout_override=5,
    ) == {"decision": "allow"}
    assert len(forwarded) == 0

    # 2. 同项目绑定的另一个目录（ws_sibling）写入也应直接放行
    assert hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="edit_file",
        tool_input={"Path": str(ws_sibling / "lib.py")},
        config_path=tmp_config_path,
        timeout_override=5,
    ) == {"decision": "allow"}
    assert len(forwarded) == 0

    # 3. 内置技能与当前对话产物目录只读直接放行
    for target in (builtin_skill, brain_out):
        assert hook_mod._handle_permission_prompt_pre_tool_use(
            base_stdin,
            tool_name="read_file",
            tool_input={"Path": str(target)},
            config_path=tmp_config_path,
            timeout_override=5,
        ) == {"decision": "allow"}
    assert len(forwarded) == 0

    # 4. V2 AUTO 预设下普通工作区外只读直接放行；但写工作区外或读敏感 .env 必须转发确认
    assert hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="read_file",
        tool_input={"Path": str(outside_doc)},
        config_path=tmp_config_path,
        timeout_override=5,
    ) == {"decision": "allow"}
    assert len(forwarded) == 0

    hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="read_file",
        tool_input={"Path": str(outside_env)},
        config_path=tmp_config_path,
        timeout_override=5,
    )
    assert len(forwarded) == 1

    hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="write_file",
        tool_input={"Path": str(outside_doc)},
        config_path=tmp_config_path,
        timeout_override=5,
    )
    assert len(forwarded) == 2

    # 5. 内置技能目录写操作绝不能因为只读白名单而放行
    hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="write_file",
        tool_input={"Path": str(builtin_skill)},
        config_path=tmp_config_path,
        timeout_override=5,
    )
    assert len(forwarded) == 3

    # 6. 项目 V2 列表格式 grant + Deny > Ask > Allow 优先级
    assert hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="call_mcp_tool",
        tool_input={"ServerName": "demo", "ToolName": "safe_tool"},
        config_path=tmp_config_path,
        timeout_override=5,
    ) == {"decision": "allow"}
    assert len(forwarded) == 3

    # demo/ask_tool 同时在全局 allow 与项目 ask 中 -> Ask 优先于 Allow，必须转发确认
    hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="call_mcp_tool",
        tool_input={"ServerName": "demo", "ToolName": "ask_tool"},
        config_path=tmp_config_path,
        timeout_override=5,
    )
    assert len(forwarded) == 4

    res_deny = hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="call_mcp_tool",
        tool_input={"ServerName": "demo", "ToolName": "blocked"},
        config_path=tmp_config_path,
        timeout_override=5,
    )
    assert res_deny["decision"] == "deny"

    # 7. TURBO 预设下工作区外写入直接自动放行
    ag_cfg.write_text(
        json.dumps(
            {
                "userSettings": {
                    "permissionPreset": "AGENT_PERMISSION_PRESET_TURBO",
                    "nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_ASK",
                }
            }
        ),
        encoding="utf-8",
    )
    assert hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="write_file",
        tool_input={"Path": str(outside_doc)},
        config_path=tmp_config_path,
        timeout_override=5,
    ) == {"decision": "allow"}
    assert len(forwarded) == 4


def test_permission_prompt_mode_run_command_false_positive_guards(
    tmp_config_path: Path, tmp_path: Path, monkeypatch
) -> None:
    """验证引号/here-string 不误报、工作区真子目录安全清理放行、工作区外/变量删除仍拦及电脑端文案。"""
    import importlib.util

    hook_script = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "ai_connector"
        / "antigravity"
        / "antigravity_hook.py"
    )
    spec = importlib.util.spec_from_file_location("_ag_hook_cmd_guard", hook_script)
    assert spec is not None and spec.loader is not None
    hook_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook_mod)

    ws_dir = tmp_path / "ws_game"
    (ws_dir / "tools" / "tmp_repo").mkdir(parents=True)
    outside_dir = tmp_path / "outside_app"
    outside_dir.mkdir(parents=True)

    ag_cfg = tmp_path / "ag_cfg_cmd" / "config.json"
    ag_cfg.parent.mkdir(parents=True)
    ag_cfg.write_text(
        json.dumps(
            {
                "userSettings": {
                    "permissionPreset": "AGENT_PERMISSION_PRESET_AUTO",
                    "autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_AUTO",
                    "enableTerminalSandbox": True,
                    "globalPermissionGrants": {
                        "allow": ["command(regex:^docker\\s+ps\\b)", "command(git status)"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AI_CONNECTOR_ANTIGRAVITY_CONFIG", str(ag_cfg))

    forwarded: list[str] = []

    def _fake_forward(**kwargs):
        forwarded.append(kwargs["permission_grant"])
        return {"decision": "allow", "permissionOverrides": [kwargs["permission_grant"]]}

    monkeypatch.setattr(hook_mod, "_forward_permission_prompt_to_gateway", _fake_forward)

    base_stdin = {
        "hookEventName": "PreToolUse",
        "conversationId": "conv-cmd-guard",
        "workspacePaths": [str(ws_dir)],
        "cwd": str(ws_dir),
    }

    # 1. 引号和 PowerShell here-string 内含 "rm -rf" / "git push" 不应误报
    for safe_cmd in (
        'python -c "assert \'rm -rf /tmp/x\' in data"',
        'git commit -m "fix git push prompt bug"',
        "@'\nassert 'rm -rf /tmp/x'\n'@ | python -",
    ):
        assert hook_mod._handle_permission_prompt_pre_tool_use(
            base_stdin,
            tool_name="run_command",
            tool_input={"CommandLine": safe_cmd},
            config_path=tmp_config_path,
            timeout_override=5,
        ) == {"decision": "allow"}
    assert len(forwarded) == 0

    # 2. 工作区真子目录内的显式静态 Remove-Item -Recurse 自动放行
    in_ws_clean = f'Remove-Item -Recurse -Force "{ws_dir / "tools" / "tmp_repo"}" -ErrorAction SilentlyContinue'
    assert hook_mod._handle_permission_prompt_pre_tool_use(
        base_stdin,
        tool_name="run_command",
        tool_input={"CommandLine": in_ws_clean},
        config_path=tmp_config_path,
        timeout_override=5,
    ) == {"decision": "allow"}
    assert len(forwarded) == 0

    # 3. 工作区外路径、工作区根目录本身、变量路径、真 git push、BypassSandbox 必须拦截转发
    for risky_cmd, extra in (
        (f'Remove-Item -Recurse -Force "{outside_dir}"', {}),
        (f'Remove-Item -Recurse -Force "{ws_dir}"', {}),
        ("Remove-Item -Recurse -Force $repoTmp", {}),
        ("git push origin main", {}),
        ("python -V", {"BypassSandbox": True}),
    ):
        before = len(forwarded)
        hook_mod._handle_permission_prompt_pre_tool_use(
            base_stdin,
            tool_name="run_command",
            tool_input={"CommandLine": risky_cmd, **extra},
            config_path=tmp_config_path,
            timeout_override=5,
        )
        assert len(forwarded) == before + 1, f"应当拦截高危命令: {risky_cmd!r}"

    # 4. 正则与前缀 command(...) 授权规则在非自动模式下也自动放行
    ag_cfg.write_text(
        json.dumps(
            {
                "userSettings": {
                    "autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_OFF",
                    "enableTerminalSandbox": False,
                    "globalPermissionGrants": {
                        "allow": ["command(regex:^docker\\s+ps\\b)", "command(git status)"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    before = len(forwarded)
    for granted_cmd in ("docker ps -a", "git status --short"):
        assert hook_mod._handle_permission_prompt_pre_tool_use(
            base_stdin,
            tool_name="run_command",
            tool_input={"CommandLine": granted_cmd},
            config_path=tmp_config_path,
            timeout_override=5,
        ) == {"decision": "allow"}
    assert len(forwarded) == before

    # 5. 电脑端（human_cli）回答 ask_question 时，回传文案准确标注“电脑端”
    monkeypatch.setattr(
        hook_mod,
        "_post_ipc_json",
        lambda ipc, path, payload, timeout: {
            "behavior": "allow",
            "reason_code": "human_approved",
            "decided_by": "human_cli",
            "selected_option": "方案 A",
            "fail_closed_triggered": False,
        },
    )
    monkeypatch.setattr(hook_mod, "_maybe_sync_desktop_endpoint", lambda ipc: None)
    ans = hook_mod._handle_ask_question_pre_tool_use(
        base_stdin,
        tool_input={"questions": [{"question": "选哪个？", "options": ["方案 A", "方案 B"]}]},
        config_path=tmp_config_path,
        timeout_override=5,
    )
    assert ans["decision"] == "deny"
    assert "用户已在电脑端回答了此问题：方案 A" in ans["reason"]
