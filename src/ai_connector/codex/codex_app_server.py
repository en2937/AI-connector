"""Codex App Server 的 UTF-8 stdio 客户端。"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any



def _registered_windows_codex() -> Path | None:
    # Ask Windows for the current user's registered package rather than
    # scanning for executables or trusting arbitrary versions on PATH.
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "$p=Get-AppxPackage -Name OpenAI.Codex | "
        "Where-Object PackageFamilyName -EQ 'OpenAI.Codex_2p2nqsd0c76g0' | "
        "Sort-Object Version -Descending | Select-Object -First 1;"
        "if($p){$p.InstallLocation}"
    )
    try:
        run = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, text=True, encoding="utf-8",
                             check=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
        root = Path(run.stdout.strip())
        exe = root / "app" / "resources" / "codex.exe"
        if root.is_absolute() and _is_packaged_codex(exe) and exe.is_file():
            return exe
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _is_packaged_codex(path: Path) -> bool:
    parts = [part.lower() for part in path.parts]
    return (path.is_absolute() and len(parts) >= 6 and parts[-5] == "windowsapps"
            and re.fullmatch(r"openai[.]codex_[0-9]+(?:[.][0-9]+){3}_(?:x64|arm64)_+2p2nqsd0c76g0", parts[-4])
            is not None and parts[-3:] == ["app", "resources", "codex.exe"])


def _spawn_codex(command, cwd):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    options = dict(cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL, creationflags=flags)
    try:
        return subprocess.Popen(command, **options)
    except FileNotFoundError:
        if os.name != "nt" or not _is_packaged_codex(Path(command[0])):
            raise
        replacement = _registered_windows_codex()
        if replacement is None:
            raise
        return subprocess.Popen([str(replacement), *command[1:]], **options)

class CodexConnectionLost(RuntimeError):
    """连接已关闭或回执未能在时限内确认。"""


class CodexRPCError(RuntimeError):
    """App Server 返回结构化请求错误。"""

    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(message)
        self.code = code


def _track_preparation_processes(pid: int) -> Callable[[], None] | None:
    """把本次桌面准备进程放入独立的 Windows 作业，仅回收它启动的临时辅助进程。"""
    if os.name != "nt":
        return None

    import ctypes
    from ctypes.wintypes import HANDLE

    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateJobObjectW.restype = HANDLE
    kernel.OpenProcess.restype = HANDLE
    job = HANDLE(kernel.CreateJobObjectW(None, None))
    if not job:
        return None
    # PROCESS_SET_QUOTA | PROCESS_TERMINATE。此时尚未发 initialize，未加载线程及其 MCP。
    process = HANDLE(kernel.OpenProcess(0x0100 | 0x0001, False, pid))
    try:
        if not process or not kernel.AssignProcessToJobObject(job, process):
            kernel.CloseHandle(job)
            return None
    finally:
        if process:
            kernel.CloseHandle(process)

    def release() -> None:
        """主进程退出后清理作业内的残留进程，不遍历或匹配系统进程名。"""
        try:
            kernel.TerminateJobObject(job, 1)
        finally:
            kernel.CloseHandle(job)

    return release


class CodexAppServer:
    """串行发送客户端 RPC，独立跟踪本连接尚待回复的原生请求。"""

    def __init__(self, command: list[str], cwd: Path, stop: threading.Event, *,
                 prepare_desktop: bool = False) -> None:
        self._stop = stop
        self.connection_id = uuid.uuid4().hex
        self._closed = threading.Event()
        self._request_id = 0
        self._messages: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        self._server_requests: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        self._outbound: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._completion_lock = threading.Lock()
        self._pending_requests: dict[str | int, tuple[str, str]] = {}
        self._received_ids: set[str | int] = set()
        self._completed_turns: dict[tuple[str, str], str] = {}
        self._child = _spawn_codex(command, cwd)
        self._release_preparation = _track_preparation_processes(self._child.pid) if prepare_desktop else None
        self._reader = threading.Thread(target=self._read, daemon=True, name="codex-app-server-reader")
        self._writer = threading.Thread(target=self._write, daemon=True, name="codex-app-server-writer")
        self._reader.start()
        self._writer.start()

    def __enter__(self) -> CodexAppServer:
        try:
            self.call("initialize", {
                "clientInfo": {"name": "ai_connector", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._send({"method": "initialized"})
        except Exception:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _read(self) -> None:
        assert self._child.stdout is not None
        try:
            for line in self._child.stdout:
                if self._closed.is_set():
                    break
                try:
                    frame = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(frame, dict):
                    continue
                params = frame.get("params")
                params = params if isinstance(params, dict) else {}
                if "id" in frame:
                    request_id = frame["id"]
                    if type(request_id) not in (str, int):
                        continue
                    if "method" not in frame:
                        self._messages.put(frame)
                        continue
                    with self._completion_lock:
                        if request_id not in self._received_ids:
                            self._received_ids.add(request_id)
                            self._pending_requests[request_id] = (params.get("threadId"), params.get("turnId"))
                            self._server_requests.put(frame)
                elif frame.get("method") == "serverRequest/resolved":
                    request_id = params.get("requestId")
                    if type(request_id) in (str, int):
                        with self._completion_lock:
                            binding = self._pending_requests.get(request_id)
                            if binding is not None and binding[0] == params.get("threadId"):
                                self._pending_requests.pop(request_id)
                elif frame.get("method") == "turn/completed":
                    turn = params.get("turn")
                    if not isinstance(turn, dict):
                        continue
                    turn_id = turn.get("id")
                    thread_id = params.get("threadId")
                    status = turn.get("status")
                    if isinstance(thread_id, str) and isinstance(turn_id, str) and isinstance(status, str):
                        with self._completion_lock:
                            self._completed_turns[thread_id, turn_id] = status
                            for pending_id, binding in tuple(self._pending_requests.items()):
                                if binding == (thread_id, turn_id):
                                    self._pending_requests.pop(pending_id)
        except OSError:
            pass
        finally:
            self._closed.set()
            self._messages.put(None)
            self._child.stdout.close()

    def saw_completion(self, thread_id: str, turn_id: str, status: str) -> bool:
        with self._completion_lock:
            return self._completed_turns.get((thread_id, turn_id)) == status

    def _write(self) -> None:
        assert self._child.stdin is not None
        try:
            with self._child.stdin as stdin:
                while (line := self._outbound.get()) is not None and not self._stop.is_set():
                    stdin.write(line)
                    stdin.flush()
        except OSError:
            self._closed.set()
            self._messages.put(None)

    def _send(self, frame: dict[str, Any]) -> None:
        if not self.is_connected:
            raise CodexConnectionLost("Codex App Server 连接已关闭")
        line = json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._outbound.put(line.encode("utf-8"))

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """等候精确的响应 ID，过期回执不会被下一条 RPC 认领。"""
        self._request_id += 1
        request_id = self._request_id
        self._send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + 5.0
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                frame = self._messages.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if frame is None:
                raise CodexConnectionLost("Codex App Server 已退出")
            if frame["id"] != request_id:
                continue
            if isinstance(frame.get("error"), dict):
                error = frame["error"]
                raise CodexRPCError(error.get("code"), str(error.get("message", "")))
            if isinstance(frame.get("result"), dict):
                return frame["result"]
            break
        raise CodexConnectionLost("未收到 Codex App Server 回执")

    @property
    def is_connected(self) -> bool:
        return not (self._stop.is_set() or self._closed.is_set())

    def take_server_request(self) -> dict[str, Any] | None:
        """取出一条原生请求，已撤回的请求由确认函数过滤。"""
        try:
            return self._server_requests.get_nowait()
        except queue.Empty:
            return None

    def has_server_request(self, request_id: str | int) -> bool:
        with self._completion_lock:
            return self.is_connected and request_id in self._pending_requests

    def reply_server_request(self, request_id: str | int, **reply: Any) -> None:
        """只能消费当前连接里仍有效的一次请求。"""
        with self._completion_lock:
            if request_id in self._pending_requests and self.is_connected:
                self._send({"id": request_id, **reply})
                self._pending_requests.pop(request_id)

    def refuse_server_request(self, frame: dict[str, Any]) -> None:
        if frame["method"] in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            self.reply_server_request(frame["id"], result={"decision": "cancel"})
        elif frame["method"] == "item/permissions/requestApproval":
            self.reply_server_request(frame["id"], result={"permissions": {}, "scope": "turn"})
        else:
            self.reply_server_request(frame["id"], error={"code": -32000, "message": "Request canceled by AI-connector"})

    def close(self) -> None:
        """先确认写入进程退出，读取线程自行关闭管道，避免等待继承句柄的辅助进程。"""
        self._closed.set()
        self._outbound.put(None)
        try:
            self._child.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self._child.kill()
            self._child.wait()
        if self._release_preparation is not None:
            self._release_preparation()
            self._release_preparation = None
        # 不能跨线程 close 正在阻塞读取的 BufferedReader，否则 join 超时后仍会死等。
        self._reader.join(timeout=0.2)
        self._writer.join(timeout=1)
