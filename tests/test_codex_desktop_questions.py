"""桌面异步提问的完整卡片、竞态、归属与同线程回填测试。"""

import json
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from ai_connector.channels.feishu import build_feishu_card_json
from ai_connector.channels.mock_channel import MockChannel
from ai_connector.cli import main
from ai_connector.gateway import codex_adapter, codex_desktop_questions
from ai_connector.gateway.codex_app_server import CodexAppServer, CodexConnectionLost, CodexRPCError
from ai_connector.gateway.codex_desktop_questions import latest_questions
from ai_connector.gateway.daemon import CoreGatewayDaemon
from ai_connector.ipc_client import IPCAuthError, IPCClientError, LocalIPCClient
from ai_connector.mcp.server import MCPStdioServer
from test_agent_launch_and_delegation import TOKEN, _codex_task, _wait_until, codex_config

OWNER = "ou_owner"


def _item():
    return {"type": "agentMessage", "phase": "final_answer", "delivery": "async", "id": "call_123",
            "completedAtMs": int(time.time() * 1000), "text": "带选项的问题",
            "questions": [{"title": "选哪个颜色？", "options": ["蓝色", "绿色"]}]}


@pytest.mark.parametrize("change", [
    {"delivery": None}, {"type": "userMessage"}, {"questions": []}, {"id": ""},
    {"questions": [{"title": "请输入验证码"}]}, {"questions": [{"title": "秘密", "isSecret": True}]},
    {"questions": [{"title": "看这里", "options": ["a", "a"]}]},
    {"questions": [{"title": "选一下", "options": ["sk-1234567890abcdef"]}]},
    {"questions": [{"title": "选项", "options": [123]}]}, {"completedAtMs": None},
])
def test_ignore_untrusted_or_sensitive_items(change):
    turn = {"id": "turn", "status": "completed", "items": [{**_item(), **change}]}
    assert latest_questions("thread", turn) is None


def test_only_latest_unanswered_question_is_live():
    item = _item()
    turn = {"id": "turn", "status": "interrupted", "completedAt": None,
            "items": [{"type": "userMessage"}, item, {"type": "agentMessage", "text": "仍在工作"}]}
    assert latest_questions("thread", turn).item == item["id"]
    assert latest_questions("thread", {**turn, "completedAt": 100}) is None
    assert latest_questions("thread", {**turn, "status": "failed"}) is None
    assert latest_questions("thread", {**turn, "items": [item, {"type": "userMessage"}]}) is None
    assert codex_adapter._answer({**turn, "items": [item]}) != item["text"]


@pytest.fixture
def desktop(codex_config, monkeypatch):
    """先跑完一笔远程任务，再从桌面单独发起新轮次，复现没有活动网关任务的情形。"""
    config, db, _ = codex_config
    agent, = config.agents
    config = replace(config, agents=(replace(agent, capabilities=("chat", "codex_desktop_questions")),))
    data = {"active": False, "items": [], "steers": [], "queued": [], "turn": str(uuid.uuid4())}
    original = CodexAppServer.call

    def call(client, method, params):
        if method == "turn/steer":
            data["steers"].append(params)
            if data.get("lost"):
                raise CodexConnectionLost()
            if data.get("not_loaded"):
                raise CodexRPCError(-32600, "thread not found")
            return {"turnId": params["expectedTurnId"]}
        result = original(client, method, params)
        if method == "thread/queue/add":
            data["queued"].append(params)
        if method == "thread/read" and data["active"]:
            result["thread"]["status"] = {"type": "active"}
        if method == "thread/turns/list" and data["items"] and params.get("limit") == 1:
            assert params["itemsView"] == "full"
            live = data["active"] or data.get("desktop_busy")
            result["data"] = [{"id": data["turn"], "items": list(data["items"]),
                               "status": "interrupted" if live else "completed",
                               "completedAt": None if live else int(time.time())}]
        return result

    def consume(url):
        with sqlite3.connect(db) as conn:
            sid = url.removeprefix("codex://threads/")
            conn.execute("INSERT INTO turns SELECT id, thread, client, prompt, 'completed' FROM queued WHERE thread=?",
                         (sid,))
            conn.execute("DELETE FROM queued WHERE thread=?", (sid,))

    monkeypatch.setattr(codex_desktop_questions, "_POLL_SECONDS", 0.04)
    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", consume)
    monkeypatch.setattr(CodexAppServer, "call", call)
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        channel.simulate_incoming_message("/to codex FIRST", operator_id=OWNER)
        first = _codex_task(daemon, "FIRST", "completed")
        assert first.session_id in daemon.storage.codex_question_owners()
        assert len(data["queued"]) == 1
        data["queued"].clear()
        data["thread"] = first.session_id
        yield daemon, data


