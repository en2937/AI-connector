"""本机电脑端轻量原生审批与提问弹窗（与飞书卡片双端竞速 Race Mode）。

设计原则：
1. 100% 仅依赖 Python 标准库（`tkinter` + `subprocess`），零第三方 UI 框架依赖；
2. 采用独立短驻子进程运行 Tkinter 事件循环，彻底规避守护进程多线程 Tcl 崩溃风险；
3. Windows 下优先使用 `pythonw.exe` + `CREATE_NO_WINDOW`，绝不闪烁控制台黑框；
4. 无头服务器、SSH 会话、Windows Session 0 或自动化测试环境下自动静默降级；
5. 双端竞速（Race Mode）：任意一端（电脑弹窗或飞书卡片）操作后，另一端立即同步关闭或刷新。
"""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class DesktopPromptRequest:
    """发送给本机桌面弹窗展示的审批或人工提问请求。"""

    request_id: str
    plan_hash: str
    interaction_kind: str  # "tool_approval" | "ask_question"
    source_label: str
    title: str
    voice_brief: str
    detail_text: str
    cwd: str = ""
    tool_name: str = ""
    options: tuple[str, ...] = ()
    timeout_seconds: int = 300
    risk_reason: str = ""
    feishu_synced: bool = True

    def to_dict(self) -> dict[str, Any]:
        """序列化为可跨 stdin/stdout 传输的纯 JSON 字典。"""
        data = asdict(self)
        data["options"] = list(self.options)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DesktopPromptRequest:
        """从 JSON 字典还原弹窗请求，自动兜底缺失或非法字段。"""
        raw_opts = raw.get("options")
        opts = (
            tuple(str(item) for item in raw_opts if isinstance(item, str) and item.strip())
            if isinstance(raw_opts, list)
            else ()
        )
        raw_timeout = raw.get("timeout_seconds", 300)
        try:
            timeout_sec = max(1, int(raw_timeout))
        except (TypeError, ValueError):
            timeout_sec = 300
        return cls(
            request_id=str(raw.get("request_id") or "").strip(),
            plan_hash=str(raw.get("plan_hash") or "").strip(),
            interaction_kind=str(raw.get("interaction_kind") or "tool_approval").strip(),
            source_label=str(raw.get("source_label") or "Agent").strip(),
            title=str(raw.get("title") or "AI-connector 确认").strip(),
            voice_brief=str(raw.get("voice_brief") or "").strip(),
            detail_text=str(raw.get("detail_text") or "").strip(),
            cwd=str(raw.get("cwd") or "").strip(),
            tool_name=str(raw.get("tool_name") or "").strip(),
            options=opts,
            timeout_seconds=timeout_sec,
            risk_reason=str(raw.get("risk_reason") or "").strip(),
            feishu_synced=bool(raw.get("feishu_synced", True)),
        )


@dataclass(frozen=True)
class DesktopPromptResponse:
    """用户在本机电脑端弹窗操作后回传给 Core Gateway 的结构化决策。"""

    request_id: str
    plan_hash: str
    behavior: str  # "allow" | "deny"
    selected_option: str | None = None
    instruction: str | None = None


class DesktopPromptPresenter(ABC):
    """本机桌面审批弹窗展示器抽象接口（便于单测注入与不同平台扩展）。"""

    @abstractmethod
    def set_decision_handler(
        self, handler: Callable[[DesktopPromptResponse], None] | None
    ) -> None:
        """注册用户在本机弹窗点击决策后的回调函数。"""

    @abstractmethod
    def show(self, prompt: DesktopPromptRequest) -> bool:
        """在电脑端展示一条挂起审批或人工提问，成功受理返回 True。"""

    @abstractmethod
    def close(self, request_id: str) -> None:
        """立即关闭指定审批单对应的电脑端弹窗（飞书已处理或超时后调用）。"""

    @abstractmethod
    def stop(self) -> None:
        """停止弹窗展示器并释放所有窗口与子进程资源。"""


