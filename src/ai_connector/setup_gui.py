"""Graphical, opt-in local setup for AI-connector. No external posts."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from io import StringIO
import json
import os
from pathlib import Path
from queue import Queue, Empty
import re
import sys
import tempfile
import threading
import tomllib

from ai_connector.config import resolve_config_path
from ai_connector.deepseek_harness.dsh_plugin import resolve_dsh_assets_dir, resolve_dsh_home
from ai_connector.install_utils import create_timestamped_backup
from ai_connector.scanner import scan_environment
from ai_connector.setup_doctor import run_setup, safe_merge_json_file

AGENTS = {"codex": "Codex", "antigravity": "Antigravity", "deepseek-harness": "DeepSeek Harness"}
TITLES = ("检测并选择", "通道和工作区", "检查并写入", "手动步骤与验收")


@dataclass(frozen=True)
class Plan:
    agents: tuple[str, ...]
    workspace: Path
    config: Path
    codex_home: Path
    dsh_home: Path
    dsh_assets: Path
    channel: str
    receive: str = ""
    antigravity_user_mcp: Path | None = None
    remote_root: Path | None = None
    codex_user_notifications: bool = False
    antigravity_user_hooks: Path | None = None

    def validate(self):
        if not self.agents or not set(self.agents) <= AGENTS.keys():
            raise ValueError("请至少选择一个受支持的 Agent。")
        if self.remote_root is not None:
            explicit_project_root(self.remote_root)
        if not self.workspace.is_dir():
            raise ValueError("所选工作区不存在。")
        if self.channel not in ("mock", "feishu"):
            raise ValueError("通道只支持 mock 或 feishu。")
        if self.receive and (self.channel != "feishu" or not re.fullmatch(r"(?:oc|ou)_[A-Za-z0-9_-]{1,120}", self.receive)):
            raise ValueError("飞书接收目标应为 oc_ 群聊 ID 或 ou_ 用户 Open ID；也可留空稍后设置。")

    def preview(self):
        self.validate()
        paths = [self.config, "网关配置所指向的 SQLite 状态库"]
        if self.remote_root is not None:
            paths.append(f"飞书远程项目根（不启用远程执行）：{explicit_project_root(self.remote_root)}")
        if "antigravity" in self.agents:
            if self.antigravity_user_hooks is not None:
                paths.append(self.antigravity_user_hooks)
                paths.append(self.antigravity_user_hooks.parent / "rules/agent-delegation.md")
                paths.append(self.antigravity_user_hooks.parent / "rules/feishu-summary.md")
            else:
                paths += [self.workspace/".agents"/name for name in
                          ("hooks.json", "mcp_config.json", "rules/agent-delegation.md")]
        if "antigravity" in self.agents and self.antigravity_user_mcp:
            paths.append(self.antigravity_user_mcp)
        if "deepseek-harness" in self.agents:
            paths += [self.dsh_home/"profiles"/"desktop"/"cordis.patch.yml", self.dsh_assets]
        if "codex" in self.agents:
            paths.append(self.codex_home/"config.toml")
            if self.codex_user_notifications:
                paths.append(self.codex_home/"hooks.json")
        return f"Agent：{', '.join(AGENTS[a] for a in self.agents)}；通道：{self.channel}\n" + "\n".join(map(str, paths))

    def manual(self):
        text = ["安装只写本地配置；不会启动网关、发送消息、安装 Agent 或修改启动计划。"]
        if self.channel == "feishu":
            text.append(
                "飞书：打开飞书开放平台 open.feishu.cn/app → 创建企业自建应用 → 启用机器人。"
                "开通 im:message、im:message:send_as_bot；私聊接收用 im:message.p2p_msg:readonly，群聊接收用 im:message.group_at_msg:readonly；附件还需 im:resource。"
                "在事件与回调中选长连接，分别添加 im.message.receive_v1 与 card.action.trigger，随后发布应用。"
                "群聊将机器人拉入群，记录 oc_ 群 ID；私聊使用自己的 ou_ 用户 Open ID。"
                "若本页之前未填接收目标，返回 Step 2 填写后再应用。\n"
                "从应用凭证页取 App ID / App Secret，在要启动网关的 PowerShell 私下设置 "
                "环境变量（把引号中的占位符换成应用凭据）：\n"
                "$env:AI_CONNECTOR_FEISHU_APP_ID = '你的 App ID'\n"
                "$env:AI_CONNECTOR_FEISHU_APP_SECRET = '你的 App Secret'\n"
                "不要贴到聊天或写入仓库。\n"
                "有现成网关就不要另外启动；没有时才运行 uv run ai-conn gateway --channel feishu。"
                "运行 uv run ai-conn status 看网关状态；状态不是飞书收发验收，请亲自在飞书发 /task 并确认收到卡片。")
        else:
            text.append("模拟验收：在没有现成网关的情况下，运行 uv run ai-conn gateway --channel mock，另开 PowerShell 运行 uv run ai-conn status。不要复用已在运行的生产端口。")
        if "codex" in self.agents:
            text.append("Codex：重新加载 MCP 配置。桌面结束通知要按 docs/codex-agent-adapter.md 配置并在 Settings → Hooks 审核信任 Stop / Interrupt；"
                        "飞书远程启动还需显式配置 Codex App Server、工作区白名单和操作者白名单。MCP 注册不等于远程启动。")
        if "antigravity" in self.agents:
            if self.antigravity_user_hooks is not None:
                text.append("Antigravity：重启桌面端以加载全局 Hooks/MCP（覆盖所有会话，含权限审查，并自动避让已有项目 Hook）。避免与已有网关争抢，本向导不写全局 Sidecar；"
                            "若需要桌面桥或独立自动启动，按 docs/agent-setup-guide.md 的 Antigravity 部分单独配置。")
            else:
                text.append("Antigravity：以所选项目目录打开，审核项目 Hooks/MCP。避免与已有网关争抢，本向导不写全局 Sidecar；"
                            "若需要桌面桥或独立自动启动，按 docs/agent-setup-guide.md 的 Antigravity 部分单独配置。")
        if "deepseek-harness" in self.agents:
            text.append("DeepSeek Harness：等在途任务结束后，由你重开桌面客户端加载 Cordis 插件。"
                        "若需飞书派发，按 docs/dsh-agent-adapter.md 声明 dsh、授权工作区、显式启用委派；"
                        "已有独立网关监管器时，请先确认网关归属，勿并行启动两份。")
        return "\n\n".join(text)


def codex_mcp(path: Path, config: Path, interpreter: str = sys.executable) -> str:
    original = path.read_bytes() if path.exists() else b""
    settings = tomllib.loads(original.decode("utf-8"))
    servers = settings.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Codex 的 mcp_servers 不是表，请先手动核对。")
    if "ai-connector" in servers:
        return "已存在 Codex ai-connector MCP；原样保留。"
    # Inline TOML tables cannot be extended by appending a nested table.
    line = "[mcp_servers.ai-connector]\n"
    block = (line + f"command = {json.dumps(interpreter, ensure_ascii=False)}\n"
             + "args = " + json.dumps(["-m", "ai_connector.mcp.server", "--config", str(config)], ensure_ascii=False) + "\n")
    merged = original.rstrip(b"\r\n") + (b"\n\n" if original else b"") + block.encode("utf-8")
    tomllib.loads(merged.decode("utf-8"))
    path.parent.mkdir(parents=True, exist_ok=True)
    if (path.read_bytes() if path.exists() else b"") != original:
        raise ValueError("Codex 配置在安装期间已变化；请重新预览后再试。")
    backup = create_timestamped_backup(path) if path.exists() else None
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(merged)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return "Codex MCP 已写入。" + (f" 备份：{backup}" if backup else "")


def antigravity_user_mcp(path: Path, config: Path) -> None:
    """保留已有用户 MCP 条目，仅注册缺失的 AI-connector。"""
    entry = {
        "command": sys.executable,
        "args": ["-m", "ai_connector.mcp.server", "--config", str(config.resolve())],
        "env": {"AI_CONNECTOR_AGENT_ID": "antigravity", "PYTHONUTF8": "1"},
    }
    def merge(existing, snippet):
        servers = existing.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError("Antigravity mcpServers 必须为 JSON 对象")
        return {**existing, "mcpServers": {"ai-connector": entry, **servers}}

    if path.exists():
        current = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(current, dict) or not isinstance(current.get("mcpServers", {}), dict):
            raise ValueError("Antigravity MCP 配置必须为 JSON 对象")
        if "ai-connector" in current.get("mcpServers", {}):
            return
    safe_merge_json_file(path, snippet={}, merge_fn=merge)


def explicit_project_root(path: Path) -> Path:
    """只接受安装者明确指定的、存在的非磁盘根目录。"""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("远程项目根必须为绝对路径，不得含 ..")
    resolved = path.resolve(strict=True)
    if resolved.parent == resolved or resolved == Path.home().resolve() or not resolved.is_dir() or resolved != path:
        raise ValueError("请选择明确的项目目录，不得使用磁盘根、用户目录或链接")
    return resolved


def write_remote_root(config: Path, selected: Path) -> None:
    """仅更新已有 remote_launch 的根路径，不改变启用状态或操作者。"""
    root = explicit_project_root(selected)
    original = config.read_bytes()
    raw = original.decode("utf-8")
    old = tomllib.loads(raw)
    pattern = r"(?ms)^(\[remote_launch\][ \t]*(?:#[^\r\n]*)?\r?\n)(.*?)(?=^\s*\[|\Z)"
    value = json.dumps(str(root), ensure_ascii=False)
    def update(match):
        body = match[2]
        body, count = re.subn(r"(?m)^workspace_base_dir[ \t]*=[^\r\n]*", lambda _: "workspace_base_dir = "+value, body)
        return match[1] + (body if count else "workspace_base_dir = "+value+"\n"+body)
    updated, count = re.subn(pattern, update, raw, count=1)
    if not count:
        if "remote_launch" in old:
            raise ValueError("请手动更新非标准 remote_launch TOML 表")
        updated = raw.rstrip()+"\n\n[remote_launch]\nworkspace_base_dir = "+value+"\n"
    expected = dict(old)
    expected["remote_launch"] = {**old.get("remote_launch", {}), "workspace_base_dir": str(root)}
    if tomllib.loads(updated) != expected:
        raise ValueError("不能只修改工作区根目录，请手动编辑配置")
    if updated == raw:
        return
    create_timestamped_backup(config)
    with tempfile.NamedTemporaryFile(dir=config.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(updated.encode("utf-8"))
    try:
        if config.read_bytes() != original:
            raise ValueError("配置已变化，请重试")
        os.replace(tmp, config)
    finally:
        tmp.unlink(missing_ok=True)


def codex_user_hooks(path: Path, config: Path) -> None:
    """安装用户级完成事件，不修改信任状态或覆盖其他 Hook。"""
    argv = [sys.executable, "-m", "ai_connector.hooks.codex_hook", "--config", str(config.resolve())]
    import shlex
    command = ("& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
               if os.name == "nt" else shlex.join(argv))
    def merge(existing, snippet):
        hooks = existing.get("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("Codex hooks 必须为 JSON 对象")
        hooks = dict(hooks)
        for event in ("Stop", "Interrupt"):
            items = hooks.get(event, [])
            if not isinstance(items, list):
                raise ValueError(f"Codex {event} Hook 必须为数组")
            if "ai_connector.hooks.codex_hook" not in json.dumps(items):
                items = [*items, {"hooks": [{"type": "command", "command": command, "timeout": 3}]}]
            hooks[event] = items
        return {**existing, "hooks": hooks}

    if path.is_file():
        current = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            raise ValueError("Codex Hook 配置必须为 JSON 对象")
        if merge(current, {}) == current:
            return
    safe_merge_json_file(path, snippet={}, merge_fn=merge)


def apply_plan(plan: Plan):
    plan.validate()
    out = StringIO()
    native = tuple(a for a in plan.agents if a != "codex")
    try:
        ag_hooks_target = plan.antigravity_user_hooks or (plan.workspace/".agents"/"hooks.json")
        rc = run_setup(
            config_path=plan.config, targets=native, config_only=not native,
            channel=plan.channel, feishu_receive_id=plan.receive or None,
            feishu_receive_id_type="open_id" if plan.receive.startswith("ou_") else "chat_id",
            write_hooks=True, non_interactive=True, install_antigravity_sidecars=False,
            install_antigravity_mcp=(plan.antigravity_user_mcp is not None or plan.antigravity_user_hooks is None),
            antigravity_hooks_path=ag_hooks_target,
            dsh_home=plan.dsh_home, dsh_assets_dir=plan.dsh_assets, stdout=out,
        )
        if rc:
            raise ValueError(f"初始化退出码 {rc}")
        if plan.remote_root is not None:
            write_remote_root(plan.config, plan.remote_root)
        if "antigravity" in plan.agents and plan.antigravity_user_mcp:
            antigravity_user_mcp(plan.antigravity_user_mcp, plan.config)
        if "codex" in plan.agents:
            out.write(codex_mcp(plan.codex_home/"config.toml", plan.config) + "\n")
            if plan.codex_user_notifications:
                codex_user_hooks(plan.codex_home/"hooks.json", plan.config)
    except (OSError, ValueError, RuntimeError) as exc:
        return False, out.getvalue() + f"\n已停止：{exc}\n日志中已完成的改动和备份保留。修复原因后可以重试；不自动覆盖现有 MCP 配置。"
    return True, out.getvalue()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path)
    p.add_argument("--workspace", type=Path, default=Path.cwd())
    p.add_argument("--codex-home", type=Path, default=Path(os.getenv("CODEX_HOME", str(Path.home()/".codex"))))
    p.add_argument("--antigravity-user-mcp", type=Path, default=Path.home()/".gemini"/"config"/"mcp_config.json")
    p.add_argument("--antigravity-user-hooks", type=Path, default=Path.home()/".gemini"/"config"/"hooks.json")
    p.add_argument("--dsh-home", type=Path)
    p.add_argument("--dsh-assets", type=Path)
    p.add_argument("--check", action="store_true", help="仅检查 GUI 依赖，不配置。")
    p.add_argument("--check-ui", action="store_true", help="构建再关闭测试窗口，不扫描或写入。")
    o = p.parse_args(argv)
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    if o.check:
        print(f"Tk {tk.TkVersion}; GUI dependencies available. No writes.")
        return 0

    root = tk.Tk()
    if o.check_ui:
        root.withdraw()
    root.title("AI-connector setup")
    root.geometry("790x585")
    root.minsize(635, 470)
    body = ttk.Frame(root, padding=20)
    body.pack(fill="both", expand=True)
    queue = Queue()
    picks = {name: tk.BooleanVar() for name in AGENTS}
    try:
        existing = tomllib.loads(resolve_config_path(o.config).read_text(encoding="utf-8"))
        initial_channel = existing.get("mobile", {}).get("provider")
    except (OSError, ValueError, AttributeError):
        initial_channel = None
    if initial_channel not in ("mock", "feishu"):
        initial_channel = "mock"
    channel, workspace, receive = tk.StringVar(value=initial_channel), tk.StringVar(value=str(o.workspace)), tk.StringVar()
    labels = {}
    step = 0
    busy = False
    applied = False
    log = ""
    global_mcp = tk.BooleanVar(value=True)
    global_ag_hooks = tk.BooleanVar(value=True)
    remote_root = tk.StringVar()
    codex_notifications = tk.BooleanVar(value=False)
    planned = None

    def plan():
        return Plan(tuple(k for k, v in picks.items() if v.get()),
                    Path(workspace.get()), resolve_config_path(o.config), o.codex_home,
                    resolve_dsh_home(o.dsh_home), resolve_dsh_assets_dir(o.dsh_assets),
                    channel.get(), receive.get().strip(),
                    o.antigravity_user_mcp if global_mcp.get() else None,
                    Path(remote_root.get().strip()) if remote_root.get().strip() else None,
                    codex_notifications.get(),
                    o.antigravity_user_hooks if global_ag_hooks.get() else None)

    def worker(fn, callback):
        nonlocal busy
        busy = True
        render()
        def work():
            try:
                queue.put((callback, fn(), None))
            except Exception as exc:
                queue.put((callback, None, str(exc)))
        threading.Thread(target=work, daemon=False).start()

    def scan():
        def finish(report, err):
            nonlocal labels
            labels = {} if err else {a["id"]: a for a in report.get("harnesses", [])}
            if err:
                messagebox.showwarning("检测未完成", "可手动选择已安装的 Agent。\n" + err)
            for k,v in picks.items():
                v.set(bool(labels.get(k, {}).get("detected")))
        scan_workspace = Path(workspace.get())
        worker(lambda: scan_environment(workspace_dir=scan_workspace, config_path=o.config,
                                        skip_runtime_probes=True), finish)

    def install():
        nonlocal applied, log
        def finish(result, err):
            nonlocal applied, log
            applied, log = result if result is not None else (False, err or "未知错误")
        worker(lambda: apply_plan(planned), finish)

    def next_page():
        nonlocal step, planned, applied, log
        try:
            if step == 0 and not any(v.get() for v in picks.values()):
                raise ValueError("至少勾选一个 Agent。")
            if step == 1:
                planned = plan()
                planned.validate()
                applied, log = False, ""
            if step == 2 and not applied:
                raise ValueError("请先点击应用配置并确认成功。")
        except ValueError as exc:
            messagebox.showwarning("还不能继续", str(exc))
            return
        if step == 3:
            root.destroy()
            return
        step += 1
        render()

    def back():
        nonlocal step
        step -= 1
        render()

    def text(value, row):
        box = tk.Text(body, height=16, wrap="word", padx=8, pady=7)
        scroll = ttk.Scrollbar(body, command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        box.grid(row=row, column=0, sticky="nsew")
        scroll.grid(row=row, column=1, sticky="ns")
        box.insert("1.0", value)
        box.configure(state="disabled")
        body.rowconfigure(row, weight=1)

    def render():
        for child in body.winfo_children():
            child.destroy()
        for row in range(10):
            body.rowconfigure(row, weight=0)
        body.columnconfigure(0, weight=1)
        ttk.Label(body, text=f"Step {step+1} / 4  ·  {TITLES[step]}", font=("Segoe UI", 17, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 14))
        if step == 0:
            for row, (key, name) in enumerate(AGENTS.items(), 1):
                found = "（已检测）" if labels.get(key, {}).get("detected") else "（未检测到；可手动勾选）"
                ttk.Checkbutton(body, text=name + found, variable=picks[key]).grid(row=row, column=0, sticky="w", pady=5)
            ttk.Button(body, text="重新只读扫描", command=scan, state="disabled" if busy else "normal").grid(row=4,column=0,sticky="w")
        elif step == 1:
            ttk.Label(body,text="项目目录（取消下方全局 Hook 时写入这里）").grid(row=1,column=0,sticky="w")
            ttk.Entry(body,textvariable=workspace).grid(row=2,column=0,sticky="ew")
            def browse():
                result = filedialog.askdirectory(initialdir=workspace.get())
                if result:
                    workspace.set(result)
            ttk.Button(body,text="浏览…",command=browse).grid(row=2,column=1)
            ttk.Radiobutton(body,text="模拟通道（不连接飞书）", variable=channel, value="mock").grid(row=3,column=0,sticky="w")
            ttk.Radiobutton(body,text="飞书通道（需要随后手动配置）", variable=channel, value="feishu").grid(row=4,column=0,sticky="w")
            ttk.Label(body,text="飞书接收 ID（可留空稍后填；此处不收集 App Secret）").grid(row=5,column=0,sticky="w")
            ttk.Entry(body,textvariable=receive).grid(row=6,column=0,sticky="ew")
            ttk.Checkbutton(body, text="Antigravity 全局通知与权限审查（覆盖所有会话，自动避让项目 Hook）", variable=global_ag_hooks).grid(row=7,column=0,sticky="w")
            ttk.Checkbutton(body, text="Antigravity 用户级 MCP（新工作区可用）", variable=global_mcp).grid(row=8,column=0,sticky="w")
            ttk.Label(body,text="飞书远程项目根（可留空，不会自动启用远程执行）").grid(row=9,column=0,sticky="w")
            ttk.Entry(body,textvariable=remote_root).grid(row=10,column=0,sticky="ew")
            ttk.Checkbutton(body, text="Codex 用户级完成通知（覆盖所有项目，仍须审查 Hook）", variable=codex_notifications).grid(row=11,column=0,sticky="w")
        elif step == 2:
            text("将处理以下路径，已有文件由安装逻辑备份、保留无关配置。\n\n" + planned.preview()
                 + ("\n\n" + log if log else ""), 2)
            ttk.Button(body,text="应用配置" if not log else "重新应用",command=install,
                       state="disabled" if busy else "normal").grid(row=3,column=0,sticky="w",pady=8)
        else:
            text(planned.manual(), 2)
        bar = ttk.Frame(body)
        bar.grid(row=12,column=0,sticky="ew",pady=(18,0))
        ttk.Label(bar,text="正在处理，请稍候…" if busy else ("本地配置已完成" if applied else "")).pack(side="left")
        ttk.Button(bar,text="完成" if step==3 else "下一步", command=next_page,
                   state="disabled" if busy or (step==2 and not applied) else "normal").pack(side="right")
        ttk.Button(bar,text="上一步",command=back,state="disabled" if busy or step==0 else "normal").pack(side="right")

    def poll():
        nonlocal busy
        try:
            cb, result, err = queue.get_nowait()
        except Empty:
            pass
        else:
            busy = False
            cb(result, err)
            render()
        root.after(100, poll)

    def close():
        if not busy:
            root.destroy()
        else:
            messagebox.showinfo("正在处理", "请等正在进行的操作结束，以免留下部分写入。")
    root.protocol("WM_DELETE_WINDOW", close)
    render()
    if o.check_ui:
        root.update_idletasks()
        for page in (1, 2, 3):
            step = page
            if page == 2:
                picks["codex"].set(True)
                planned = plan()
            render()
            root.update_idletasks()
        root.destroy()
        print("Rendered Step 1–4; no configuration written.")
        return 0
    root.after(100, poll)
    root.after(0, scan)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
