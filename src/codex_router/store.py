"""Router SQLite WAL 本地持久存储层（10 张核心表，支持状态、摘要、告警、派发审计、自动修复、定时调度、派发确认提案、高优关注项、语义匹配缓存与候选 TODO）。

并发设计：
- 启用 WAL 模式与 5000ms busy_timeout，支持常驻 Daemon 写入与 MCP Server 进程并发读写，
  避免额外引入自研 IPC 进程通信复杂度。
- 严格执行“人工标题优先”：一旦检测到用户手动命名（user_manual），永久锁定不再被自动标题覆盖。
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from codex_router.extractor import infer_project_name

SCHEMA_VERSION = "1.10"

# 属于会话异常类的 P0/P1 事件类型（含早期 v1.1 历史遗留的 subagent_retry_loop），
# 用于在会话恢复健康或正常完成后自动消解陈旧告警，同时不影响里程碑、滞留提醒与高优 TODO 事件。
ANOMALY_EVENT_TYPES: tuple[str, ...] = (
    "hard_error",
    "retry_loop",
    "human_block_timeout",
    "silent_hang",
    "subagent_retry_loop",
)

# v1.6 增量迁移列定义（面向已存在的 v1.5 SQLite 数据库自动补列，不破坏历史数据）
MANAGED_SESSIONS_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("followup_status", "TEXT"),
    ("completed_turn_id", "TEXT"),
    ("completed_at", "INTEGER"),
    ("read_at", "INTEGER"),
    ("followup_suppressed_turn_id", "TEXT"),
    ("followup_suppressed_forever", "INTEGER NOT NULL DEFAULT 0"),
    ("unread_reminder_count", "INTEGER NOT NULL DEFAULT 0"),
    ("unread_last_reminded_at", "INTEGER"),
    ("read_idle_reminder_count", "INTEGER NOT NULL DEFAULT 0"),
    ("read_idle_last_reminded_at", "INTEGER"),
)

# v1.10 增量迁移列定义（为历史 v1.9 的 priority_focuses 幂等补齐 scope 列，默认 topic 语义匹配）
PRIORITY_FOCUSES_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("scope", "TEXT NOT NULL DEFAULT 'topic'"),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS router_meta (
    key                TEXT PRIMARY KEY,
    value              TEXT NOT NULL,
    updated_at         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS managed_sessions (
    thread_id          TEXT PRIMARY KEY,
    parent_thread_id   TEXT,
    name               TEXT,
    display_title      TEXT,
    title_source       TEXT NOT NULL DEFAULT 'unknown',
    cwd                TEXT,
    git_branch         TEXT,
    source_kind        TEXT,
    status             TEXT NOT NULL,
    active_flags_json  TEXT NOT NULL DEFAULT '[]',
    active_turn_id     TEXT,
    has_unread         INTEGER NOT NULL DEFAULT 0,
    last_activity_at   INTEGER NOT NULL,
    waiting_since_at   INTEGER,
    consecutive_fails  INTEGER NOT NULL DEFAULT 0,
    last_seen_item_id  TEXT,
    facts_json         TEXT NOT NULL DEFAULT '{}',
    bootstrap_done     INTEGER NOT NULL DEFAULT 0,
    summary_mission    TEXT,
    summary_progress   TEXT,
    summary_detail     TEXT,
    summary_blocker    TEXT,
    summary_next       TEXT,
    summary_glossary   TEXT NOT NULL DEFAULT '{}',
    summary_updated_at INTEGER,
    muted_until        INTEGER,
    followup_status              TEXT,
    completed_turn_id            TEXT,
    completed_at                 INTEGER,
    read_at                      INTEGER,
    followup_suppressed_turn_id  TEXT,
    followup_suppressed_forever  INTEGER NOT NULL DEFAULT 0,
    unread_reminder_count        INTEGER NOT NULL DEFAULT 0,
    unread_last_reminded_at      INTEGER,
    read_idle_reminder_count     INTEGER NOT NULL DEFAULT 0,
    read_idle_last_reminded_at   INTEGER,
    updated_at         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_managed_parent ON managed_sessions(parent_thread_id);
CREATE INDEX IF NOT EXISTS idx_managed_status ON managed_sessions(status, last_activity_at DESC);

CREATE TABLE IF NOT EXISTS session_events (
    event_id           TEXT PRIMARY KEY,
    thread_id          TEXT NOT NULL,
    severity           TEXT NOT NULL,
    event_type         TEXT NOT NULL,
    dedup_key          TEXT NOT NULL,
    payload_json       TEXT NOT NULL,
    state              TEXT NOT NULL,
    created_at         INTEGER NOT NULL,
    pushed_at          INTEGER
);

CREATE INDEX IF NOT EXISTS idx_events_dedup ON session_events(dedup_key, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_state ON session_events(state, created_at DESC);

CREATE TABLE IF NOT EXISTS dispatch_audit (
    dispatch_id        TEXT PRIMARY KEY,
    source_turn_id     TEXT,
    target_thread_id   TEXT NOT NULL,
    strategy           TEXT NOT NULL,
    confirmation_mode  TEXT NOT NULL,
    result_thread_id   TEXT,
    result_turn_id     TEXT,
    worktree_path      TEXT,
    status             TEXT NOT NULL,
    detail_json        TEXT NOT NULL DEFAULT '{}',
    created_at         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS session_recovery (
    thread_id              TEXT PRIMARY KEY,
    error_class            TEXT NOT NULL,
    attempts               INTEGER NOT NULL DEFAULT 0,
    chain_attempts         INTEGER NOT NULL DEFAULT 0,
    phase                  TEXT NOT NULL DEFAULT 'idle',
    last_failed_turn_id    TEXT,
    last_recovery_turn_id  TEXT,
    last_action            TEXT,
    phase_started_at       INTEGER NOT NULL,
    next_retry_at          REAL,
    last_error_summary     TEXT,
    history_json           TEXT NOT NULL DEFAULT '[]',
    updated_at             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    schedule_id         TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    prompt              TEXT NOT NULL,
    schedule_kind       TEXT NOT NULL,
    interval_minutes    INTEGER,
    align_to_clock      INTEGER NOT NULL DEFAULT 0,
    daily_time          TEXT,
    weekdays_json       TEXT NOT NULL DEFAULT '[]',
    run_at              INTEGER,
    only_if_active      INTEGER NOT NULL DEFAULT 0,
    enabled             INTEGER NOT NULL DEFAULT 1,
    state               TEXT NOT NULL DEFAULT 'active',
    next_run_at         REAL,
    pending_slot_key    TEXT,
    pending_due_at      REAL,
    retry_count         INTEGER NOT NULL DEFAULT 0,
    next_retry_at       REAL,
    last_slot_key       TEXT,
    last_run_at         INTEGER,
    last_turn_id        TEXT,
    last_status         TEXT,
    last_error          TEXT,
    run_count           INTEGER NOT NULL DEFAULT 0,
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_schedules_due
    ON scheduled_tasks(state, enabled, next_run_at);

CREATE TABLE IF NOT EXISTS dispatch_proposals (
    token              TEXT PRIMARY KEY,
    kind               TEXT NOT NULL,
    prompt             TEXT NOT NULL,
    target_thread_id   TEXT,
    payload_json       TEXT NOT NULL DEFAULT '{}',
    state              TEXT NOT NULL DEFAULT 'pending',
    created_at         INTEGER NOT NULL,
    expires_at         INTEGER NOT NULL,
    consumed_at        INTEGER
);

CREATE INDEX IF NOT EXISTS idx_dispatch_proposals_state
    ON dispatch_proposals(state, expires_at);

CREATE TABLE IF NOT EXISTS priority_focuses (
    focus_id                   TEXT PRIMARY KEY,
    name                       TEXT NOT NULL,
    description                TEXT NOT NULL DEFAULT '',
    scope                      TEXT NOT NULL DEFAULT 'topic',
    projects_json              TEXT NOT NULL DEFAULT '[]',
    keywords_json              TEXT NOT NULL DEFAULT '[]',
    pinned_thread_ids_json     TEXT NOT NULL DEFAULT '[]',
    excluded_thread_ids_json   TEXT NOT NULL DEFAULT '[]',
    state                      TEXT NOT NULL DEFAULT 'active',
    last_user_engagement_at    INTEGER NOT NULL,
    initial_scan_done          INTEGER NOT NULL DEFAULT 0,
    last_todo_scan_at          INTEGER,
    scan_cursors_json          TEXT NOT NULL DEFAULT '{}',
    fadeout_candidate_since    INTEGER,
    fadeout_prompted_at        INTEGER,
    fadeout_cooldown_until     INTEGER,
    created_at                 INTEGER NOT NULL,
    updated_at                 INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_priority_focuses_state
    ON priority_focuses(state, updated_at DESC);

CREATE TABLE IF NOT EXISTS priority_match_cache (
    focus_id                   TEXT NOT NULL,
    thread_id                  TEXT NOT NULL,
    verdict                    INTEGER NOT NULL,
    confidence                 TEXT NOT NULL DEFAULT 'medium',
    reason                     TEXT NOT NULL DEFAULT '',
    input_fingerprint          TEXT NOT NULL,
    judged_at                  INTEGER NOT NULL,
    PRIMARY KEY (focus_id, thread_id)
);

CREATE INDEX IF NOT EXISTS idx_priority_match_cache_focus
    ON priority_match_cache(focus_id, verdict);

CREATE TABLE IF NOT EXISTS priority_todos (
    todo_id                    TEXT PRIMARY KEY,
    focus_id                   TEXT NOT NULL,
    source_thread_id           TEXT NOT NULL,
    related_thread_ids_json    TEXT NOT NULL DEFAULT '[]',
    title                      TEXT NOT NULL,
    action_prompt              TEXT NOT NULL,
    evidence                   TEXT NOT NULL DEFAULT '',
    fingerprint                TEXT NOT NULL,
    state                      TEXT NOT NULL DEFAULT 'proposed',
    snoozed_until              INTEGER,
    prompted_at                INTEGER,
    resolved_at                INTEGER,
    source_turn_id             TEXT,
    created_at                 INTEGER NOT NULL,
    updated_at                 INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_priority_todos_focus_state
    ON priority_todos(focus_id, state, created_at DESC);
"""


def _looks_like_manual_title(raw_name: Optional[str], preview: Optional[str]) -> bool:
    """启发式判断 app-server 返回的 thread.name 是否来自用户手工命名。

    用户手工改过的标题通常较短且不等于原始首条消息截断 preview；
    若是空的或直接照搬超过 40 字的原始口语长句，则视为尚未人工命名（unknown）。
    """
    if not raw_name or not raw_name.strip():
        return False
    cleaned = raw_name.strip()
    if len(cleaned) > 42:
        return False
    if preview and cleaned == preview.strip()[: len(cleaned)] and len(cleaned) > 26:
        return False
    return True


