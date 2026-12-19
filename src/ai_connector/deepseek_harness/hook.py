"""DeepSeek Harness entry for the shared local IPC hook transport."""

from __future__ import annotations

import sys
from typing import Sequence

from ai_connector.hooks.claude_code_hook import main


def main_dsh(argv: Sequence[str] | None = None) -> int:
    """DeepSeek Harness 专用 Hook 快捷入口（默认注入 `--source deepseek_harness_hook`）。"""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    has_source_flag = any(
        tok == "--source" or tok.startswith("--source=") for tok in raw_args
    )
    effective_args = (
        raw_args
        if has_source_flag
        else ["--source", "deepseek_harness_hook", *raw_args]
    )
    return main(effective_args)
