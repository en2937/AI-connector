"""DeepSeek Harness 原生适配插件、Hook 转发与 Cordis 安全配置单元测试。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from ai_connector.dsh_plugin import (
    DSH_MANAGED_END,
    DSH_MANAGED_START,
    DSH_PLUGIN_IDS,
    build_cordis_managed_block,
    build_gateway_autostart_mjs,
    inspect_dsh_integration,
    install_dsh_plugin,
    merge_cordis_patch_text,
    remove_cordis_managed_block_text,
    uninstall_dsh_plugin,
)


def _find_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_install_dsh_plugin_generates_zero_secret_assets_and_valid_mjs(
    tmp_path: Path, monkeypatch
) -> None:
    """生成自启插件与专用 hooks.json 必须零密钥泄露、不触碰 ~/.claude 且通过 node --check。"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    secret_feishu = "feishu-secret-never-write-999"
    secret_ipc = "ipc-token-never-write-888"
    secret_llm = "sk-llm-never-write-777"
    monkeypatch.setenv("AI_CONNECTOR_FEISHU_APP_SECRET", secret_feishu)
    monkeypatch.setenv("AI_CONNECTOR_IPC_TOKEN", secret_ipc)
    monkeypatch.setenv("AI_CONNECTOR_LLM_API_KEY", secret_llm)

    dsh_home = tmp_path / "dsh_home"
    assets_dir = tmp_path / "assets"
    cfg_path = tmp_path / "cfg" / "config.toml"

    res = install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        config_path=cfg_path,
        channel="feishu",
        keep_alive_on_exit=False,
    )

    pkg_path = Path(res["package_json_path"])
    mjs_path = Path(res["autostart_mjs_path"])
    hooks_path = Path(res["hooks_json_path"])
    patch_path = Path(res["cordis_patch_path"])

    assert pkg_path.is_file()
    assert mjs_path.is_file()
    assert hooks_path.is_file()
    assert patch_path.is_file()

    # 绝不修改 ~/.claude/settings.json
    assert not (fake_home / ".claude" / "settings.json").exists()

    pkg_doc = json.loads(pkg_path.read_text(encoding="utf-8"))
    assert pkg_doc["type"] == "module"
    assert pkg_doc["main"] == "./gateway-autostart.mjs"

    mjs_text = mjs_path.read_text(encoding="utf-8")
    hooks_text = hooks_path.read_text(encoding="utf-8")
    patch_text = patch_path.read_text(encoding="utf-8")
    for content in (mjs_text, hooks_text, patch_text):
        assert secret_feishu not in content
        assert secret_ipc not in content
        assert secret_llm not in content

    hooks_doc = json.loads(hooks_text)
    assert set(hooks_doc["hooks"].keys()) == {"PermissionRequest", "Notification", "Stop"}
    perm_entry = hooks_doc["hooks"]["PermissionRequest"][0]["hooks"][0]
    assert "--source deepseek_harness_hook" in perm_entry["command"]
    assert perm_entry["timeout"] == 315

    assert DSH_MANAGED_START in patch_text
    assert DSH_MANAGED_END in patch_text
    for pid in DSH_PLUGIN_IDS:
        assert f"id: {pid}" in patch_text
    # Cordis 插件必须写纯绝对 POSIX 路径，严禁 file:/// 协议前缀
    assert mjs_path.resolve().as_posix() in patch_text
    assert "file://" not in patch_text
    # 默认挂载网关、原生 adapter 与 Stdio MCP，不写入未预装的 Hooks 桥接包
    assert "@deepseek-ai/dsh-hooks-claude-code" not in patch_text
    assert "ai-connector-hooks" not in patch_text
    assert "@deepseek-ai/dsh-mcp-client" in patch_text
    assert 'PYTHONUTF8: "1"' in patch_text
    # 安装阶段只生成资产，运行态探针只能由插件真正加载后写入
    assert not (assets_dir / "runtime-status.json").exists()

    inspection = inspect_dsh_integration(dsh_home, profile="desktop", assets_dir=assets_dir)
    assert inspection["status"] == "ok"
    assert inspection["mounted_plugins"] == list(DSH_PLUGIN_IDS)
    assert inspection["runtime_status"] is None

    node_bin = shutil.which("node")
    assert node_bin is not None, "测试环境必须可用 node 以验证 ESM 插件语法与生命周期"
    check_proc = subprocess.run(
        [node_bin, "--check", str(mjs_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert check_proc.returncode == 0, check_proc.stderr


def test_cordis_managed_block_defaults_and_optional_hooks_bridge(tmp_path: Path) -> None:
    """默认托管区块只含内置自启网关与 Stdio MCP，hooks 桥接项仅在显式请求时写入。"""
    autostart_path = tmp_path / "gateway-autostart.mjs"
    hooks_path = tmp_path / "hooks.json"

    default_block = build_cordis_managed_block(
        autostart_mjs_path=autostart_path,
        hooks_json_path=hooks_path,
        channel="mock",
    )
    assert "id: ai-connector-gateway" in default_block
    assert "id: ai-connector-mcp" in default_block
    assert "ai-connector-hooks" not in default_block
    assert "@deepseek-ai/dsh-hooks-claude-code" not in default_block
    assert "@deepseek-ai/dsh-mcp-client" in default_block
    assert autostart_path.resolve().as_posix() in default_block
    assert "file://" not in default_block

    optional_block = build_cordis_managed_block(
        autostart_mjs_path=autostart_path,
        hooks_json_path=hooks_path,
        channel="mock",
        include_hooks_bridge=True,
    )
    assert "id: ai-connector-hooks" in optional_block
    assert "@deepseek-ai/dsh-hooks-claude-code" in optional_block
    assert "@deepseek-ai/dsh-mcp-client" in optional_block

    dsh_home = tmp_path / "dsh_home"
    assets_dir = tmp_path / "assets#with-fragment"
    res = install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        channel="mock",
        include_hooks_bridge=True,
    )
    assert set(res["plugin_ids"]) == {
        "ai-connector-gateway",
        "ai-connector-agent-adapter",
        "ai-connector-hooks",
        "ai-connector-mcp",
    }
    inspection = inspect_dsh_integration(dsh_home, profile="desktop", assets_dir=assets_dir)
    assert inspection["status"] == "ok"
    assert set(inspection["mounted_plugins"]) == set(res["plugin_ids"])


def test_runtime_status_probe_records_load_mode_prompt_and_event_without_privacy(
    tmp_path: Path,
) -> None:
    """插件真正加载后写入零隐私 runtime-status.json，并随模式/提示词/事件上报更新。"""
    node_bin = shutil.which("node")
    assert node_bin is not None

    mjs_path = tmp_path / "gateway-autostart.mjs"
    mjs_path.write_text(build_gateway_autostart_mjs(channel="mock"), encoding="utf-8")
    cfg_path = tmp_path / "config.toml"
    token_path = tmp_path / "gateway.token"
    token_path.write_text("runtime-status-test-token", encoding="utf-8")

    driver_js = tmp_path / "runtime-status-driver.mjs"
    driver_js.write_text(
        r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [mjsFile, cfgFile, tokenFile] = process.argv.slice(2);
const statusFile = path.join(path.dirname(mjsFile), "runtime-status.json");

let eventPosts = 0;
const server = http.createServer((req, res) => {
  if (req.method === "GET" && req.url === "/healthz") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ status: "ok" }));
    return;
  }
  if (req.method === "POST" && req.url === "/v1/events") {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      eventPosts += 1;
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ event_id: "test-event" }));
    });
    return;
  }
  res.writeHead(404);
  res.end("{}");
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const port = server.address().port;
fs.writeFileSync(
  cfgFile,
  [
    "[gateway]",
    'ipc_mode = "tcp_loopback"',
    'tcp_host = "127.0.0.1"',
    `tcp_port = ${port}`,
    `auth_token_path = "${tokenFile.replace(/\\/g, "/")}"`,
  ].join("\n") + "\n",
  "utf8"
);