def _show(daemon, data, item=None):
    data["items"] = [item or _item()]
    assert _wait_until(lambda: len(daemon.channel.sent_approval_cards) == 1)
    return daemon.channel.sent_approval_cards[0]


def _client(daemon):
    """走真实回环 IPC，避免测试进程直接从数据库取答。"""
    return LocalIPCClient(port=daemon.ipc_port, auth_token=TOKEN, timeout=5)


def test_busy_desktop_wait_before_click(desktop, codex_config, monkeypatch, capsys):
    """模拟桌面独占且连接看不到活动轮次。CLI 收齐两题后结束，任务总线不产生续聊。"""
    daemon, data = desktop
    _, _, work = codex_config
    data["desktop_busy"] = True
    item = _item()
    title = item["questions"][0]["title"]
    item["questions"].append({"title": "说明"})
    card = _show(daemon, data, item)
    thread = data["thread"]
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.chdir(work)
    monkeypatch.setattr(LocalIPCClient, "from_config", lambda cfg: _client(daemon))
    monkeypatch.setattr("ai_connector.cli.load_config", lambda path: None)
    capsys.readouterr()
    with ThreadPoolExecutor() as pool:
        waiting = pool.submit(main, ["codex-wait", "--question", title])
        assert _wait_until(lambda: daemon._codex_adapter._questions._pending[thread].waiting)
        with pytest.raises(IPCClientError, match="codex_question_busy"):
            _client(daemon).wait_codex_answer(thread, str(work), title)
        daemon.channel.simulate_button_click(card.payload.card_payload.approval_id, action="allow",
                                             operator_id=OWNER, selected_option="绿色")
        assert _wait_until(lambda: len(daemon.channel.sent_approval_cards) == 2)
        assert not waiting.done()
        second = daemon.channel.sent_approval_cards[-1]
        daemon.channel.simulate_reply_text(second.message_id, "深绿色", operator_id=OWNER)
        assert waiting.result(timeout=3) == 0
    assert json.loads(capsys.readouterr().out) == {
        "thread_id": thread, "turn_id": data["turn"], "answers": ["绿色", "深绿色"],
    }
    time.sleep(0.15)
    assert not data["queued"] and not data["steers"] and len(daemon.storage.list_agent_tasks()) == 1
    assert len(daemon.channel.sent_approval_cards) == 2


def test_mcp_wait_only_uses_host_thread(desktop, codex_config, monkeypatch):
    """专用进程仅开放同轮等待，模型不能指定线程、工作区或发起新任务。"""
    daemon, data = desktop
    _, _, work = codex_config
    monkeypatch.chdir(work)
    server = MCPStdioServer(_client(daemon), codex_wait_only=True)
    tools = server.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]
    assert [item["name"] for item in tools] == ["wait_for_feishu_answer"]
    args = {"question": "选哪个颜色？"}
    params = {"name": "wait_for_feishu_answer", "arguments": args, "_meta": {"threadId": data["thread"]}}
    request = {"method": "tools/call", "id": 2, "params": params}
    for invalid in ({"name": "delegate_task"}, {"name": "request_remote_decision"}, {"_meta": {}},
                    {"arguments": {**args, "thread_id": data["thread"]}}):
        assert server.handle_message({**request, "params": {**params, **invalid}})["error"]["code"] == -32602
    data["desktop_busy"] = True
    with ThreadPoolExecutor() as pool:
        wait = pool.submit(server.handle_message, request)
        card = _show(daemon, data)
        assert _wait_until(lambda: daemon._codex_adapter._questions._pending[data["thread"]].waiting)
        daemon.channel.simulate_reply_text(card.message_id, "蓝色", operator_id=OWNER)
        result = wait.result(timeout=3)["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {
        "thread_id": data["thread"], "turn_id": data["turn"], "answers": ["蓝色"],
    }
    assert not data["queued"] and not data["steers"]


