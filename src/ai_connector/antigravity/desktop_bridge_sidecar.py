"""独立进程 Antigravity 桌面端桥接 Sidecar 与一次性注册 CLI 模块。

严格遵循 AGENTS.md 第 3.2 条进程隔离规范：
1. 本模块仅使用 Python 标准库与 `ai_connector.config.resolve_config_path`，
   严禁导入 `ai_connector.gateway` 或 `ai_connector.channels`；
2. Sidecar 模式在 `127.0.0.1:0` 启动极轻回环 HTTP 服务（随机 32 字节 Bearer Token），
   负责调用官方 `agentapi send-message --as-user` 在桌面端已有对话中续聊；
3. 按固定心跳间隔向 Core Gateway `POST /v1/desktop-bridge/register` 注册本机
   `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN`（永不落盘）。
"""

from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import tomllib
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence

from ai_connector.config import resolve_config_path

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_BRIDGE_SIDECAR_NAME = "ai-connector-bridge"
DEFAULT_GATEWAY_SIDECAR_NAME = "ai-connector-gateway"
_ALLOWED_GATEWAY_CHANNELS = frozenset({"auto", "mock", "feishu", "none"})


class _UnixHTTPConnection(http.client.HTTPConnection):
    """基于 POSIX Unix Domain Socket 的标准库 HTTPConnection。"""

    def __init__(self, socket_path: Path, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise OSError("当前系统不支持 Unix Domain Socket")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def build_send_message_command(
    agentapi_exe: str | None,
    *,
    conversation_id: str,
    prompt: str,
    model: str | None = None,
) -> list[str]:
    """构造调用官方 `agentapi send-message --as-user` 的安全参数列表（严禁 shell=True）。"""
    cid = (conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id 不能为空")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 不能为空")

    exe = (agentapi_exe or "").strip()
    cmd: list[str] = [exe, "agentapi"] if exe else ["agentapi"]
    cmd.extend(["send-message", "--as-user"])
    if isinstance(model, str) and model.strip():
        cmd.append(f"--model={model.strip()}")
    # 使用 `--` 隔断参数，防止以 `-` 开头的对话 ID 或文本被误解析为 CLI 开关
    cmd.extend(["--", cid, prompt])
    return cmd


def _load_gateway_ipc_target(config_path: Path | None) -> dict[str, Any]:
    """使用标准库读取 Core Gateway 本地 IPC 连接参数与 Bearer Token。"""
    target = resolve_config_path(config_path)
    ipc_mode = "auto"
    host = "127.0.0.1"
    port = 19780
    unix_socket = Path.home() / ".ai-connector" / "gateway.sock"
    token_path = Path.home() / ".ai-connector" / "gateway.token"
    token_env = "AI_CONNECTOR_IPC_TOKEN"

    if target.is_file():
        data = tomllib.loads(target.read_bytes().decode("utf-8"))
        gw = data.get("gateway") or {}
        if isinstance(gw, dict):
            ipc_mode = str(gw.get("ipc_mode", ipc_mode))
            host = str(gw.get("tcp_host", host))
            if host not in _ALLOWED_LOOPBACK_HOSTS:
                raise ValueError(f"拒绝连接非回环地址: {host!r}")
            port = int(gw.get("tcp_port", port))
            unix_socket = Path(str(gw.get("unix_socket_path", unix_socket))).expanduser()
            token_path = Path(str(gw.get("auth_token_path", token_path))).expanduser()
            token_env = str(gw.get("auth_token_env", token_env))

    token = os.environ.get("AI_CONNECTOR_IPC_TOKEN", "").strip()
    if not token and token_env:
        token = os.environ.get(token_env, "").strip()
    if not token and token_path.is_file():
        token = token_path.read_text(encoding="utf-8").strip()

    unix_supported = os.name == "posix" and hasattr(socket, "AF_UNIX")
    use_unix = ipc_mode == "unix_socket" or (
        ipc_mode == "auto" and unix_supported and unix_socket.exists()
    )
    return {
        "host": host,
        "port": port,
        "unix_socket": unix_socket if use_unix else None,
        "token": token,
    }


def register_desktop_endpoint_to_gateway(
    *,
    config_path: Path | None = None,
    source: str = "sidecar",
    bridge_url: str | None = None,
    bridge_token: str | None = None,
    supports_send_as_user: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """向 Core Gateway 的 `/v1/desktop-bridge/register` 上报本机 Antigravity 桌面端端点。"""
    ls_address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_address or not csrf_token:
        raise RuntimeError(
            "当前环境变量缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN；"
            "请在 Antigravity 对话或 Sidecar 环境中运行，或在 Automations 面板启用 AI-connector Desktop Bridge。"
        )

    app_data_dir = (
        os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
        or str((Path.home() / ".gemini" / "antigravity").expanduser())
    )
    agentapi_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip() or None

    payload: dict[str, Any] = {
        "ls_address": ls_address,
        "csrf_token": csrf_token,
        "app_data_dir": app_data_dir,
        "agentapi_exe": agentapi_exe,
        "supports_send_as_user": bool(supports_send_as_user and bridge_url and bridge_token),
        "source": source,
        "pid": os.getpid(),
    }
    if bridge_url and bridge_token and supports_send_as_user:
        payload["bridge_url"] = bridge_url
        payload["bridge_token"] = bridge_token

    ipc = _load_gateway_ipc_target(config_path)
    unix_sock: Path | None = ipc["unix_socket"]
    conn: http.client.HTTPConnection
    if unix_sock is not None:
        conn = _UnixHTTPConnection(unix_sock, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(ipc["host"], ipc["port"], timeout=timeout)

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if ipc["token"]:
        headers["Authorization"] = f"Bearer {ipc['token']}"

    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        conn.request("POST", "/v1/desktop-bridge/register", body=raw_body, headers=headers)
        resp = conn.getresponse()
        resp_bytes = resp.read()
    finally:
        conn.close()

    parsed = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
    if resp.status >= 400:
        err = parsed.get("error", f"HTTP {resp.status}") if isinstance(parsed, dict) else resp.status
        raise RuntimeError(f"网关注册桌面端失败 (status={resp.status}): {err}")
    if not isinstance(parsed, dict):
        raise RuntimeError("网关返回非 JSON 对象")
    return parsed


class _BridgeHTTPRequestHandler(BaseHTTPRequestHandler):
    """Sidecar 本地回环 HTTP 服务处理器：仅暴露健康检查与 `--as-user` 续聊转发。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _is_authorized(self) -> bool:
        expected: str = self.server.bridge_token  # type: ignore[attr-defined]
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        provided = auth[7:].strip()
        return bool(provided) and hmac.compare_digest(provided, expected)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/healthz":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/v1/conversations/send":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not self._is_authorized():
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return

        try:
            raw_len = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
            return
        if raw_len < 0 or raw_len > 2 * 1024 * 1024:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload too large"})
            return

        raw_bytes = self.rfile.read(raw_len) if raw_len > 0 else b"{}"
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
            return
        if not isinstance(data, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "body must be a JSON object"})
            return

        conv_id = str(data.get("conversation_id") or "").strip()
        prompt = data.get("prompt")
        model = data.get("model")
        try:
            cmd = build_send_message_command(
                self.server.agentapi_exe,  # type: ignore[attr-defined]
                conversation_id=conv_id,
                prompt=prompt if isinstance(prompt, str) else "",
                model=model if isinstance(model, str) else None,
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        try:
            proc = subprocess.run(
                cmd,
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._send_json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": f"执行 agentapi 失败: {exc}"},
            )
            return

        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip() or f"exit_code={proc.returncode}"
            self._send_json(
                HTTPStatus.BAD_GATEWAY,
                {"ok": False, "error": err_msg[:400]},
            )
            return

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "stdout": (proc.stdout or "").strip(),
            },
        )


class _BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, bridge_token: str, agentapi_exe: str | None) -> None:
        self.bridge_token = bridge_token
        self.agentapi_exe = agentapi_exe
        super().__init__(("127.0.0.1", 0), _BridgeHTTPRequestHandler)


def _backup_existing_file(target: Path) -> Path:
    """为已存在的目标文件创建不覆盖历史的时间戳备份。"""
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    candidate = target.with_name(f"{target.name}.bak.{stamp}")
    idx = 1
    while candidate.exists():
        candidate = target.with_name(f"{target.name}.bak.{stamp}.{idx}")
        idx += 1
    shutil.copy2(target, candidate)
    return candidate


def _resolve_sidecar_subcommand(
    subcommand_args: list[str],
    *,
    module_fallback: str,
    module_args: list[str],
    repo_dir: Path | None = None,
    uv_binary: str | None = None,
    ai_conn_binary: str | None = None,
) -> tuple[str, list[str]]:
    """解析供 Antigravity Sidecar 托管使用的可执行命令与参数（优先绝对路径）。"""
    resolved_uv = uv_binary or shutil.which("uv")
    if repo_dir is not None and resolved_uv:
        return str(resolved_uv), [
            "run",
            "--no-sync",
            "--quiet",
            "--directory",
            str(repo_dir.expanduser().resolve()),
            "ai-conn",
            *subcommand_args,
        ]
    resolved_cli = ai_conn_binary or shutil.which("ai-conn")
    if resolved_cli:
        return str(resolved_cli), list(subcommand_args)
    return sys.executable, ["-m", module_fallback, *module_args]


def build_bridge_sidecar_doc(
    *,
    repo_dir: Path | None = None,
    uv_binary: str | None = None,
    ai_conn_binary: str | None = None,
) -> dict[str, Any]:
    """构建 Antigravity Desktop Bridge Sidecar 的 `sidecar.json` 字典。"""
    command, args = _resolve_sidecar_subcommand(
        ["desktop-bridge"],
        module_fallback="ai_connector.desktop_bridge_sidecar",
        module_args=[],
        repo_dir=repo_dir,
        uv_binary=uv_binary,
        ai_conn_binary=ai_conn_binary,
    )
    return {
        "command": command,
        "args": args,
        "env": {
            "PYTHONUTF8": "1",
        },
        "restart_policy": "always",
        "display_name": "AI-connector Desktop Bridge",
        "description": (
            "Connects AI-connector local gateway to the running Antigravity desktop app "
            "so remote tasks open native desktop chats."
        ),
    }


def build_gateway_sidecar_doc(
    *,
    repo_dir: Path | None = None,
    config_path: Path | None = None,
    channel: str = "auto",
    uv_binary: str | None = None,
    ai_conn_binary: str | None = None,
) -> dict[str, Any]:
    """构建 Antigravity Core Gateway Sidecar 的 `sidecar.json` 字典（严禁写入密钥）。"""
    normalized_channel = (channel or "auto").strip().lower()
    if normalized_channel not in _ALLOWED_GATEWAY_CHANNELS:
        raise ValueError(
            f"不支持的 gateway sidecar 通道 {channel!r}，可选：{', '.join(sorted(_ALLOWED_GATEWAY_CHANNELS))}"
        )

    sub_args = ["gateway", "--channel", normalized_channel]
    if config_path is not None:
        resolved_cfg = str(config_path.expanduser().resolve())
        sub_args.extend(["--config", resolved_cfg])

    command, args = _resolve_sidecar_subcommand(
        sub_args,
        module_fallback="ai_connector.cli",
        module_args=sub_args,
        repo_dir=repo_dir,
        uv_binary=uv_binary,
        ai_conn_binary=ai_conn_binary,
    )
    return {
        "command": command,
        "args": args,
        "env": {
            "PYTHONUTF8": "1",
        },
        "restart_policy": "always",
        "display_name": "AI-connector Core Gateway",
        "description": (
            "Runs the AI-connector local Core Gateway daemon automatically alongside "
            "Antigravity for hooks, MCP tools, and Feishu/mobile approvals."
        ),
    }


def write_sidecar_json(
    sidecar_dir: Path,
    doc: dict[str, Any],
    *,
    backup_existing: bool = True,
) -> tuple[Path, Path | None]:
    """只更新有变化的 sidecar.json，返回配置与备份路径，不触碰宿主配置。"""
    target_dir = sidecar_dir.expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    sidecar_file = target_dir / "sidecar.json"
    backup = None
    if sidecar_file.is_file():
        try:
            existing = json.loads(sidecar_file.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            existing = None
        if existing == doc:
            return sidecar_file, None
        if backup_existing:
            backup = _backup_existing_file(sidecar_file)
    sidecar_file.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return sidecar_file, backup


def generate_sidecar_config(
    sidecar_dir: Path,
    *,
    repo_dir: Path | None = None,
    uv_binary: str | None = None,
    ai_conn_binary: str | None = None,
    backup_existing: bool = True,
) -> Path:
    """生成官方 Antigravity Desktop Bridge Sidecar 配置文件 `sidecar.json`。"""
    doc = build_bridge_sidecar_doc(
        repo_dir=repo_dir,
        uv_binary=uv_binary,
        ai_conn_binary=ai_conn_binary,
    )
    written, _ = write_sidecar_json(sidecar_dir, doc, backup_existing=backup_existing)
    return written


def generate_gateway_sidecar_config(
    sidecar_dir: Path,
    *,
    repo_dir: Path | None = None,
    config_path: Path | None = None,
    channel: str = "auto",
    uv_binary: str | None = None,
    ai_conn_binary: str | None = None,
    backup_existing: bool = True,
) -> Path:
    """生成官方 Antigravity Core Gateway Sidecar 配置文件 `sidecar.json`。"""
    doc = build_gateway_sidecar_doc(
        repo_dir=repo_dir,
        config_path=config_path,
        channel=channel,
        uv_binary=uv_binary,
        ai_conn_binary=ai_conn_binary,
    )
    written, _ = write_sidecar_json(sidecar_dir, doc, backup_existing=backup_existing)
    return written


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-conn-desktop-bridge",
        description="AI-connector Antigravity 桌面端桥接 Sidecar 与端点注册器",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="指定 ~/.ai-connector/config.toml 路径",
    )
    parser.add_argument(
        "--register-once",
        action="store_true",
        help="仅读取当前环境中的 ANTIGRAVITY_LS_ADDRESS/CSRF 并向网关注册一次后退出",
    )
    parser.add_argument(
        "--heartbeat-seconds",
        type=float,
        default=10.0,
        help="Sidecar 常驻心跳上报间隔秒数（默认 10.0）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Sidecar 桥接进程或一次性注册入口。"""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.register_once:
        res = register_desktop_endpoint_to_gateway(
            config_path=args.config,
            source="cli_once",
            supports_send_as_user=False,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    bridge_token = secrets.token_hex(32)
    agentapi_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip() or None
    server = _BridgeHTTPServer(bridge_token, agentapi_exe)
    port = int(server.server_address[1])
    bridge_url = f"http://127.0.0.1:{port}"

    stop_event = threading.Event()
    srv_thread = threading.Thread(
        target=server.serve_forever,
        name="ai-conn-desktop-bridge-http",
        daemon=True,
    )
    srv_thread.start()

    interval = max(2.0, float(args.heartbeat_seconds))
    try:
        while not stop_event.is_set():
            try:
                register_desktop_endpoint_to_gateway(
                    config_path=args.config,
                    source="sidecar",
                    bridge_url=bridge_url,
                    bridge_token=bridge_token,
                    supports_send_as_user=True,
                )
            except Exception as exc:
                print(
                    f"[desktop-bridge] 向 Core Gateway 上报心跳失败（稍后重试）: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            stop_event.wait(interval)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
