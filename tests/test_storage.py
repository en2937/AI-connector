"""SQLite 审批与事件流水持久化层及 Fail-Closed 事务单元测试。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_connector.jcs import compute_approval_plan_hash
from ai_connector.storage import (
    ApprovalAlreadyDecidedError,
    ApprovalNotFoundError,
    DuplicateRecordError,
    SQLiteStorage,
)


def _sample_request(
    *,
    request_id: str = "req-100",
    session_id: str = "sess-lab-1",
    tool_name: str = "Bash",
    tool_input: dict | None = None,
    timeout_seconds: int = 300,
    voice_brief: str = "实验室 GPU 删除命令，是否批准执行？",
) -> dict:
    ti = tool_input or {"command": "rm -rf checkpoints/tmp_01"}
    plan_hash = compute_approval_plan_hash(
        session_id=session_id,
        tool_name=tool_name,
        tool_input=ti,
    )
    return {
        "request_id": request_id,
        "session_id": session_id,
        "source": "claude_code_hook",
        "tool_name": tool_name,
        "tool_input": ti,
        "plan_hash": plan_hash,
        "risk_level": "L3",
        "timeout_seconds": timeout_seconds,
        "fail_closed": True,
        "voice_brief": voice_brief,
        "context": {"cwd": "/home/lab/exp"},
    }


def test_sqlite_wal_and_idempotent_init(tmp_db_path: Path) -> None:
    """验证文件型数据库启用 WAL 模式且多次 initialize 幂等。"""
    with SQLiteStorage(tmp_db_path) as storage:
        storage.initialize()
        row = storage._conn.execute("PRAGMA journal_mode;").fetchone()
        assert row[0].lower() == "wal"
        ver = storage._conn.execute("SELECT version FROM schema_migrations").fetchall()
        assert [r[0] for r in ver] == [1]


def test_approval_allow_and_deny_lifecycle(tmp_db_path: Path) -> None:
    """验证审批请求创建、允许决策、防重放及历史查询。"""
    t0 = datetime(2026, 12, 14, 11, 0, 0, tzinfo=timezone.utc)
    req_data = _sample_request(request_id="req-allow-1")

    with SQLiteStorage(tmp_db_path) as storage:
        rec = storage.create_approval_request(req_data, now_utc=t0)
        assert rec.status == "pending"
        assert rec.fail_closed is True

        sess = storage.get_session("sess-lab-1")
        assert sess is not None
        assert sess.current_state == "NeedApproval"

        assert len(storage.list_pending_approvals()) == 1

        # 重复 request_id 必须拒绝
        with pytest.raises(DuplicateRecordError):
            storage.create_approval_request(req_data, now_utc=t0)

        dec = storage.record_approval_decision(
            {
                "request_id": "req-allow-1",
                "plan_hash": req_data["plan_hash"],
                "behavior": "allow",
                "reason_code": "human_approved",
                "decided_by": "human_mobile",
                "fail_closed_triggered": False,
                "selected_option": "确认执行",
            },
            now_utc=t0 + timedelta(seconds=30),
        )
        assert dec.behavior == "allow"
        assert dec.fail_closed_triggered is False

        loaded = storage.get_approval("req-allow-1")
        assert loaded is not None
        assert loaded.request.status == "approved"
        assert loaded.decision is not None
        assert loaded.decision.selected_option == "确认执行"

        sess_after = storage.get_session("sess-lab-1")
        assert sess_after is not None
        assert sess_after.current_state == "Running"

        # 禁止对已终结请求二次决策
        with pytest.raises(ApprovalAlreadyDecidedError):
            storage.record_approval_decision(
                {
                    "request_id": "req-allow-1",
                    "plan_hash": req_data["plan_hash"],
                    "behavior": "deny",
                    "reason_code": "human_denied",
                    "decided_by": "human_cli",
                    "fail_closed_triggered": False,
                },
                now_utc=t0 + timedelta(seconds=40),
            )


def test_plan_hash_mismatch_forces_fail_closed(tmp_db_path: Path) -> None:
    """即使客户端传入 allow，只要 PlanHash 不匹配必须强制 Fail-Closed 拒绝。"""
    t0 = datetime(2026, 12, 14, 11, 0, 0, tzinfo=timezone.utc)
    req_data = _sample_request(request_id="req-mismatch-1")

    with SQLiteStorage(tmp_db_path) as storage:
        storage.create_approval_request(req_data, now_utc=t0)
        tampered_hash = "sha256:" + ("f" * 64)

        dec = storage.record_approval_decision(
            {
                "request_id": "req-mismatch-1",
                "plan_hash": tampered_hash,
                "behavior": "allow",
                "reason_code": "human_approved",
                "decided_by": "human_mobile",
                "fail_closed_triggered": False,
            },
            now_utc=t0 + timedelta(seconds=5),
        )
        assert dec.behavior == "deny"
        assert dec.reason_code == "plan_hash_mismatch_fail_closed"
        assert dec.decided_by == "fail_closed_guard"
        assert dec.fail_closed_triggered is True
        assert dec.plan_hash == req_data["plan_hash"]

        loaded = storage.get_approval("req-mismatch-1")
        assert loaded is not None and loaded.request.status == "failed_closed"
        sess = storage.get_session("sess-lab-1")
        assert sess is not None and sess.current_state == "Error"


def test_late_allow_after_timeout_forces_fail_closed(tmp_db_path: Path) -> None:
    """超过超时窗口后到达的 allow 决策必须被强转为 timeout_fail_closed。"""
    t0 = datetime(2026, 12, 14, 11, 0, 0, tzinfo=timezone.utc)
    req_data = _sample_request(request_id="req-late-1", timeout_seconds=60)

    with SQLiteStorage(tmp_db_path) as storage:
        storage.create_approval_request(req_data, now_utc=t0)
        dec = storage.record_approval_decision(
            {
                "request_id": "req-late-1",
                "plan_hash": req_data["plan_hash"],
                "behavior": "allow",
                "reason_code": "human_approved",
                "decided_by": "human_mobile",
                "fail_closed_triggered": False,
            },
            now_utc=t0 + timedelta(seconds=61),
        )
        assert dec.behavior == "deny"
        assert dec.reason_code == "timeout_fail_closed"
        assert dec.decided_by == "timeout_guard"
        assert dec.fail_closed_triggered is True

        loaded = storage.get_approval("req-late-1")
        assert loaded is not None and loaded.request.status == "expired"


def test_expire_and_relay_disconnect_batch_fail_closed(tmp_db_path: Path) -> None:
    """验证批量超时扫描与中继断联 Fail-Closed 清理。"""
    t0 = datetime(2026, 12, 14, 11, 0, 0, tzinfo=timezone.utc)
    r1 = _sample_request(request_id="req-b1", session_id="sess-1", timeout_seconds=30)
    r2 = _sample_request(request_id="req-b2", session_id="sess-2", timeout_seconds=300)

    with SQLiteStorage(tmp_db_path) as storage:
        storage.create_approval_request(r1, now_utc=t0)
        storage.create_approval_request(r2, now_utc=t0)

        expired = storage.expire_pending_approvals(now_utc=t0 + timedelta(seconds=60))
        assert [d.request_id for d in expired] == ["req-b1"]
        assert expired[0].reason_code == "timeout_fail_closed"

        # 剩余 r2 因中继断联统一 Fail-Closed
        disconnected = storage.fail_close_pending_approvals(
            now_utc=t0 + timedelta(seconds=65)
        )
        assert [d.request_id for d in disconnected] == ["req-b2"]
        assert disconnected[0].reason_code == "relay_disconnected_fail_closed"
        assert disconnected[0].behavior == "deny"
        assert storage.list_pending_approvals() == []


def test_events_logging_and_filtering(tmp_db_path: Path) -> None:
    """验证事件通知流水写入、按 session/state 过滤与会话状态同步。"""
    t0 = datetime(2026, 12, 14, 11, 0, 0, tzinfo=timezone.utc)
    with SQLiteStorage(tmp_db_path) as storage:
        storage.append_event(
            {
                "event_id": "evt-1",
                "session_id": "sess-train-01",
                "source": "cli_probe",
                "event_type": "session_started",
                "state": "Running",
                "severity": "info",
                "voice_brief": "训练任务已启动。",
                "metrics": {"gpu": 0},
            },
            now_utc=t0,
        )
        storage.append_event(
            {
                "event_id": "evt-2",
                "session_id": "sess-train-01",
                "source": "cli_probe",
                "event_type": "gpu_oom",
                "state": "Error",
                "severity": "critical",
                "voice_brief": "A100 显存溢出，已截获日志。",
                "summary": "CUDA out of memory at step 400",
                "metrics": {"step": 400},
            },
            now_utc=t0 + timedelta(seconds=10),
        )

        all_evts = storage.list_events(session_id="sess-train-01")
        assert [e.event_id for e in all_evts] == ["evt-2", "evt-1"]

        err_evts = storage.list_events(state="Error")
        assert len(err_evts) == 1
        assert err_evts[0].metrics == {"step": 400}

        sess = storage.get_session("sess-train-01")
        assert sess is not None
        assert sess.current_state == "Error"
        assert sess.last_voice_brief == "A100 显存溢出，已截获日志。"


def test_missing_approval_and_sql_check_constraints(tmp_db_path: Path) -> None:
    """验证不存在请求报错与 SQLite 表级 CHECK 安全防线。"""
    with SQLiteStorage(tmp_db_path) as storage:
        with pytest.raises(ApprovalNotFoundError):
            storage.record_approval_decision(
                {
                    "request_id": "not-exist",
                    "plan_hash": "sha256:" + ("a" * 64),
                    "behavior": "deny",
                    "reason_code": "human_denied",
                    "decided_by": "human_cli",
                    "fail_closed_triggered": False,
                }
            )

        # 绕过 Python API 直接向 SQLite 写入违反安全约束的记录，必须被 DB 级 CHECK 拦下
        with pytest.raises(sqlite3.IntegrityError):
            storage._conn.execute(
                """
                INSERT INTO approval_requests (
                    request_id, session_id, source, tool_name, tool_input_json,
                    plan_hash, risk_level, status, voice_brief, context_json,
                    timeout_seconds, fail_closed, created_at, expires_at, expires_at_ms
                ) VALUES (
                    'raw-bad', 's1', 'cli_probe', 'Bash', '{}',
                    'sha256:aaaa', 'L3', 'pending', NULL, '{}',
                    60, 0, '2026-12-14T11:00:00Z', '2026-12-14T11:01:00Z', 1000
                )
                """
            )

        req_data = _sample_request(request_id="req-sql-check")
        storage.create_approval_request(req_data)
        with pytest.raises(sqlite3.IntegrityError):
            storage._conn.execute(
                """
                INSERT INTO approval_decisions (
                    decision_id, request_id, session_id, plan_hash, behavior,
                    reason_code, decided_by, fail_closed_triggered, decided_at
                ) VALUES (
                    'dec-bad', 'req-sql-check', 'sess-lab-1', ?, 'allow',
                    'timeout_fail_closed', 'timeout_guard', 1, '2026-12-14T11:05:00Z'
                )
                """,
                (req_data["plan_hash"],),
            )


def test_feishu_card_sessions_harness_migration_and_roundtrip(tmp_db_path: Path) -> None:
    """验证旧版缺少 harness 列的 feishu_card_sessions 自动幂等迁移并透传读写。"""
    # 1) 构造旧版表结构（不含 harness 列）并插入一条历史卡片会话
    conn = sqlite3.connect(str(tmp_db_path))
    conn.execute(
        """
        CREATE TABLE feishu_card_sessions (
            message_id TEXT PRIMARY KEY,
            card_kind TEXT NOT NULL,
            project_id TEXT,
            project_name TEXT,
            workspace_path TEXT,
            conversation_id TEXT,
            conversation_title TEXT,
            mode TEXT NOT NULL DEFAULT 'default',
            task_id TEXT,
            operator_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO feishu_card_sessions (
            message_id, card_kind, project_id, project_name, workspace_path,
            conversation_id, conversation_title, mode, task_id,
            operator_id, created_at, updated_at
        ) VALUES (
            'om_legacy_1', 'task_result', 'p1', 'demo', '/ws',
            'conv_1', 'Old Conv', 'default', 't1',
            'ou_1', '2026-12-14T00:00:00Z', '2026-12-14T00:00:00Z'
        )
        """
    )
    conn.commit()
    conn.close()

    # 2) initialize() 应自动 ALTER TABLE 补齐 harness 列，且旧记录默认回填 antigravity
    with SQLiteStorage(tmp_db_path) as storage:
        legacy = storage.get_card_session("om_legacy_1")
        assert legacy is not None
        assert legacy.harness == "antigravity"

        # 3) 写入并读取 deepseek-harness 记录，且再次 initialize() 保持幂等
        saved = storage.upsert_card_session(
            {
                "message_id": "om_dsh_1",
                "card_kind": "task_result",
                "project_id": "p2",
                "project_name": "dsh-ws",
                "workspace_path": "/ws2",
                "conversation_id": "conv_dsh_1",
                "conversation_title": "DSH Conv",
                "mode": "default",
                "task_id": "t2",
                "operator_id": "ou_1",
                "harness": "deepseek-harness",
            }
        )
        assert saved.harness == "deepseek-harness"
        loaded = storage.get_card_session("om_dsh_1")
        assert loaded is not None
        assert loaded.harness == "deepseek-harness"
        storage.initialize()
        assert storage.get_card_session("om_dsh_1").harness == "deepseek-harness"

        # Codex 新表追加后同库仍可读 Antigravity 与 DSH 的旧卡。
        task, _ = storage.create_agent_task({
            "task_id": "task_codex_1", "root_task_id": "task_codex_1", "parent_task_id": None,
            "from_agent": "operator", "to_agent": "codex", "depth": 0, "status": "running",
            "workspace_path": "/ws3", "operator_id": "ou_1", "timeout_seconds": 60,
            "instruction": "Codex 迁移验证",
        })
        thread_id = "01a281ef-15c5-71a3-9046-9f236bead6aa"
        storage.bind_codex_delivery(task.task_id, thread_id)
        assert storage.mark_codex_sent(task.task_id)
        assert not storage.mark_codex_sent(task.task_id)
        storage.initialize()
        assert storage.get_agent_task(task.task_id).session_id == thread_id
        assert storage.get_codex_delivery(task.task_id).phase == "sent"
        assert storage.get_card_session("om_legacy_1").conversation_id == "conv_1"
        assert storage.get_card_session("om_dsh_1").conversation_id == "conv_dsh_1"