const plugin = await import(pathToFileURL(mjsFile).href);
const listeners = new Map();
const cleanups = [];
let promptRegistered = false;
let delegationPromptRegistered = false;
const registeredNames = [];
const ctx = {
  logger: () => ({ info: () => {}, warn: () => {} }),
  inject(deps, cb) {
    assert.deepEqual(deps, ["systemPrompt"]);
    cb({
      systemPrompt: {
        section(sec) {
          registeredNames.push(sec.name);
          if (sec.name === "ai-connector:feishu-summary") promptRegistered = true;
          if (sec.name === "ai-connector:agent-delegation") delegationPromptRegistered = true;
          return () => {};
        },
      },
    });
  },
  on(eventName, handler) {
    if (!listeners.has(eventName)) listeners.set(eventName, []);
    listeners.get(eventName).push(handler);
    return () => {
      const arr = listeners.get(eventName) || [];
      const idx = arr.indexOf(handler);
      if (idx >= 0) arr.splice(idx, 1);
    };
  },
  effect(fn) {
    const cleanup = fn();
    if (typeof cleanup === "function") cleanups.push(cleanup);
  },
};
// 模拟 Cordis 严格服务访问规则：未通过 inject 声明就读取 systemPrompt 会直接抛错，
// 用于防止插件再次因直接访问 ctx.systemPrompt 而中断 apply（导致事件监听完全不注册）。
Object.defineProperty(ctx, "systemPrompt", {
  get() {
    throw new Error('cannot get property "systemPrompt" without inject');
  },
});

function readStatus() {
  return JSON.parse(fs.readFileSync(statusFile, "utf8"));
}

function emit(eventName, payload) {
  for (const fn of [...(listeners.get(eventName) || [])]) fn(payload);
}

const handle = plugin.apply(ctx, { configPath: cfgFile });
await handle.ready();
assert.equal(handle.state.mode, "attached");
assert.equal(promptRegistered, true);
assert.equal(delegationPromptRegistered, true);
assert.deepEqual(registeredNames.sort(), [
  "ai-connector:agent-delegation",
  "ai-connector:feishu-summary",
]);

const initial = readStatus();
assert.deepEqual(Object.keys(initial).sort(), [
  "delegationPromptRegistered",
  "lastEventReport",
  "loaded_at",
  "mode",
  "promptRegistered",
]);
assert.equal(initial.mode, "attached");
assert.equal(initial.promptRegistered, true);
assert.equal(initial.delegationPromptRegistered, true);
assert.equal(initial.lastEventReport, null);
assert.ok(!Number.isNaN(Date.parse(initial.loaded_at)));

