"""安装器共用的命令行格式化与本地文件备份工具。"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Sequence


def detect_repo_dir(explicit: Path | None = None) -> Path | None:
    """识别开发态仓库，隔离安装时优先使用已安装的命令。"""
    if explicit is not None:
        return explicit.expanduser().resolve()
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "pyproject.toml").is_file() and (candidate / "src" / "ai_connector").is_dir():
        return candidate
    return None


def format_command_line(binary: str, prefix_args: Sequence[str], extra_args: Sequence[str]) -> str:
    """为 Hook 命令中含空白的路径和参数加双引号。"""
    tokens = [binary, *prefix_args, *extra_args]
    return " ".join(f'"{tok}"' if any(ch.isspace() for ch in tok) else tok for tok in tokens)


def create_timestamped_backup(target: Path) -> Path:
    """为已存在的文件创建时间戳副本，保留同一秒内的历次备份。"""
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    candidate = target.with_name(f"{target.name}.bak.{stamp}")
    idx = 1
    while candidate.exists():
        candidate = target.with_name(f"{target.name}.bak.{stamp}.{idx}")
        idx += 1
    shutil.copy2(target, candidate)
    return candidate


def write_generated_text(
    target: Path, content: str, *, backup_existing: bool = True
) -> tuple[Path, Path | None]:
    """仅在生成内容变化时备份并写入，重复安装保留原换行符和修改时间。"""
    backup = None
    if target.is_file():
        try:
            existing = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            existing = None
        if existing == content:
            return target, None
        if backup_existing:
            backup = create_timestamped_backup(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target, backup