def test_cli_failed_wait_utf8(monkeypatch, capsysbinary):
    """Windows 默认代码页下，失败原因也按 UTF-8 输出，不能在标准输出伪造回答。"""
    monkeypatch.setenv("CODEX_THREAD_ID", str(uuid.uuid4()))
    monkeypatch.setattr("ai_connector.cli.load_config", lambda path: None)
    monkeypatch.setattr(LocalIPCClient, "from_config", lambda cfg: LocalIPCClient())

    def closed(*args, **kwargs):
        raise IPCClientError("问题已经失效")

    monkeypatch.setattr(LocalIPCClient, "wait_codex_answer", closed)
    assert main(["codex-wait", "--question", "选哪个颜色？"]) == 1
    output = capsysbinary.readouterr()
    assert output.out == b"" and output.err.decode("utf-8").strip() == "问题已经失效"


def test_fast_click_before_wait_and_wrong_receiver(desktop, codex_config):
    """飞书先点击，错误的工作区、题目、凭据均不能领取答案。"""
    daemon, data = desktop
    _, _, work = codex_config
    data["desktop_busy"] = True
    card = _show(daemon, data)
    thread = data["thread"]
    title = _item()["questions"][0]["title"]
    daemon.channel.simulate_reply_text(card.message_id, "蓝色", operator_id=OWNER)
    assert _wait_until(lambda: daemon._codex_adapter._questions._pending[thread].ready_at is not None)
    with pytest.raises(IPCAuthError):
        LocalIPCClient(port=daemon.ipc_port, auth_token="wrong").wait_codex_answer(thread, str(work), title)
    for path, question in ((work / "other", title), (work, "其他问题")):
        with pytest.raises(IPCClientError):
            _client(daemon).wait_codex_answer(thread, str(path), question)
    assert _client(daemon).wait_codex_answer(thread, str(work), title)["answers"] == ["蓝色"]
    assert not data["queued"] and not data["steers"]


@pytest.mark.parametrize("event", ["local", "disconnect", "replaced", "expired", "wrong_hash"])
def test_wait_invalidated(desktop, codex_config, event):
    """等待时发生竞态或鉴权错误，应及时解除等待且不交付任何答案。"""
    daemon, data = desktop
    _, _, work = codex_config
    data["desktop_busy"] = True
    observer = daemon._codex_adapter._questions
    if event == "expired":
        observer._timeout = 1
    card = _show(daemon, data)
    with ThreadPoolExecutor() as pool:
        wait = pool.submit(_client(daemon).wait_codex_answer, data["thread"], str(work), "选哪个颜色？")
        assert _wait_until(lambda: observer._pending[data["thread"]].waiting)
        if event == "local":
            data["items"].append({"type": "userMessage"})
        elif event == "disconnect":
            daemon.channel.simulate_disconnect()
        elif event == "replaced":
            data["items"] = [{**_item(), "id": "other"}]
        elif event == "wrong_hash":
            daemon.channel.simulate_button_click(card.payload.card_payload.approval_id, action="allow",
                                                 operator_id=OWNER, selected_option="蓝色",
                                                 plan_hash="sha256:" + "0" * 64)
        with pytest.raises(IPCClientError, match="codex_question_closed"):
            wait.result(timeout=3)
    assert not data["queued"] and not data["steers"]


def test_completed_while_waiting_for_receiver_queues_once(desktop):
    """无人等待且原轮已结束，立即走普通续聊，无需等完缓冲时间。"""
    daemon, data = desktop
    data["desktop_busy"] = True
    card = _show(daemon, data)
    daemon.channel.simulate_reply_text(card.message_id, "绿色", operator_id=OWNER)
    assert _wait_until(lambda: daemon._codex_adapter._questions._pending[data["thread"]].ready_at is not None)
    data["desktop_busy"] = False
    _codex_task(daemon, "飞书对上一组问题的回答：\n1. 绿色", "completed")
    assert len(data["queued"]) == 1


