"""本地工作区（Project）与历史对话只读发现及安全新建工作区管理模块。

完全使用 Python 标准库实现：
1. 读取 `~/.gemini/config/projects/*.json` 获取工作区列表；
2. 以只读 URI（`?mode=ro`）查询桌面端与 CLI 的 `conversation_summaries.db`，
   按 `project_id` 与工作区 URI 聚合去重最近对话；
3. 严格校验目录名称与路径边界后，在 `workspace_base_dir` 下创建新工作区目录
   并生成标准 Antigravity 项目配置文件。
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote, unquote, urlparse

_INVALID_NAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


@dataclass(frozen=True)
class WorkspaceProject:
    """本地已登记的 Antigravity 工作区/项目元数据。"""

    project_id: str
    name: str
    workspace_path: Path | None
    folder_uri: str | None
    source_file: Path


@dataclass(frozen=True)
class ConversationSummaryItem:
    """历史对话摘要条目（用于飞书下拉选择器展示与续聊路由）。"""

    conversation_id: str
    title: str
    project_id: str
    status: str
    last_modified_time: str
    app_data_dir: str


def folder_uri_to_path(uri: str | None) -> Path | None:
    """将 `file:///d%3A/...` 形式的 URI 转换为本地 Path。"""
    if not isinstance(uri, str) or not uri.strip():
        return None
    parsed = urlparse(uri.strip())
    if parsed.scheme != "file":
        return None

    raw_path = unquote(parsed.path or "")
    if not raw_path:
        return None

    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return Path(f"//{parsed.netloc}{raw_path}")

    # Windows `file:///d:/foo` 在 urlparse 后会带前导斜杠 `/d:/foo`
    if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    return Path(raw_path)


def path_to_folder_uri(path: Path) -> str:
    """将本地目录转换为 Antigravity 兼容的 `file:///d%3A/...` URI 格式。"""
    resolved = path.expanduser().resolve()
    posix = resolved.as_posix()
    if len(posix) >= 2 and posix[1] == ":" and posix[0].isalpha():
        drive = posix[0].lower()
        rest = quote(posix[2:], safe="/-_.~")
        return f"file:///{drive}%3A{rest}"
    encoded = quote(posix, safe="/-_.~")
    return f"file://{encoded}"


def _extract_resource_folder_uri(item: Any) -> str | None:
    """从 projectResources.resources 单项提取 folderUri。

    兼容顶层 `{"folderUri": "..."}` 以及 Antigravity 多根/Git 工作区常用的
    `{"gitFolder": {"folderUri": "..."}}` 和 `{"folder": {"folderUri": "..."}}` 结构。
    """
    if not isinstance(item, dict):
        return None
    top_uri = item.get("folderUri")
    if isinstance(top_uri, str) and top_uri.strip():
        return top_uri.strip()
    for key in ("gitFolder", "folder"):
        nested = item.get(key)
        if isinstance(nested, dict):
            nested_uri = nested.get("folderUri")
            if isinstance(nested_uri, str) and nested_uri.strip():
                return nested_uri.strip()
    return None


def _resolve_primary_project_resource(resources: Any) -> tuple[str | None, Path | None]:
    """从 projectResources.resources 列表中解析主工作区 URI 与本地路径。

    优先选取首个本地实际存在的目录（避免失效条目抢占主工作区）；
    若无现存目录，则回退为首个合法的 file:// URI 解析结果以保持兼容。
    """
    if not isinstance(resources, list):
        return None, None
    fallback: tuple[str, Path] | None = None
    for item in resources:
        uri_val = _extract_resource_folder_uri(item)
        if not uri_val:
            continue
        parsed_path = folder_uri_to_path(uri_val)
        if parsed_path is None:
            continue
        if fallback is None:
            fallback = (uri_val, parsed_path)
        if parsed_path.is_dir():
            return uri_val, parsed_path
    return fallback if fallback is not None else (None, None)


def validate_workspace_name(name: str) -> str:
    """校验新建工作区名称，严防路径穿越、控制字符及 Windows 保留设备名。"""
    if not isinstance(name, str):
        raise ValueError("工作区名称必须为字符串")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("工作区名称不能为空")
    if len(cleaned) > 64:
        raise ValueError("工作区名称长度不能超过 64 个字符")
    if cleaned.startswith(".") or ".." in cleaned:
        raise ValueError("工作区名称不能以 '.' 开头或包含 '..'")
    if cleaned.endswith("."):
        raise ValueError("工作区名称不能以 '.' 结尾")
    if _INVALID_NAME_CHARS_RE.search(cleaned):
        raise ValueError("工作区名称包含非法路径字符（如 \\ / : * ? \" < > |）")

    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"工作区名称不能使用系统保留名: {cleaned!r}")
    return cleaned


class WorkspaceRegistry:
    """本地工作区扫描、历史对话只读查询与安全新建工作区管理服务。"""

    def __init__(
        self,
        *,
        workspace_base_dir: Path,
        projects_dir: Path,
        conversation_db_paths: Sequence[Path] = (),
    ) -> None:
        self._workspace_base_dir = workspace_base_dir.expanduser()
        self._projects_dir = projects_dir.expanduser()
        self._conversation_db_paths = tuple(p.expanduser() for p in conversation_db_paths)

    @property
    def workspace_base_dir(self) -> Path:
        return self._workspace_base_dir

    @property
    def projects_dir(self) -> Path:
        return self._projects_dir

    def _collect_project_activity(self) -> dict[str, str]:
        """统计各 project_id 最近一次对话更新时间（只读，单库损坏自动跳过）。"""
        latest_by_project: dict[str, str] = {}
        for db_path in self._conversation_db_paths:
            if not db_path.is_file():
                continue
            try:
                con = sqlite3.connect(
                    f"{db_path.absolute().as_uri()}?mode=ro",
                    uri=True,
                    timeout=2.0,
                )
                try:
                    rows = con.execute(
                        """
                        SELECT project_id, MAX(last_modified_time)
                        FROM conversation_summaries
                        WHERE parent_conversation_id = '' AND project_id != ''
                        GROUP BY project_id
                        """
                    ).fetchall()
                finally:
                    con.close()
            except sqlite3.Error:
                continue

            for pid, ts in rows:
                if not isinstance(pid, str) or not pid or not isinstance(ts, str):
                    continue
                prev = latest_by_project.get(pid, "")
                if ts > prev:
                    latest_by_project[pid] = ts
        return latest_by_project

    def _scan_all_projects(self) -> list[WorkspaceProject]:
        if not self._projects_dir.is_dir():
            return []

        projects: list[WorkspaceProject] = []
        for file_path in sorted(self._projects_dir.glob("*.json")):
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue

            pid = str(data.get("id") or file_path.stem).strip()
            name = str(data.get("name") or pid).strip()
            if not pid:
                continue

            project_resources = data.get("projectResources")
            resources = (
                project_resources.get("resources")
                if isinstance(project_resources, dict)
                else None
            )
            folder_uri, workspace_path = _resolve_primary_project_resource(resources)

            projects.append(
                WorkspaceProject(
                    project_id=pid,
                    name=name or pid,
                    workspace_path=workspace_path,
                    folder_uri=folder_uri,
                    source_file=file_path,
                )
            )
        return projects

    def list_projects(self, *, limit: int = 30) -> list[WorkspaceProject]:
        """列出可用本地工作区（优先过滤含有效目录路径的项目并按最近活跃排序）。"""
        all_projects = self._scan_all_projects()
        with_dir = [p for p in all_projects if p.workspace_path is not None]
        candidates = with_dir if with_dir else all_projects

        activity = self._collect_project_activity()
        candidates.sort(
            key=lambda p: (
                activity.get(p.project_id, ""),
                p.name.lower(),
            ),
            reverse=True,
        )
        return candidates[: max(1, limit)]

    def get_project(self, project_id: str) -> WorkspaceProject | None:
        """按 project_id 查找工作区详情。"""
        target_id = (project_id or "").strip()
        if not target_id:
            return None
        for proj in self._scan_all_projects():
            if proj.project_id == target_id:
                return proj
        return None

    def find_project_by_path(
        self, workspace_path: Path | str | None
    ) -> WorkspaceProject | None:
        """按本地工作区目录路径反查已登记的 Antigravity 项目元数据。"""
        if workspace_path is None:
            return None
        raw = str(workspace_path).strip()
        if not raw:
            return None
        try:
            target = Path(raw).expanduser().resolve()
        except OSError:
            return None

        for proj in self._scan_all_projects():
            if proj.workspace_path is None:
                continue
            try:
                proj_resolved = proj.workspace_path.expanduser().resolve()
            except OSError:
                continue
            if proj_resolved == target:
                return proj
        return None

    def find_conversation_context(
        self, conversation_id: str
    ) -> tuple[str | None, str | None, Path | None]:
        """按 conversation_id 只读反查所属 project_id、标题与工作区目录。"""
        cid = (conversation_id or "").strip()
        if not cid:
            return None, None, None

        best_ts = ""
        best_pid: str | None = None
        best_title: str | None = None
        best_ws: Path | None = None

        for db_path in self._conversation_db_paths:
            if not db_path.is_file():
                continue
            try:
                con = sqlite3.connect(
                    f"{db_path.absolute().as_uri()}?mode=ro",
                    uri=True,
                    timeout=2.0,
                )
                try:
                    row = con.execute(
                        """
                        SELECT title, preview, project_id, last_modified_time, workspace_uris
                        FROM conversation_summaries
                        WHERE conversation_id = ?
                        LIMIT 1
                        """,
                        (cid,),
                    ).fetchone()
                finally:
                    con.close()
            except sqlite3.Error:
                continue

            if row is None:
                continue
            title, preview, row_pid, ts, uris_raw = row
            ts_str = str(ts or "")
            if best_ts and ts_str < best_ts:
                continue

            parsed_ws: Path | None = None
            if isinstance(uris_raw, str) and uris_raw.strip():
                try:
                    uris = json.loads(uris_raw)
                except json.JSONDecodeError:
                    uris = []
                if isinstance(uris, list):
                    for u in uris:
                        p = folder_uri_to_path(u if isinstance(u, str) else None)
                        if p is not None and p.is_dir():
                            parsed_ws = p
                            break

            raw_title = (title or "").strip() if isinstance(title, str) else ""
            raw_preview = (preview or "").strip() if isinstance(preview, str) else ""
            display_title = re.sub(r"\s+", " ", raw_title or raw_preview).strip()
            if len(display_title) > 48:
                display_title = display_title[:45] + "..."

            best_ts = ts_str
            best_pid = str(row_pid).strip() if isinstance(row_pid, str) and row_pid.strip() else None
            best_title = display_title or None
            best_ws = parsed_ws

        return best_pid, best_title, best_ws

    def list_conversations(
        self,
        project_id: str,
        *,
        limit: int = 15,
        workspace_path: Path | None = None,
    ) -> list[ConversationSummaryItem]:
        """按项目 ID 只读查询最近历史对话列表（多库聚合去重并按更新时间倒序）。"""
        target_pid = (project_id or "").strip()
        if not target_pid:
            return []

        target_uri = path_to_folder_uri(workspace_path) if workspace_path else None
        merged: dict[str, ConversationSummaryItem] = {}

        for db_path in self._conversation_db_paths:
            if not db_path.is_file():
                continue
            try:
                con = sqlite3.connect(
                    f"{db_path.absolute().as_uri()}?mode=ro",
                    uri=True,
                    timeout=2.0,
                )
                try:
                    if target_uri:
                        rows = con.execute(
                            """
                            SELECT conversation_id, title, preview, project_id,
                                   status, last_modified_time, app_data_dir, workspace_uris
                            FROM conversation_summaries
                            WHERE parent_conversation_id = ''
                              AND (project_id = ? OR workspace_uris LIKE ?)
                            ORDER BY last_modified_time DESC
                            LIMIT ?
                            """,
                            (target_pid, f"%{target_uri}%", max(limit * 3, 30)),
                        ).fetchall()
                    else:
                        rows = con.execute(
                            """
                            SELECT conversation_id, title, preview, project_id,
                                   status, last_modified_time, app_data_dir, workspace_uris
                            FROM conversation_summaries
                            WHERE parent_conversation_id = '' AND project_id = ?
                            ORDER BY last_modified_time DESC
                            LIMIT ?
                            """,
                            (target_pid, max(limit * 3, 30)),
                        ).fetchall()
                finally:
                    con.close()
            except sqlite3.Error:
                continue

            for cid, title, preview, row_pid, status, ts, app_dir, _uris in rows:
                if not isinstance(cid, str) or not cid.strip():
                    continue
                raw_title = (title or "").strip()
                raw_preview = (preview or "").strip()
                display_title = raw_title or raw_preview or f"对话 {cid[:8]}"
                display_title = re.sub(r"\s+", " ", display_title).strip()
                if len(display_title) > 48:
                    display_title = display_title[:45] + "..."

                item = ConversationSummaryItem(
                    conversation_id=cid.strip(),
                    title=display_title,
                    project_id=str(row_pid or target_pid),
                    status=str(status or ""),
                    last_modified_time=str(ts or ""),
                    app_data_dir=str(app_dir or ""),
                )
                prev = merged.get(item.conversation_id)
                if prev is None or item.last_modified_time > prev.last_modified_time or (
                    item.last_modified_time == prev.last_modified_time
                    and not prev.title
                    and bool(item.title)
                ):
                    merged[item.conversation_id] = item

        ordered = sorted(
            merged.values(),
            key=lambda x: x.last_modified_time,
            reverse=True,
        )
        return ordered[: max(1, limit)]

    def create_workspace(self, name: str) -> WorkspaceProject:
        """在 workspace_base_dir 下安全创建新工作区目录并登记 Antigravity 项目 JSON。"""
        clean_name = validate_workspace_name(name)
        base_dir = self._workspace_base_dir.expanduser().resolve()
        target_dir = (base_dir / clean_name).resolve()

        # 严格校验目录边界，杜绝任何路径穿越或符号链接逃逸
        if target_dir.parent != base_dir or not target_dir.is_relative_to(base_dir):
            raise ValueError("目标工作区路径越界，已拒绝创建")

        if target_dir.exists():
            raise ValueError(f"目标工作区目录已存在: {clean_name}")

        existing_projects = self._scan_all_projects()
        if any(p.name.lower() == clean_name.lower() for p in existing_projects):
            raise ValueError(f"已存在同名工作区配置: {clean_name}")

        base_dir.mkdir(parents=True, exist_ok=True)
        target_dir.mkdir(parents=False, exist_ok=False)
        self._projects_dir.mkdir(parents=True, exist_ok=True)

        project_id = str(uuid.uuid4())
        folder_uri = path_to_folder_uri(target_dir)
        project_doc = {
            "id": project_id,
            "name": clean_name,
            "projectResources": {
                "resources": [
                    {
                        "folderUri": folder_uri,
                    }
                ]
            },
            "permissionGrants": {
                "v2Migrated": True,
            },
            "settings": {},
            "isWorkspaceOnly": False,
        }
        project_file = self._projects_dir / f"{project_id}.json"
        project_file.write_text(
            json.dumps(project_doc, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        return WorkspaceProject(
            project_id=project_id,
            name=clean_name,
            workspace_path=target_dir,
            folder_uri=folder_uri,
            source_file=project_file,
        )
