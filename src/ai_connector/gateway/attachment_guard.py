"""本地附件安全拦截与路径越界防御模块。

在任何本地图片或文件被上传到飞书等第三方通道前，统一执行：
1. `blind` 隐私模式强拦截；
2. 敏感文件名、私钥后缀及敏感系统/凭据目录黑名单校验（含软链真实路径二次校验）；
3. `allowed_roots` 目录白名单防越界校验；
4. 文件存在性、0 字节空文件与飞书平台体积上限（图片 10 MiB / 文件 30 MiB）校验。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from ai_connector.gateway.sanitizer import (
    PRIVACY_MODE_BLIND,
    redact_secrets,
)

IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".tiff", ".tif"}
)
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_FILE_BYTES = 30 * 1024 * 1024   # 30 MiB
MAX_ATTACHMENTS_PER_BATCH = 5

_SENSITIVE_FILENAMES = frozenset(
    {
        ".env",
        "config.toml",
        "gateway.token",
        "state.db",
        "state.db-wal",
        "state.db-shm",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials.json",
        ".credentials.json",
        ".credentials.yaml",
        ".credentials.yml",
        "credentials.yaml",
        "credentials.yml",
        "auth.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".git-credentials",
    }
)
_SENSITIVE_EXTENSIONS = frozenset(
    {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk", ".kdbx"}
)
_SENSITIVE_DIR_PARTS = frozenset(
    {".ai-connector", ".ssh", ".aws", ".gnupg", ".kube", ".dsh", ".codex", ".claude"}
)
_POSIX_SENSITIVE_PREFIXES = ("/etc", "/proc", "/sys")


@dataclass(frozen=True)
class ValidatedAttachment:
    """通过安全审计、可安全推送至移动通道的本地附件描述。"""

    path: Path
    display_name: str
    kind: str  # "image" | "file"
    size_bytes: int
    caption: str | None = None


@dataclass(frozen=True)
class RejectedAttachment:
    """被安全策略或规格限制拦截的附件审计记录。"""

    raw_path: str
    display_name: str
    reason_code: str
    reason: str


@dataclass(frozen=True)
class AttachmentAuditResult:
    """批量附件安全审计结果。"""

    accepted: tuple[ValidatedAttachment, ...]
    rejected: tuple[RejectedAttachment, ...]


def _is_sensitive_path(candidate: Path) -> bool:
    """检查路径是否命中敏感文件名、密钥后缀或敏感系统/凭据目录。"""
    name_lower = candidate.name.lower().rstrip(" .")
    if os.name == "nt" and (candidate.drive.startswith("\\\\") or ":" in candidate.name):
        return True
    if name_lower in _SENSITIVE_FILENAMES or name_lower.startswith(".env."):
        return True
    if Path(name_lower).suffix in _SENSITIVE_EXTENSIONS:
        return True

    parts_lower = [part.lower() for part in candidate.parts]
    if any(part in _SENSITIVE_DIR_PARTS for part in parts_lower):
        return True

    if (".gemini", "config") in zip(parts_lower, parts_lower[1:]):
        return True

    norm_posix = candidate.as_posix().lower()
    for prefix in _POSIX_SENSITIVE_PREFIXES:
        if norm_posix == prefix or norm_posix.startswith(prefix + "/"):
            return True

    if os.name == "nt" or (len(norm_posix) >= 3 and norm_posix[1:3] == ":/"):
        # 拦截 Windows 系统目录（如 C:\Windows）
        if len(parts_lower) >= 2 and parts_lower[1] == "windows":
            return True
    return False


def _resolve_allowed_roots(
    allowed_roots: Sequence[str | Path] | None,
) -> list[Path]:
    roots: list[Path] = []
    if not allowed_roots:
        return roots
    for item in allowed_roots:
        raw = str(item or "").strip()
        if not raw:
            continue
        try:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute() or candidate.drive.startswith("\\\\"):
                continue
            resolved = candidate.resolve(strict=True)
            if not resolved.is_dir():
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _parse_raw_attachment(item: Any) -> tuple[str, str, str | None] | None:
    if isinstance(item, (str, Path)):
        raw_path = str(item).strip()
        return (raw_path, "auto", None) if raw_path else None
    if isinstance(item, dict):
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            return None
        raw_kind = str(item.get("kind") or "auto").strip().lower()
        kind_hint = raw_kind if raw_kind in {"auto", "image", "file"} else "auto"
        raw_caption = item.get("caption")
        caption = (
            redact_secrets(str(raw_caption).strip())[:200]
            if isinstance(raw_caption, str) and raw_caption.strip()
            else None
        )
        return raw_path, kind_hint, caption
    return None


def _safe_display_name(raw_path: str) -> str:
    leaf = raw_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    cleaned = redact_secrets(leaf).strip()
    return cleaned or "<unnamed>"


def validate_attachments(
    raw_items: Sequence[Any],
    *,
    privacy_mode: str,
    allowed_roots: Sequence[str | Path] | None = None,
    trusted_roots: Sequence[Path] | None = None,
    max_items: int = MAX_ATTACHMENTS_PER_BATCH,
) -> AttachmentAuditResult:
    """对候选附件列表执行隐私模式、敏感文件、目录越界、体积与数量安全审计。"""
    accepted: list[ValidatedAttachment] = []
    rejected: list[RejectedAttachment] = []
    seen_resolved: set[Path] = set()
    resolved_roots = _resolve_allowed_roots(allowed_roots)
    if trusted_roots is not None:
        # 客户端只能缩小网关授权范围，空集合不代表无限制。
        trusted = _resolve_allowed_roots(trusted_roots)
        resolved_roots = [
            root for root in resolved_roots
            if any(root.is_relative_to(base) for base in trusted)
        ]
    effective_max = max(1, int(max_items))

    for item in raw_items:
        parsed = _parse_raw_attachment(item)
        if parsed is None:
            continue
        raw_path, kind_hint, caption = parsed
        display_name = _safe_display_name(raw_path)

        # 1. blind 隐私模式严禁任何本地文件/图片外发
        if privacy_mode == PRIVACY_MODE_BLIND:
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="blind_mode_blocked",
                    reason="blind 隐私模式禁止上传本地图片或文件到外部通道",
                )
            )
            continue

        # 2. 对输入路径先做一次静态敏感黑名单检测（防止敏感文件名通过报错探测）
        try:
            raw_candidate = Path(raw_path).expanduser()
        except RuntimeError:
            rejected.append(RejectedAttachment(
                raw_path, display_name, "file_not_found", "无法解析用户目录",
            ))
            continue
        if _is_sensitive_path(raw_candidate):
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="sensitive_file_blocked",
                    reason=f"命中敏感文件或凭据目录黑名单，已禁止外传: {display_name}",
                )
            )
            continue

        if not resolved_roots:
            rejected.append(RejectedAttachment(
                raw_path, display_name, "outside_allowed_root", "未提供有效的工作区目录",
            ))
            continue

        # 相对路径仅在允许根目录下定位
        target_candidate = raw_candidate
        if not raw_candidate.is_absolute():
            for root in resolved_roots:
                joined = root / raw_candidate
                if joined.exists():
                    target_candidate = joined
                    break
            else:
                target_candidate = resolved_roots[0] / raw_candidate

        # 3. 文件存在性与常规文件校验
        try:
            resolved = target_candidate.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="file_not_found",
                    reason=f"文件不存在或无法访问: {display_name}",
                )
            )
            continue

        if not resolved.is_file():
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="not_a_file",
                    reason=f"目标不是常规文件: {display_name}",
                )
            )
            continue

        # 4. allowed_roots 白名单防越界校验
        if not any(resolved.is_relative_to(root) for root in resolved_roots):
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="outside_allowed_root",
                    reason=f"文件位于允许的工作区目录之外，已拒绝越界读取: {display_name}",
                )
            )
            continue

        # 5. 对 resolve() 后的真实路径二次校验敏感黑名单（防软链接绕过）
        if _is_sensitive_path(resolved):
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="sensitive_file_blocked",
                    reason=f"目标真实路径命中敏感文件黑名单，已禁止外传: {display_name}",
                )
            )
            continue

        # 6. 去重（同一真实文件不重复上传）
        if resolved in seen_resolved:
            continue

        # 7. 文件大小与媒体类型校验
        try:
            size_bytes = resolved.stat().st_size
        except OSError:
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="file_not_found",
                    reason=f"无法读取文件大小: {display_name}",
                )
            )
            continue

        if size_bytes <= 0:
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="empty_file",
                    reason=f"不允许上传 0 字节空文件: {display_name}",
                )
            )
            continue

        ext = resolved.suffix.lower()
        is_image = (ext in IMAGE_EXTENSIONS and kind_hint != "file") or (
            kind_hint == "image" and ext in IMAGE_EXTENSIONS
        )
        effective_kind = "image" if is_image else "file"

        if effective_kind == "image" and size_bytes > MAX_IMAGE_BYTES:
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="image_too_large",
                    reason=f"图片大小超过 10 MiB 上限: {display_name}",
                )
            )
            continue

        if effective_kind == "file" and size_bytes > MAX_FILE_BYTES:
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="file_too_large",
                    reason=f"文件大小超过 30 MiB 上限: {display_name}",
                )
            )
            continue

        # 8. 批次数量上限拦截
        if len(accepted) >= effective_max:
            rejected.append(
                RejectedAttachment(
                    raw_path=raw_path,
                    display_name=display_name,
                    reason_code="too_many_attachments",
                    reason=f"超出单次最多 {effective_max} 个附件限制，已跳过: {display_name}",
                )
            )
            continue

        seen_resolved.add(resolved)
        accepted.append(
            ValidatedAttachment(
                path=resolved,
                display_name=display_name,
                kind=effective_kind,
                size_bytes=size_bytes,
                caption=caption,
            )
        )

    return AttachmentAuditResult(
        accepted=tuple(accepted),
        rejected=tuple(rejected),
    )