def test_desktop_question_owner_option_and_no_duplicate(desktop):
    daemon, data = desktop
    channel = daemon.channel
    card = _show(daemon, data)
    shown = card.payload.card_payload
    assert shown.interaction_kind == "ask_question" and "选哪个颜色" in shown.command_or_summary
    buttons = [el for el in build_feishu_card_json(card.payload)["body"]["elements"] if el["tag"] == "button"]
    assert [b["behaviors"][0]["value"]["selected_option"] for b in buttons] == ["蓝色", "绿色"]
    assert daemon.storage.get_approval(shown.approval_id).request.tool_input["turnId"] == data["turn"]

    def click(who, option):
        return channel.simulate_button_click(shown.approval_id, action="allow", operator_id=who,
                                             selected_option=option)

    assert click("stranger", "绿色").toast_type == "error"
    assert click(OWNER, "伪造选项").toast_type == "error"
    assert click(OWNER, "绿色").toast_type == "success"
    assert click(OWNER, "绿色").toast_type == "warning"
    follow = _codex_task(daemon, "飞书对上一组问题的回答：\n1. 绿色", "completed")
    assert follow.session_id == data["thread"]
    assert len(data["queued"]) == 1 and data["queued"][0]["threadId"] == data["thread"]
    assert len(channel.sent_approval_cards) == 1 and not data["steers"]


@pytest.mark.parametrize("lost", [False, True])
def test_live_desktop_multi_question_text_and_uncertain_ack(desktop, lost):
    daemon, data = desktop
    data.update(active=True, lost=lost)
    item = _item()
    item["questions"].append({"title": "备注？"})
    first = _show(daemon, data, item)
    channel = daemon.channel
    channel.simulate_button_click(first.payload.card_payload.approval_id, action="allow", operator_id=OWNER,
                                  selected_option="蓝色")
    assert _wait_until(lambda: len(channel.sent_approval_cards) == 2)
    assert not data["steers"] and not data["queued"]
    second = channel.sent_approval_cards[1]
    assert not any(el["tag"] == "button" for el in build_feishu_card_json(second.payload)["body"]["elements"])
    channel.simulate_reply_text(second.message_id, "自定义文字", operator_id=OWNER)
    assert _wait_until(lambda: len(data["steers"]) == 1)
    request, = data["steers"]
    assert request["threadId"] == data["thread"] and request["expectedTurnId"] == data["turn"]
    assert request["input"][0]["text"].endswith("1. 蓝色\n2. 自定义文字")
    time.sleep(0.2)
    assert len(data["steers"]) == 1 and not data["queued"]
    assert len(daemon.storage.list_agent_tasks()) == 1


@pytest.mark.parametrize("event", ["answered", "disconnect", "wrong_hash", "old_turn", "timeout"])
def test_desktop_question_invalidated_without_delivery(desktop, event):
    daemon, data = desktop
    item = _item()
    if event == "timeout":
        daemon._codex_adapter._questions._timeout = 1
    card = _show(daemon, data, item)
    request_id = card.payload.card_payload.approval_id
    if event == "answered":
        data["items"].append({"type": "userMessage"})
    elif event == "disconnect":
        daemon.channel.simulate_disconnect()
    elif event == "wrong_hash":
        daemon.channel.simulate_button_click(request_id, action="allow", operator_id=OWNER,
                                             selected_option="绿色", plan_hash="sha256:" + "0" * 64)
    elif event == "old_turn":
        data["items"] = [{"type": "agentMessage", "phase": "final_answer"}]
    assert _wait_until(lambda: daemon.storage.get_approval(request_id).decision)
    assert daemon.storage.get_approval(request_id).decision.fail_closed_triggered
    assert not data["steers"] and not data["queued"] and len(daemon.storage.list_agent_tasks()) == 1


def test_no_history_replay_after_gateway_start(desktop):
    daemon, data = desktop
    data["items"] = [{**_item(), "completedAtMs": 10}]
    time.sleep(0.2)
    assert not daemon.channel.sent_approval_cards
    _show(daemon, data)


def test_definite_not_loaded_reply_falls_back_to_same_thread(desktop):
    daemon, data = desktop
    data.update(active=True, not_loaded=True)
    card = _show(daemon, data)
    daemon.channel.simulate_reply_text(card.message_id, "橙色", operator_id=OWNER)
    task = _codex_task(daemon, "飞书对上一组问题的回答：\n1. 橙色", "completed")
    assert task.session_id == data["thread"]
    assert len(data["steers"]) == len(data["queued"]) == 1


