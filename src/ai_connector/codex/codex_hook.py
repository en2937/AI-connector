"""Codex 桌面终态 Hook，只转发原生线程和轮次的身份。"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

from ai_connector.hooks.claude_code_hook import _load_ipc_target, _post_ipc_json


def main() -> int:
    """使用 UTF-8 stdio，向 Codex 返回无控制指令的 JSON。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    try:
        raw = json.loads(sys.stdin.buffer.read(4 * 1024 * 1024 + 1).decode("utf-8"))
        if (isinstance(raw, dict) and raw.get("hook_event_name") in {"Stop", "Interrupt"}
                and not raw.get("agent_id") and not raw.get("agent_type")):
            thread_id = str(uuid.UUID(raw["session_id"]))
            turn_id = str(uuid.UUID(raw["turn_id"]))
            cwd = raw.get("cwd")
            if isinstance(cwd, str) and 0 < len(cwd) <= 1024 and Path(cwd).is_absolute():
                target = _load_ipc_target(args.config)
                if target["token"]:
                    _post_ipc_json(target, "/v1/codex/turns/hint", {
                        "thread_id": thread_id, "turn_id": turn_id, "workspace_path": cwd,
                    }, timeout=0.75)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        print("AI-connector 未能转发 Codex 终态提示。", file=sys.stderr)
    sys.stdout.buffer.write(b"{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
