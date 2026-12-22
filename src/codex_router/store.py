"""Router SQLite WAL 本地持久存储层（4 张核心表，对齐设计文档 v1.2 第 10.2 节）。

并发设计：
- 启用 WAL 模式与 5000ms busy_timeout，支持常驻 Daemon 写入与 MCP Server 进程并发读写，
  避免额外引入自研 IPC 进程通信复杂度。
- 严格执行“人工标题优先”：一旦检测到用户手动命名（user_manual），永久锁定不再被自动标题覆盖。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Optional

SCHEMA_VERSION = "1.4"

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

    def _connect(self) -> sqlite3.Connection:
        """创建启用 WAL 与 Row 字典视图的短生命周期数据库连接。"""
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        """初始化全部数据表并写入 schema_version 元数据。"""
        now_ts = int(time.time())
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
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
    ) -> dict[str, Any]:
        """写入或刷新单个会话的 Layer 1 事实态，同时严格维护人工标题优先级与 waiting_since_at。"""
        now_ts = int(time.time())
        is_waiting = any(
            flag in ("waitingOnApproval", "waitingOnUserInput") for flag in active_flags
        )
        flags_json = json.dumps(active_flags, ensure_ascii=False)
        facts_json = json.dumps(facts, ensure_ascii=False)

        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT name, display_title, title_source, status, waiting_since_at,
                       last_seen_item_id, bootstrap_done, summary_updated_at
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
                    else now_ts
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

            conn.execute(
                """
                INSERT INTO managed_sessions (
                    thread_id, parent_thread_id, name, display_title, title_source,
                    cwd, git_branch, source_kind, status, active_flags_json,
                    active_turn_id, has_unread, last_activity_at, waiting_since_at,
                    consecutive_fails, last_seen_item_id, facts_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    now_ts,
                ),
            )

            return {
                "prev_status": prev_status,
                "new_status": status,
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
    ) -> Optional[dict[str, Any]]:
        """处理全局 WebSocket 广播（status/name/readState），毫秒级更新已有会话事实态。"""
        now_ts = int(time.time())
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
                    else now_ts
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
                now_ts
                if status is not None or active_flags is not None
                else existing["last_activity_at"]
            )

            conn.execute(
                """
                UPDATE managed_sessions
                SET name = ?, display_title = ?, title_source = ?,
                    status = ?, active_flags_json = ?, waiting_since_at = ?,
                    has_unread = ?, last_activity_at = ?, updated_at = ?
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
                    now_ts,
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

    def list_top_level_sessions(
        self,
        *,
        scope: str = "recent",
        recent_window_seconds: int = 24 * 3600,
        exclude_thread_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """读取顶层被管会话并聚合其 sub-agent 状态统计与未确认告警。"""
        now_ts = int(time.time())
        cutoff = now_ts - recent_window_seconds
        with self._connect() as conn:
            all_rows = conn.execute(
                "SELECT * FROM managed_sessions ORDER BY last_activity_at DESC"
            ).fetchall()
            open_events = conn.execute(
                """
                SELECT * FROM session_events
                WHERE state IN ('pending', 'pushed')
                  AND event_type != 'milestone'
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
                        "silent_seconds": max(0, now_ts - child["last_activity_at"]),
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
    ) -> Optional[dict[str, Any]]:
        """写入异常/里程碑事件；若会话处于静默期或同类 dedup_key 在冷却窗口内则跳过。"""
        now_ts = int(time.time())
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
                ORDER BY created_at DESC LIMIT ?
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

    def list_pending_events_for_push(
        self,
        *,
        limit: int = 5,
        include_milestones: bool = True,
    ) -> list[dict[str, Any]]:
        """按严重级别（P0 > P1 > P2）与产生时间先后读取待推送的 pending 事件。"""
        severity_filter = "" if include_milestones else "AND e.severity IN ('P0', 'P1')"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    e.*,
                    s.display_title AS session_display_title,
                    s.name AS session_name,
                    s.status AS session_status,
                    s.active_flags_json AS session_active_flags_json,
                    s.consecutive_fails AS session_consecutive_fails,
                    s.last_activity_at AS session_last_activity_at
                FROM session_events AS e
                LEFT JOIN managed_sessions AS s ON s.thread_id = e.thread_id
                WHERE e.state = 'pending' {severity_filter}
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
                event_dict["session_live"] = {
                    "status": str(row["session_status"]),
                    "active_flags": json.loads(row["session_active_flags_json"] or "[]"),
                    "consecutive_fails": int(row["session_consecutive_fails"] or 0),
                    "last_activity_at": int(row["session_last_activity_at"] or 0),
                }
            else:
                event_dict["session_live"] = None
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
                "glossary": json.loads(row["summary_glossary"] or "{}"),
                "updated_at": row["summary_updated_at"],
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
