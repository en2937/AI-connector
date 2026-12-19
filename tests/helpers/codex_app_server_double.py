"""跨进程保存线程和轮次的可控 Codex stdio 测试替身。"""

import json
import os
import sqlite3
import sys
import threading
import uuid
from pathlib import Path


def new_id():
    return str(uuid.uuid4())


def send(frame):
    sys.stdout.buffer.write((json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
    sys.stdout.buffer.flush()


with sqlite3.connect(sys.argv[1], isolation_level=None, timeout=10) as connection:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, cwd TEXT, desktop INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, thread TEXT, client TEXT, prompt TEXT, status TEXT);
        CREATE TABLE IF NOT EXISTS queued (id TEXT PRIMARY KEY, thread TEXT, client TEXT, prompt TEXT);
        CREATE TABLE IF NOT EXISTS attempts (prompt TEXT);
        CREATE TABLE IF NOT EXISTS decisions (turn TEXT, response TEXT);
        CREATE TABLE IF NOT EXISTS desktop_prepared (thread TEXT PRIMARY KEY);
    """)
    pending = None
    for line in sys.stdin.buffer:
        frame = json.loads(line)
        if "id" not in frame:
            continue
        if "method" not in frame:
            assert pending is not None and frame["id"] == "native-request"
            pending_thread, pending_turn, workspace = pending
            pending = None
            decision = frame.get("result", {})
            connection.execute("INSERT INTO decisions VALUES (?, ?)", (pending_turn, json.dumps(frame)))
            if decision.get("decision") == "accept":
                (Path(workspace) / "marker.txt").write_text("approved", encoding="utf-8")
            status = "interrupted" if "error" in frame or decision.get("decision") == "cancel" else "completed"
            connection.execute("UPDATE turns SET status = ? WHERE id = ?", (status, pending_turn))
            send({"method": "serverRequest/resolved", "params": {"threadId": pending_thread, "requestId": frame["id"]}})
            continue
        method = frame["method"]
        params = frame["params"]
        thread_id = params.get("threadId")
        error = None
        result = {}
        if method == "thread/start":
            thread_id = new_id()
            connection.execute("INSERT INTO threads (id, cwd) VALUES (?, ?)", (thread_id, params["cwd"]))
        if method == "thread/inject_items":
            assert params["items"][0]["role"] == "developer"
            connection.execute("INSERT INTO desktop_prepared VALUES (?)", (thread_id,))
        if method == "thread/list":
            requested, = params["includedThreadIds"]
            indexed = connection.execute("SELECT 1 FROM turns WHERE thread = ? LIMIT 1", (requested,)).fetchone()
            result = {"data": [{"id": requested}] if indexed else []}
        if method in {"thread/start", "thread/read", "thread/resume"}:
            row = connection.execute("SELECT cwd, desktop FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if not row:
                error = "thread not found"
            elif method == "thread/resume" and row[1]:
                error = "already has an active writer"
            else:
                result = {"thread": {"id": thread_id, "cwd": row[0], "status": {"type": "idle"},
                                     "source": {"subAgent": "review"} if row[1] == 2 else "appServer"}}
                if method == "thread/resume" and "sandbox" not in params:
                    assert connection.execute("SELECT 1 FROM desktop_prepared WHERE thread = ?", (thread_id,)).fetchone()
                    result.update(sandbox={"type": "readOnly", "networkAccess": False}, approvalPolicy="never")
        if method == "thread/queue/add":
            queued = (new_id(), thread_id, params["clientUserMessageId"], params["input"][0]["text"])
            connection.execute("INSERT INTO queued VALUES (?, ?, ?, ?)", queued)
            result = {"queuedSubmission": {"id": queued[0], "clientUserMessageId": queued[2]}}
        if method == "thread/queue/list":
            result = {"data": [
                {"id": item_id, "clientUserMessageId": client_id}
                for item_id, client_id in connection.execute("SELECT id, client FROM queued WHERE thread = ?", (thread_id,))
            ]}
        if method == "thread/queue/delete":
            deleted = connection.execute("DELETE FROM queued WHERE id = ? AND thread = ?",
                                         (params["queuedSubmissionId"], thread_id)).rowcount
            result = {"deleted": bool(deleted)}
        if method == "turn/start":
            assert params["sandboxPolicy"]["type"] == "readOnly"
            prompt = params["input"][0]["text"]
            connection.execute("INSERT INTO attempts VALUES (?)", (prompt,))
            if prompt == "NO_RECEIPT":
                break
            status = {"HOLD": "inProgress", "FAIL": "failed", "RESTART": "inProgress"}.get(prompt, "completed")
            turn_id = new_id()
            if prompt in {"NATIVE_COMMAND", "NATIVE_DROP", "NATIVE_QUESTION"}:
                status = "inProgress"
                cwd, = connection.execute("SELECT cwd FROM threads WHERE id = ?", (thread_id,)).fetchone()
                binding = {"threadId": thread_id, "turnId": turn_id, "itemId": "native-item"}
                if prompt != "NATIVE_QUESTION":
                    assert params["approvalPolicy"] == "on-request" and params["approvalsReviewer"] == "user"
                    native_method = "item/commandExecution/requestApproval"
                    binding.update(command="Set-Content -LiteralPath 'marker.txt' -Value probe", cwd=cwd,
                                   availableDecisions=["accept", "decline", "cancel"])
                else:
                    assert params["collaborationMode"]["mode"] == "plan"
                    native_method = "item/tool/requestUserInput"
                    binding["questions"] = [{"id": "color", "question": "Choose a color", "isOther": True,
                                              "options": [{"label": "Blue"}, {"label": "Green"}]}]
                pending = thread_id, turn_id, cwd
                request = {"id": "native-request", "method": native_method, "params": binding}
                send(request)
                send(request)
                if prompt == "NATIVE_DROP":
                    threading.Timer(1.5, os._exit, args=(3,)).start()
            connection.execute("INSERT INTO turns VALUES (?, ?, ?, ?, ?)",
                               (turn_id, thread_id, params["clientUserMessageId"], prompt, status))
            if prompt == "EXIT_AFTER_ACCEPT":
                break
            result = {"turn": {"id": turn_id, "status": status}}
        if method == "thread/turns/list":
            result = {"data": [
                {"id": turn_id, "status": "interrupted" if status == "inProgress" else status,
                 "completedAt": None if status == "inProgress" else 1234, "items": [
                    {"type": "userMessage", "clientId": client_id},
                    {"type": "agentMessage", "phase": "final_answer", "text": f"完成 {prompt}"},
                ]}
                for turn_id, client_id, prompt, status in connection.execute(
                    "SELECT id, client, prompt, status FROM turns WHERE thread = ? ORDER BY rowid DESC", (thread_id,)
                )
            ]}
        if method == "turn/interrupt":
            assert connection.execute("UPDATE turns SET status = 'interrupted' WHERE id = ? AND thread = ?",
                                      (params["turnId"], thread_id)).rowcount == 1
        if method == "collaborationMode/list":
            result = {"data": [{"mode": "plan", "model": "test-model"}]}
        response = {"id": frame["id"]}
        if error:
            response["error"] = {"code": -32600, "message": error}
        else:
            response["result"] = result
        send(response)