class RouterStore:
    """基于 SQLite WAL 的 Codex Router 本地状态与摘要存储。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """创建启用 WAL 与 Row 字典视图的短生命周期数据库连接，退出上下文后显式关闭。"""
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            # sqlite3.Connection 的上下文协议只提交/回滚事务而不关闭底层 FD，
            # 必须在外层 finally 显式 close，避免常驻 Daemon 与 MCP 子进程堆积大量 SQLite 文件句柄。
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        """初始化全部数据表、执行幂等增量列迁移并写入 schema_version 元数据。"""
        now_ts = int(time.time())
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # 对历史 v1.5 及更早库执行幂等 ALTER TABLE 补列，保证无痛热升级
            existing_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(managed_sessions)").fetchall()
            }
            for col_name, col_ddl in MANAGED_SESSIONS_EXTRA_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(
                        f"ALTER TABLE managed_sessions ADD COLUMN {col_name} {col_ddl}"
                    )
            # 对历史 v1.9 库执行 priority_focuses 幂等补列，老高优项默认平滑升级为 scope='topic'
            focus_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(priority_focuses)").fetchall()
            }
            for col_name, col_ddl in PRIORITY_FOCUSES_EXTRA_COLUMNS:
                if col_name not in focus_cols:
                    conn.execute(
                        f"ALTER TABLE priority_focuses ADD COLUMN {col_name} {col_ddl}"
                    )
            conn.execute(
                """
                INSERT INTO router_meta(key, value, updated_at)
                VALUES('schema_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (SCHEMA_VERSION, now_ts),
            )

    # ---------- router_meta ----------

    def get_meta(self, key: str) -> Optional[str]:
        """读取单条系统元数据。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM router_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        """写入或更新系统元数据（如 router_thread_id / router_section_id）。"""
        now_ts = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO router_meta(key, value, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, now_ts),
            )

    # ---------- managed_sessions ----------

    def upsert_session_facts(
        self,
        *,
        thread_id: str,
        parent_thread_id: Optional[str],
        name: Optional[str],
        preview: Optional[str],
        cwd: Optional[str],
        git_branch: Optional[str],
        source_kind: str,
        status: str,
        active_flags: list[str],
        active_turn_id: Optional[str],
        has_unread: bool,
        last_activity_at: int,
        consecutive_fails: int,
        last_seen_item_id: Optional[str],
        facts: dict[str, Any],
        explicit_title_source: Optional[str] = None,
        now_ts: Optional[int] = None,
        recent_window_seconds: int = 24 * 3600,
    ) -> dict[str, Any]:
        """写入或刷新单个会话的 Layer 1 事实态，同时严格维护人工标题优先级、waiting_since_at 与跟进状态时钟。"""
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        is_waiting = any(
            flag in ("waitingOnApproval", "waitingOnUserInput") for flag in active_flags
        )
        flags_json = json.dumps(active_flags, ensure_ascii=False)
        facts_json = json.dumps(facts, ensure_ascii=False)
        latest_turn_id = str(facts.get("latest_turn_id") or "").strip() or None
        latest_turn_status = str(facts.get("latest_turn_status") or "").strip() or None
        latest_turn_error = facts.get("latest_turn_error")
        is_clean_completed = (
            status not in ("active", "systemError")
            and latest_turn_status in ("completed", None)
            and not latest_turn_error
        )

        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT name, display_title, title_source, status, waiting_since_at,
                       last_seen_item_id, bootstrap_done, summary_updated_at,
                       has_unread, followup_status, completed_turn_id, completed_at,
                       read_at, followup_suppressed_turn_id, followup_suppressed_forever,
                       unread_reminder_count, unread_last_reminded_at,
                       read_idle_reminder_count, read_idle_last_reminded_at
                FROM managed_sessions
                WHERE thread_id = ?
                """,
                (thread_id,),
            ).fetchone()

            prev_status = existing["status"] if existing else None
            prev_item_id = existing["last_seen_item_id"] if existing else None

            # 计算 waiting_since_at：进入等待态时记录起点，离开等待态时清空
            if is_waiting:
                waiting_since_at = (
                    int(existing["waiting_since_at"])
                    if existing and existing["waiting_since_at"] is not None
                    else current_ts
                )
            else:
                waiting_since_at = None

            # 计算 title_source 与 display_title，确保用户手动改名后永不被自动覆盖
            if explicit_title_source == "router_auto" and name:
                title_source = "router_auto"
                display_title = name
            elif existing is None:
                if _looks_like_manual_title(name, preview):
                    title_source = "user_manual"
                    display_title = name.strip() if name else None
                else:
                    title_source = "unknown"
                    display_title = (name or "").strip() or None
            else:
                old_source = existing["title_source"]
                old_name = existing["name"]
                old_display = existing["display_title"]
                if old_source == "user_manual":
                    title_source = "user_manual"
                    display_title = (name or "").strip() or old_display
                elif (
                    old_source == "router_auto"
                    and name
                    and old_name
                    and name.strip() != old_name.strip()
                ):
                    # 原本是自动标题但被用户在客户端改名 -> 立即晋升为人工锁定
                    title_source = "user_manual"
                    display_title = name.strip()
                elif old_source == "unknown" and _looks_like_manual_title(name, preview):
                    title_source = "user_manual"
                    display_title = name.strip() if name else old_display
                else:
                    title_source = old_source
                    display_title = old_display or ((name or "").strip() or None)

            # 维护滞留跟进时钟（completed_at / read_at / 提醒计数）与冷启动基线保护
            followup_status = existing["followup_status"] if existing else None
            completed_turn_id = existing["completed_turn_id"] if existing else None
            completed_at = existing["completed_at"] if existing else None
            read_at = existing["read_at"] if existing else None
            suppressed_turn_id = (
                existing["followup_suppressed_turn_id"] if existing else None
            )
            suppressed_forever = (
                int(existing["followup_suppressed_forever"] or 0) if existing else 0
            )
            unread_count = int(existing["unread_reminder_count"] or 0) if existing else 0
            unread_last_at = existing["unread_last_reminded_at"] if existing else None
            read_idle_count = (
                int(existing["read_idle_reminder_count"] or 0) if existing else 0
            )
            read_idle_last_at = (
                existing["read_idle_last_reminded_at"] if existing else None
            )
            new_completed_turn = False

            if status == "active":
                # 进入新一轮执行后清空旧轮滞留时钟与旧轮语义分类，避免新旧回合串台
                if completed_turn_id == "__pending__":
                    completed_turn_id = None
                completed_at = None
                read_at = None
                followup_status = None
                unread_count = 0
                unread_last_at = None
                read_idle_count = 0
                read_idle_last_at = None
            elif not is_clean_completed:
                # systemError / failed / interrupted 不进入正常完成滞留提醒
                completed_at = None
                read_at = None
                unread_count = 0
                unread_last_at = None
                read_idle_count = 0
                read_idle_last_at = None
            else:
                is_fresh_completion = (
                    prev_status == "active"
                    or completed_turn_id == "__pending__"
                    or (
                        completed_turn_id is not None
                        and latest_turn_id is not None
                        and latest_turn_id != completed_turn_id
                    )
                )
                if is_fresh_completion:
                    new_completed_turn = True
                    turn_marker = latest_turn_id or f"turn:{current_ts}"
                    if completed_turn_id == "__pending__" and completed_at is not None:
                        completed_at = int(completed_at)
                    else:
                        completed_at = current_ts
                    completed_turn_id = turn_marker
                    # 若完成时用户正停留在窗口内（has_unread=False），从完成时刻起算已读未续
                    read_at = None if has_unread else completed_at
                    followup_status = None
                    unread_count = 0
                    unread_last_at = None
                    read_idle_count = 0
                    read_idle_last_at = None
                    if suppressed_turn_id and suppressed_turn_id != turn_marker:
                        suppressed_turn_id = None
                elif completed_turn_id is None and completed_at is None:
                    # 冷启动基线保护：升级前已处空闲的存量会话不瞬间爆发催办；
                    # 对最近活跃窗口内仍未读（has_unread=True）的完成回合保持未屏蔽，
                    # 待用户后续点开阅读（has_unread -> False）后再自然进入已读未续计时
                    turn_marker = latest_turn_id or f"baseline:{last_activity_at}"
                    completed_turn_id = turn_marker
                    completed_at = int(last_activity_at)
                    if has_unread and (current_ts - int(last_activity_at)) <= recent_window_seconds:
                        read_at = None
                    else:
                        read_at = int(last_activity_at) if not has_unread else None
                        suppressed_turn_id = turn_marker
                else:
                    # 同一完成回合保持空闲：实时捕捉 has_unread 翻转以精准记录 read_at
                    prev_unread = bool(existing["has_unread"]) if existing else False
                    if prev_unread and not has_unread:
                        read_at = current_ts
                    elif not prev_unread and has_unread:
                        # 兼容 app-server 广播乱序（先 idle 后 firstUnread）
                        read_at = None
                    elif not has_unread and read_at is None:
                        read_at = completed_at or current_ts

            conn.execute(
                """
                INSERT INTO managed_sessions (
                    thread_id, parent_thread_id, name, display_title, title_source,
                    cwd, git_branch, source_kind, status, active_flags_json,
                    active_turn_id, has_unread, last_activity_at, waiting_since_at,
                    consecutive_fails, last_seen_item_id, facts_json,
                    followup_status, completed_turn_id, completed_at, read_at,
                    followup_suppressed_turn_id, followup_suppressed_forever,
                    unread_reminder_count, unread_last_reminded_at,
                    read_idle_reminder_count, read_idle_last_reminded_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    parent_thread_id  = COALESCE(excluded.parent_thread_id, managed_sessions.parent_thread_id),
                    name              = COALESCE(excluded.name, managed_sessions.name),
                    display_title     = COALESCE(excluded.display_title, managed_sessions.display_title),
                    title_source      = excluded.title_source,
                    cwd               = COALESCE(excluded.cwd, managed_sessions.cwd),
                    git_branch        = COALESCE(excluded.git_branch, managed_sessions.git_branch),
                    source_kind       = excluded.source_kind,
                    status            = excluded.status,
                    active_flags_json = excluded.active_flags_json,
                    active_turn_id    = excluded.active_turn_id,
                    has_unread        = excluded.has_unread,
                    last_activity_at  = excluded.last_activity_at,
                    waiting_since_at  = excluded.waiting_since_at,
                    consecutive_fails = excluded.consecutive_fails,
                    last_seen_item_id = COALESCE(excluded.last_seen_item_id, managed_sessions.last_seen_item_id),
                    facts_json        = excluded.facts_json,
                    followup_status              = excluded.followup_status,
                    completed_turn_id            = excluded.completed_turn_id,
                    completed_at                 = excluded.completed_at,
                    read_at                      = excluded.read_at,
                    followup_suppressed_turn_id  = excluded.followup_suppressed_turn_id,
                    followup_suppressed_forever  = excluded.followup_suppressed_forever,
                    unread_reminder_count        = excluded.unread_reminder_count,
                    unread_last_reminded_at      = excluded.unread_last_reminded_at,
                    read_idle_reminder_count     = excluded.read_idle_reminder_count,
                    read_idle_last_reminded_at   = excluded.read_idle_last_reminded_at,
                    updated_at        = excluded.updated_at
                """,
                (
                    thread_id,
                    parent_thread_id,
                    name,
                    display_title,
                    title_source,
                    cwd,
                    git_branch,
                    source_kind,
                    status,
                    flags_json,
                    active_turn_id,
                    1 if has_unread else 0,
                    last_activity_at,
                    waiting_since_at,
                    consecutive_fails,
                    last_seen_item_id,
                    facts_json,
                    followup_status,
                    completed_turn_id,
                    completed_at,
                    read_at,
                    suppressed_turn_id,
                    suppressed_forever,
                    unread_count,
                    unread_last_at,
                    read_idle_count,
                    read_idle_last_at,
                    current_ts,
                ),
            )

            return {
                "prev_status": prev_status,
                "new_status": status,
                "new_completed_turn": new_completed_turn,
                "has_new_items": bool(
                    last_seen_item_id and last_seen_item_id != prev_item_id
                ),
                "bootstrap_done": bool(existing["bootstrap_done"]) if existing else False,
                "summary_updated_at": existing["summary_updated_at"] if existing else None,
                "waiting_since_at": waiting_since_at,
            }

    def apply_realtime_status(
        self,
        thread_id: str,
        *,
        status: Optional[str] = None,
        active_flags: Optional[list[str]] = None,
        name: Optional[str] = None,
        has_unread: Optional[bool] = None,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """处理全局 WebSocket 广播（status/name/readState），毫秒级更新已有会话事实态。"""
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM managed_sessions WHERE thread_id = ?", (thread_id,)
            ).fetchone()
            if existing is None:
                return None

            new_status = status if status is not None else existing["status"]
            new_flags = (
                active_flags
                if active_flags is not None
                else json.loads(existing["active_flags_json"] or "[]")
            )
            is_waiting = any(
                flag in ("waitingOnApproval", "waitingOnUserInput") for flag in new_flags
            )
            if is_waiting:
                waiting_since_at = (
                    existing["waiting_since_at"]
                    if existing["waiting_since_at"] is not None
                    else current_ts
                )
            else:
                waiting_since_at = None

            new_name = name if name is not None else existing["name"]
            new_display = existing["display_title"]
            new_title_source = existing["title_source"]
            if name is not None and name.strip():
                # 全局 thread/name/updated 广播出现非自动写入的新名称时，尊重用户人工改名
                if existing["title_source"] != "router_auto" or name.strip() != (
                    existing["name"] or ""
                ).strip():
                    new_title_source = "user_manual"
                    new_display = name.strip()

            new_unread = (
                (1 if has_unread else 0)
                if has_unread is not None
                else existing["has_unread"]
            )
            new_activity = (
                current_ts
                if status is not None or active_flags is not None
                else existing["last_activity_at"]
            )

            # 实时同步滞留时钟：active->idle 记下完成瞬间；has_unread True->False 记下已读瞬间
            completed_turn_id = existing["completed_turn_id"]
            completed_at = existing["completed_at"]
            read_at = existing["read_at"]
            followup_status = existing["followup_status"]
            unread_count = int(existing["unread_reminder_count"] or 0)
            unread_last_at = existing["unread_last_reminded_at"]
            read_idle_count = int(existing["read_idle_reminder_count"] or 0)
            read_idle_last_at = existing["read_idle_last_reminded_at"]

            if existing["status"] == "active" and new_status == "idle":
                completed_turn_id = "__pending__"
                completed_at = current_ts
                read_at = None if new_unread else current_ts
                followup_status = None
                unread_count = 0
                unread_last_at = None
                read_idle_count = 0
                read_idle_last_at = None
            elif existing["status"] != "active" and new_status == "active":
                if completed_turn_id == "__pending__":
                    completed_turn_id = None
                completed_at = None
                read_at = None
                followup_status = None
                unread_count = 0
                unread_last_at = None
                read_idle_count = 0
                read_idle_last_at = None
            elif new_status != "active" and has_unread is not None:
                prev_unread = bool(existing["has_unread"])
                if prev_unread and not has_unread:
                    read_at = current_ts
                elif not prev_unread and has_unread:
                    read_at = None

            conn.execute(
                """
                UPDATE managed_sessions
                SET name = ?, display_title = ?, title_source = ?,
                    status = ?, active_flags_json = ?, waiting_since_at = ?,
                    has_unread = ?, last_activity_at = ?,
                    followup_status = ?, completed_turn_id = ?, completed_at = ?, read_at = ?,
                    unread_reminder_count = ?, unread_last_reminded_at = ?,
                    read_idle_reminder_count = ?, read_idle_last_reminded_at = ?,
                    updated_at = ?
                WHERE thread_id = ?
                """,
                (
                    new_name,
                    new_display,
                    new_title_source,
                    new_status,
                    json.dumps(new_flags, ensure_ascii=False),
                    waiting_since_at,
                    new_unread,
                    new_activity,
                    followup_status,
                    completed_turn_id,
                    completed_at,
                    read_at,
                    unread_count,
                    unread_last_at,
                    read_idle_count,
                    read_idle_last_at,
                    current_ts,
                    thread_id,
                ),
            )
            return {
                "prev_status": existing["status"],
                "new_status": new_status,
                "parent_thread_id": existing["parent_thread_id"],
            }

    def save_session_summary(
        self,
        thread_id: str,
        *,
        mission: str,
        progress_short: str,
        progress_detail: str,
        blocker_or_risk: str,
        next_step: str,
        glossary: dict[str, str],
        recommended_title: Optional[str] = None,
        followup_status: Optional[str] = None,
        mark_bootstrap_done: bool = True,
    ) -> None:
        """持久化 Layer 2 全会话摘要与术语表；仅当标题非人工锁定时更新展示别名 display_title。"""
        now_ts = int(time.time())
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT title_source, display_title FROM managed_sessions WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            if existing is None:
                return

            display_title = existing["display_title"]
            if recommended_title and existing["title_source"] != "user_manual":
                display_title = recommended_title.strip()

            conn.execute(
                """
                UPDATE managed_sessions
                SET display_title = ?,
                    bootstrap_done = CASE WHEN ? THEN 1 ELSE bootstrap_done END,
                    summary_mission = ?,
                    summary_progress = ?,
                    summary_detail = ?,
                    summary_blocker = ?,
                    summary_next = ?,
                    summary_glossary = ?,
                    summary_updated_at = ?,
                    followup_status = COALESCE(?, followup_status),
                    updated_at = ?
                WHERE thread_id = ?
                """,
                (
                    display_title,
                    1 if mark_bootstrap_done else 0,
                    mission,
                    progress_short,
                    progress_detail,
                    blocker_or_risk,
                    next_step,
                    json.dumps(glossary, ensure_ascii=False),
                    now_ts,
                    followup_status,
                    now_ts,
                    thread_id,
                ),
            )

    def get_session(self, thread_id: str) -> Optional[dict[str, Any]]:
        """按精确 ID 或 8 位短前缀读取单个受管会话记录。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM managed_sessions WHERE thread_id = ?", (thread_id,)
            ).fetchone()
            if row is None and len(thread_id) >= 6:
                rows = conn.execute(
                    "SELECT * FROM managed_sessions WHERE thread_id LIKE ? LIMIT 2",
                    (f"{thread_id}%",),
                ).fetchall()
                if len(rows) == 1:
                    row = rows[0]
            return self._row_to_session(row) if row is not None else None

    def get_sessions_by_ids(
        self, thread_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """按精确 thread_id 批量读取受管/历史会话缓存，供归档检索一次叠加摘要避免 N+1 连接开销。"""
        clean_ids = [str(tid).strip() for tid in thread_ids if str(tid or "").strip()]
        if not clean_ids:
            return {}
        result: dict[str, dict[str, Any]] = {}
        # 分批规避 SQLite 单条语句参数上限，单次连接即可完成数百条历史会话摘要加载
        with self._connect() as conn:
            for start in range(0, len(clean_ids), 200):
                chunk = clean_ids[start : start + 200]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM managed_sessions WHERE thread_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    sess = self._row_to_session(row)
                    result[sess["thread_id"]] = sess
        return result

    def list_top_level_sessions(
        self,
        *,
        scope: str = "recent",
        recent_window_seconds: int = 24 * 3600,
        exclude_thread_id: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """读取顶层被管会话并聚合其 sub-agent 状态统计与未确认告警。"""
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        cutoff = current_ts - recent_window_seconds
        with self._connect() as conn:
            all_rows = conn.execute(
                "SELECT * FROM managed_sessions ORDER BY last_activity_at DESC"
            ).fetchall()
            open_events = conn.execute(
                """
                SELECT * FROM session_events
                WHERE state IN ('pending', 'pushed')
                  AND event_type NOT IN (
                      'milestone', 'unread_stale', 'read_idle',
                      'priority_milestone', 'priority_todo', 'priority_fadeout'
                  )
                ORDER BY created_at DESC
                """
            ).fetchall()

        subagents_by_parent: dict[str, list[dict[str, Any]]] = {}
        top_rows: list[dict[str, Any]] = []
        for row in all_rows:
            sess = self._row_to_session(row)
            if exclude_thread_id and sess["thread_id"] == exclude_thread_id:
                continue
            if sess["parent_thread_id"]:
                subagents_by_parent.setdefault(sess["parent_thread_id"], []).append(sess)
            else:
                top_rows.append(sess)

        events_by_thread: dict[str, list[dict[str, Any]]] = {}
        for ev_row in open_events:
            events_by_thread.setdefault(ev_row["thread_id"], []).append(
                self._row_to_event(ev_row)
            )

        results: list[dict[str, Any]] = []
        for sess in top_rows:
            if scope == "active" and sess["status"] != "active":
                continue
            if (
                scope == "recent"
                and sess["status"] != "active"
                and sess["last_activity_at"] < cutoff
            ):
                continue
            children = subagents_by_parent.get(sess["thread_id"], [])
            active_children = [child for child in children if child["status"] == "active"]
            sess["subagents_summary"] = {
                "tracked_count": len(children),
                "active_count": len(active_children),
                "active": [
                    {
                        "thread_id": child["thread_id"],
                        "short_id": child["thread_id"][:8],
                        "title": child["display_title"] or child["name"],
                        "status": child["status"],
                        "silent_seconds": max(0, current_ts - child["last_activity_at"]),
                    }
                    for child in active_children
                ],
            }
            sess["open_alerts"] = events_by_thread.get(sess["thread_id"], [])[:5]
            results.append(sess)

        results.sort(
            key=lambda item: (
                0 if item["status"] == "active" else 1,
                -item["last_activity_at"],
            )
        )
        return results

    def set_mute(self, thread_id: str, duration_minutes: Optional[int]) -> bool:
        """为指定会话设置或取消临时告警静默窗口。"""
        now_ts = int(time.time())
        muted_until = (
            now_ts + duration_minutes * 60
            if duration_minutes is not None and duration_minutes > 0
            else None
        )
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE managed_sessions SET muted_until = ?, updated_at = ? WHERE thread_id = ?",
                (muted_until, now_ts, thread_id),
            )
            return cursor.rowcount > 0

    def set_followup_suppression(
        self,
        thread_id: str,
        *,
        suppressed: bool,
        scope: str = "current_turn",
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """屏蔽或恢复指定会话的滞留跟进提醒（支持仅屏蔽本轮 current_turn 或会话级永久屏蔽 session）。"""
        session = self.get_session(thread_id)
        if session is None:
            return None
        resolved_tid = session["thread_id"]
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        followup = session.get("followup") or {}
        completed_turn_id = followup.get("completed_turn_id")
        turn_marker = (
            completed_turn_id
            if completed_turn_id and completed_turn_id != "__pending__"
            else (session.get("active_turn_id") or f"suppressed:{current_ts}")
        )

        expired_pending_count = 0
        with self._connect() as conn:
            if suppressed:
                if scope == "session":
                    conn.execute(
                        """
                        UPDATE managed_sessions
                        SET followup_suppressed_forever = 1, updated_at = ?
                        WHERE thread_id = ?
                        """,
                        (current_ts, resolved_tid),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE managed_sessions
                        SET followup_suppressed_turn_id = ?, updated_at = ?
                        WHERE thread_id = ?
                        """,
                        (turn_marker, current_ts, resolved_tid),
                    )
                # 立即作废队列中尚未推送的滞留提醒事件，避免刚屏蔽又立刻弹出一条
                cur = conn.execute(
                    """
                    UPDATE session_events
                    SET state = 'expired'
                    WHERE thread_id = ?
                      AND state = 'pending'
                      AND event_type IN ('unread_stale', 'read_idle')
                    """,
                    (resolved_tid,),
                )
                expired_pending_count = cur.rowcount
            else:
                conn.execute(
                    """
                    UPDATE managed_sessions
                    SET followup_suppressed_turn_id = NULL,
                        followup_suppressed_forever = 0,
                        updated_at = ?
                    WHERE thread_id = ?
                    """,
                    (current_ts, resolved_tid),
                )

        return {
            "thread_id": resolved_tid,
            "display_title": session.get("display_title") or resolved_tid[:8],
            "scope": scope if suppressed else "all",
            "suppressed": suppressed,
            "suppressed_turn_id": turn_marker if (suppressed and scope != "session") else None,
            "expired_pending_count": expired_pending_count,
        }

    def record_followup_reminder_emitted(
        self,
        thread_id: str,
        *,
        reminder_kind: str,
        reminder_count: int,
        now_ts: int,
    ) -> None:
        """原子更新指定会话的未读滞留或已读未续已提醒次数与最近提醒时刻。"""
        with self._connect() as conn:
            if reminder_kind == "unread_stale":
                conn.execute(
                    """
                    UPDATE managed_sessions
                    SET unread_reminder_count = ?, unread_last_reminded_at = ?, updated_at = ?
                    WHERE thread_id = ?
                    """,
                    (reminder_count, now_ts, now_ts, thread_id),
                )
            elif reminder_kind == "read_idle":
                conn.execute(
                    """
                    UPDATE managed_sessions
                    SET read_idle_reminder_count = ?, read_idle_last_reminded_at = ?, updated_at = ?
                    WHERE thread_id = ?
                    """,
                    (reminder_count, now_ts, now_ts, thread_id),
                )
            else:
                raise ValueError(f"Unsupported reminder_kind: {reminder_kind}")

    def list_followup_candidates(
        self, *, exclude_thread_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """返回全部具备完成时钟且未永久屏蔽的非活跃顶层会话，供滞留提醒引擎评估。"""
        with self._connect() as conn:
            if exclude_thread_id:
                rows = conn.execute(
                    """
                    SELECT * FROM managed_sessions
                    WHERE parent_thread_id IS NULL
                      AND thread_id != ?
                      AND status IN ('idle', 'notLoaded')
                      AND completed_at IS NOT NULL
                      AND completed_turn_id IS NOT NULL
                      AND completed_turn_id != '__pending__'
                      AND followup_suppressed_forever = 0
                    ORDER BY completed_at ASC
                    """,
                    (exclude_thread_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM managed_sessions
                    WHERE parent_thread_id IS NULL
                      AND status IN ('idle', 'notLoaded')
                      AND completed_at IS NOT NULL
                      AND completed_turn_id IS NOT NULL
                      AND completed_turn_id != '__pending__'
                      AND followup_suppressed_forever = 0
                    ORDER BY completed_at ASC
                    """
                ).fetchall()
            alert_rows = conn.execute(
                """
                SELECT thread_id, MAX(created_at) AS latest_alert_at
                FROM session_events
                WHERE state IN ('pending', 'pushed')
                  AND severity IN ('P0', 'P1')
                  AND event_type NOT IN (
                      'milestone', 'unread_stale', 'read_idle',
                      'priority_milestone', 'priority_todo', 'priority_fadeout'
                  )
                GROUP BY thread_id
                """
            ).fetchall()
        latest_alert_by_tid = {
            str(r["thread_id"]): int(r["latest_alert_at"])
            for r in alert_rows
            if r["latest_alert_at"] is not None
        }
        results: list[dict[str, Any]] = []
        for row in rows:
            sess = self._row_to_session(row)
            latest_alert_at = latest_alert_by_tid.get(sess["thread_id"])
            completed_at = sess["followup"].get("completed_at")
            # 仅把最近一次正常完成时刻及之后仍未关闭的 P0/P1 视为当前阻塞；
            # 完成前遗留的历史异常不再永久封杀后续回合的已读未续提醒。
            sess["has_open_p0_p1"] = bool(
                latest_alert_at is not None
                and (completed_at is None or latest_alert_at >= int(completed_at))
            )
            results.append(sess)
        return results

    # ---------- session_events ----------

    def record_event_if_not_cooled_down(
        self,
        *,
        thread_id: str,
        severity: str,
        event_type: str,
        dedup_key: str,
        payload: dict[str, Any],
        cooldown_seconds: Optional[int] = 15 * 60,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """写入异常/里程碑事件；若会话处于静默期或同类 dedup_key 在冷却窗口内则跳过。"""
        now_ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as conn:
            sess_row = conn.execute(
                "SELECT muted_until FROM managed_sessions WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            if (
                sess_row is not None
                and sess_row["muted_until"] is not None
                and int(sess_row["muted_until"]) > now_ts
                and severity != "P0"
            ):
                # P1/P2 受静默窗口抑制，P0 不可恢复硬异常仍记录以防漏报
                return None

            if cooldown_seconds is None:
                # cooldown_seconds=None 表示按 dedup_key 永久去重（例如绑定到具体失败 turn_id 的 P0）
                recent = conn.execute(
                    """
                    SELECT event_id, created_at FROM session_events
                    WHERE dedup_key = ? AND state != 'cancelled'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (dedup_key,),
                ).fetchone()
            else:
                recent = conn.execute(
                    """
                    SELECT event_id, created_at FROM session_events
                    WHERE dedup_key = ? AND created_at >= ? AND state != 'cancelled'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (dedup_key, now_ts - cooldown_seconds),
                ).fetchone()
            if recent is not None:
                return None

            event_id = f"evt_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO session_events (
                    event_id, thread_id, severity, event_type, dedup_key,
                    payload_json, state, created_at, pushed_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (
                    event_id,
                    thread_id,
                    severity,
                    event_type,
                    dedup_key,
                    json.dumps(payload, ensure_ascii=False),
                    now_ts,
                ),
            )
            return {
                "event_id": event_id,
                "thread_id": thread_id,
                "severity": severity,
                "event_type": event_type,
                "dedup_key": dedup_key,
                "payload": payload,
                "state": "pending",
                "created_at": now_ts,
            }

    def list_events(
        self,
        *,
        thread_id: Optional[str] = None,
        states: tuple[str, ...] = ("pending", "pushed"),
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """按状态和可选线程 ID 检索告警事件。"""
        placeholders = ",".join("?" for _ in states)
        params: list[Any] = list(states)
        where_clause = f"state IN ({placeholders})"
        if thread_id:
            where_clause += " AND thread_id = ?"
            params.append(thread_id)
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM session_events
                WHERE {where_clause}
                ORDER BY created_at DESC, rowid DESC LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_event(row) for row in rows]

    def ack_events(
        self, *, event_id: Optional[str] = None, thread_id: Optional[str] = None
    ) -> int:
        """把单条或某会话下全部未处理告警标记为 acked。"""
        with self._connect() as conn:
            if event_id:
                cursor = conn.execute(
                    "UPDATE session_events SET state = 'acked' WHERE event_id = ?",
                    (event_id,),
                )
                return cursor.rowcount
            if thread_id:
                cursor = conn.execute(
                    """
                    UPDATE session_events SET state = 'acked'
                    WHERE thread_id = ? AND state IN ('pending', 'pushed')
                    """,
                    (thread_id,),
                )
                return cursor.rowcount
            cursor = conn.execute(
                "UPDATE session_events SET state = 'acked' WHERE state IN ('pending', 'pushed')"
            )
            return cursor.rowcount

    def resolve_thread_anomalies(
        self,
        thread_id: str,
        *,
        event_types: Optional[Sequence[str]] = None,
        created_before: Optional[int] = None,
    ) -> int:
        """将指定会话已恢复或过期的 P0/P1 异常事件标记为 resolved。

        采用 resolved 而非 cancelled，从而继续满足冷却与单失败回合去重查询中的
        `state != 'cancelled'` 条件，避免清障后对同一故障回合二次刷屏。
        """
        target_types = (
            list(ANOMALY_EVENT_TYPES)
            if event_types is None
            else [str(et) for et in event_types if str(et)]
        )
        if not target_types:
            return 0
        placeholders = ",".join("?" for _ in target_types)
        params: list[Any] = [thread_id, *target_types]
        extra_clause = ""
        if created_before is not None:
            extra_clause = " AND created_at < ?"
            params.append(int(created_before))
        with self._connect() as conn:
            cursor = conn.execute(
                f"""
                UPDATE session_events
                SET state = 'resolved'
                WHERE thread_id = ?
                  AND state IN ('pending', 'pushed')
                  AND severity IN ('P0', 'P1')
                  AND event_type IN ({placeholders}){extra_clause}
                """,
                params,
            )
            return cursor.rowcount

    def resolve_stale_anomalies(self) -> int:
        """启动回填：批量消解已正常完成空闲会话在 completed_at 之前遗留的陈旧 P0/P1 异常。"""
        placeholders = ",".join("?" for _ in ANOMALY_EVENT_TYPES)
        with self._connect() as conn:
            cursor = conn.execute(
                f"""
                UPDATE session_events
                SET state = 'resolved'
                WHERE state IN ('pending', 'pushed')
                  AND severity IN ('P0', 'P1')
                  AND event_type IN ({placeholders})
                  AND EXISTS (
                      SELECT 1 FROM managed_sessions AS s
                      WHERE s.thread_id = session_events.thread_id
                        AND s.status IN ('idle', 'notLoaded')
                        AND s.completed_at IS NOT NULL
                        AND session_events.created_at < s.completed_at
                  )
                """,
                list(ANOMALY_EVENT_TYPES),
            )
            return cursor.rowcount

    def list_pending_events_for_push(
        self,
        *,
        limit: int = 5,
        include_milestones: bool = True,
    ) -> list[dict[str, Any]]:
        """按严重级别（P0 > P1 > P2）与产生时间先后读取待推送的 pending 事件。"""
        # include_milestones=False 仅过滤旧版 30s 无条件完成推送，不误伤 v1.6 的 P2 滞留提醒
        event_filter = "" if include_milestones else "AND e.event_type != 'milestone'"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    e.*,
                    s.display_title AS session_display_title,
                    s.name AS session_name,
                    s.cwd AS session_cwd,
                    s.git_branch AS session_git_branch,
                    s.summary_mission AS session_summary_mission,
                    s.summary_progress AS session_summary_progress,
                    s.summary_detail AS session_summary_detail,
                    s.summary_blocker AS session_summary_blocker,
                    s.waiting_since_at AS session_waiting_since_at,
                    s.completed_at AS session_completed_at,
                    s.read_at AS session_read_at,
                    s.status AS session_status,
                    s.active_flags_json AS session_active_flags_json,
                    s.consecutive_fails AS session_consecutive_fails,
                    s.last_activity_at AS session_last_activity_at,
                    s.has_unread AS session_has_unread,
                    s.followup_status AS session_followup_status,
                    s.completed_turn_id AS session_completed_turn_id,
                    s.followup_suppressed_turn_id AS session_followup_suppressed_turn_id,
                    s.followup_suppressed_forever AS session_followup_suppressed_forever,
                    s.summary_next AS session_summary_next,
                    s.unread_reminder_count AS session_unread_reminder_count,
                    s.read_idle_reminder_count AS session_read_idle_reminder_count,
                    s.muted_until AS session_muted_until
                FROM session_events AS e
                LEFT JOIN managed_sessions AS s ON s.thread_id = e.thread_id
                WHERE e.state = 'pending' {event_filter}
                ORDER BY
                    CASE e.severity WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END ASC,
                    e.created_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            event_dict = self._row_to_event(row)
            event_dict["display_title"] = (
                row["session_display_title"]
                or row["session_name"]
                or event_dict["payload"].get("name")
                or event_dict["thread_id"][:8]
            )
            if row["session_status"] is not None:
                active_flags = json.loads(row["session_active_flags_json"] or "[]")
                event_dict["session_live"] = {
                    "status": str(row["session_status"]),
                    "active_flags": active_flags,
                    "consecutive_fails": int(row["session_consecutive_fails"] or 0),
                    "last_activity_at": int(row["session_last_activity_at"] or 0),
                    "has_unread": bool(row["session_has_unread"]),
                    "followup_status": row["session_followup_status"],
                    "completed_turn_id": row["session_completed_turn_id"],
                    "followup_suppressed_turn_id": row["session_followup_suppressed_turn_id"],
                    "followup_suppressed_forever": bool(row["session_followup_suppressed_forever"]),
                    "summary_next": row["session_summary_next"],
                    "read_idle_reminder_count": int(
                        row["session_read_idle_reminder_count"] or 0
                    ),
                    "muted_until": row["session_muted_until"],
                }
                session_cwd = row["session_cwd"]
                event_dict["session_context"] = {
                    "cwd": session_cwd,
                    "project": infer_project_name(session_cwd),
                    "git_branch": row["session_git_branch"],
                    "status": str(row["session_status"]),
                    "active_flags": active_flags,
                    "has_unread": bool(row["session_has_unread"]),
                    "mission": row["session_summary_mission"],
                    "progress_short": row["session_summary_progress"],
                    "progress_detail": row["session_summary_detail"],
                    "blocker_or_risk": row["session_summary_blocker"],
                    "next_step": row["session_summary_next"],
                    "waiting_since_at": row["session_waiting_since_at"],
                    "completed_at": row["session_completed_at"],
                    "read_at": row["session_read_at"],
                    "last_activity_at": int(row["session_last_activity_at"] or 0),
                    "unread_reminder_count": int(row["session_unread_reminder_count"] or 0),
                    "read_idle_reminder_count": int(row["session_read_idle_reminder_count"] or 0),
                }
            else:
                event_dict["session_live"] = None
                event_dict["session_context"] = None
            results.append(event_dict)
        return results

    def mark_events_expired(self, event_ids: list[str]) -> int:
        """将推送前二次校验确认已自愈或失效的 pending 事件标记为 expired，不再打扰用户。"""
        if not event_ids:
            return 0
        placeholders = ",".join("?" for _ in event_ids)
        with self._connect() as conn:
            cursor = conn.execute(
                f"""
                UPDATE session_events
                SET state = 'expired'
                WHERE state = 'pending' AND event_id IN ({placeholders})
                """,
                list(event_ids),
            )
            return cursor.rowcount

    def mark_events_pushed(
        self, event_ids: list[str], *, push_turn_id: Optional[str] = None
    ) -> int:
        """将一批已成功通过 turn/start 写入 Router 会话的事件原子标记为 pushed。"""
        if not event_ids:
            return 0
        now_ts = int(time.time())
        placeholders = ",".join("?" for _ in event_ids)
        with self._connect() as conn:
            cursor = conn.execute(
                f"""
                UPDATE session_events
                SET state = 'pushed', pushed_at = ?
                WHERE state = 'pending' AND event_id IN ({placeholders})
                """,
                [now_ts, *event_ids],
            )
            if push_turn_id:
                conn.execute(
                    """
                    INSERT INTO router_meta(key, value, updated_at)
                    VALUES('last_push_turn_id', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (push_turn_id, now_ts),
                )
            return cursor.rowcount

    def has_hard_error_event_for_turn(self, thread_id: str, turn_id: str) -> bool:
        """检查指定失败回合是否已在历史事件表生成过 P0，用于冷启动防误重试历史失败会话。"""
        if not turn_id:
            return False
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM session_events
                WHERE thread_id = ?
                  AND event_type = 'hard_error'
                  AND dedup_key LIKE ?
                  AND state != 'cancelled'
                LIMIT 1
                """,
                (thread_id, f"%:{turn_id}"),
            ).fetchone()
            return row is not None

    # ---------- session_recovery ----------

    def get_recovery_state(self, thread_id: str) -> Optional[dict[str, Any]]:
        """读取指定会话的自动修复持久化状态与近期尝试审计轨迹。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM session_recovery WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            return self._row_to_recovery(row) if row is not None else None

    def upsert_recovery_state(
        self,
        thread_id: str,
        *,
        error_class: str,
        attempts: int,
        chain_attempts: int,
        phase: str,
        last_failed_turn_id: Optional[str],
        last_recovery_turn_id: Optional[str],
        last_action: Optional[str],
        phase_started_at: int,
        next_retry_at: Optional[float],
        last_error_summary: Optional[str],
        history: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """写入或更新会话自动修复状态机记录，保证 Daemon 重启后不丢失 2 次上限计数。"""
        now_ts = int(time.time())
        # 仅保留最近 12 条审计记录，防止长期运行导致字段膨胀
        trimmed_history = history[-12:]
        history_json = json.dumps(trimmed_history, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO session_recovery (
                    thread_id, error_class, attempts, chain_attempts, phase,
                    last_failed_turn_id, last_recovery_turn_id, last_action,
                    phase_started_at, next_retry_at, last_error_summary,
                    history_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    error_class           = excluded.error_class,
                    attempts              = excluded.attempts,
                    chain_attempts        = excluded.chain_attempts,
                    phase                 = excluded.phase,
                    last_failed_turn_id   = excluded.last_failed_turn_id,
                    last_recovery_turn_id = excluded.last_recovery_turn_id,
                    last_action           = excluded.last_action,
                    phase_started_at      = excluded.phase_started_at,
                    next_retry_at         = excluded.next_retry_at,
                    last_error_summary    = excluded.last_error_summary,
                    history_json          = excluded.history_json,
                    updated_at            = excluded.updated_at
                """,
                (
                    thread_id,
                    error_class,
                    attempts,
                    chain_attempts,
                    phase,
                    last_failed_turn_id,
                    last_recovery_turn_id,
                    last_action,
                    phase_started_at,
                    next_retry_at,
                    last_error_summary,
                    history_json,
                    now_ts,
                ),
            )
        return {
            "thread_id": thread_id,
            "error_class": error_class,
            "attempts": attempts,
            "chain_attempts": chain_attempts,
            "phase": phase,
            "last_failed_turn_id": last_failed_turn_id,
            "last_recovery_turn_id": last_recovery_turn_id,
            "last_action": last_action,
            "phase_started_at": phase_started_at,
            "next_retry_at": next_retry_at,
            "last_error_summary": last_error_summary,
            "history": trimmed_history,
            "updated_at": now_ts,
        }

    def next_recovery_retry_at(self) -> Optional[float]:
        """返回所有处于退避等待（backoff）状态会话中最早到期的重试时间戳。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT MIN(next_retry_at) AS earliest
                FROM session_recovery
                WHERE phase = 'backoff' AND next_retry_at IS NOT NULL
                """
            ).fetchone()
            if row is None or row["earliest"] is None:
                return None
            return float(row["earliest"])

    # ---------- scheduled_tasks ----------

    def create_schedule(
        self,
        *,
        name: str,
        prompt: str,
        schedule_kind: str,
        next_run_at: Optional[float],
        interval_minutes: Optional[int] = None,
        align_to_clock: bool = False,
        daily_time: Optional[str] = None,
        weekdays: Optional[list[str]] = None,
        run_at: Optional[int] = None,
        only_if_active: bool = False,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """创建并持久化一条定时或延迟任务，返回完整任务记录。"""
        current_ts = int(time.time() if now_ts is None else now_ts)
        schedule_id = f"sch_{uuid.uuid4().hex[:10]}"
        weekdays_json = json.dumps(list(weekdays or []), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_tasks (
                    schedule_id, name, prompt, schedule_kind,
                    interval_minutes, align_to_clock, daily_time, weekdays_json,
                    run_at, only_if_active, enabled, state,
                    next_run_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'active', ?, ?, ?)
                """,
                (
                    schedule_id,
                    name,
                    prompt,
                    schedule_kind,
                    interval_minutes,
                    1 if align_to_clock else 0,
                    daily_time,
                    weekdays_json,
                    run_at,
                    1 if only_if_active else 0,
                    next_run_at,
                    current_ts,
                    current_ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_schedule(row)

    def get_schedule(self, schedule_id: str) -> Optional[dict[str, Any]]:
        """按精确 ID 或至少 6 位唯一前缀读取单条定时任务。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            if row is None and len(schedule_id) >= 6:
                rows = conn.execute(
                    "SELECT * FROM scheduled_tasks WHERE schedule_id LIKE ? LIMIT 2",
                    (f"{schedule_id}%",),
                ).fetchall()
                if len(rows) == 1:
                    row = rows[0]
            return self._row_to_schedule(row) if row is not None else None

    def list_schedules(
        self, *, include_completed: bool = True
    ) -> list[dict[str, Any]]:
        """按活跃优先、下次触发时间升序列出所有定时/延迟任务。"""
        query = "SELECT * FROM scheduled_tasks"
        if not include_completed:
            query += " WHERE state != 'completed'"
        query += (
            " ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END,"
            " COALESCE(next_run_at, 9999999999) ASC, created_at DESC"
        )
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        return [self._row_to_schedule(row) for row in rows]

    def list_runnable_schedules(self) -> list[dict[str, Any]]:
        """返回全部处于 active 且已启用的定时任务，供 Daemon 评估到期与重试槽位。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_tasks
                WHERE state = 'active' AND enabled = 1
                ORDER BY COALESCE(pending_due_at, next_run_at, 9999999999) ASC, created_at ASC
                """
            ).fetchall()
        return [self._row_to_schedule(row) for row in rows]

    def update_schedule(
        self,
        schedule_id: str,
        *,
        now_ts: Optional[float] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        """按白名单字段原子更新单条定时任务的状态、槽位或调度参数。"""
        allowed_columns = {
            "name",
            "prompt",
            "schedule_kind",
            "interval_minutes",
            "align_to_clock",
            "daily_time",
            "weekdays",
            "run_at",
            "only_if_active",
            "enabled",
            "state",
            "next_run_at",
            "pending_slot_key",
            "pending_due_at",
            "retry_count",
            "next_retry_at",
            "last_slot_key",
            "last_run_at",
            "last_turn_id",
            "last_status",
            "last_error",
            "run_count",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed_columns:
                raise ValueError(f"Unsupported schedule field: {key}")
            if key == "weekdays":
                assignments.append("weekdays_json = ?")
                values.append(json.dumps(list(value or []), ensure_ascii=False))
            elif key in ("align_to_clock", "only_if_active", "enabled"):
                assignments.append(f"{key} = ?")
                values.append(1 if value else 0)
            else:
                assignments.append(f"{key} = ?")
                values.append(value)

        current_ts = int(time.time() if now_ts is None else now_ts)
        assignments.append("updated_at = ?")
        values.append(current_ts)
        values.append(schedule_id)

        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE scheduled_tasks SET {', '.join(assignments)} WHERE schedule_id = ?",
                tuple(values),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
        return self._row_to_schedule(row) if row is not None else None

    def delete_schedule(self, schedule_id: str) -> bool:
        """删除单条定时任务，返回是否存在并已删除。"""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM scheduled_tasks WHERE schedule_id = ?",
                (schedule_id,),
            )
            return cur.rowcount > 0

    def next_schedule_wake_at(self) -> Optional[float]:
        """返回下一条定时/重试槽位的最早唤醒时间戳；Router 忙态推迟项不触发忙等自旋。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT next_run_at, pending_slot_key, next_retry_at, last_status
                FROM scheduled_tasks
                WHERE state = 'active' AND enabled = 1
                """
            ).fetchall()
        candidates: list[float] = []
        for row in rows:
            if row["pending_slot_key"]:
                if row["next_retry_at"] is not None:
                    candidates.append(float(row["next_retry_at"]))
                elif row["last_status"] != "deferred_busy":
                    # 例如刚通过 trigger_now 写入的立即执行槽位
                    candidates.append(0.0)
            if row["next_run_at"] is not None:
                candidates.append(float(row["next_run_at"]))
        return min(candidates) if candidates else None

    def has_active_work_or_open_alerts(
        self, *, exclude_thread_id: Optional[str] = None
    ) -> dict[str, Any]:
        """快速检查是否存在运行中顶层会话或未处理 P0/P1 告警（供 only_if_active 条件免 token 预判）。"""
        with self._connect() as conn:
            if exclude_thread_id:
                active_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM managed_sessions
                    WHERE parent_thread_id IS NULL
                      AND status = 'active'
                      AND thread_id != ?
                    """,
                    (exclude_thread_id,),
                ).fetchone()
                alert_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM session_events
                    WHERE state IN ('pending', 'pushed')
                      AND severity IN ('P0', 'P1')
                      AND event_type != 'milestone'
                      AND thread_id != ?
                    """,
                    (exclude_thread_id,),
                ).fetchone()
            else:
                active_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM managed_sessions
                    WHERE parent_thread_id IS NULL
                      AND status = 'active'
                    """
                ).fetchone()
                alert_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM session_events
                    WHERE state IN ('pending', 'pushed')
                      AND severity IN ('P0', 'P1')
                      AND event_type != 'milestone'
                    """
                ).fetchone()
        active_count = int(active_row["cnt"]) if active_row is not None else 0
        alert_count = int(alert_row["cnt"]) if alert_row is not None else 0
        return {
            "active_session_count": active_count,
            "open_alert_count": alert_count,
            "has_active": active_count > 0 or alert_count > 0,
        }

    # ---------- dispatch_audit ----------

    def record_dispatch_audit(
        self,
        *,
        target_thread_id: str,
        strategy: str,
        confirmation_mode: str,
        status: str,
        source_turn_id: Optional[str] = None,
        result_thread_id: Optional[str] = None,
        result_turn_id: Optional[str] = None,
        worktree_path: Optional[str] = None,
        detail: Optional[dict[str, Any]] = None,
    ) -> str:
        """记录跨会话任务派发或新建会话的完整审计日志。"""
        dispatch_id = f"dsp_{uuid.uuid4().hex[:12]}"
        now_ts = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dispatch_audit (
                    dispatch_id, source_turn_id, target_thread_id, strategy,
                    confirmation_mode, result_thread_id, result_turn_id,
                    worktree_path, status, detail_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dispatch_id,
                    source_turn_id,
                    target_thread_id,
                    strategy,
                    confirmation_mode,
                    result_thread_id,
                    result_turn_id,
                    worktree_path,
                    status,
                    json.dumps(detail or {}, ensure_ascii=False),
                    now_ts,
                ),
            )
        return dispatch_id

    # ---------- dispatch_proposals（v1.7：跨 MCP 重启与双击幂等确认提案） ----------

    def create_dispatch_proposal(
        self,
        *,
        kind: str,
        prompt: str,
        target_thread_id: Optional[str],
        payload: Optional[dict[str, Any]] = None,
        ttl_seconds: int = 1800,
        token: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> str:
        """持久化一条单次有效的派发确认提案，锁定原始 prompt 防止跨回合改写。"""
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        self.prune_expired_proposals(now_ts=current_ts)
        effective_token = token or f"cfm_{uuid.uuid4().hex[:12]}"
        expires_at = current_ts + max(60, int(ttl_seconds))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dispatch_proposals (
                    token, kind, prompt, target_thread_id, payload_json,
                    state, created_at, expires_at, consumed_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
                """,
                (
                    effective_token,
                    kind,
                    prompt,
                    target_thread_id,
                    json.dumps(payload or {}, ensure_ascii=False),
                    current_ts,
                    expires_at,
                ),
            )
        return effective_token

    def get_dispatch_proposal(self, token: str) -> Optional[dict[str, Any]]:
        """按 token 读取单条派发确认提案记录（不改变其状态）。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM dispatch_proposals WHERE token = ?",
                (token,),
            ).fetchone()
        return self._row_to_dispatch_proposal(row) if row else None

    def consume_dispatch_proposal(
        self,
        token: str,
        *,
        expected_kind: str,
        expected_target: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> tuple[Optional[dict[str, Any]], str]:
        """原子校验并消费单次确认提案，返回 (提案记录, 状态码) 以彻底杜绝双击重复派发。"""
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM dispatch_proposals WHERE token = ?",
                (token,),
            ).fetchone()
            if row is None:
                return None, "not_found"
            record = self._row_to_dispatch_proposal(row)
            if record["kind"] != expected_kind:
                return record, "kind_mismatch"
            if record["state"] == "executed":
                return record, "already_executed"
            if record["state"] == "cancelled":
                return record, "cancelled"
            if int(record["expires_at"]) < current_ts:
                return record, "expired"
            allow_any_target = bool((record.get("payload") or {}).get("allow_any_target"))
            if (
                expected_target is not None
                and not allow_any_target
                and record.get("target_thread_id") != expected_target
            ):
                return record, "target_mismatch"

            # 通过条件 UPDATE 保证并发点击同一确认按钮时仅有一个调用能成功消费
            cursor = conn.execute(
                """
                UPDATE dispatch_proposals
                SET state = 'executed', consumed_at = ?
                WHERE token = ? AND state = 'pending' AND expires_at >= ?
                """,
                (current_ts, token, current_ts),
            )
            if cursor.rowcount != 1:
                refreshed = conn.execute(
                    "SELECT * FROM dispatch_proposals WHERE token = ?",
                    (token,),
                ).fetchone()
                if refreshed is None:
                    return None, "not_found"
                refreshed_rec = self._row_to_dispatch_proposal(refreshed)
                if refreshed_rec["state"] == "executed":
                    return refreshed_rec, "already_executed"
                return refreshed_rec, "expired"
            record["state"] = "executed"
            record["consumed_at"] = current_ts
            return record, "ok"

    def cancel_dispatch_proposal(
        self, token: str, *, now_ts: Optional[int] = None
    ) -> bool:
        """将待确认提案显式标记为已取消，防止后续重放。"""
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE dispatch_proposals
                SET state = 'cancelled', consumed_at = ?
                WHERE token = ? AND state = 'pending'
                """,
                (current_ts, token),
            )
            return cursor.rowcount > 0

    def prune_expired_proposals(
        self,
        *,
        now_ts: Optional[int] = None,
        keep_consumed_seconds: int = 86400,
    ) -> int:
        """清理超出保留期的历史提案，控制本地 SQLite 体积。"""
        current_ts = int(time.time()) if now_ts is None else int(now_ts)
        # 过期但近期消费的提案保留 keep_consumed_seconds，以便双击/重放时仍能精准返回 already_executed / expired
        cutoff = current_ts - max(300, int(keep_consumed_seconds))
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM dispatch_proposals
                WHERE (state = 'pending' AND expires_at < ?)
                   OR (state != 'pending' AND COALESCE(consumed_at, created_at) < ?)
                """,
                (cutoff, cutoff),
            )
            return cursor.rowcount

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> dict[str, Any]:
        """将 SQLite 行反序列化为统一会话字典。"""
        return {
            "thread_id": row["thread_id"],
            "short_id": row["thread_id"][:8],
            "parent_thread_id": row["parent_thread_id"],
            "name": row["name"],
            "display_title": row["display_title"] or row["name"],
            "title_source": row["title_source"],
            "cwd": row["cwd"],
            "git_branch": row["git_branch"],
            "source_kind": row["source_kind"],
            "status": row["status"],
            "active_flags": json.loads(row["active_flags_json"] or "[]"),
            "active_turn_id": row["active_turn_id"],
            "has_unread": bool(row["has_unread"]),
            "last_activity_at": int(row["last_activity_at"]),
            "waiting_since_at": row["waiting_since_at"],
            "consecutive_fails": int(row["consecutive_fails"]),
            "last_seen_item_id": row["last_seen_item_id"],
            "facts": json.loads(row["facts_json"] or "{}"),
            "bootstrap_done": bool(row["bootstrap_done"]),
            "summary": {
                "mission": row["summary_mission"],
                "progress_short": row["summary_progress"],
                "progress_detail": row["summary_detail"],
                "blocker_or_risk": row["summary_blocker"],
                "next_step": row["summary_next"],
                "followup_status": row["followup_status"],
                "glossary": json.loads(row["summary_glossary"] or "{}"),
                "updated_at": row["summary_updated_at"],
            },
            "followup": {
                "status": row["followup_status"],
                "completed_turn_id": row["completed_turn_id"],
                "completed_at": row["completed_at"],
                "read_at": row["read_at"],
                "suppressed_turn_id": row["followup_suppressed_turn_id"],
                "suppressed_forever": bool(row["followup_suppressed_forever"]),
                "unread_reminder_count": int(row["unread_reminder_count"] or 0),
                "unread_last_reminded_at": row["unread_last_reminded_at"],
                "read_idle_reminder_count": int(row["read_idle_reminder_count"] or 0),
                "read_idle_last_reminded_at": row["read_idle_last_reminded_at"],
            },
            "muted_until": row["muted_until"],
            "updated_at": int(row["updated_at"]),
        }

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
        """将告警事件行转换为字典结构。"""
        return {
            "event_id": row["event_id"],
            "thread_id": row["thread_id"],
            "severity": row["severity"],
            "event_type": row["event_type"],
            "dedup_key": row["dedup_key"],
            "payload": json.loads(row["payload_json"] or "{}"),
            "state": row["state"],
            "created_at": int(row["created_at"]),
            "pushed_at": row["pushed_at"],
        }

    @staticmethod
    def _row_to_recovery(row: sqlite3.Row) -> dict[str, Any]:
        """将会话自动修复持久化行转换为字典结构。"""
        return {
            "thread_id": row["thread_id"],
            "error_class": row["error_class"],
            "attempts": int(row["attempts"]),
            "chain_attempts": int(row["chain_attempts"]),
            "phase": row["phase"],
            "last_failed_turn_id": row["last_failed_turn_id"],
            "last_recovery_turn_id": row["last_recovery_turn_id"],
            "last_action": row["last_action"],
            "phase_started_at": int(row["phase_started_at"]),
            "next_retry_at": row["next_retry_at"],
            "last_error_summary": row["last_error_summary"],
            "history": json.loads(row["history_json"] or "[]"),
            "updated_at": int(row["updated_at"]),
        }

    # --- v1.9 高优关注项与候选 TODO 持久化管理 ---

    def list_recent_dispatches(
        self, *, since_ts: int, limit: int = 200
    ) -> list[dict[str, Any]]:
        """按时间下限读取近期跨会话派发审计记录（含 detail_json），供血缘召回与行为消退评估使用。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT dispatch_id, target_thread_id, result_thread_id, strategy, status, detail_json, created_at
                FROM dispatch_audit
                WHERE created_at >= ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (int(since_ts), int(limit)),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                detail = json.loads(row["detail_json"] or "{}")
                if not isinstance(detail, dict):
                    detail = {}
            except json.JSONDecodeError:
                detail = {}
            results.append(
                {
                    "dispatch_id": row["dispatch_id"],
                    "target_thread_id": row["target_thread_id"],
                    "result_thread_id": row["result_thread_id"],
                    "strategy": row["strategy"],
                    "status": row["status"],
                    "detail": detail,
                    "created_at": int(row["created_at"]),
                }
            )
        return results

    def create_priority_focus(
        self,
        *,
        name: str,
        description: str = "",
        scope: str = "topic",
        projects: Optional[list[str]] = None,
        keywords: Optional[list[str]] = None,
        pinned_thread_ids: Optional[list[str]] = None,
        excluded_thread_ids: Optional[list[str]] = None,
        now_ts: Optional[int] = None,
    ) -> dict[str, Any]:
        """新建一条活跃高优关注项并落盘（默认 initial_scan_done=0 以触发首次 TODO 扫描）。"""
        ts = int(time.time()) if now_ts is None else int(now_ts)
        norm_scope = "project" if str(scope or "").strip().lower() == "project" else "topic"
        focus_id = f"pri_{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO priority_focuses (
                    focus_id, name, description, scope,
                    projects_json, keywords_json,
                    pinned_thread_ids_json, excluded_thread_ids_json,
                    state, last_user_engagement_at,
                    initial_scan_done, last_todo_scan_at, scan_cursors_json,
                    fadeout_candidate_since, fadeout_prompted_at, fadeout_cooldown_until,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, 0, NULL, '{}', NULL, NULL, NULL, ?, ?)
                """,
                (
                    focus_id,
                    name.strip(),
                    description.strip(),
                    norm_scope,
                    json.dumps(list(projects or []), ensure_ascii=False),
                    json.dumps(list(keywords or []), ensure_ascii=False),
                    json.dumps(list(pinned_thread_ids or []), ensure_ascii=False),
                    json.dumps(list(excluded_thread_ids or []), ensure_ascii=False),
                    ts,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM priority_focuses WHERE focus_id = ?", (focus_id,)
            ).fetchone()
        return self._row_to_priority_focus(row)

    def get_priority_focus(self, focus_id_or_name: str) -> Optional[dict[str, Any]]:
        """按精确 focus_id、前缀或名称（大小写无关）查询高优关注项。"""
        key = str(focus_id_or_name or "").strip()
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM priority_focuses WHERE focus_id = ?", (key,)
            ).fetchone()
            if row is None:
                row = conn.execute(
                    """
                    SELECT * FROM priority_focuses
                    WHERE lower(name) = lower(?)
                    ORDER BY CASE state WHEN 'active' THEN 0 ELSE 1 END ASC, updated_at DESC
                    LIMIT 1
                    """,
                    (key,),
                ).fetchone()
            if row is None and len(key) >= 4:
                row = conn.execute(
                    """
                    SELECT * FROM priority_focuses
                    WHERE focus_id LIKE ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (f"{key}%",),
                ).fetchone()
        return self._row_to_priority_focus(row) if row is not None else None

    def list_priority_focuses(
        self, *, state: Optional[str] = "active"
    ) -> list[dict[str, Any]]:
        """列出活跃或全部高优关注项，按最近更新时间倒序排列。"""
        with self._connect() as conn:
            if state:
                rows = conn.execute(
                    "SELECT * FROM priority_focuses WHERE state = ? ORDER BY updated_at DESC",
                    (state,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM priority_focuses
                    ORDER BY CASE state WHEN 'active' THEN 0 ELSE 1 END ASC, updated_at DESC
                    """
                ).fetchall()
        return [self._row_to_priority_focus(row) for row in rows]

    def update_priority_focus(
        self,
        focus_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        scope: Optional[str] = None,
        projects: Optional[list[str]] = None,
        keywords: Optional[list[str]] = None,
        pinned_thread_ids: Optional[list[str]] = None,
        excluded_thread_ids: Optional[list[str]] = None,
        state: Optional[str] = None,
        reset_initial_scan: bool = False,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """更新高优关注项规则或状态；重新激活为 active 时自动刷新投入时间并重置消退状态。"""
        existing = self.get_priority_focus(focus_id)
        if existing is None:
            return None
        ts = int(time.time()) if now_ts is None else int(now_ts)
        new_state = state if state is not None else existing["state"]
        new_scope = (
            ("project" if str(scope).strip().lower() == "project" else "topic")
            if scope is not None
            else str(existing.get("scope") or "topic")
        )
        new_initial_done = 0 if reset_initial_scan else int(bool(existing["initial_scan_done"]))
        new_engagement = ts if new_state == "active" else int(existing["last_user_engagement_at"])
        new_fade_since = None if new_state == "active" else existing["fadeout_candidate_since"]
        new_fade_prompted = None if new_state == "active" else existing["fadeout_prompted_at"]

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE priority_focuses
                SET name = ?, description = ?, scope = ?,
                    projects_json = ?, keywords_json = ?,
                    pinned_thread_ids_json = ?, excluded_thread_ids_json = ?,
                    state = ?, last_user_engagement_at = ?,
                    initial_scan_done = ?,
                    fadeout_candidate_since = ?, fadeout_prompted_at = ?,
                    updated_at = ?
                WHERE focus_id = ?
                """,
                (
                    (name if name is not None else existing["name"]).strip(),
                    (description if description is not None else existing["description"]).strip(),
                    new_scope,
                    json.dumps(
                        existing["projects"] if projects is None else list(projects),
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        existing["keywords"] if keywords is None else list(keywords),
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        existing["pinned_thread_ids"]
                        if pinned_thread_ids is None
                        else list(pinned_thread_ids),
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        existing["excluded_thread_ids"]
                        if excluded_thread_ids is None
                        else list(excluded_thread_ids),
                        ensure_ascii=False,
                    ),
                    new_state,
                    new_engagement,
                    new_initial_done,
                    new_fade_since,
                    new_fade_prompted,
                    ts,
                    existing["focus_id"],
                ),
            )
            row = conn.execute(
                "SELECT * FROM priority_focuses WHERE focus_id = ?",
                (existing["focus_id"],),
            ).fetchone()
        return self._row_to_priority_focus(row) if row is not None else None

    def touch_priority_focus_engagement(
        self,
        focus_id: str,
        *,
        engaged_at: int,
        reset_fadeout: bool = True,
        cooldown_until: Optional[int] = None,
    ) -> None:
        """刷新高优关注项最近用户投入时间，必要时重置消退消抖状态或写入冷却截止时间。"""
        ts = int(time.time())
        with self._connect() as conn:
            if cooldown_until is not None:
                conn.execute(
                    """
                    UPDATE priority_focuses
                    SET last_user_engagement_at = MAX(last_user_engagement_at, ?),
                        fadeout_candidate_since = NULL,
                        fadeout_prompted_at = NULL,
                        fadeout_cooldown_until = ?,
                        updated_at = ?
                    WHERE focus_id = ?
                    """,
                    (int(engaged_at), int(cooldown_until), ts, focus_id),
                )
            elif reset_fadeout:
                conn.execute(
                    """
                    UPDATE priority_focuses
                    SET last_user_engagement_at = MAX(last_user_engagement_at, ?),
                        fadeout_candidate_since = NULL,
                        fadeout_prompted_at = NULL,
                        updated_at = ?
                    WHERE focus_id = ?
                    """,
                    (int(engaged_at), ts, focus_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE priority_focuses
                    SET last_user_engagement_at = MAX(last_user_engagement_at, ?),
                        updated_at = ?
                    WHERE focus_id = ?
                    """,
                    (int(engaged_at), ts, focus_id),
                )

    def update_priority_focus_scan_state(
        self,
        focus_id: str,
        *,
        initial_scan_done: bool,
        last_todo_scan_at: int,
        scan_cursors: dict[str, Any],
    ) -> None:
        """持久化高优关注项的 TODO 扫描完成标记、扫描时间与会话级增量游标。"""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE priority_focuses
                SET initial_scan_done = ?,
                    last_todo_scan_at = ?,
                    scan_cursors_json = ?,
                    updated_at = ?
                WHERE focus_id = ?
                """,
                (
                    1 if initial_scan_done else 0,
                    int(last_todo_scan_at),
                    json.dumps(scan_cursors, ensure_ascii=False),
                    int(time.time()),
                    focus_id,
                ),
            )

    def update_priority_focus_fadeout(
        self,
        focus_id: str,
        *,
        candidate_since: Optional[int],
        prompted_at: Optional[int] = None,
    ) -> None:
        """更新高优关注项的消退消抖起始时间与确认推送时间。"""
        with self._connect() as conn:
            if prompted_at is not None:
                conn.execute(
                    """
                    UPDATE priority_focuses
                    SET fadeout_candidate_since = ?,
                        fadeout_prompted_at = ?,
                        updated_at = ?
                    WHERE focus_id = ?
                    """,
                    (candidate_since, int(prompted_at), int(time.time()), focus_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE priority_focuses
                    SET fadeout_candidate_since = ?,
                        updated_at = ?
                    WHERE focus_id = ?
                    """,
                    (candidate_since, int(time.time()), focus_id),
                )

    # --- v1.10 高优二阶段语义匹配缓存（读写分离，确保 15s 对账/查询路径零 LLM 阻塞） ---

    def get_priority_match_cache(
        self, *, focus_id: Optional[str] = None
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """按 focus_id 或全量读取语义匹配缓存，统一返回 (focus_id, thread_id) -> 判定记录映射。"""
        with self._connect() as conn:
            if focus_id:
                rows = conn.execute(
                    "SELECT * FROM priority_match_cache WHERE focus_id = ?",
                    (focus_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM priority_match_cache").fetchall()
        result: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            fid = str(row["focus_id"])
            tid = str(row["thread_id"])
            result[(fid, tid)] = {
                "focus_id": fid,
                "thread_id": tid,
                "verdict": bool(row["verdict"]),
                "confidence": str(row["confidence"] or "medium"),
                "reason": str(row["reason"] or ""),
                "input_fingerprint": str(row["input_fingerprint"] or ""),
                "judged_at": int(row["judged_at"]),
            }
        return result

    def upsert_priority_match_cache(
        self,
        focus_id: str,
        entries: list[dict[str, Any]],
        *,
        now_ts: Optional[int] = None,
    ) -> int:
        """批量写入或刷新某高优项的语义精判结果缓存。"""
        if not entries:
            return 0
        ts = int(time.time()) if now_ts is None else int(now_ts)
        written = 0
        with self._connect() as conn:
            for item in entries:
                tid = str(item.get("thread_id") or "").strip()
                if not tid:
                    continue
                verdict_int = 1 if bool(item.get("verdict")) else 0
                confidence = str(item.get("confidence") or "medium").strip().lower()
                if confidence not in ("high", "medium", "low"):
                    confidence = "medium"
                reason = str(item.get("reason") or "").strip()
                fingerprint = str(item.get("input_fingerprint") or "").strip()
                judged_at = int(item.get("judged_at") or ts)
                conn.execute(
                    """
                    INSERT INTO priority_match_cache (
                        focus_id, thread_id, verdict, confidence, reason,
                        input_fingerprint, judged_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(focus_id, thread_id) DO UPDATE SET
                        verdict = excluded.verdict,
                        confidence = excluded.confidence,
                        reason = excluded.reason,
                        input_fingerprint = excluded.input_fingerprint,
                        judged_at = excluded.judged_at
                    """,
                    (focus_id, tid, verdict_int, confidence, reason, fingerprint, judged_at),
                )
                written += 1
        return written

    def clear_priority_match_cache(
        self, focus_id: str, *, thread_ids: Optional[list[str]] = None
    ) -> int:
        """清理指定高优项（或其中若干会话）的语义匹配缓存。"""
        with self._connect() as conn:
            if thread_ids:
                placeholders = ",".join("?" for _ in thread_ids)
                cur = conn.execute(
                    f"DELETE FROM priority_match_cache WHERE focus_id = ? AND thread_id IN ({placeholders})",
                    (focus_id, *[str(tid) for tid in thread_ids]),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM priority_match_cache WHERE focus_id = ?",
                    (focus_id,),
                )
            return int(cur.rowcount or 0)

    def create_priority_todo(
        self,
        *,
        focus_id: str,
        source_thread_id: str,
        related_thread_ids: list[str],
        title: str,
        action_prompt: str,
        evidence: str,
        fingerprint: str,
        source_turn_id: Optional[str] = None,
        now_ts: Optional[int] = None,
    ) -> dict[str, Any]:
        """落盘一条新发现的高优候选 TODO（默认状态 proposed，未推送）。"""
        ts = int(time.time()) if now_ts is None else int(now_ts)
        todo_id = f"todo_{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO priority_todos (
                    todo_id, focus_id, source_thread_id, related_thread_ids_json,
                    title, action_prompt, evidence, fingerprint,
                    state, snoozed_until, prompted_at, resolved_at,
                    source_turn_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'proposed', NULL, NULL, NULL, ?, ?, ?)
                """,
                (
                    todo_id,
                    focus_id,
                    source_thread_id,
                    json.dumps(list(related_thread_ids), ensure_ascii=False),
                    title.strip(),
                    action_prompt.strip(),
                    evidence.strip(),
                    fingerprint,
                    source_turn_id,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM priority_todos WHERE todo_id = ?", (todo_id,)
            ).fetchone()
        return self._row_to_priority_todo(row)

    def get_priority_todo(self, todo_id: str) -> Optional[dict[str, Any]]:
        """按精确 todo_id 或前缀读取单条候选 TODO。"""
        key = str(todo_id or "").strip()
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM priority_todos WHERE todo_id = ?", (key,)
            ).fetchone()
            if row is None and len(key) >= 4:
                row = conn.execute(
                    "SELECT * FROM priority_todos WHERE todo_id LIKE ? ORDER BY created_at DESC LIMIT 1",
                    (f"{key}%",),
                ).fetchone()
        return self._row_to_priority_todo(row) if row is not None else None

    def list_priority_todos(
        self,
        *,
        focus_id: Optional[str] = None,
        states: Optional[list[str]] = None,
        source_thread_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按高优项、状态或来源会话筛选候选 TODO 列表。"""
        clauses: list[str] = []
        params: list[Any] = []
        if focus_id:
            clauses.append("focus_id = ?")
            params.append(focus_id)
        if source_thread_id:
            clauses.append("source_thread_id = ?")
            params.append(source_thread_id)
        if states:
            placeholders = ",".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(states)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM priority_todos
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._row_to_priority_todo(row) for row in rows]

    def list_unprompted_proposed_todos(
        self, *, focus_id: str, limit: int = 5
    ) -> list[dict[str, Any]]:
        """读取某高优关注项下尚未推送给用户的 proposed 候选 TODO。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM priority_todos
                WHERE focus_id = ? AND state = 'proposed' AND prompted_at IS NULL
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (focus_id, int(limit)),
            ).fetchall()
        return [self._row_to_priority_todo(row) for row in rows]

    def mark_priority_todos_prompted(
        self, todo_ids: list[str], *, now_ts: Optional[int] = None
    ) -> None:
        """批量标记候选 TODO 已进入 Router 推送队列，避免重复推送。"""
        if not todo_ids:
            return
        ts = int(time.time()) if now_ts is None else int(now_ts)
        placeholders = ",".join("?" for _ in todo_ids)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE priority_todos SET prompted_at = ?, updated_at = ? WHERE todo_id IN ({placeholders})",
                (ts, ts, *todo_ids),
            )

    def wake_due_snoozed_todos(
        self, *, focus_id: Optional[str] = None, now_ts: Optional[int] = None
    ) -> int:
        """将已到暂缓截止时间的 snoozed TODO 重新唤醒为待推送的 proposed 状态。"""
        ts = int(time.time()) if now_ts is None else int(now_ts)
        with self._connect() as conn:
            if focus_id:
                cur = conn.execute(
                    """
                    UPDATE priority_todos
                    SET state = 'proposed', snoozed_until = NULL, prompted_at = NULL, updated_at = ?
                    WHERE focus_id = ? AND state = 'snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?
                    """,
                    (ts, focus_id, ts),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE priority_todos
                    SET state = 'proposed', snoozed_until = NULL, prompted_at = NULL, updated_at = ?
                    WHERE state = 'snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?
                    """,
                    (ts, ts),
                )
            return int(cur.rowcount)

    def update_priority_todo_state(
        self,
        todo_id: str,
        *,
        state: str,
        snoozed_until: Optional[int] = None,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """推进单条候选 TODO 状态（accepted / snoozed / dismissed / done / proposed）。"""
        existing = self.get_priority_todo(todo_id)
        if existing is None:
            return None
        ts = int(time.time()) if now_ts is None else int(now_ts)
        resolved_at = ts if state in ("accepted", "dismissed", "done") else None
        eff_snooze = int(snoozed_until) if (state == "snoozed" and snoozed_until is not None) else None
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE priority_todos
                SET state = ?, snoozed_until = ?, resolved_at = ?, updated_at = ?
                WHERE todo_id = ?
                """,
                (state, eff_snooze, resolved_at, ts, existing["todo_id"]),
            )
            row = conn.execute(
                "SELECT * FROM priority_todos WHERE todo_id = ?",
                (existing["todo_id"],),
            ).fetchone()
        return self._row_to_priority_todo(row) if row is not None else None

    @staticmethod
    def _row_to_priority_focus(row: sqlite3.Row) -> dict[str, Any]:
        """将 priority_focuses 表行转换为结构化字典。"""
        return {
            "focus_id": row["focus_id"],
            "name": row["name"],
            "description": row["description"] or "",
            "scope": str(row["scope"] or "topic") if "scope" in row.keys() else "topic",
            "projects": json.loads(row["projects_json"] or "[]"),
            "keywords": json.loads(row["keywords_json"] or "[]"),
            "pinned_thread_ids": json.loads(row["pinned_thread_ids_json"] or "[]"),
            "excluded_thread_ids": json.loads(row["excluded_thread_ids_json"] or "[]"),
            "state": row["state"],
            "last_user_engagement_at": int(row["last_user_engagement_at"]),
            "initial_scan_done": bool(row["initial_scan_done"]),
            "last_todo_scan_at": row["last_todo_scan_at"],
            "scan_cursors": json.loads(row["scan_cursors_json"] or "{}"),
            "fadeout_candidate_since": row["fadeout_candidate_since"],
            "fadeout_prompted_at": row["fadeout_prompted_at"],
            "fadeout_cooldown_until": row["fadeout_cooldown_until"],
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    @staticmethod
    def _row_to_priority_todo(row: sqlite3.Row) -> dict[str, Any]:
        """将 priority_todos 表行转换为结构化字典。"""
        return {
            "todo_id": row["todo_id"],
            "focus_id": row["focus_id"],
            "source_thread_id": row["source_thread_id"],
            "related_thread_ids": json.loads(row["related_thread_ids_json"] or "[]"),
            "title": row["title"],
            "action_prompt": row["action_prompt"],
            "evidence": row["evidence"] or "",
            "fingerprint": row["fingerprint"],
            "state": row["state"],
            "snoozed_until": row["snoozed_until"],
            "prompted_at": row["prompted_at"],
            "resolved_at": row["resolved_at"],
            "source_turn_id": row["source_turn_id"],
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> dict[str, Any]:
        """将 scheduled_tasks 表行转换为结构化定时任务字典。"""
        return {
            "schedule_id": row["schedule_id"],
            "name": row["name"],
            "prompt": row["prompt"],
            "schedule_kind": row["schedule_kind"],
            "interval_minutes": row["interval_minutes"],
            "align_to_clock": bool(row["align_to_clock"]),
            "daily_time": row["daily_time"],
            "weekdays": json.loads(row["weekdays_json"] or "[]"),
            "run_at": row["run_at"],
            "only_if_active": bool(row["only_if_active"]),
            "enabled": bool(row["enabled"]),
            "state": row["state"],
            "next_run_at": row["next_run_at"],
            "pending_slot_key": row["pending_slot_key"],
            "pending_due_at": row["pending_due_at"],
            "retry_count": int(row["retry_count"]),
            "next_retry_at": row["next_retry_at"],
            "last_slot_key": row["last_slot_key"],
            "last_run_at": row["last_run_at"],
            "last_turn_id": row["last_turn_id"],
            "last_status": row["last_status"],
            "last_error": row["last_error"],
            "run_count": int(row["run_count"]),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    @staticmethod
    def _row_to_dispatch_proposal(row: sqlite3.Row) -> dict[str, Any]:
        """将 dispatch_proposals 表行转换为结构化字典。"""
        return {
            "token": row["token"],
            "kind": row["kind"],
            "prompt": row["prompt"],
            "target_thread_id": row["target_thread_id"],
            "payload": json.loads(row["payload_json"] or "{}"),
            "state": row["state"],
            "created_at": int(row["created_at"]),
            "expires_at": int(row["expires_at"]),
            "consumed_at": row["consumed_at"],
        }