def is_desktop_gui_available() -> bool:
    """检测当前运行环境是否适合弹出本地图形窗口（无头/测试/服务会话自动返回 False）。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    disabled = os.environ.get("AI_CONNECTOR_DISABLE_DESKTOP_PROMPT", "").strip().lower()
    if disabled in {"1", "true", "yes", "on"}:
        return False
    if importlib.util.find_spec("tkinter") is None:
        return False

    if sys.platform == "win32":
        # Windows Session 0 为非交互式系统服务会话，不能安全弹出桌面 GUI
        try:
            import ctypes

            session_id = ctypes.c_uint(0)
            ok = ctypes.windll.kernel32.ProcessIdToSessionId(
                os.getpid(), ctypes.byref(session_id)
            )
            if ok and session_id.value == 0:
                return False
        except Exception:
            pass
        return True

    if sys.platform == "darwin":
        return not bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))

    # Linux / BSD 需存在图形显示环境变量且非纯无图形 SSH
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _resolve_gui_python_executable(explicit_python: str | None = None) -> str:
    """Windows 下优先选用同环境 `pythonw.exe` 避免弹出黑框控制台窗口。"""
    if explicit_python:
        return explicit_python
    exe_path = Path(sys.executable)
    if sys.platform == "win32" and exe_path.name.lower() == "python.exe":
        pythonw = exe_path.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(exe_path)


class SubprocessDesktopPromptPresenter(DesktopPromptPresenter):
    """基于独立轻量 Tkinter 子进程的本机桌面弹窗展示器。"""

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        worker_module: str = "ai_connector.gateway.desktop_prompt",
    ) -> None:
        self._python_exe = _resolve_gui_python_executable(python_executable)
        self._worker_module = worker_module
        self._lock = threading.RLock()
        self._handler: Callable[[DesktopPromptResponse], None] | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stopped = False

    def set_decision_handler(
        self, handler: Callable[[DesktopPromptResponse], None] | None
    ) -> None:
        with self._lock:
            self._handler = handler

    def _spawn_worker_locked(self) -> subprocess.Popen[bytes] | None:
        if self._stopped:
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        cmd = [self._python_exe, "-B", "-m", self._worker_module, "--worker"]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "env": env,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError:
            return None

        self._proc = proc
        self._reader_thread = threading.Thread(
            target=self._read_stdout_loop,
            args=(proc,),
            name="ai-connector-desktop-prompt-reader",
            daemon=True,
        )
        self._reader_thread.start()
        return proc

    def _read_stdout_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            for raw_line in iter(stdout.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict) or msg.get("op") != "decision":
                    continue
                req_id = str(msg.get("request_id") or "").strip()
                plan_hash = str(msg.get("plan_hash") or "").strip()
                behavior = str(msg.get("behavior") or "").strip()
                if not req_id or not plan_hash or behavior not in {"allow", "deny"}:
                    continue
                raw_opt = msg.get("selected_option")
                raw_inst = msg.get("instruction")
                resp = DesktopPromptResponse(
                    request_id=req_id,
                    plan_hash=plan_hash,
                    behavior=behavior,
                    selected_option=str(raw_opt).strip()[:200]
                    if isinstance(raw_opt, str) and raw_opt.strip()
                    else None,
                    instruction=str(raw_inst).strip()[:500]
                    if isinstance(raw_inst, str) and raw_inst.strip()
                    else None,
                )
                with self._lock:
                    handler = self._handler
                if handler is not None:
                    try:
                        handler(resp)
                    except Exception:
                        pass
        except OSError:
            pass
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None

    def _send_command(self, payload: dict[str, Any], *, spawn: bool) -> bool:
        raw_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            if self._stopped:
                return False
            proc = self._proc
            if proc is None or proc.poll() is not None:
                if not spawn:
                    return False
                proc = self._spawn_worker_locked()
            if proc is None or proc.stdin is None:
                return False
            try:
                proc.stdin.write(raw_bytes)
                proc.stdin.flush()
                return True
            except OSError:
                # 管道失效时清理旧进程；若允许拉起则重建一次重试
                self._terminate_proc_locked(proc)
                if not spawn:
                    return False
                proc = self._spawn_worker_locked()
                if proc is None or proc.stdin is None:
                    return False
                try:
                    proc.stdin.write(raw_bytes)
                    proc.stdin.flush()
                    return True
                except OSError:
                    self._terminate_proc_locked(proc)
                    return False

    def _terminate_proc_locked(self, proc: subprocess.Popen[bytes]) -> None:
        if self._proc is proc:
            self._proc = None
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def show(self, prompt: DesktopPromptRequest) -> bool:
        return self._send_command({"op": "show", "prompt": prompt.to_dict()}, spawn=True)

    def close(self, request_id: str) -> None:
        rid = (request_id or "").strip()
        if not rid:
            return
        self._send_command({"op": "close", "request_id": rid}, spawn=False)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None and proc.poll() is None:
                proc.stdin.write(b'{"op":"shutdown"}\n')
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _emit_worker_json(payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def _format_workspace_label(cwd: str) -> str:
    cleaned = cwd.strip()
    if not cleaned:
        return "未指定工作区"
    name = Path(cleaned).name
    if name and name != cleaned:
        return f"{name}  ({cleaned})"
    return cleaned


def run_desktop_prompt_worker() -> int:
    """独立 GUI 子进程入口：监听 stdin 指令并在本机桌面展示/同步关闭原生交互弹窗。"""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    try:
        import tkinter as tk
    except Exception:
        return 1

    try:
        root = tk.Tk()
    except Exception:
        return 1

    root.withdraw()
    cmd_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
    active_windows: dict[str, tk.Toplevel] = {}

    def _stdin_reader() -> None:
        try:
            for raw_line in iter(sys.stdin.buffer.readline, b""):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    cmd_queue.put(msg)
                    if msg.get("op") == "shutdown":
                        return
        except OSError:
            pass
        finally:
            cmd_queue.put(None)

    threading.Thread(
        target=_stdin_reader,
        name="ai-connector-desktop-worker-stdin",
        daemon=True,
    ).start()

    def _close_window(request_id: str) -> None:
        win = active_windows.pop(request_id, None)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _open_window(prompt: DesktopPromptRequest) -> None:
        if not prompt.request_id:
            return
        _close_window(prompt.request_id)

        is_question = prompt.interaction_kind == "ask_question"
        accent = "#2563EB" if is_question else "#D97706"
        header_tag = "人工判断" if is_question else "权限确认"

        win = tk.Toplevel(root)
        win.title(f"AI-connector · {prompt.source_label} {header_tag}")
        win.configure(bg="#F8FAFC")
        win.resizable(True, True)
        win.minsize(500, 360)

        # 置顶提示，确保用户在其他工作区操作时立刻可见
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass

        font_family = "Microsoft YaHei UI" if sys.platform == "win32" else "Sans"
        mono_family = "Consolas" if sys.platform == "win32" else "Monospace"

        # 1. 顶部色带与倒计时
        header = tk.Frame(win, bg=accent, padx=16, pady=10)
        header.pack(fill=tk.X)

        title_lbl = tk.Label(
            header,
            text=f"[{prompt.source_label}] {header_tag}",
            bg=accent,
            fg="#FFFFFF",
            font=(font_family, 11, "bold"),
            anchor="w",
        )
        title_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        deadline_mono = time.monotonic() + max(1, prompt.timeout_seconds)
        countdown_var = tk.StringVar(value=f"剩余 {prompt.timeout_seconds}s")
        countdown_lbl = tk.Label(
            header,
            textvariable=countdown_var,
            bg=accent,
            fg="#FEF3C7" if not is_question else "#DBEAFE",
            font=(font_family, 9, "bold"),
            anchor="e",
        )
        countdown_lbl.pack(side=tk.RIGHT)

        # 2. 摘要与工作区信息卡片
        body = tk.Frame(win, bg="#F8FAFC", padx=16, pady=12)
        body.pack(fill=tk.BOTH, expand=True)

        brief_text = prompt.voice_brief or prompt.title
        tk.Label(
            body,
            text=brief_text,
            bg="#F8FAFC",
            fg="#0F172A",
            font=(font_family, 10, "bold"),
            anchor="w",
            justify=tk.LEFT,
            wraplength=540,
        ).pack(fill=tk.X, pady=(0, 6))

        meta_lines: list[str] = []
        if prompt.cwd:
            meta_lines.append(f"工作区：{_format_workspace_label(prompt.cwd)}")
        if prompt.tool_name:
            meta_lines.append(f"工具：{prompt.tool_name}")
        if prompt.risk_reason and not is_question:
            meta_lines.append(f"说明：{prompt.risk_reason}")
        if meta_lines:
            tk.Label(
                body,
                text="\n".join(meta_lines),
                bg="#F1F5F9",
                fg="#334155",
                font=(font_family, 9),
                anchor="w",
                justify=tk.LEFT,
                padx=10,
                pady=6,
                wraplength=530,
            ).pack(fill=tk.X, pady=(0, 8))

        # 3. 完整详情滚动区
        detail_frame = tk.Frame(body, bg="#CBD5E1", padx=1, pady=1)
        detail_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        detail_inner = tk.Frame(detail_frame, bg="#FFFFFF")
        detail_inner.pack(fill=tk.BOTH, expand=True)

        text_scroll = tk.Scrollbar(detail_inner, orient=tk.VERTICAL)
        text_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        detail_box = tk.Text(
            detail_inner,
            height=8,
            wrap=tk.WORD,
            bg="#FFFFFF",
            fg="#0F172A",
            font=(mono_family, 9),
            relief=tk.FLAT,
            padx=8,
            pady=6,
            yscrollcommand=text_scroll.set,
        )
        detail_box.insert("1.0", prompt.detail_text or brief_text)
        detail_box.configure(state=tk.DISABLED)
        detail_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        text_scroll.configure(command=detail_box.yview)

        submitted = {"done": False}

        def _submit(
            behavior: str,
            *,
            selected_option: str | None = None,
            instruction: str | None = None,
        ) -> None:
            if submitted["done"]:
                return
            submitted["done"] = True
            _close_window(prompt.request_id)
            _emit_worker_json(
                {
                    "op": "decision",
                    "request_id": prompt.request_id,
                    "plan_hash": prompt.plan_hash,
                    "behavior": behavior,
                    "selected_option": selected_option,
                    "instruction": instruction,
                }
            )

        # 4. 输入区（自定义回答 / 拒绝说明）
        input_label = "自定义回答 / 补充说明（回车可直接提交）：" if is_question else "可选补充说明 / 拒绝原因："
        tk.Label(
            body,
            text=input_label,
            bg="#F8FAFC",
            fg="#475569",
            font=(font_family, 9),
            anchor="w",
        ).pack(fill=tk.X, pady=(0, 3))

        entry_var = tk.StringVar()
        entry = tk.Entry(
            body,
            textvariable=entry_var,
            font=(font_family, 9),
            bg="#FFFFFF",
            fg="#0F172A",
            relief=tk.SOLID,
            bd=1,
        )
        entry.pack(fill=tk.X, ipady=4, pady=(0, 10))

        # 5. 选项区（单题快捷选项或合法执行预案）
        if prompt.options:
            opts_frame = tk.Frame(body, bg="#F8FAFC")
            opts_frame.pack(fill=tk.X, pady=(0, 8))
            for idx, opt in enumerate(prompt.options[:6]):
                btn_bg = "#2563EB" if (is_question and idx == 0) else "#E2E8F0"
                btn_fg = "#FFFFFF" if (is_question and idx == 0) else "#0F172A"
                btn_active = "#1D4ED8" if (is_question and idx == 0) else "#CBD5E1"
                tk.Button(
                    opts_frame,
                    text=opt[:64],
                    bg=btn_bg,
                    fg=btn_fg,
                    activebackground=btn_active,
                    activeforeground=btn_fg,
                    relief=tk.FLAT,
                    font=(font_family, 9, "bold" if (is_question and idx == 0) else "normal"),
                    padx=10,
                    pady=5,
                    anchor="w",
                    cursor="hand2",
                    command=lambda o=opt: _submit(
                        "allow",
                        selected_option=o,
                        instruction=entry_var.get().strip() or None,
                    ),
                ).pack(fill=tk.X, pady=2)

        # 6. 主操作按钮区
        actions = tk.Frame(body, bg="#F8FAFC")
        actions.pack(fill=tk.X)

        if is_question:
            def _submit_custom(_event: Any = None) -> None:
                text = entry_var.get().strip()
                if text:
                    _submit("allow", instruction=text)
                elif prompt.options:
                    _submit("allow", selected_option=prompt.options[0])
                else:
                    _submit("allow", instruction="确认继续")

            entry.bind("<Return>", _submit_custom)
            tk.Button(
                actions,
                text="提交回答" if prompt.options else "✅ 确认继续",
                bg="#16A34A",
                fg="#FFFFFF",
                activebackground="#15803D",
                activeforeground="#FFFFFF",
                relief=tk.FLAT,
                font=(font_family, 9, "bold"),
                padx=16,
                pady=6,
                cursor="hand2",
                command=_submit_custom,
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6))

            tk.Button(
                actions,
                text="⛔ 取消",
                bg="#DC2626",
                fg="#FFFFFF",
                activebackground="#B91C1C",
                activeforeground="#FFFFFF",
                relief=tk.FLAT,
                font=(font_family, 9, "bold"),
                padx=16,
                pady=6,
                cursor="hand2",
                command=lambda: _submit(
                    "deny",
                    instruction=entry_var.get().strip() or None,
                ),
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(6, 0))
        else:
            tk.Button(
                actions,
                text="✅ 允许执行",
                bg="#16A34A",
                fg="#FFFFFF",
                activebackground="#15803D",
                activeforeground="#FFFFFF",
                relief=tk.FLAT,
                font=(font_family, 9, "bold"),
                padx=16,
                pady=6,
                cursor="hand2",
                command=lambda: _submit(
                    "allow",
                    instruction=entry_var.get().strip() or None,
                ),
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 6))

            tk.Button(
                actions,
                text="⛔ 拒绝",
                bg="#DC2626",
                fg="#FFFFFF",
                activebackground="#B91C1C",
                activeforeground="#FFFFFF",
                relief=tk.FLAT,
                font=(font_family, 9, "bold"),
                padx=16,
                pady=6,
                cursor="hand2",
                command=lambda: _submit(
                    "deny",
                    instruction=entry_var.get().strip() or None,
                ),
            ).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(6, 0))

        # 7. 底部同步状态提示
        sync_note = (
            "飞书已同步推送 · 任一端操作后另一端自动更新 · 点右上角 × 仅收起本窗口"
            if prompt.feishu_synced
            else "延迟转发窗口内可在电脑直接确认 · 点右上角 × 仅收起本窗口"
        )
        tk.Label(
            body,
            text=sync_note,
            bg="#F8FAFC",
            fg="#64748B",
            font=(font_family, 8),
            anchor="w",
        ).pack(fill=tk.X, pady=(8, 0))

        # 点右上角 × 仅隐藏本机窗口，绝不误判为拒绝，保留飞书端继续审批
        win.protocol("WM_DELETE_WINDOW", lambda rid=prompt.request_id: _close_window(rid))

        # 定位在屏幕右上/偏中区域，多窗口并发时自动错开
        win.update_idletasks()
        width = max(540, min(640, win.winfo_reqwidth()))
        height = max(390, min(640, win.winfo_reqheight()))
        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()
        offset = (len(active_windows) % 6) * 28
        pos_x = max(24, (screen_w - width) // 2 + offset)
        pos_y = max(24, (screen_h - height) // 3 + offset)
        win.geometry(f"{width}x{height}+{pos_x}+{pos_y}")

        active_windows[prompt.request_id] = win
        try:
            win.deiconify()
            win.lift()
            win.bell()
        except Exception:
            pass

        def _tick_countdown() -> None:
            if prompt.request_id not in active_windows:
                return
            remaining = int(max(0.0, deadline_mono - time.monotonic()))
            countdown_var.set(f"剩余 {remaining}s")
            if remaining > 0:
                win.after(1000, _tick_countdown)

        win.after(1000, _tick_countdown)

    def _poll_commands() -> None:
        while True:
            try:
                msg = cmd_queue.get_nowait()
            except queue.Empty:
                break
            if msg is None:
                for rid in list(active_windows):
                    _close_window(rid)
                root.quit()
                return
            op = msg.get("op")
            if op == "shutdown":
                for rid in list(active_windows):
                    _close_window(rid)
                root.quit()
                return
            if op == "close":
                rid = str(msg.get("request_id") or "").strip()
                if rid:
                    _close_window(rid)
            elif op == "show":
                raw_prompt = msg.get("prompt")
                if isinstance(raw_prompt, dict):
                    try:
                        _open_window(DesktopPromptRequest.from_dict(raw_prompt))
                    except Exception:
                        pass
        root.after(60, _poll_commands)

    _emit_worker_json({"op": "ready"})
    root.after(60, _poll_commands)
    try:
        root.mainloop()
    finally:
        for rid in list(active_windows):
            _close_window(rid)
        try:
            root.destroy()
        except Exception:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--worker" in args:
        return run_desktop_prompt_worker()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