def test_desktop_answer_wins_before_queue_write(desktop, monkeypatch):
    """提交到任务总线后，若人已回复，则不再写入旧答案。"""
    daemon, data = desktop
    card = _show(daemon, data)
    manager = daemon.agent_task_manager
    original = manager.delegate_task

    def race(*args, **kwargs):
        data["items"].append({"type": "userMessage"})
        return original(*args, **kwargs)

    monkeypatch.setattr(manager, "delegate_task", race)
    daemon.channel.simulate_reply_text(card.message_id, "蓝色", operator_id=OWNER)
    task = _codex_task(daemon, "飞书对上一组问题的回答：\n1. 蓝色", "failed")
    assert task.error["code"] == "codex_question_stale"
    assert not data["steers"] and not data["queued"]


def test_blind_mode_suppresses_questions(desktop, monkeypatch):
    daemon, data = desktop
    monkeypatch.setattr(daemon.approval_engine._info_generator, "_privacy_mode", "blind")
    assert not daemon.approval_engine.can_display_questions()
    data["items"] = [_item()]
    time.sleep(0.2)
    assert not daemon.channel.sent_approval_cards


def test_plan_keeps_native_question_path(codex_config):
    config, _, _ = codex_config
    agent, = config.agents
    agent = replace(agent, capabilities=("chat", "codex_plan", "codex_desktop_questions"))
    with CoreGatewayDaemon(replace(config, agents=(agent,)), channel=MockChannel(), auth_token=TOKEN) as daemon:
        assert daemon._codex_adapter.describe()["desktop_questions"] is False


@pytest.fixture
def projects(codex_config, monkeypatch):
    """两页桌面索引，两个独立项目，启动时网关没有任何已登记会话。"""
    config, db, work = codex_config
    agent, = config.agents
    agent = replace(agent, capabilities=("chat", "codex_desktop_questions", "codex_workspace_questions"))
    config = replace(config, agents=(agent,))
    rows, details, questions, reads, sent = {}, {}, {}, [], []
    for name in ("甲项目", "乙项目"):
        project = work / name
        project.mkdir()
        sid = str(uuid.uuid4())
        rows[sid] = {"id": sid, "source": "vscode", "originator": "Codex Desktop",
                     "cwd": str(project), "ephemeral": False}
        details[sid] = {**rows[sid], "threadSource": "user", "status": {"type": "notLoaded"}}
    original = CodexAppServer.call

    def call(client, method, params):
        sid = params.get("threadId")
        if method == "thread/list":
            assert params["useStateDbOnly"] and params["sortKey"] == "updated_at"
            assert params["sourceKinds"] == ["vscode"] and params["archived"] is False
            page = int(params.get("cursor", 0))
            row = list(rows.values())[page]
            return {"data": [{**row, "updatedAt": int(time.time())}], "nextCursor": "1" if not page else None}
        if method == "thread/read":
            reads.append(("meta", sid))
            return {"thread": details[sid]}
        if method == "thread/turns/list" and params["limit"] == 1:
            reads.append(("turn", sid))
            return {"data": [{"id": sid, "items": list(questions.get(sid, [])),
                              "status": "interrupted", "completedAt": None}]}
        if method == "thread/queue/add":
            sent.append(params)
        return original(client, method, params)

    def consume(url):
        with sqlite3.connect(db) as conn:
            sid = url.removeprefix("codex://threads/")
            conn.execute("INSERT INTO turns SELECT id, thread, client, prompt, 'completed' FROM queued WHERE thread=?",
                         (sid,))
            conn.execute("DELETE FROM queued WHERE thread=?", (sid,))

    monkeypatch.setattr(codex_desktop_questions, "_POLL_SECONDS", 0.04)
    monkeypatch.setattr(codex_adapter, "_DESKTOP_OPEN", consume)
    monkeypatch.setattr(CodexAppServer, "call", call)
    # 这里验证无人等待时的旧版队列路径，缩短等待窗口。
    monkeypatch.setattr(codex_desktop_questions, "_WAIT_GRACE_SECONDS", 0.1)
    return config, rows, details, questions, reads, sent