const secretChat = "SECRET-CHAT-CONTENT-42";
const session = {
  header: { cwd: "D:/codex_projects/AI-connector" },
  events: [{ seq: 1, type: "user/message", data: { text: "hello" } }],
};
const agent = { id: "dsh-runtime-status-001", session };
emit("agent/status", { agent, status: "running" });
session.events.push({
  seq: 2,
  type: "assistant/message",
  data: {
    message: {
      role: "assistant",
      content: [{ type: "text", text: `已完成。\n\n---\n\n📋 **任务摘要**\n${secretChat}` }],
    },
  },
});
emit("agent/status", { agent, status: "idle" });

let afterEvent = null;
for (let i = 0; i < 60; i += 1) {
  const current = readStatus();
  if (current.lastEventReport) {
    afterEvent = current;
    break;
  }
  await new Promise((resolve) => setTimeout(resolve, 50));
}
assert.ok(afterEvent, "runtime-status.json 未记录事件上报状态");
assert.equal(afterEvent.lastEventReport.eventType, "task_completed");
assert.equal(afterEvent.lastEventReport.state, "Done");
assert.equal(afterEvent.lastEventReport.ok, true);
assert.ok(eventPosts >= 1);
const rawStatus = fs.readFileSync(statusFile, "utf8");
assert.ok(!rawStatus.includes(secretChat));
assert.ok(!rawStatus.includes("Bearer"));

for (const fn of cleanups) await fn();
const disposed = readStatus();
assert.equal(disposed.mode, "disposed");
assert.equal(disposed.promptRegistered, true);
await new Promise((resolve) => server.close(resolve));
console.log("RUNTIME_STATUS_OK");
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node_bin, str(driver_js), str(mjs_path), str(cfg_path), str(token_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "RUNTIME_STATUS_OK" in proc.stdout

    status_doc = json.loads((tmp_path / "runtime-status.json").read_text(encoding="utf-8"))
    assert set(status_doc) == {
        "loaded_at",
        "mode",
        "promptRegistered",
        "delegationPromptRegistered",
        "lastEventReport",
    }
    assert status_doc["mode"] == "disposed"
    assert status_doc["promptRegistered"] is True
    assert status_doc["delegationPromptRegistered"] is True
    assert status_doc["lastEventReport"]["ok"] is True
    assert "SECRET-CHAT-CONTENT" not in json.dumps(status_doc, ensure_ascii=False)


def test_cordis_patch_backup_idempotency_and_uninstall(tmp_path: Path) -> None:
    """验证 cordis.patch.yml 在空数组、复杂用户配置与 !!js 下幂等合并、备份与卸载恢复。"""
    dsh_home = tmp_path / "dsh_home"
    assets_dir = tmp_path / "assets"
    patch_path = dsh_home / "profiles" / "desktop" / "cordis.patch.yml"
    patch_path.parent.mkdir(parents=True)

    # 1) 初始仅有注释与空数组 []
    patch_path.write_text("# profile patch\n[]\n", encoding="utf-8")
    res1 = install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        channel="mock",
    )
    assert res1["patch_backup_path"] is not None
    assert Path(res1["patch_backup_path"]).is_file()
    content1 = patch_path.read_text(encoding="utf-8")
    assert "# profile patch" in content1
    assert "\n[]\n" not in content1
    assert content1.count(DSH_MANAGED_START) == 1

    # 2) 构造包含用户复杂配置、注释与 !!js 表达式的 patch
    user_yaml = (
        "# User header comment\n"
        "- id: agent-default-model\n"
        '  name: "@deepseek-ai/dsh-agent-default-model"\n'
        "  config:\n"
        "    provider: deepseek-account\n"
        "    model: deepseek-flash\n"
        "- id: plugin-manager\n"
        '  disabled: !!js "!ctx.get(\'profileContext\')"\n'
    )
    patch_path.write_text(user_yaml, encoding="utf-8")

    res2 = install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        channel="feishu",
    )
    assert res2["patch_backup_path"] is not None
    assert Path(res2["patch_backup_path"]).read_text(encoding="utf-8") == user_yaml
    merged2 = patch_path.read_text(encoding="utf-8")
    assert user_yaml.strip() in merged2
    assert merged2.count(DSH_MANAGED_START) == 1

    # 3) 重复幂等更新参数（keep_alive_on_exit=True），不产生重复区块且保留用户配置
    res3 = install_dsh_plugin(
        dsh_home=dsh_home,
        profile="desktop",
        assets_dir=assets_dir,
        channel="auto",
        keep_alive_on_exit=True,
    )
    assert res3["patch_backup_path"] is not None
    merged3 = patch_path.read_text(encoding="utf-8")
    assert user_yaml.strip() in merged3
    assert merged3.count(DSH_MANAGED_START) == 1
    assert "keepAliveOnExit: true" in merged3

    # 4) 卸载托管区块，完整恢复原有用户条目
    unres = uninstall_dsh_plugin(dsh_home=dsh_home, profile="desktop")
    assert unres["removed"] is True
    assert unres["backup_path"] is not None
    after_uninstall = patch_path.read_text(encoding="utf-8")
    assert DSH_MANAGED_START not in after_uninstall
    assert DSH_MANAGED_END not in after_uninstall
    assert user_yaml.strip() in after_uninstall

    # 5) 破坏标记时必须拒绝覆盖
    with pytest.raises(ValueError):
        merge_cordis_patch_text(f"{DSH_MANAGED_START}\nbroken\n", f"{DSH_MANAGED_START}\nok\n{DSH_MANAGED_END}\n")
    with pytest.raises(ValueError):
        remove_cordis_managed_block_text(f"{DSH_MANAGED_START}\nbroken\n")


