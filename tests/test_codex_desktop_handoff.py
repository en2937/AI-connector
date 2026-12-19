"""验证 Windows 桌面接管及旧版结果卡的写入权边界。"""

import os
import sqlite3
import sys
import threading

import pytest

from ai_connector.channels.mock_channel import MockChannel
from ai_connector.gateway import codex_adapter
from ai_connector.gateway.codex_app_server import CodexAppServer
from ai_connector.gateway.daemon import CoreGatewayDaemon
from test_agent_launch_and_delegation import TOKEN, _codex_reply, _codex_task, _wait_until, codex_config


@pytest.mark.parametrize("prepare", [False, True])
def test_codex_inherited_stdout_does_not_hold_handoff(tmp_path, prepare):
    """模拟写入进程退出但辅助进程仍持有 stdout，接管不能被管道 EOF 拖住。"""
    helper = """
import time
from pathlib import Path
for _ in range(200):
    if Path('release').exists():
        break
    time.sleep(0.05)
"""
    server = """
import json, subprocess, sys
request = json.loads(sys.stdin.buffer.readline())
subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdin=subprocess.DEVNULL,
                 stdout=sys.stdout, stderr=subprocess.DEVNULL)
print(json.dumps({'id': request['id'], 'result': {}}), flush=True)
sys.stdin.buffer.read()
"""
    command = [sys.executable, "-c", server, helper]
    with CodexAppServer(command, tmp_path, threading.Event(), prepare_desktop=prepare) as client:
        closed = threading.Thread(target=client.close, daemon=True)
        closed.start()
        try:
            closed.join(timeout=3)
            assert not closed.is_alive()
            assert client._child.poll() is not None and not client.is_connected
            if prepare and os.name == "nt":
                assert _wait_until(lambda: not client._reader.is_alive())
        finally:
            (tmp_path / "release").touch()
            closed.join(timeout=3)
        assert _wait_until(lambda: client._child.stdout.closed)


@pytest.mark.parametrize("consume_immediately", [False, True])
def test_codex_legacy_card_uses_desktop_even_if_queue_already_drained(
    codex_config, monkeypatch, consume_immediately,
):
    """旧卡首次续聊时直接让桌面消费，队列已经转成轮次时也要打开同一会话。"""
    config, db, _ = codex_config
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        daemon.channel.simulate_incoming_message("/to codex LEGACY", operator_id="ou_owner")
        initial = _codex_task(daemon, "LEGACY", "completed")
        assert not daemon.storage.codex_thread_runs_on_desktop(initial.session_id)

    opened, methods = [], []
    original = CodexAppServer.call

    def consume():
        """把本次测试的唯一一笔投递从队列移动到原会话历史。"""
        with sqlite3.connect(db) as conn:
            assert conn.execute(
                "INSERT INTO turns SELECT id, thread, client, prompt, 'completed' FROM queued WHERE thread = ?",
                (initial.session_id,),
            ).rowcount == 1
            conn.execute("DELETE FROM queued WHERE thread = ?", (initial.session_id,))

    def call(client, method, params):
        methods.append(method)
        result = original(client, method, params)
        if method == "thread/queue/add" and consume_immediately:
            consume()
        return result

    monkeypatch.setattr(CodexAppServer, "call", call)
    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", opened.append)
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        _codex_reply(channel, initial.card_message_id, "CONTINUE", "legacy-reply")
        assert _wait_until(lambda: bool(opened))
        if not consume_immediately:
            consume()
        follow = _codex_task(daemon, "CONTINUE", "completed")
        assert follow.session_id == initial.session_id
        assert daemon.storage.codex_thread_runs_on_desktop(follow.session_id)
    assert opened == [f"codex://threads/{initial.session_id}"]
    assert methods.count("thread/queue/add") == 1
    assert not {"thread/start", "thread/resume", "turn/start", "thread/queue/start"}.intersection(methods)