def test_workspace_questions_two_local_projects_no_registration(projects):
    config, rows, _, questions, _, sent = projects
    first, second = rows
    channel = MockChannel()
    with CoreGatewayDaemon(config, channel=channel, auth_token=TOKEN) as daemon:
        assert not daemon.storage.codex_question_owners()
        questions.update({first: [_item()], second: [_item()]})
        assert _wait_until(lambda: len(channel.sent_approval_cards) == 2)
        assert not daemon.storage.list_agent_tasks()
        cards = {card.payload.card_payload.session_id: card.payload.card_payload
                 for card in channel.sent_approval_cards}
        assert "甲项目" in cards[first].voice_brief and "乙项目" in cards[second].voice_brief
        for sid, option in ((second, "绿色"), (first, "蓝色")):
            card = cards[sid]
            ack = channel.simulate_button_click(card.approval_id, action="allow", operator_id=OWNER,
                                                selected_option=option)
            assert ack.toast_type == "success"
            task = _codex_task(daemon, f"飞书对上一组问题的回答：\n1. {option}", "completed")
            assert task.session_id == sid and task.workspace_path == rows[sid]["cwd"]
            assert daemon.storage.codex_workspace_question_allowed(sid, OWNER)
            assert not daemon.storage.codex_workspace_question_allowed(sid, "other")
        assert [s["threadId"] for s in sent] == [second, first]
        assert not daemon.storage.codex_question_owners()
        assert len(channel.sent_approval_cards) == 2
        questions[first] = [{**_item(), "id": "next"}]
        assert _wait_until(lambda: len(channel.sent_approval_cards) == 3)
        assert channel.sent_approval_cards[-1].payload.card_payload.session_id == first


@pytest.mark.parametrize("block", ["disabled", "ambiguous", "no_owner", "blind"])
def test_workspace_questions_require_opt_in_and_unique_operator(projects, block):
    config, rows, _, questions, reads, _ = projects
    if block == "disabled":
        agent, = config.agents
        config = replace(config, agents=(replace(agent, capabilities=("chat", "codex_desktop_questions")),))
    elif block == "blind":
        config = replace(config, mobile=replace(config.mobile, privacy_mode="blind"))
    else:
        operators = (OWNER, "ou_other") if block == "ambiguous" else ()
        config = replace(config, remote_launch=replace(config.remote_launch, allowed_operator_ids=operators))
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        questions.update({sid: [_item()] for sid in rows})
        time.sleep(0.25)
        assert not reads and not daemon.channel.sent_approval_cards


def test_workspace_questions_filter_before_read_and_invalidate_on_change(projects):
    config, rows, details, questions, reads, sent = projects
    first, second = rows
    rows[first]["cwd"] = str(config.remote_launch.workspace_base_dir.parent)
    details[second]["threadSource"] = "automation"
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        questions.update({sid: [_item()] for sid in rows})
        assert _wait_until(lambda: len(reads) >= 2)
        assert set(reads) == {("meta", second)} and not daemon.channel.sent_approval_cards
        details[second]["threadSource"] = "user"
        assert _wait_until(lambda: len(daemon.channel.sent_approval_cards) == 1)
        card = daemon.channel.sent_approval_cards[0].payload.card_payload
        assert card.session_id == second
        details[second]["cwd"] = details[first]["cwd"]
        assert _wait_until(lambda: daemon.storage.get_approval(card.approval_id).decision)
        assert daemon.storage.get_approval(card.approval_id).decision.fail_closed_triggered
        assert not sent


def test_workspace_question_rechecks_origin_when_answer_queued(projects, monkeypatch):
    config, rows, details, questions, _, sent = projects
    first, _ = rows
    with CoreGatewayDaemon(config, channel=MockChannel(), auth_token=TOKEN) as daemon:
        questions[first] = [_item()]
        assert _wait_until(lambda: len(daemon.channel.sent_approval_cards) == 1)
        manager = daemon.agent_task_manager
        original = manager.delegate_task

        def race(*args, **kwargs):
            details[first]["source"] = {"subAgent": "review"}
            return original(*args, **kwargs)

        monkeypatch.setattr(manager, "delegate_task", race)
        daemon.channel.simulate_reply_text(daemon.channel.sent_approval_cards[0].message_id, "绿色", operator_id=OWNER)
        task = _codex_task(daemon, "飞书对上一组问题的回答：\n1. 绿色", "failed")
        assert task.error["code"] == "codex_question_stale" and not sent
