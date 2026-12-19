"""Current-session Windows desktop lifecycle for the AI-connector gateway."""
from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
import json
import logging
import re
import socket
import subprocess
import sys
import time


NAMES = {"codex.exe": "codex", "chatgpt.exe": "codex", "antigravity.exe": "antigravity",
         "deepseek harness.exe": "dsh"}
AUX = re.compile(
    r"(?:^|\s)(?:--type(?:=|\s)|--utility-sub-type|app-server\b|exec-server\b|"
    r"mcp-server\b|exec\b|--expose-internals|--node\b|--background\b)", re.I
)


def desktop_agents(rows):
    agents = set()
    for row in rows:
        name = (row.get("Name") or "").lower()
        path = (row.get("ExecutablePath") or "").lower().replace("/", "\\")
        command = row.get("CommandLine")
        if name not in NAMES or not path or not command or AUX.search(command):
            continue
        if (row.get("ElectronAsNode") or re.search(r"\b(?:cli|bin)\.js\b", command, re.I)) or (NAMES[name] == "codex" and (
                "\\resources\\" in path or ("\\windowsapps\\openai.codex_" not in path))):
            continue
        agents.add(NAMES[name])
    return frozenset(agents)


@dataclass
class Supervisor:
    start: object
    external: object
    grace: float = 12.0
    retry: float = 12.0
    gateway: object = None
    empty_since: float | None = None
    retry_at: float = 0.0

    def tick(self, active, now):
        if active is None:   # a failed process scan is not evidence everyone quit
            self.empty_since = None
            return
        if active:
            self.empty_since = None
            if self.gateway is None and now >= self.retry_at:
                self.retry_at = now + self.retry
                try:
                    if not self.external():
                        self.gateway = self.start()
                        logging.info("Gateway started.")
                except Exception as exc:
                    logging.error("Gateway start failed (%s); retrying.", type(exc).__name__)
            return
        if self.gateway is None:
            return
        if self.empty_since is None:
            self.empty_since = now
        if now - self.empty_since >= self.grace:
            self.close()

    def close(self):
        if self.gateway is not None:
            self.gateway.stop()
            self.gateway = None
            logging.info("Owned gateway stopped.")


def observe_windows():
    session = ctypes.c_ulong()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(__import__("os").getpid(), ctypes.byref(session)):
        raise OSError("Cannot determine current Windows session")
    query = " OR ".join("Name='" + n + "'" for n in NAMES)
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "$ErrorActionPreference='Stop'; "
              f"$p=Get-CimInstance Win32_Process -Filter \"SessionId={session.value} AND ({query})\"; "
              "ConvertTo-Json -Compress -InputObject @($p | Select-Object Name,ExecutablePath,CommandLine)")
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, encoding="utf-8",
                          creationflags=subprocess.CREATE_NO_WINDOW, timeout=10, check=True)
    return desktop_agents(json.loads(proc.stdout))


def port_owned(host, port):
    try:
        with socket.create_connection((host, port), timeout=.5):
            return True
    except ConnectionRefusedError:
        return False
    except TimeoutError:
        # Windows filtering can time out on a free loopback port. Consult the
        # OS listener table before declaring an unresponsive port available.
        if sys.platform != "win32":
            return True
        script = (
            "$ErrorActionPreference='Stop'; "
            "if ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties()"
            f".GetActiveTcpListeners() | Where-Object Port -eq {int(port)})"
            " { 'LISTENING' } else { 'FREE' }"
        )
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5, check=True,
            )
            return result.stdout.strip() != "FREE"
        except (OSError, ValueError, subprocess.SubprocessError):
            return True
    except OSError:
        return True  # ambiguous socket state: avoid starting a second gateway


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config")
    p.add_argument("--channel", default="feishu", choices=("feishu", "mock", "none"))
    p.add_argument("--detect", action="store_true", help="Read-only detection; do not start gateway.")
    o = p.parse_args(argv)
    if sys.platform != "win32":
        p.error("Windows only")
    if o.detect:
        print(json.dumps(sorted(observe_windows())))
        return 0
    from ai_connector.config import load_config
    from ai_connector.gateway.daemon import CoreGatewayDaemon
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ctypes.windll.kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\AIConnectorDesktopGatewaySupervisor")
    if not handle:
        raise ctypes.WinError()
    if ctypes.windll.kernel32.GetLastError() == 183:
        return 0

    def config():
        return load_config(o.config)

    def external():
        c = config()
        return port_owned(c.gateway.tcp_host, c.gateway.tcp_port)

    def start():
        daemon = CoreGatewayDaemon(config(), channel_mode=o.channel)
        daemon.start()
        return daemon

    supervisor = Supervisor(start, external)
    try:
        while True:
            try:
                active = observe_windows()
            except (OSError, ValueError, subprocess.SubprocessError):
                logging.warning("Desktop process scan failed; not stopping gateway.")
                active = None
            supervisor.tick(active, time.monotonic())
            time.sleep(3)
    except KeyboardInterrupt:
        return 0
    finally:
        supervisor.close()


if __name__ == "__main__":
    raise SystemExit(main())