def test_gateway_autostart_mjs_lifecycle_attach_and_spawn_dispose(tmp_path: Path) -> None:
    """使用真实 Node 24 运行生成的 ESM 插件：验证已在线复用不误杀 vs 自主拉起随退出清理。"""
    node_bin = shutil.which("node")
    assert node_bin is not None

    mjs_path = tmp_path / "gateway-autostart.mjs"
    mjs_path.write_text(
        build_gateway_autostart_mjs(channel="mock"),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "config.toml"
    token_path = tmp_path / "gateway.token"
    token_path.write_text("test-ipc-token-abc", encoding="utf-8")
    free_port = _find_unused_port()
    cfg_path.write_text(
        (
            "[gateway]\n"
            'ipc_mode = "tcp_loopback"\n'
            'tcp_host = "127.0.0.1"\n'
            f"tcp_port = {free_port}\n"
            f'auth_token_path = "{token_path.as_posix()}"\n'
        ),
        encoding="utf-8",
    )

    # 构造一个最小 mock 网关脚本（监听指定端口并返回 /healthz ok）
    mock_gw_js = tmp_path / "mock-gw.mjs"
    mock_gw_js.write_text(
        """
import http from "node:http";
const port = Number(process.argv[2]);
const server = http.createServer((req, res) => {
  if (req.url === "/healthz") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ status: "ok" }));
    return;
  }
  res.writeHead(404);
  res.end("{}");
});
server.listen(port, "127.0.0.1", () => {
  process.stdout.write("READY\\n");
});
process.on("SIGTERM", () => {
  server.close(() => process.exit(0));
});
""",
        encoding="utf-8",
    )

    driver_js = tmp_path / "lifecycle-driver.mjs"
    driver_js.write_text(
        """
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { pathToFileURL } from "node:url";

const [mjsFile, cfgFile, mockGwFile, portStr] = process.argv.slice(2);
const port = Number(portStr);
const plugin = await import(pathToFileURL(mjsFile).href);

function createCtx() {
  const cleanups = [];
  return {
    logger: () => ({ info: () => {}, warn: () => {} }),
    effect(fn) {
      const cleanup = fn();
      if (typeof cleanup === "function") cleanups.push(cleanup);
    },
    async runDispose() {
      for (const fn of cleanups) await fn();
    },
  };
}

function isPidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

// 场景 A：外部已有网关在线 -> 插件进入 attached 模式，不拉起新进程，dispose() 绝不误杀外部网关
const extProc = spawn(process.execPath, [mockGwFile, String(port)], { stdio: ["ignore", "pipe", "pipe"] });
await new Promise((resolve, reject) => {
  extProc.once("error", reject);
  extProc.stdout.on("data", (chunk) => {
    if (String(chunk).includes("READY")) resolve();
  });
});

const ctxA = createCtx();
const handleA = plugin.apply(ctxA, { configPath: cfgFile, command: process.execPath, args: [mockGwFile, String(port)] });
await handleA.ready();
assert.equal(handleA.state.mode, "attached");
assert.equal(handleA.state.ownedByPlugin, false);
assert.equal(handleA.state.child, null);

await ctxA.runDispose();
assert.equal(isPidAlive(extProc.pid), true, "attached 模式 dispose() 不得杀死外部网关");

extProc.kill("SIGTERM");
await new Promise((resolve) => extProc.once("exit", resolve));

// 场景 B：无网关在线 -> 插件自主拉起子进程并在 dispose() 时默认自动关闭
const ctxB = createCtx();
const handleB = plugin.apply(ctxB, {
  configPath: cfgFile,
  command: process.execPath,
  args: [mockGwFile, String(port)],
  shutdownTimeoutMs: 1200,
});
await handleB.ready();
assert.equal(handleB.state.ownedByPlugin, true);
assert.equal(handleB.state.mode, "running");
assert.ok(handleB.state.child && handleB.state.child.pid, "应已拉起网关子进程");
const spawnedPid = handleB.state.child.pid;

await ctxB.runDispose();
await new Promise((r) => setTimeout(r, 150));
assert.equal(isPidAlive(spawnedPid), false, "默认退出时应自动停止由插件拉起的网关子进程");

// 场景 C：keepAliveOnExit=true 时 dispose() 保留自拉起网关
const ctxC = createCtx();
const handleC = plugin.apply(ctxC, {
  configPath: cfgFile,
  command: process.execPath,
  args: [mockGwFile, String(port)],
  keepAliveOnExit: true,
});
await handleC.ready();
assert.equal(handleC.state.ownedByPlugin, true);
const keptPid = handleC.state.child.pid;
await ctxC.runDispose();
assert.equal(isPidAlive(keptPid), true, "keepAliveOnExit=true 时退出不应杀死网关子进程");
process.kill(keptPid);
console.log("NODE_LIFECYCLE_OK");
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node_bin, str(driver_js), str(mjs_path), str(cfg_path), str(mock_gw_js), str(free_port)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "NODE_LIFECYCLE_OK" in proc.stdout


def test_dsh_hook_source_forwarding_and_fail_closed(tmp_path: Path) -> None:
    """验证 ai-conn-dsh-hook / --source deepseek_harness_hook 上报来源与 Fail-Closed 行为。"""
    unused_port = _find_unused_port()
    cfg_path = tmp_path / "cfg.toml"
    cfg_path.write_text(
        f'[gateway]\nipc_mode = "tcp_loopback"\ntcp_host = "127.0.0.1"\ntcp_port = {unused_port}\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["AI_CONNECTOR_CONFIG"] = str(cfg_path)
    env["AI_CONNECTOR_IPC_TOKEN"] = "test-dsh-hook-token"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    # 1) 网关不可达时 PermissionRequest 必须 Fail-Closed 显式拒绝
    perm_payload = json.dumps(
        {
            "hook_event_name": "PermissionRequest",
            "session_id": "dsh-sess-1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /tmp/test"},
        },
        ensure_ascii=False,
    )
    proc_perm = subprocess.run(
        [
            sys.executable,
            "-m",
            "ai_connector.hooks.claude_code_hook",
            "--source",
            "deepseek_harness_hook",
            "--event",
            "PermissionRequest",
            "--timeout",
            "1",
        ],
        input=perm_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
        check=False,
    )
    assert proc_perm.returncode == 0, proc_perm.stderr
    perm_out = json.loads(proc_perm.stdout.strip())
    assert perm_out["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # 2) 使用本地模拟网关核验上报帧中的 source == deepseek_harness_hook 与 <=40 字 voice_brief
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    captured: list[tuple[str, dict]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            del fmt, args

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            captured.append((self.path, body))
            resp = (
                {"behavior": "allow", "fail_closed_triggered": False}
                if self.path.startswith("/v1/approvals")
                else {"event_id": body.get("event_id")}
            )
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    cfg_path.write_text(
        f'[gateway]\nipc_mode = "tcp_loopback"\ntcp_host = "127.0.0.1"\ntcp_port = {port}\n',
        encoding="utf-8",
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        from ai_connector.hooks.claude_code_hook import main_dsh

        # 直接在子进程中调用 main_dsh 验证入口函数
        stop_payload = json.dumps(
            {
                "hook_event_name": "Stop",
                "session_id": "dsh-sess-2",
                "last_assistant_message": "正文结束\n\n---\n\n📋 **任务摘要**\n已完成 DeepSeek Harness 阶段一适配并通过全量单元测试验证。",
            },
            ensure_ascii=False,
        )
        proc_stop = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from ai_connector.hooks.claude_code_hook import main_dsh; sys.exit(main_dsh())",
                "--event",
                "Stop",
                "--timeout",
                "2",
            ],
            input=stop_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert proc_stop.returncode == 0, proc_stop.stderr
        assert json.loads(proc_stop.stdout.strip()) == {}

        proc_allow = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from ai_connector.hooks.claude_code_hook import main_dsh; sys.exit(main_dsh())",
                "--event",
                "PermissionRequest",
                "--timeout",
                "5",
            ],
            input=perm_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )
        assert proc_allow.returncode == 0, proc_allow.stderr
        assert json.loads(proc_allow.stdout.strip())["hookSpecificOutput"]["decision"]["behavior"] == "allow"
        assert callable(main_dsh)
    finally:
        srv.shutdown()
        srv.server_close()

    assert len(captured) == 2
    stop_path, stop_body = captured[0]
    assert stop_path == "/v1/events"
    assert stop_body["source"] == "deepseek_harness_hook"
    assert stop_body["event_id"].startswith("dshs_")
    assert len(stop_body["voice_brief"]) <= 40

    perm_path, perm_body = captured[1]
    assert perm_path.startswith("/v1/approvals")
    assert perm_body["source"] == "deepseek_harness_hook"
    assert perm_body["request_id"].startswith("dsh_")


def test_dsh_autostart_injects_feishu_summary_prompt_and_respects_toggle(tmp_path: Path) -> None:
    """验证 Cordis 插件默认向 systemPrompt 注入飞书摘要约定，且支持 injectSummaryPrompt=false 关闭。"""
    node_bin = shutil.which("node")
    assert node_bin is not None

    mjs_path = tmp_path / "gateway-autostart.mjs"
    mjs_path.write_text(build_gateway_autostart_mjs(channel="mock"), encoding="utf-8")

    cfg_path = tmp_path / "config.toml"
    token_path = tmp_path / "gateway.token"
    token_path.write_text("prompt-test-token", encoding="utf-8")
    unused_port = _find_unused_port()
    cfg_path.write_text(
        (
            "[gateway]\n"
            'ipc_mode = "tcp_loopback"\n'
            'tcp_host = "127.0.0.1"\n'
            f"tcp_port = {unused_port}\n"
            f'auth_token_path = "{token_path.as_posix()}"\n'
        ),
        encoding="utf-8",
    )

    driver_js = tmp_path / "prompt-driver.mjs"
    driver_js.write_text(
        """
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const [mjsFile, cfgFile] = process.argv.slice(2);
const plugin = await import(pathToFileURL(mjsFile).href);

// 1) 默认开启 injectSummaryPrompt
const registeredSections = [];
let disposedCalled = false;
const cleanups = [];
const ctxEnabled = {
  logger: () => ({ info: () => {}, warn: () => {} }),
  inject(deps, cb) {
    assert.deepEqual(deps, ["systemPrompt"]);
    cb({
      systemPrompt: {
        section(sec) {
          registeredSections.push(sec);
          return () => {
            disposedCalled = true;
          };
        },
      },
    });
  },
  effect(fn) {
    const cleanup = fn();
    if (typeof cleanup === "function") cleanups.push(cleanup);
  },
};

const h1 = plugin.apply(ctxEnabled, {
  configPath: cfgFile,
  command: process.execPath,
  args: ["-e", "setInterval(() => {}, 1000)"],
});
await h1.ready();

assert.equal(registeredSections.length, 2);
assert.equal(registeredSections[0].name, "ai-connector:feishu-summary");
assert.equal(registeredSections[0].order, 120);
const promptText = registeredSections[0].text();
assert.ok(promptText.includes("📋 **任务摘要**"));
assert.ok(promptText.includes("250 字"));
assert.ok(promptText.includes("notify_progress"));
assert.equal(registeredSections[1].name, "ai-connector:agent-delegation");
assert.equal(registeredSections[1].order, 121);
const delegationText = registeredSections[1].text();
assert.ok(delegationText.includes("delegate_task"));
assert.ok(delegationText.includes("wait_task"));
assert.ok(delegationText.includes("parent_task_id"));
assert.ok(delegationText.includes("list_agents"));
assert.ok(delegationText.includes("L3"));

for (const fn of cleanups) await fn();
assert.equal(disposedCalled, true);

// 2) injectSummaryPrompt=false 时绝不注入
const disabledSections = [];
const cleanups2 = [];
const ctxDisabled = {
  logger: () => ({ info: () => {}, warn: () => {} }),
  inject(_deps, cb) {
    cb({
      systemPrompt: {
        section(sec) {
          disabledSections.push(sec);
        },
      },
    });
  },
  effect(fn) {
    const cleanup = fn();
    if (typeof cleanup === "function") cleanups2.push(cleanup);
  },
};

const h2 = plugin.apply(ctxDisabled, {
  configPath: cfgFile,
  command: process.execPath,
  args: ["-e", "setInterval(() => {}, 1000)"],
  injectSummaryPrompt: false,
});
await h2.ready();
assert.equal(disabledSections.length, 0);
for (const fn of cleanups2) await fn();
console.log("PROMPT_SECTION_OK");
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node_bin, str(driver_js), str(mjs_path), str(cfg_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "PROMPT_SECTION_OK" in proc.stdout


def test_dsh_autostart_native_completion_and_error_events(tmp_path: Path) -> None:
    """验证插件原生监听 agent/status 与 agent/error 并自动向网关 /v1/events 推送卡片。"""
    node_bin = shutil.which("node")
    assert node_bin is not None

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    expected_token = "test-native-dsh-token-789"
    received_events: list[tuple[str, dict]] = []
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            del fmt, args

        def do_GET(self):
            if self.path == "/healthz":
                raw = json.dumps({"status": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(ln).decode("utf-8"))
            auth = self.headers.get("Authorization", "")
            with lock:
                received_events.append((auth, body))
            raw = json.dumps({"event_id": body.get("event_id")}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    try:
        mjs_path = tmp_path / "gateway-autostart.mjs"
        mjs_path.write_text(build_gateway_autostart_mjs(channel="feishu"), encoding="utf-8")

        token_path = tmp_path / "gateway.token"
        token_path.write_text(expected_token, encoding="utf-8")
        cfg_path = tmp_path / "config.toml"
        cfg_path.write_text(
            (
                "[gateway]\n"
                'ipc_mode = "tcp_loopback"\n'
                'tcp_host = "127.0.0.1"\n'
                f"tcp_port = {port}\n"
                f'auth_token_path = "{token_path.as_posix()}"\n'
            ),
            encoding="utf-8",
        )

        driver_js = tmp_path / "events-driver.mjs"
        driver_js.write_text(
            """
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const [mjsFile, cfgFile] = process.argv.slice(2);
const plugin = await import(pathToFileURL(mjsFile).href);

const listeners = new Map();
const cleanups = [];
const ctx = {
  logger: () => ({ info: () => {}, warn: () => {} }),
  on(eventName, handler) {
    if (!listeners.has(eventName)) listeners.set(eventName, []);
    listeners.get(eventName).push(handler);
    return () => {
      const arr = listeners.get(eventName) || [];
      const idx = arr.indexOf(handler);
      if (idx >= 0) arr.splice(idx, 1);
    };
  },
  effect(fn) {
    const cleanup = fn();
    if (typeof cleanup === "function") cleanups.push(cleanup);
  },
};

function emit(eventName, payload) {
  for (const fn of [...(listeners.get(eventName) || [])]) {
    fn(payload);
  }
}

const handle = plugin.apply(ctx, { configPath: cfgFile });
await handle.ready();
assert.equal(handle.state.mode, "attached");

// 1) 嵌套 stream 格式（reasoning-delta + text-delta）+ 专有任务摘要块
const mainSession = {
  header: { cwd: "D:/codex_projects/AI-connector" },
  events: [
    { seq: 1, type: "user/message", data: { text: "请优化插件" } },
  ],
  ownEvents() {
    return this.events;
  },
};
const mainAgent = { id: "dsh-main-001", session: mainSession };

emit("agent/status", { agent: mainAgent, status: "running" });
mainSession.events.push({
  seq: 2,
  type: "assistant/message",
  data: {
    stream: [
      { type: "chunk", chunk: { type: "reasoning-delta", text: "内部思考不应出现在摘要里" } },
      { type: "chunk", chunk: { type: "text-delta", text: "好的，已完成修改。\\n\\n---\\n\\n📋 **任务摘要**\\n" } },
      { type: "chunk", chunk: { type: "text-delta", text: "已升级 DeepSeek Harness 原生自动推卡并注入系统摘要约束。" } },
    ],
  },
});
emit("agent/status", { agent: mainAgent, status: "idle" });

// 相同 seq 再次触发 idle -> 必须去重不重复推送
emit("agent/status", { agent: mainAgent, status: "idle" });

// 2) data.message.content 无摘要块 -> 降级截取正文
emit("agent/status", { agent: mainAgent, status: "running" });
mainSession.events.push({
  seq: 3,
  type: "assistant/message",
  data: {
    message: {
      role: "assistant",
      content: [{ type: "text", text: "普通纯文本回复，没有附带任务摘要块。" }],
    },
  },
});
emit("agent/status", { agent: mainAgent, status: "idle" });

// 3) 子代理回合结束 -> 必须被过滤，不上报
const subSession = {
  header: { parentSession: "dsh-main-001", cwd: "D:/codex_projects/AI-connector" },
  events: [],
};
const subAgent = { id: "dsh-sub-999", session: subSession };
emit("agent/status", { agent: subAgent, status: "running" });
subSession.events.push({
  seq: 10,
  type: "assistant/message",
  data: { text: "子代理输出" },
});
emit("agent/status", { agent: subAgent, status: "idle" });

// 4) 主代理发生 agent/error 后回到 idle -> 上报 Error 事件
emit("agent/status", { agent: mainAgent, status: "running" });
emit("agent/error", { agent: mainAgent, error: new Error("CUDA out of memory on rank 0") });
emit("agent/status", { agent: mainAgent, status: "idle" });

// 等待异步 HTTP POST 完成
await new Promise((r) => setTimeout(r, 400));

for (const fn of cleanups) await fn();
assert.equal((listeners.get("agent/status") || []).length, 0);
assert.equal((listeners.get("agent/error") || []).length, 0);
console.log("NATIVE_EVENTS_OK");
""",
            encoding="utf-8",
        )

        proc = subprocess.run(
            [node_bin, str(driver_js), str(mjs_path), str(cfg_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "NATIVE_EVENTS_OK" in proc.stdout
    finally:
        srv.shutdown()
        srv.server_close()

    assert len(received_events) == 3

    auth1, ev1 = received_events[0]
    assert auth1 == f"Bearer {expected_token}"
    assert ev1["source"] == "deepseek_harness_hook"
    assert ev1["event_id"].startswith("dsh_")
    assert ev1["session_id"] == "dsh-main-001"
    assert ev1["event_type"] == "task_completed"
    assert ev1["state"] == "Done"
    assert ev1["severity"] == "info"
    assert len(ev1["voice_brief"]) <= 40
    assert "内部思考" not in ev1["summary"]
    assert "内部思考" not in ev1["voice_brief"]
    assert "已升级 DeepSeek Harness 原生自动推卡并注入系统摘要约束。" in ev1["summary"]
    assert ev1["metadata"]["native_plugin"] is True
    assert ev1["metadata"]["had_task_summary"] is True

    auth2, ev2 = received_events[1]
    assert auth2 == f"Bearer {expected_token}"
    assert ev2["event_type"] == "task_completed"
    assert ev2["state"] == "Done"
    assert "普通纯文本回复" in ev2["summary"]
    assert ev2["metadata"]["had_task_summary"] is False

    auth3, ev3 = received_events[2]
    assert auth3 == f"Bearer {expected_token}"
    assert ev3["event_type"] == "agent_error"
    assert ev3["state"] == "Error"
    assert ev3["severity"] == "error"
    assert "CUDA out of memory" in ev3["summary"]
    assert len(ev3["voice_brief"]) <= 40


def test_cordis_managed_block_preserves_stray_user_entries_on_merge_and_uninstall() -> None:
    """客户端将用户条目插在托管标记内部时，重新合并与卸载都必须完整保留该条目。"""
    stray_entry = (
        "- id: agent-default-model\n"
        '  name: "@deepseek-ai/dsh-agent-default-model"\n'
        "  config:\n"
        "    provider: deepseek-account\n"
        "    model: deepseek-flash"
    )
    existing = (
        "- id: ui-settings\n"
        '  name: "@deepseek-ai/dsh-client-ui-settings"\n'
        "  config:\n"
        "    enabled: true\n\n"
        f"{DSH_MANAGED_START}\n"
        "- insert:\n"
        "    - id: ai-connector-gateway\n"
        '      name: "file:///old/gateway-autostart.mjs"\n'
        f"{stray_entry}\n"
        f"{DSH_MANAGED_END}\n"
    )
    new_managed = (
        f"{DSH_MANAGED_START}\n"
        "- insert:\n"
        "    - id: ai-connector-gateway\n"
        '      name: "file:///new/gateway-autostart.mjs"\n'
        "      config:\n"
        '        channel: "auto"\n'
        "        autoNotifyCompletion: true\n"
        "        injectSummaryPrompt: true\n"
        f"{DSH_MANAGED_END}\n"
    )

    merged = merge_cordis_patch_text(existing, new_managed)
    assert merged.count(DSH_MANAGED_START) == 1
    assert merged.count(DSH_MANAGED_END) == 1
    assert merged.count("id: agent-default-model") == 1
    assert stray_entry in merged
    # 确保用户条目已移到托管区块之外，再次合并或卸载不会丢失
    assert merged.index("id: agent-default-model") < merged.index(DSH_MANAGED_START)

    uninstalled, removed = remove_cordis_managed_block_text(existing)
    assert removed is True
    assert DSH_MANAGED_START not in uninstalled
    assert DSH_MANAGED_END not in uninstalled
    assert "id: ui-settings" in uninstalled
    assert stray_entry in uninstalled


def test_autostart_attachment_extraction_respects_roots_extensions_and_limit(
    tmp_path: Path,
) -> None:
    """结果附件引用仅限工作区/Artifact 目录内的图片与文档，且最多 3 个。"""
    node_bin = shutil.which("node")
    assert node_bin is not None
    ws = tmp_path / "ws"
    artifacts = ws / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\nchart")
    (artifacts / "report.md").write_text("# report", encoding="utf-8")
    (artifacts / "credentials.json").write_text("{}", encoding="utf-8")
    (artifacts / "extra.pdf").write_bytes(b"%PDF-1.4")
    (ws / "app.py").write_text("print('x')", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")

    mjs_path = tmp_path / "gateway-autostart.mjs"
    mjs_path.write_text(build_gateway_autostart_mjs(channel="mock"), encoding="utf-8")
    driver = tmp_path / "extract-driver.mjs"
    driver.write_text(
        """
import { pathToFileURL } from "node:url";
const [mjsFile, ws] = process.argv.slice(2);
const plugin = await import(pathToFileURL(mjsFile).href);
const roots = plugin.collectAllowedRoots(ws, []);
const attachments = plugin.extractAttachmentReferences(
  "![图](artifacts/chart.png)\\n" +
  "[报告](artifacts/report.md)\\n" +
  "[凭据](artifacts/credentials.json)\\n" +
  "[附加](artifacts/extra.pdf)\\n" +
  "[源码](app.py)\\n" +
  "[环境](.env)\\n" +
  "[越界](../outside/secret.txt)",
  { allowedRoots: roots, maxItems: 10 },
);
console.log(JSON.stringify({ roots, attachments }));
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node_bin, str(driver), str(mjs_path), str(ws)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    names = [Path(item["path"]).name for item in payload["attachments"]]
    assert names == ["chart.png", "report.md", "credentials.json"]
    kinds = {Path(item["path"]).name: item["kind"] for item in payload["attachments"]}
    assert kinds["chart.png"] == "image"
    assert kinds["report.md"] == "file"
    assert any(Path(root).name == "artifacts" for root in payload["roots"])
    assert all(Path(item["path"]).is_relative_to(ws) for item in payload["attachments"])


def test_autostart_native_completion_event_includes_agent_and_attachments(
    tmp_path: Path,
) -> None:
    """原生完成监听上报 metadata.agent_id 与工作区内图片引用，供网关审计推送。"""
    node_bin = shutil.which("node")
    assert node_bin is not None
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    ws = tmp_path / "ws"
    artifacts = ws / "artifacts"
    artifacts.mkdir(parents=True)
    chart = artifacts / "chart.png"
    chart.write_bytes(b"\x89PNG\r\n\x1a\nchart")
    received: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003
            return

        def do_GET(self):  # noqa: N802
            if self.path != "/healthz":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            received.append(body)
            self.send_response(200)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    import threading

    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        token_path = tmp_path / "gateway.token"
        token_path.write_text("dsh-native-token", encoding="utf-8")
        cfg_path = tmp_path / "node_config.toml"
        cfg_path.write_text(
            "\n".join(
                [
                    "[gateway]",
                    'ipc_mode = "tcp_loopback"',
                    'tcp_host = "127.0.0.1"',
                    f"tcp_port = {srv.server_address[1]}",
                    f'auth_token_path = "{token_path.as_posix()}"',
                    "",
                ]
            ),
            encoding="utf-8",
        )
        mjs_path = tmp_path / "gateway-autostart.mjs"
        mjs_path.write_text(build_gateway_autostart_mjs(channel="mock"), encoding="utf-8")
        driver = tmp_path / "native-attach-driver.mjs"
        driver.write_text(
            """
import { pathToFileURL } from "node:url";
const [mjsFile, cfgFile, ws] = process.argv.slice(2);
const plugin = await import(pathToFileURL(mjsFile).href);
const listeners = new Map();
const ctx = {
  logger: () => ({ info: () => {}, warn: () => {} }),
  on(name, handler) {
    if (!listeners.has(name)) listeners.set(name, []);
    listeners.get(name).push(handler);
    return () => {};
  },
  effect(fn) { fn(); },
};
const handle = plugin.apply(ctx, {
  configPath: cfgFile,
  agentId: "custom-dsh-agent",
  autoNotifyCompletion: true,
  injectSummaryPrompt: false,
});
await handle.ready();
const session = { header: { cwd: ws }, events: [], ownEvents() { return this.events; } };
const agent = { id: "dsh-native-attach", session };
for (const fn of listeners.get("agent/status") || []) fn({ agent, status: "running" });
session.events.push({
  seq: 1,
  type: "assistant/message",
  data: { message: { role: "assistant", content: [{ type: "text", text: "图表已生成：![chart](artifacts/chart.png)" }] } },
});
for (const fn of listeners.get("agent/status") || []) fn({ agent, status: "idle" });
await new Promise((r) => setTimeout(r, 400));
await handle.dispose?.();
console.log("NATIVE_ATTACH_OK");
""",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node_bin, str(driver), str(mjs_path), str(cfg_path), str(ws)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        assert "NATIVE_ATTACH_OK" in proc.stdout
    finally:
        srv.shutdown()
        srv.server_close()

    assert len(received) == 1
    event = received[0]
    assert event["source"] == "deepseek_harness_hook"
    assert event["metadata"]["agent_id"] == "custom-dsh-agent"
    assert event["metadata"]["allowed_roots"]
    assert [Path(item["path"]).name for item in event["attachments"]] == ["chart.png"]
    assert event["attachments"][0]["kind"] == "image"
