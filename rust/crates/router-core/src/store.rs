//! 多宿主 SQLite WAL 本地持久化存储层（`router-core`）。
//!
//! 关键设计：
//! 1. 启用 WAL 模式 + 5000ms `busy_timeout`，支持常驻后台 Daemon、GPUI 主线程与 CLI 安全并发读写；
//! 2. 所有会话与项目级状态采用 `(host_id, thread_id)` / `(host_id, project_name)` 复合主键，彻底杜绝多宿主冲突；
//! 3. 展示标题由最新内容摘要驱动演进（`router_auto`），原始 Desktop 线程名保留在 `name` 字段；仅当用户在 Desktop 显式改名（`name` 变化）时采纳新名，并始终保留 `【HOLD】` 暂缓前缀；
//! 4. 内置 `import_from_legacy_sqlite`，一键幂等导入远端 `devbox` 旧 Python 版状态库中的高优主题、TODO、匹配缓存与定时任务。

use crate::config::{CROSS_HOST_GROUP_ID, OTHER_TASKS_PROJECT_NAME, TEMP_PROJECT_NAME};
use crate::models::{
    AnomalyRecord, DispatchAuditRecord, FollowupState, LivingSummary, PriorityFocus,
    PriorityMatchEntry, PriorityTodo, ProjectDigest, ProjectKey, ProjectTodoItem, RecoveryState,
    ProgressSuggestion, ProgressSuggestionItem, ProgressSuggestionKind, ProjectWorkstreamSummary,
    RouterChatMessage, RouterChatRole, ScheduleKind, ScheduledTask, SecretaryPrefCategory,
    SecretaryPreference, SecretaryQuestion, SecretaryQuestionKind, SecretaryQuestionOption,
    SessionDeferState, SessionKey, SessionRecord,
};
use crate::rules::{
    MAX_OPEN_PROGRESS_SUGGESTIONS, MAX_OPEN_SECRETARY_QUESTIONS, apply_content_driven_title,
    is_session_awaiting_user, is_session_deferred, session_turn_marker,
};
use anyhow::{Context, Result};
use rusqlite::{Connection, OpenFlags, OptionalExtension, params};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{SystemTime, UNIX_EPOCH};
use uuid::Uuid;

pub const SCHEMA_VERSION: &str = "2.0-rust-multihost";

const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS router_meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS hosts_config (
    host_id      TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    ssh_alias    TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    updated_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS managed_sessions (
    host_id                      TEXT NOT NULL,
    thread_id                    TEXT NOT NULL,
    host_display_name            TEXT NOT NULL,
    parent_thread_id             TEXT,
    project_name                 TEXT NOT NULL,
    project_source               TEXT NOT NULL DEFAULT 'desktop',
    project_host_id              TEXT,
    project_classify_fp          TEXT NOT NULL DEFAULT '',
    name                         TEXT,
    display_title                TEXT NOT NULL,
    title_source                 TEXT NOT NULL DEFAULT 'unknown',
    preview                      TEXT NOT NULL DEFAULT '',
    cwd                          TEXT,
    git_branch                   TEXT,
    rollout_path                 TEXT,
    source_kind                  TEXT NOT NULL DEFAULT 'vscode',
    is_automation                INTEGER NOT NULL DEFAULT 0,
    status                       TEXT NOT NULL,
    active_flags_json            TEXT NOT NULL DEFAULT '[]',
    active_turn_id               TEXT,
    latest_turn_id               TEXT,
    latest_turn_status           TEXT,
    latest_turn_error_json       TEXT,
    has_unread                   INTEGER NOT NULL DEFAULT 0,
    last_activity_at             INTEGER NOT NULL,
    waiting_since_at             INTEGER,
    consecutive_fails            INTEGER NOT NULL DEFAULT 0,
    last_seen_item_id            TEXT,
    in_progress_detail           TEXT,
    opening_user_prompt          TEXT NOT NULL DEFAULT '',
    recent_agent_msgs_json       TEXT NOT NULL DEFAULT '[]',
    recent_commands_json         TEXT NOT NULL DEFAULT '[]',
    recent_files_json            TEXT NOT NULL DEFAULT '[]',
    anomalies_json               TEXT NOT NULL DEFAULT '[]',
    bootstrap_done               INTEGER NOT NULL DEFAULT 0,
    summary_mission              TEXT NOT NULL DEFAULT '',
    summary_progress_short       TEXT NOT NULL DEFAULT '',
    summary_progress_detail      TEXT NOT NULL DEFAULT '',
    summary_blocker              TEXT NOT NULL DEFAULT '无',
    summary_next                 TEXT NOT NULL DEFAULT '',
    summary_followup_status      TEXT,
    summary_glossary_json        TEXT NOT NULL DEFAULT '{}',
    summary_updated_at           INTEGER,
    followup_status              TEXT,
    completed_turn_id            TEXT,
    completed_at                 INTEGER,
    read_at                      INTEGER,
    followup_suppressed_turn_id  TEXT,
    followup_suppressed_forever  INTEGER NOT NULL DEFAULT 0,
    read_idle_reminder_count     INTEGER NOT NULL DEFAULT 0,
    read_idle_last_reminded_at   INTEGER,
    muted_until                  INTEGER,
    defer_resume_at              INTEGER,
    defer_never_remind           INTEGER NOT NULL DEFAULT 0,
    defer_condition_note         TEXT,
    defer_turn_id                TEXT,
    defer_set_at                 INTEGER,
    defer_resumed_turn_id        TEXT,
    updated_at                   INTEGER NOT NULL,
    PRIMARY KEY (host_id, thread_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_host_project
    ON managed_sessions(host_id, project_name, last_activity_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_parent
    ON managed_sessions(host_id, parent_thread_id);

CREATE TABLE IF NOT EXISTS project_digests (
    host_id             TEXT NOT NULL,
    project_name        TEXT NOT NULL,
    progress_summary    TEXT NOT NULL,
    workstreams_json    TEXT NOT NULL DEFAULT '[]',
    key_todos_json      TEXT NOT NULL DEFAULT '[]',
    source_fingerprint  TEXT NOT NULL DEFAULT '',
    updated_at          INTEGER NOT NULL,
    PRIMARY KEY (host_id, project_name)
);

CREATE TABLE IF NOT EXISTS session_events (
    event_id      TEXT PRIMARY KEY,
    host_id       TEXT NOT NULL,
    thread_id     TEXT NOT NULL,
    severity      TEXT NOT NULL,
    event_type    TEXT NOT NULL,
    dedup_key     TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    state         TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    notified_at   INTEGER
);

CREATE INDEX IF NOT EXISTS idx_events_dedup
    ON session_events(dedup_key, created_at DESC);

CREATE TABLE IF NOT EXISTS dispatch_audit (
    dispatch_id       TEXT PRIMARY KEY,
    host_id           TEXT NOT NULL,
    target_thread_id  TEXT NOT NULL,
    strategy          TEXT NOT NULL,
    result_thread_id  TEXT,
    result_turn_id    TEXT,
    worktree_path     TEXT,
    status            TEXT NOT NULL,
    detail_json       TEXT NOT NULL DEFAULT '{}',
    created_at        INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dispatch_created
    ON dispatch_audit(created_at DESC);

CREATE TABLE IF NOT EXISTS session_recovery (
    host_id                TEXT NOT NULL,
    thread_id              TEXT NOT NULL,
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
    updated_at             INTEGER NOT NULL,
    PRIMARY KEY (host_id, thread_id)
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

CREATE TABLE IF NOT EXISTS priority_focuses (
    focus_id                TEXT PRIMARY KEY,
    name                    TEXT NOT NULL,
    description             TEXT NOT NULL DEFAULT '',
    scope                   TEXT NOT NULL DEFAULT 'topic',
    projects_json           TEXT NOT NULL DEFAULT '[]',
    keywords_json           TEXT NOT NULL DEFAULT '[]',
    pinned_thread_ids_json  TEXT NOT NULL DEFAULT '[]',
    excluded_thread_ids_json TEXT NOT NULL DEFAULT '[]',
    state                   TEXT NOT NULL DEFAULT 'active',
    last_user_engagement_at INTEGER NOT NULL,
    initial_scan_done       INTEGER NOT NULL DEFAULT 0,
    last_todo_scan_at       INTEGER,
    scan_cursors_json       TEXT NOT NULL DEFAULT '{}',
    fadeout_candidate_since INTEGER,
    fadeout_prompted_at     INTEGER,
    fadeout_cooldown_until  INTEGER,
    created_at              INTEGER NOT NULL,
    updated_at              INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS priority_match_cache (
    focus_id           TEXT NOT NULL,
    host_id            TEXT NOT NULL,
    thread_id          TEXT NOT NULL,
    verdict            INTEGER NOT NULL,
    confidence         TEXT NOT NULL DEFAULT 'medium',
    reason             TEXT NOT NULL DEFAULT '',
    input_fingerprint  TEXT NOT NULL DEFAULT '',
    judged_at          INTEGER NOT NULL,
    PRIMARY KEY (focus_id, host_id, thread_id)
);

CREATE TABLE IF NOT EXISTS priority_todos (
    todo_id                 TEXT PRIMARY KEY,
    focus_id                TEXT NOT NULL,
    host_id                 TEXT NOT NULL,
    source_thread_id        TEXT NOT NULL,
    related_thread_ids_json TEXT NOT NULL DEFAULT '[]',
    title                   TEXT NOT NULL,
    action_prompt           TEXT NOT NULL,
    evidence                TEXT NOT NULL DEFAULT '',
    fingerprint             TEXT NOT NULL,
    state                   TEXT NOT NULL DEFAULT 'proposed',
    snoozed_until           INTEGER,
    prompted_at             INTEGER,
    resolved_at             INTEGER,
    source_turn_id          TEXT,
    created_at              INTEGER NOT NULL,
    updated_at              INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_todos_focus_state
    ON priority_todos(focus_id, state, created_at DESC);

CREATE TABLE IF NOT EXISTS router_chat_messages (
    message_id              TEXT PRIMARY KEY,
    role                    TEXT NOT NULL,
    content                 TEXT NOT NULL,
    dispatch_proposal_json  TEXT,
    created_at              INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS secretary_preferences (
    pref_id       TEXT PRIMARY KEY,
    scope_project TEXT,
    category      TEXT NOT NULL,
    rule_text     TEXT NOT NULL,
    source        TEXT NOT NULL DEFAULT 'manual',
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_secretary_prefs_scope
    ON secretary_preferences(scope_project, updated_at DESC);

CREATE TABLE IF NOT EXISTS secretary_questions (
    question_id   TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    host_id       TEXT,
    project_name  TEXT,
    thread_id     TEXT,
    dedup_key     TEXT NOT NULL,
    question      TEXT NOT NULL,
    context       TEXT NOT NULL DEFAULT '',
    current_guess TEXT NOT NULL DEFAULT '',
    options_json  TEXT NOT NULL DEFAULT '[]',
    state         TEXT NOT NULL DEFAULT 'open',
    answer_text   TEXT,
    snoozed_until INTEGER,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_secretary_questions_state
    ON secretary_questions(state, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_secretary_questions_dedup
    ON secretary_questions(dedup_key, updated_at DESC);

CREATE TABLE IF NOT EXISTS progress_suggestions (
    suggestion_id            TEXT PRIMARY KEY,
    kind                     TEXT NOT NULL,
    dedup_key                TEXT NOT NULL,
    title                    TEXT NOT NULL,
    rationale                TEXT NOT NULL DEFAULT '',
    suggested_resume_at      INTEGER,
    suggested_never_remind   INTEGER NOT NULL DEFAULT 0,
    suggested_condition_note TEXT NOT NULL DEFAULT '',
    items_json               TEXT NOT NULL DEFAULT '[]',
    state                    TEXT NOT NULL DEFAULT 'open',
    created_at               INTEGER NOT NULL,
    updated_at               INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_progress_suggestions_state
    ON progress_suggestions(state, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_progress_suggestions_dedup
    ON progress_suggestions(dedup_key, updated_at DESC);
"#;

/// 旧版 `devbox` SQLite 导入结果统计。
#[derive(Debug, Clone, Default)]
pub struct LegacyImportReport {
    pub focuses_imported: usize,
    pub todos_imported: usize,
    pub match_cache_imported: usize,
    pub schedules_imported: usize,
}

/// 获取当前 Unix 秒级时间戳。
pub fn now_unix_ts() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// SQLite WAL 存储访问句柄（进程内复用单条持久连接，消除高频短连接反复 `open / PRAGMA / sqlite3ReadSchema` 开销）。
///
/// 性能取舍：
/// - 历史上每次查询/写入都重新 `Connection::open()`，在 5s 轮询与批量对账下会触发数百次 `open/unixShmMap/schema` 热点；
/// - 改为 `Arc<Mutex<Connection>>` 长连接复用 + 8MB 页缓存 + 批量事务写入，同一实例内串行复用连接，跨进程/跨实例仍依靠 WAL + `busy_timeout=5000` 并发。
#[derive(Debug, Clone)]
pub struct RouterStore {
    db_path: PathBuf,
    conn: Arc<Mutex<Connection>>,
}

impl RouterStore {
    /// 打开或初始化状态库，自动创建父目录、启用 WAL 模式并初始化表结构。
    pub fn open(db_path: impl Into<PathBuf>) -> Result<Self> {
        let path = db_path.into();
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)
                .with_context(|| format!("创建数据库目录失败: {}", parent.display()))?;
        }
        let conn = Connection::open(&path)
            .with_context(|| format!("打开 SQLite 失败: {}", path.display()))?;
        // `busy_timeout` 必须最先设置，保证多进程并发访问时平滑等待而不直接抛 SQLITE_BUSY
        conn.pragma_update(None, "busy_timeout", 5000)?;
        conn.pragma_update(None, "synchronous", "NORMAL")?;
        conn.pragma_update(None, "temp_store", "MEMORY")?;
        conn.pragma_update(None, "cache_size", -8000)?;
        let store = Self {
            db_path: path,
            conn: Arc::new(Mutex::new(conn)),
        };
        store.init_schema()?;
        Ok(store)
    }

    /// 返回底层 SQLite 文件路径。
    pub fn path(&self) -> &Path {
        &self.db_path
    }

    /// 获取复用的 SQLite 持久连接锁。
    ///
    /// 注意：不可在持有连接锁期间递归调用其他会调用 `self.connect()` 的方法，以免自死锁。
    fn connect(&self) -> Result<MutexGuard<'_, Connection>> {
        self.conn
            .lock()
            .map_err(|_| anyhow::anyhow!("SQLite 持久连接锁异常中断"))
    }

    /// 幂等建表并写入当前 Schema 版本号。
    fn init_schema(&self) -> Result<()> {
        let conn = self.connect()?;
        // WAL 模式持久化写入数据库文件头，仅在初始化阶段设置一次且受 busy_timeout 保护
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.execute_batch(SCHEMA_SQL)?;
        // 兼容旧版状态库：若 `project_digests` 缺少 `workstreams_json` 列则幂等补齐
        let mut stmt = conn.prepare("PRAGMA table_info(project_digests)")?;
        let has_workstreams: bool = stmt
            .query_map([], |row| row.get::<_, String>(1))?
            .filter_map(|r| r.ok())
            .any(|col| col == "workstreams_json");
        drop(stmt);
        if !has_workstreams {
            conn.execute(
                "ALTER TABLE project_digests ADD COLUMN workstreams_json TEXT NOT NULL DEFAULT '[]'",
                [],
            )?;
        }
        // 兼容旧版状态库：幂等补齐 `managed_sessions` 暂缓推进相关列
        let mut ms_stmt = conn.prepare("PRAGMA table_info(managed_sessions)")?;
        let existing_ms_cols: std::collections::HashSet<String> = ms_stmt
            .query_map([], |row| row.get::<_, String>(1))?
            .filter_map(|r| r.ok())
            .collect();
        drop(ms_stmt);
        for (col, ddl) in [
            (
                "defer_resume_at",
                "ALTER TABLE managed_sessions ADD COLUMN defer_resume_at INTEGER",
            ),
            (
                "defer_never_remind",
                "ALTER TABLE managed_sessions ADD COLUMN defer_never_remind INTEGER NOT NULL DEFAULT 0",
            ),
            (
                "defer_condition_note",
                "ALTER TABLE managed_sessions ADD COLUMN defer_condition_note TEXT",
            ),
            (
                "defer_turn_id",
                "ALTER TABLE managed_sessions ADD COLUMN defer_turn_id TEXT",
            ),
            (
                "defer_set_at",
                "ALTER TABLE managed_sessions ADD COLUMN defer_set_at INTEGER",
            ),
            (
                "defer_resumed_turn_id",
                "ALTER TABLE managed_sessions ADD COLUMN defer_resumed_turn_id TEXT",
            ),
            (
                "project_source",
                "ALTER TABLE managed_sessions ADD COLUMN project_source TEXT NOT NULL DEFAULT 'desktop'",
            ),
            (
                "project_host_id",
                "ALTER TABLE managed_sessions ADD COLUMN project_host_id TEXT",
            ),
            (
                "project_classify_fp",
                "ALTER TABLE managed_sessions ADD COLUMN project_classify_fp TEXT NOT NULL DEFAULT ''",
            ),
        ] {
            if !existing_ms_cols.contains(col) {
                conn.execute(ddl, [])?;
            }
        }
        // 幂等迁移历史「临时会话」记录为跨宿主待分类会话（「其他事项」），并清理旧版「临时会话」项目汇总
        conn.execute(
            "UPDATE managed_sessions
             SET project_name = ?1,
                 project_host_id = ?2,
                 project_source = 'unattached',
                 project_classify_fp = ''
             WHERE project_name = ?3 AND project_source != 'user_manual'",
            params![
                OTHER_TASKS_PROJECT_NAME,
                CROSS_HOST_GROUP_ID,
                TEMP_PROJECT_NAME
            ],
        )?;
        conn.execute(
            "DELETE FROM project_digests WHERE project_name = ?1",
            params![TEMP_PROJECT_NAME],
        )?;
        let ts = now_unix_ts();
        conn.execute(
            "INSERT INTO router_meta(key, value, updated_at) VALUES ('schema_version', ?, ?)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            params![SCHEMA_VERSION, ts],
        )?;
        Ok(())
    }

    /// 读取 `router_meta` 键值。
    pub fn get_meta(&self, key: &str) -> Result<Option<String>> {
        let conn = self.connect()?;
        conn.query_row(
            "SELECT value FROM router_meta WHERE key = ?",
            params![key],
            |row| row.get(0),
        )
        .optional()
        .map_err(Into::into)
    }

    /// 写入或更新 `router_meta` 键值。
    pub fn set_meta(&self, key: &str, value: &str) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "INSERT INTO router_meta(key, value, updated_at) VALUES (?, ?, ?)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            params![key, value, now_unix_ts()],
        )?;
        Ok(())
    }

    /// 读取全部宿主开关覆盖配置（`host_id -> enabled`）。
    pub fn list_host_overrides(&self) -> Result<HashMap<String, bool>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare("SELECT host_id, enabled FROM hosts_config")?;
        let rows = stmt.query_map([], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)? != 0))
        })?;
        let mut map = HashMap::new();
        for row in rows {
            let (hid, enabled) = row?;
            map.insert(hid, enabled);
        }
        Ok(map)
    }

    /// 持久化单个宿主的启用/停用偏好。
    pub fn set_host_enabled(
        &self,
        host_id: &str,
        display_name: &str,
        ssh_alias: Option<&str>,
        enabled: bool,
    ) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "INSERT INTO hosts_config(host_id, display_name, ssh_alias, enabled, updated_at)
             VALUES (?, ?, ?, ?, ?)
             ON CONFLICT(host_id) DO UPDATE SET
                display_name = excluded.display_name,
                ssh_alias = excluded.ssh_alias,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at",
            params![
                host_id,
                display_name,
                ssh_alias,
                if enabled { 1 } else { 0 },
                now_unix_ts()
            ],
        )?;
        Ok(())
    }

    /// 写入或增量合并单个受管会话的事实态（严格保护人工标题、已生成的 Living Summary 与用户静音/屏蔽态）。
    pub fn upsert_session_facts(&self, incoming: &SessionRecord) -> Result<()> {
        let conn = self.connect()?;
        self.upsert_session_facts_with_conn(&conn, incoming)
    }

    /// 在单次 SQLite 事务中批量写入或增量合并多个受管会话，将 30~100 次独立 WAL 提交合并为 1 次提交。
    pub fn upsert_session_facts_batch(&self, incoming: &[SessionRecord]) -> Result<()> {
        if incoming.is_empty() {
            return Ok(());
        }
        let mut conn = self.connect()?;
        let tx = conn.transaction()?;
        for sess in incoming {
            self.upsert_session_facts_with_conn(&tx, sess)?;
        }
        tx.commit()?;
        Ok(())
    }

    /// 在已有连接或事务内执行单条会话事实态的合并写入。
    fn upsert_session_facts_with_conn(
        &self,
        conn: &Connection,
        incoming: &SessionRecord,
    ) -> Result<()> {
        let existing = self.get_session_with_conn(conn, &incoming.host_id, &incoming.thread_id)?;

        // 标题合并策略：
        // 1. 摘要已产出内容驱动标题（`router_auto`）后，周期对账携带的未改动旧 Desktop `name` 不得把标题回滚；
        // 2. 仅当 Desktop `name` 实际发生变化（用户显式重命名）时，才立即采纳新 `name` 为 `user_manual`；
        // 3. 预览兜底标题（`preview`/`preview_fallback`）永不覆盖已有的 `user_manual` 或 `router_auto` 标题。
        let (display_title, title_source) = match &existing {
            Some(prev) => {
                let incoming_name = incoming
                    .name
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let prev_name = prev
                    .name
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                if incoming.title_source == "user_manual" {
                    if let Some(new_name) = incoming_name {
                        if prev.title_source == "router_auto" && incoming_name == prev_name {
                            (prev.display_title.clone(), prev.title_source.clone())
                        } else {
                            (new_name.to_string(), "user_manual".to_string())
                        }
                    } else {
                        (prev.display_title.clone(), prev.title_source.clone())
                    }
                } else if matches!(prev.title_source.as_str(), "user_manual" | "router_auto") {
                    (prev.display_title.clone(), prev.title_source.clone())
                } else {
                    (incoming.display_title.clone(), incoming.title_source.clone())
                }
            }
            None => (incoming.display_title.clone(), incoming.title_source.clone()),
        };

        // 项目归属保护：
        // 1. 用户手动锁定（user_manual）永久优先，绝不被自动识别或对账覆写；
        // 2. 显式 Desktop 项目/仓库（desktop）优先于未归属与自动专题；
        // 3. 未归属会话若已有自动语义归类（auto_topic），保留其归属与分类指纹，避免每 15 秒对账冲回兜底分组。
        let (project_name, project_host_id, project_source, project_classify_fp) = match &existing {
            Some(prev) if prev.project_source == "user_manual" => (
                prev.project_name.clone(),
                prev.project_host_id.clone(),
                "user_manual".to_string(),
                prev.project_classify_fp.clone(),
            ),
            _ if incoming.project_source == "desktop" => (
                incoming.project_name.clone(),
                None,
                "desktop".to_string(),
                String::new(),
            ),
            Some(prev)
                if incoming.project_source == "unattached" && prev.project_source == "auto_topic" =>
            {
                (
                    prev.project_name.clone(),
                    prev.project_host_id.clone(),
                    "auto_topic".to_string(),
                    prev.project_classify_fp.clone(),
                )
            }
            _ => (
                incoming.project_name.clone(),
                incoming.project_host_id.clone(),
                incoming.project_source.clone(),
                incoming.project_classify_fp.clone(),
            ),
        };

        // 跟进态迁移：检测 active -> idle 完成跃迁与 has_unread: true -> false 已读时刻
        let now_ts = now_unix_ts();
        let mut followup = existing
            .as_ref()
            .map(|e| e.followup.clone())
            .unwrap_or_else(|| incoming.followup.clone());

        if incoming.status == "active" {
            // 新回合开启，重置旧回合的已读未续计数
            followup.read_idle_reminder_count = 0;
            followup.read_idle_last_reminded_at = None;
            followup.completed_turn_id = Some("__pending__".to_string());
        } else {
            let prev_was_active = existing
                .as_ref()
                .map(|e| e.status == "active")
                .unwrap_or(false);
            if prev_was_active || followup.completed_at.is_none() {
                followup.completed_at = Some(incoming.last_activity_at.max(now_ts));
                followup.completed_turn_id = incoming
                    .latest_turn_id
                    .clone()
                    .or_else(|| Some(format!("baseline:{}", incoming.last_activity_at)));
                if !incoming.has_unread {
                    followup.read_at = Some(now_ts);
                }
            } else if existing.as_ref().map(|e| e.has_unread).unwrap_or(false)
                && !incoming.has_unread
                && followup.read_at.is_none()
            {
                followup.read_at = Some(now_ts);
            }
        }

        let waiting_since = if incoming.is_waiting_human() {
            existing
                .as_ref()
                .and_then(|e| e.waiting_since_at)
                .or(incoming.waiting_since_at)
                .or(Some(now_ts))
        } else {
            None
        };

        let summary = existing
            .as_ref()
            .filter(|e| e.bootstrap_done || !e.summary.mission.is_empty())
            .map(|e| e.summary.clone())
            .unwrap_or_else(|| incoming.summary.clone());
        let bootstrap_done = existing
            .as_ref()
            .map(|e| e.bootstrap_done)
            .unwrap_or(incoming.bootstrap_done);
        let muted_until = existing
            .as_ref()
            .and_then(|e| e.muted_until)
            .or(incoming.muted_until);

        // 保留用户设置的「暂缓推进」状态，但当会话重新进入活跃态或推进到新回合时自动解除暂缓
        let mut defer = existing
            .as_ref()
            .map(|e| e.defer.clone())
            .unwrap_or_else(|| incoming.defer.clone());
        let prev_turn = existing.as_ref().and_then(|e| e.latest_turn_id.as_deref());
        let new_turn = incoming.latest_turn_id.as_deref();
        let turn_advanced = matches!((prev_turn, new_turn), (Some(old), Some(new)) if old != new)
            || (defer.deferred_turn_id.is_some()
                && new_turn.is_some()
                && defer.deferred_turn_id.as_deref() != new_turn);
        if incoming.status == "active" || turn_advanced {
            defer = SessionDeferState::default();
            if followup.status.as_deref() == Some("on_hold") {
                followup.status = None;
            }
        }

        conn.execute(
            r#"
            INSERT INTO managed_sessions (
                host_id, thread_id, host_display_name, parent_thread_id, project_name,
                project_source, project_host_id, project_classify_fp,
                name, display_title, title_source, preview, cwd, git_branch, rollout_path,
                source_kind, is_automation, status, active_flags_json, active_turn_id,
                latest_turn_id, latest_turn_status, latest_turn_error_json, has_unread,
                last_activity_at, waiting_since_at, consecutive_fails, last_seen_item_id,
                in_progress_detail, opening_user_prompt, recent_agent_msgs_json,
                recent_commands_json, recent_files_json, anomalies_json,
                bootstrap_done, summary_mission, summary_progress_short, summary_progress_detail,
                summary_blocker, summary_next, summary_followup_status, summary_glossary_json,
                summary_updated_at, followup_status, completed_turn_id, completed_at, read_at,
                followup_suppressed_turn_id, followup_suppressed_forever,
                read_idle_reminder_count, read_idle_last_reminded_at, muted_until,
                defer_resume_at, defer_never_remind, defer_condition_note,
                defer_turn_id, defer_set_at, defer_resumed_turn_id, updated_at
            ) VALUES (
                ?1, ?2, ?3, ?4, ?5,
                ?57, ?58, ?59,
                ?6, ?7, ?8, ?9, ?10, ?11, ?12,
                ?13, ?14, ?15, ?16, ?17,
                ?18, ?19, ?20, ?21,
                ?22, ?23, ?24, ?25,
                ?26, ?27, ?28,
                ?29, ?30, ?31,
                ?32, ?33, ?34, ?35,
                ?36, ?37, ?38, ?39,
                ?40, ?41, ?42, ?43, ?44,
                ?45, ?46,
                ?47, ?48, ?49,
                ?50, ?51, ?52,
                ?53, ?54, ?55, ?56
            )
            ON CONFLICT(host_id, thread_id) DO UPDATE SET
                host_display_name = excluded.host_display_name,
                parent_thread_id = excluded.parent_thread_id,
                project_name = excluded.project_name,
                project_source = excluded.project_source,
                project_host_id = excluded.project_host_id,
                project_classify_fp = excluded.project_classify_fp,
                name = excluded.name,
                display_title = excluded.display_title,
                title_source = excluded.title_source,
                preview = excluded.preview,
                cwd = excluded.cwd,
                git_branch = excluded.git_branch,
                rollout_path = COALESCE(excluded.rollout_path, managed_sessions.rollout_path),
                source_kind = excluded.source_kind,
                is_automation = excluded.is_automation,
                status = excluded.status,
                active_flags_json = excluded.active_flags_json,
                active_turn_id = excluded.active_turn_id,
                latest_turn_id = COALESCE(excluded.latest_turn_id, managed_sessions.latest_turn_id),
                latest_turn_status = COALESCE(excluded.latest_turn_status, managed_sessions.latest_turn_status),
                latest_turn_error_json = excluded.latest_turn_error_json,
                has_unread = excluded.has_unread,
                last_activity_at = excluded.last_activity_at,
                waiting_since_at = excluded.waiting_since_at,
                consecutive_fails = excluded.consecutive_fails,
                last_seen_item_id = COALESCE(excluded.last_seen_item_id, managed_sessions.last_seen_item_id),
                in_progress_detail = excluded.in_progress_detail,
                opening_user_prompt = CASE
                    WHEN excluded.opening_user_prompt != '' THEN excluded.opening_user_prompt
                    ELSE managed_sessions.opening_user_prompt
                END,
                recent_agent_msgs_json = excluded.recent_agent_msgs_json,
                recent_commands_json = excluded.recent_commands_json,
                recent_files_json = excluded.recent_files_json,
                anomalies_json = excluded.anomalies_json,
                followup_status = excluded.followup_status,
                completed_turn_id = excluded.completed_turn_id,
                completed_at = excluded.completed_at,
                read_at = excluded.read_at,
                read_idle_reminder_count = excluded.read_idle_reminder_count,
                read_idle_last_reminded_at = excluded.read_idle_last_reminded_at,
                defer_resume_at = excluded.defer_resume_at,
                defer_never_remind = excluded.defer_never_remind,
                defer_condition_note = excluded.defer_condition_note,
                defer_turn_id = excluded.defer_turn_id,
                defer_set_at = excluded.defer_set_at,
                defer_resumed_turn_id = excluded.defer_resumed_turn_id,
                updated_at = excluded.updated_at
            "#,
            params![
                incoming.host_id,
                incoming.thread_id,
                incoming.host_display_name,
                incoming.parent_thread_id,
                project_name,
                incoming.name,
                display_title,
                title_source,
                incoming.preview,
                incoming.cwd,
                incoming.git_branch,
                incoming.rollout_path,
                incoming.source_kind,
                if incoming.is_automation { 1 } else { 0 },
                incoming.status,
                serde_json::to_string(&incoming.active_flags)?,
                incoming.active_turn_id,
                incoming.latest_turn_id,
                incoming.latest_turn_status,
                incoming
                    .latest_turn_error
                    .as_ref()
                    .map(serde_json::to_string)
                    .transpose()?,
                if incoming.has_unread { 1 } else { 0 },
                incoming.last_activity_at,
                waiting_since,
                incoming.consecutive_fails,
                incoming.last_seen_item_id,
                incoming.in_progress_detail,
                incoming.opening_user_prompt,
                serde_json::to_string(&incoming.recent_agent_msgs)?,
                serde_json::to_string(&incoming.recent_commands)?,
                serde_json::to_string(&incoming.recent_files)?,
                serde_json::to_string(&incoming.anomalies)?,
                if bootstrap_done { 1 } else { 0 },
                summary.mission,
                summary.progress_short,
                summary.progress_detail,
                summary.blocker_or_risk,
                summary.next_step,
                summary.followup_status,
                serde_json::to_string(&summary.glossary)?,
                summary.updated_at,
                followup.status,
                followup.completed_turn_id,
                followup.completed_at,
                followup.read_at,
                followup.suppressed_turn_id,
                if followup.suppressed_forever { 1 } else { 0 },
                followup.read_idle_reminder_count,
                followup.read_idle_last_reminded_at,
                muted_until,
                defer.resume_at,
                if defer.never_remind { 1 } else { 0 },
                defer.condition_note,
                defer.deferred_turn_id,
                defer.deferred_at,
                defer.resumed_turn_id,
                now_ts,
                project_source,
                project_host_id,
                project_classify_fp,
            ],
        )?;
        Ok(())
    }

    /// 写回单会话的 Living Summary，并同步以最新内容推荐标题更新展示标题（保留原始 `name` 与 `【HOLD】` 前缀）。
    pub fn save_session_summary(
        &self,
        host_id: &str,
        thread_id: &str,
        summary: &LivingSummary,
        recommended_title: Option<&str>,
    ) -> Result<()> {
        let conn = self.connect()?;
        let ts = now_unix_ts();
        let existing = self.get_session_with_conn(&conn, host_id, thread_id)?;
        let (new_title, new_source) = match (&existing, recommended_title) {
            (Some(prev), Some(rec)) => {
                match apply_content_driven_title(rec, &prev.display_title, prev.name.as_deref()) {
                    Some(title) => (Some(title), Some("router_auto".to_string())),
                    None => (None, None),
                }
            }
            _ => (None, None),
        };
        // 若用户在摘要生成期间已显式标记暂缓，避免异步回写的摘要覆盖 `on_hold` 状态
        let keep_deferred_hold = existing
            .as_ref()
            .map(|e| {
                e.defer.never_remind
                    || e.defer.resume_at.map(|r| r > ts).unwrap_or(false)
            })
            .unwrap_or(false);
        let effective_followup_status = if keep_deferred_hold {
            Some("on_hold")
        } else {
            summary.followup_status.as_deref()
        };

        conn.execute(
            r#"
            UPDATE managed_sessions SET
                bootstrap_done = 1,
                summary_mission = ?1,
                summary_progress_short = ?2,
                summary_progress_detail = ?3,
                summary_blocker = ?4,
                summary_next = ?5,
                summary_followup_status = ?6,
                followup_status = COALESCE(?13, followup_status),
                summary_glossary_json = ?7,
                summary_updated_at = ?8,
                display_title = COALESCE(?9, display_title),
                title_source = COALESCE(?10, title_source),
                updated_at = ?8
            WHERE host_id = ?11 AND thread_id = ?12
            "#,
            params![
                summary.mission,
                summary.progress_short,
                summary.progress_detail,
                summary.blocker_or_risk,
                summary.next_step,
                summary.followup_status,
                serde_json::to_string(&summary.glossary)?,
                ts,
                new_title,
                new_source,
                host_id,
                thread_id,
                effective_followup_status,
            ],
        )?;
        Ok(())
    }

    /// 自动清理指定宿主中已归档或不存在于最新未归档快照的会话记录（对齐 Q3 口径）。
    pub fn prune_missing_sessions_for_host(
        &self,
        host_id: &str,
        live_thread_ids: &[String],
    ) -> Result<usize> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare("SELECT thread_id FROM managed_sessions WHERE host_id = ?")?;
        let existing: Vec<String> = stmt
            .query_map(params![host_id], |row| row.get(0))?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let live_set: std::collections::HashSet<&str> =
            live_thread_ids.iter().map(String::as_str).collect();
        let mut removed = 0usize;
        for tid in existing {
            if !live_set.contains(tid.as_str()) {
                conn.execute(
                    "DELETE FROM managed_sessions WHERE host_id = ? AND thread_id = ?",
                    params![host_id, tid],
                )?;
                removed += 1;
            }
        }
        Ok(removed)
    }

    /// 清理已无任何顶层会话归属的孤立项目汇总（例如重命名项目、语义改归属或跨宿主合卡后的旧汇总行）。
    pub fn prune_orphan_project_digests(&self) -> Result<usize> {
        let conn = self.connect()?;
        let removed = conn.execute(
            "DELETE FROM project_digests
             WHERE NOT EXISTS (
                 SELECT 1 FROM managed_sessions ms
                 WHERE COALESCE(NULLIF(ms.project_host_id, ''), ms.host_id) = project_digests.host_id
                   AND ms.project_name = project_digests.project_name
                   AND ms.parent_thread_id IS NULL
             )",
            [],
        )?;
        Ok(removed)
    }

    /// 写回未归属会话的后台自动语义归类结果（绝不覆写 `desktop` 或 `user_manual` 会话）。
    ///
    /// 返回 `Ok(Some((old_pk, new_pk)))` 便于调用方仅对受影响的旧/新项目卡片触发增量汇总刷新。
    pub fn apply_auto_project_assignment(
        &self,
        host_id: &str,
        thread_id: &str,
        project_name: &str,
        project_host_id: Option<&str>,
        classify_fp: &str,
    ) -> Result<Option<(ProjectKey, ProjectKey)>> {
        let clean_name = project_name.trim();
        if clean_name.is_empty() {
            return Ok(None);
        }
        let conn = self.connect()?;
        let Some(existing) = self.get_session_with_conn(&conn, host_id, thread_id)? else {
            return Ok(None);
        };
        if !existing.is_auto_classifiable() {
            return Ok(None);
        }
        let old_pk = existing.project_key();
        let norm_proj_host = project_host_id
            .map(str::trim)
            .filter(|s| !s.is_empty() && *s != host_id)
            .map(String::from);
        let changed = conn.execute(
            "UPDATE managed_sessions
             SET project_name = ?1,
                 project_host_id = ?2,
                 project_source = 'auto_topic',
                 project_classify_fp = ?3,
                 updated_at = ?4
             WHERE host_id = ?5
               AND thread_id = ?6
               AND project_source IN ('unattached', 'auto_topic')",
            params![
                clean_name,
                norm_proj_host,
                classify_fp,
                now_unix_ts(),
                host_id,
                thread_id
            ],
        )?;
        if changed == 0 {
            return Ok(None);
        }
        let new_pk = ProjectKey::new(norm_proj_host.as_deref().unwrap_or(host_id), clean_name);
        Ok(Some((old_pk, new_pk)))
    }

    /// 用户手动指定并永久锁定会话的项目/专题归属（`project_source = "user_manual"`）。
    pub fn set_manual_project_assignment(
        &self,
        host_id: &str,
        thread_id: &str,
        project_name: &str,
        project_host_id: Option<&str>,
    ) -> Result<Option<(ProjectKey, ProjectKey)>> {
        let clean_name = project_name.trim();
        if clean_name.is_empty() {
            return Ok(None);
        }
        let conn = self.connect()?;
        let Some(existing) = self.get_session_with_conn(&conn, host_id, thread_id)? else {
            return Ok(None);
        };
        let old_pk = existing.project_key();
        let norm_proj_host = project_host_id
            .map(str::trim)
            .filter(|s| !s.is_empty() && *s != host_id)
            .map(String::from);
        conn.execute(
            "UPDATE managed_sessions
             SET project_name = ?1,
                 project_host_id = ?2,
                 project_source = 'user_manual',
                 project_classify_fp = '',
                 updated_at = ?3
             WHERE host_id = ?4 AND thread_id = ?5",
            params![clean_name, norm_proj_host, now_unix_ts(), host_id, thread_id],
        )?;
        let new_pk = ProjectKey::new(norm_proj_host.as_deref().unwrap_or(host_id), clean_name);
        Ok(Some((old_pk, new_pk)))
    }

    /// 解除用户手动锁定并恢复为自动识别归属（同时清空 `project_classify_fp` 以便未归属会话重新参与语义归类）。
    pub fn reset_session_project_to_auto(
        &self,
        host_id: &str,
        thread_id: &str,
        inferred_project_name: &str,
        inferred_project_host_id: Option<&str>,
        inferred_project_source: &str,
    ) -> Result<Option<(ProjectKey, ProjectKey)>> {
        let clean_name = inferred_project_name.trim();
        if clean_name.is_empty() {
            return Ok(None);
        }
        let conn = self.connect()?;
        let Some(existing) = self.get_session_with_conn(&conn, host_id, thread_id)? else {
            return Ok(None);
        };
        let old_pk = existing.project_key();
        let norm_proj_host = inferred_project_host_id
            .map(str::trim)
            .filter(|s| !s.is_empty() && *s != host_id)
            .map(String::from);
        conn.execute(
            "UPDATE managed_sessions
             SET project_name = ?1,
                 project_host_id = ?2,
                 project_source = ?3,
                 project_classify_fp = '',
                 updated_at = ?4
             WHERE host_id = ?5 AND thread_id = ?6",
            params![
                clean_name,
                norm_proj_host,
                inferred_project_source,
                now_unix_ts(),
                host_id,
                thread_id
            ],
        )?;
        let new_pk = ProjectKey::new(norm_proj_host.as_deref().unwrap_or(host_id), clean_name);
        Ok(Some((old_pk, new_pk)))
    }

    /// 读取单条受管会话。
    pub fn get_session(&self, host_id: &str, thread_id: &str) -> Result<Option<SessionRecord>> {
        let conn = self.connect()?;
        self.get_session_with_conn(&conn, host_id, thread_id)
    }

    fn get_session_with_conn(
        &self,
        conn: &Connection,
        host_id: &str,
        thread_id: &str,
    ) -> Result<Option<SessionRecord>> {
        conn.query_row(
            "SELECT * FROM managed_sessions WHERE host_id = ? AND thread_id = ?",
            params![host_id, thread_id],
            Self::row_to_session,
        )
        .optional()
        .map_err(Into::into)
    }

    /// 列出全部顶层受管会话（不含子代理，按最近活跃倒序）。
    pub fn list_top_sessions(&self) -> Result<Vec<SessionRecord>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT * FROM managed_sessions
             WHERE parent_thread_id IS NULL
             ORDER BY last_activity_at DESC",
        )?;
        let rows = stmt.query_map([], Self::row_to_session)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    /// 静音指定会话到目标时间戳（秒）。
    pub fn mute_session(&self, host_id: &str, thread_id: &str, until_ts: i64) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "UPDATE managed_sessions SET muted_until = ?, updated_at = ?
             WHERE host_id = ? AND thread_id = ?",
            params![until_ts, now_unix_ts(), host_id, thread_id],
        )?;
        Ok(())
    }

    /// 屏蔽指定会话的滞留跟进提醒（支持仅屏蔽本轮或整个会话永久屏蔽）。
    pub fn suppress_session_followup(
        &self,
        host_id: &str,
        thread_id: &str,
        forever: bool,
    ) -> Result<()> {
        let conn = self.connect()?;
        let current_turn = self
            .get_session_with_conn(&conn, host_id, thread_id)?
            .and_then(|s| s.followup.completed_turn_id.or(s.latest_turn_id))
            .unwrap_or_else(|| "current".to_string());
        let ts = now_unix_ts();
        if forever {
            conn.execute(
                "UPDATE managed_sessions
                 SET followup_suppressed_forever = 1,
                     followup_status = 'completed',
                     defer_condition_note = NULL,
                     updated_at = ?
                 WHERE host_id = ? AND thread_id = ?",
                params![ts, host_id, thread_id],
            )?;
        } else {
            conn.execute(
                "UPDATE managed_sessions
                 SET followup_suppressed_turn_id = ?,
                     followup_status = 'completed',
                     defer_condition_note = NULL,
                     updated_at = ?
                 WHERE host_id = ? AND thread_id = ?",
                params![current_turn, ts, host_id, thread_id],
            )?;
        }
        Ok(())
    }

    /// 将指定会话标记为「暂缓推进」，可设定自动恢复提醒时间或「永不提醒」及恢复条件备注。
    pub fn defer_session(
        &self,
        host_id: &str,
        thread_id: &str,
        resume_at: Option<i64>,
        never_remind: bool,
        condition_note: Option<&str>,
    ) -> Result<()> {
        let conn = self.connect()?;
        let turn_marker = self
            .get_session_with_conn(&conn, host_id, thread_id)?
            .map(|s| session_turn_marker(&s));
        let cleaned_note = condition_note
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from);
        let effective_resume_at = if never_remind { None } else { resume_at };
        let ts = now_unix_ts();
        conn.execute(
            "UPDATE managed_sessions
             SET defer_resume_at = ?1,
                 defer_never_remind = ?2,
                 defer_condition_note = ?3,
                 defer_turn_id = ?4,
                 defer_set_at = ?5,
                 defer_resumed_turn_id = NULL,
                 followup_status = 'on_hold',
                 read_idle_reminder_count = 0,
                 read_idle_last_reminded_at = NULL,
                 updated_at = ?5
             WHERE host_id = ?6 AND thread_id = ?7",
            params![
                effective_resume_at,
                if never_remind { 1 } else { 0 },
                cleaned_note,
                turn_marker,
                ts,
                host_id,
                thread_id,
            ],
        )?;
        Ok(())
    }

    /// 手动恢复已暂缓会话，记录当前回合的恢复覆写以同时解除 `【HOLD】`/`on_hold` 的自动隐藏。
    pub fn resume_session(&self, host_id: &str, thread_id: &str) -> Result<()> {
        let conn = self.connect()?;
        let turn_marker = self
            .get_session_with_conn(&conn, host_id, thread_id)?
            .map(|s| session_turn_marker(&s));
        let ts = now_unix_ts();
        conn.execute(
            "UPDATE managed_sessions
             SET defer_resume_at = NULL,
                 defer_never_remind = 0,
                 defer_condition_note = NULL,
                 defer_turn_id = NULL,
                 defer_set_at = NULL,
                 defer_resumed_turn_id = ?1,
                 followup_status = CASE WHEN followup_status = 'on_hold' THEN 'completed' ELSE followup_status END,
                 updated_at = ?2
             WHERE host_id = ?3 AND thread_id = ?4",
            params![turn_marker, ts, host_id, thread_id],
        )?;
        Ok(())
    }

    /// 唤醒所有已到达预定恢复时间（`defer_resume_at <= now_ts` 且非永不提醒）的暂缓会话，
    /// 将其重新转入 `awaiting_user` 待跟进状态并保留用户备注的继续推进条件。
    pub fn wake_due_deferred_sessions(&self, now_ts: i64) -> Result<Vec<SessionRecord>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT * FROM managed_sessions
             WHERE parent_thread_id IS NULL
               AND defer_never_remind = 0
               AND defer_resume_at IS NOT NULL
               AND defer_resume_at <= ?1",
        )?;
        let due: Vec<SessionRecord> = stmt
            .query_map(params![now_ts], Self::row_to_session)?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        drop(stmt);

        let mut woken = Vec::with_capacity(due.len());
        for mut sess in due {
            let turn_marker = session_turn_marker(&sess);
            conn.execute(
                "UPDATE managed_sessions
                 SET defer_resume_at = NULL,
                     defer_never_remind = 0,
                     defer_turn_id = NULL,
                     defer_set_at = NULL,
                     defer_resumed_turn_id = ?1,
                     followup_status = 'awaiting_user',
                     followup_suppressed_turn_id = NULL,
                     followup_suppressed_forever = 0,
                     read_idle_reminder_count = 0,
                     read_idle_last_reminded_at = NULL,
                     updated_at = ?2
                 WHERE host_id = ?3 AND thread_id = ?4",
                params![turn_marker, now_ts, sess.host_id, sess.thread_id],
            )?;
            sess.defer.resume_at = None;
            sess.defer.never_remind = false;
            sess.defer.deferred_turn_id = None;
            sess.defer.deferred_at = None;
            sess.defer.resumed_turn_id = Some(turn_marker);
            sess.followup.status = Some("awaiting_user".to_string());
            sess.followup.suppressed_turn_id = None;
            sess.followup.suppressed_forever = false;
            woken.push(sess);
        }
        Ok(woken)
    }

    /// 推进单会话的「已读未续」提醒计数与最近提醒时间戳。
    pub fn record_read_idle_reminded(&self, host_id: &str, thread_id: &str, ts: i64) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "UPDATE managed_sessions
             SET read_idle_reminder_count = read_idle_reminder_count + 1,
                 read_idle_last_reminded_at = ?,
                 updated_at = ?
             WHERE host_id = ? AND thread_id = ?",
            params![ts, ts, host_id, thread_id],
        )?;
        Ok(())
    }

    /// 保存或更新项目级压缩汇总（Project Digest）。
    pub fn upsert_project_digest(&self, digest: &ProjectDigest) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "INSERT INTO project_digests(host_id, project_name, progress_summary, workstreams_json, key_todos_json, source_fingerprint, updated_at)
             VALUES (?, ?, ?, ?, ?, ?, ?)
             ON CONFLICT(host_id, project_name) DO UPDATE SET
                progress_summary = excluded.progress_summary,
                workstreams_json = excluded.workstreams_json,
                key_todos_json = excluded.key_todos_json,
                source_fingerprint = excluded.source_fingerprint,
                updated_at = excluded.updated_at",
            params![
                digest.host_id,
                digest.project_name,
                digest.progress_summary,
                serde_json::to_string(&digest.workstreams)?,
                serde_json::to_string(&digest.key_todos)?,
                digest.source_fingerprint,
                digest.updated_at,
            ],
        )?;
        Ok(())
    }

    /// 读取全部项目级汇总缓存。
    pub fn list_project_digests(&self) -> Result<Vec<ProjectDigest>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT host_id, project_name, progress_summary, workstreams_json, key_todos_json, source_fingerprint, updated_at
             FROM project_digests",
        )?;
        let rows = stmt.query_map([], |row| {
            let workstreams_json: String = row.get(3)?;
            let todos_json: String = row.get(4)?;
            let workstreams: Vec<ProjectWorkstreamSummary> =
                serde_json::from_str(&workstreams_json).unwrap_or_default();
            let key_todos: Vec<ProjectTodoItem> =
                serde_json::from_str(&todos_json).unwrap_or_default();
            Ok(ProjectDigest {
                host_id: row.get(0)?,
                project_name: row.get(1)?,
                progress_summary: row.get(2)?,
                workstreams,
                key_todos,
                source_fingerprint: row.get(5)?,
                updated_at: row.get(6)?,
                is_refreshing: false,
            })
        })?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    /// 按冷却窗口去重写入事件，并返回是否属于首次应触发通知的新事件。
    pub fn record_event_if_cooled(
        &self,
        host_id: &str,
        thread_id: &str,
        severity: &str,
        event_type: &str,
        dedup_key: &str,
        payload: &Value,
        cooldown_secs: u64,
    ) -> Result<bool> {
        let conn = self.connect()?;
        let ts = now_unix_ts();
        let latest: Option<i64> = conn
            .query_row(
                "SELECT created_at FROM session_events WHERE dedup_key = ? ORDER BY created_at DESC LIMIT 1",
                params![dedup_key],
                |row| row.get(0),
            )
            .optional()?;
        if let Some(prev_ts) = latest {
            if ts - prev_ts < cooldown_secs as i64 {
                return Ok(false);
            }
        }
        let event_id = format!("evt_{}", &Uuid::new_v4().simple().to_string()[..12]);
        conn.execute(
            "INSERT INTO session_events(event_id, host_id, thread_id, severity, event_type, dedup_key, payload_json, state, created_at, notified_at)
             VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
            params![
                event_id,
                host_id,
                thread_id,
                severity,
                event_type,
                dedup_key,
                serde_json::to_string(payload)?,
                ts,
                ts
            ],
        )?;
        Ok(true)
    }

    /// 写入派发审计记录（供高优血缘召回和淡出评估使用）。
    #[allow(clippy::too_many_arguments)]
    pub fn record_dispatch_audit(
        &self,
        host_id: &str,
        target_thread_id: &str,
        strategy: &str,
        result_thread_id: Option<&str>,
        result_turn_id: Option<&str>,
        worktree_path: Option<&str>,
        status: &str,
        detail: &Value,
    ) -> Result<String> {
        let conn = self.connect()?;
        let dispatch_id = format!("dsp_{}", &Uuid::new_v4().simple().to_string()[..10]);
        conn.execute(
            "INSERT INTO dispatch_audit(dispatch_id, host_id, target_thread_id, strategy, result_thread_id, result_turn_id, worktree_path, status, detail_json, created_at)
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params![
                dispatch_id,
                host_id,
                target_thread_id,
                strategy,
                result_thread_id,
                result_turn_id,
                worktree_path,
                status,
                serde_json::to_string(detail)?,
                now_unix_ts()
            ],
        )?;
        Ok(dispatch_id)
    }

    /// 读取近期派发审计记录。
    pub fn list_recent_dispatches(&self, limit: usize) -> Result<Vec<DispatchAuditRecord>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT dispatch_id, host_id, target_thread_id, strategy, result_thread_id, result_turn_id, worktree_path, status, detail_json, created_at
             FROM dispatch_audit ORDER BY created_at DESC LIMIT ?",
        )?;
        let rows = stmt.query_map(params![limit as i64], |row| {
            let detail_raw: String = row.get(8)?;
            Ok(DispatchAuditRecord {
                dispatch_id: row.get(0)?,
                host_id: row.get(1)?,
                target_thread_id: row.get(2)?,
                strategy: row.get(3)?,
                result_thread_id: row.get(4)?,
                result_turn_id: row.get(5)?,
                worktree_path: row.get(6)?,
                status: row.get(7)?,
                detail: serde_json::from_str(&detail_raw).unwrap_or(Value::Null),
                created_at: row.get(9)?,
            })
        })?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    /// 读取单个会话的自动恢复状态。
    pub fn get_recovery(&self, host_id: &str, thread_id: &str) -> Result<Option<RecoveryState>> {
        let conn = self.connect()?;
        conn.query_row(
            "SELECT * FROM session_recovery WHERE host_id = ? AND thread_id = ?",
            params![host_id, thread_id],
            Self::row_to_recovery,
        )
        .optional()
        .map_err(Into::into)
    }

    /// 一次性读取全部会话的自动恢复状态，供 5s 周期巡检按内存哈希表查询，避免 N+1 次逐会话查库。
    pub fn list_all_recoveries(&self) -> Result<HashMap<SessionKey, RecoveryState>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare("SELECT * FROM session_recovery")?;
        let rows = stmt.query_map([], Self::row_to_recovery)?;
        let mut out = HashMap::new();
        for row in rows {
            let rec = row?;
            out.insert(SessionKey::new(&rec.host_id, &rec.thread_id), rec);
        }
        Ok(out)
    }

    fn row_to_recovery(row: &rusqlite::Row<'_>) -> rusqlite::Result<RecoveryState> {
        let hist_raw: String = row.get("history_json")?;
        Ok(RecoveryState {
            host_id: row.get("host_id")?,
            thread_id: row.get("thread_id")?,
            error_class: row.get("error_class")?,
            attempts: row.get::<_, i64>("attempts")? as u32,
            chain_attempts: row.get::<_, i64>("chain_attempts")? as u32,
            phase: row.get("phase")?,
            last_failed_turn_id: row.get("last_failed_turn_id")?,
            last_recovery_turn_id: row.get("last_recovery_turn_id")?,
            last_action: row.get("last_action")?,
            phase_started_at: row.get("phase_started_at")?,
            next_retry_at: row.get("next_retry_at")?,
            last_error_summary: row.get("last_error_summary")?,
            history: serde_json::from_str(&hist_raw).unwrap_or_default(),
            updated_at: row.get("updated_at")?,
        })
    }

    /// 保存或更新单会话自动恢复状态机。
    pub fn upsert_recovery(&self, state: &RecoveryState) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "INSERT INTO session_recovery (
                host_id, thread_id, error_class, attempts, chain_attempts, phase,
                last_failed_turn_id, last_recovery_turn_id, last_action,
                phase_started_at, next_retry_at, last_error_summary, history_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(host_id, thread_id) DO UPDATE SET
                error_class = excluded.error_class,
                attempts = excluded.attempts,
                chain_attempts = excluded.chain_attempts,
                phase = excluded.phase,
                last_failed_turn_id = excluded.last_failed_turn_id,
                last_recovery_turn_id = excluded.last_recovery_turn_id,
                last_action = excluded.last_action,
                phase_started_at = excluded.phase_started_at,
                next_retry_at = excluded.next_retry_at,
                last_error_summary = excluded.last_error_summary,
                history_json = excluded.history_json,
                updated_at = excluded.updated_at",
            params![
                state.host_id,
                state.thread_id,
                state.error_class,
                state.attempts as i64,
                state.chain_attempts as i64,
                state.phase,
                state.last_failed_turn_id,
                state.last_recovery_turn_id,
                state.last_action,
                state.phase_started_at,
                state.next_retry_at,
                state.last_error_summary,
                serde_json::to_string(&state.history)?,
                state.updated_at,
            ],
        )?;
        Ok(())
    }

    /// 清除已恢复健康会话的自动恢复记录。
    pub fn delete_recovery(&self, host_id: &str, thread_id: &str) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "DELETE FROM session_recovery WHERE host_id = ? AND thread_id = ?",
            params![host_id, thread_id],
        )?;
        Ok(())
    }

    /// 列出全部高优主题（可按 `only_active` 过滤）。
    pub fn list_priority_focuses(&self, only_active: bool) -> Result<Vec<PriorityFocus>> {
        let conn = self.connect()?;
        // 按不可变的 created_at + focus_id 升序固定高优主题条展示位置，避免后台扫描刷新 updated_at 时左右互换
        let sql = if only_active {
            "SELECT * FROM priority_focuses WHERE state = 'active' ORDER BY created_at ASC, focus_id ASC"
        } else {
            "SELECT * FROM priority_focuses ORDER BY CASE state WHEN 'active' THEN 0 ELSE 1 END, created_at ASC, focus_id ASC"
        };
        let mut stmt = conn.prepare(sql)?;
        let rows = stmt.query_map([], Self::row_to_priority_focus)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    /// 创建或更新一条高优主题。
    pub fn upsert_priority_focus(&self, focus: &PriorityFocus) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "INSERT INTO priority_focuses (
                focus_id, name, description, scope, projects_json, keywords_json,
                pinned_thread_ids_json, excluded_thread_ids_json, state,
                last_user_engagement_at, initial_scan_done, last_todo_scan_at,
                scan_cursors_json, fadeout_candidate_since, fadeout_prompted_at,
                fadeout_cooldown_until, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(focus_id) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                scope = excluded.scope,
                projects_json = excluded.projects_json,
                keywords_json = excluded.keywords_json,
                pinned_thread_ids_json = excluded.pinned_thread_ids_json,
                excluded_thread_ids_json = excluded.excluded_thread_ids_json,
                state = excluded.state,
                last_user_engagement_at = excluded.last_user_engagement_at,
                initial_scan_done = excluded.initial_scan_done,
                last_todo_scan_at = excluded.last_todo_scan_at,
                scan_cursors_json = excluded.scan_cursors_json,
                fadeout_candidate_since = excluded.fadeout_candidate_since,
                fadeout_prompted_at = excluded.fadeout_prompted_at,
                fadeout_cooldown_until = excluded.fadeout_cooldown_until,
                updated_at = excluded.updated_at",
            params![
                focus.focus_id,
                focus.name,
                focus.description,
                focus.scope,
                serde_json::to_string(&focus.projects)?,
                serde_json::to_string(&focus.keywords)?,
                serde_json::to_string(&focus.pinned_thread_ids)?,
                serde_json::to_string(&focus.excluded_thread_ids)?,
                focus.state,
                focus.last_user_engagement_at,
                if focus.initial_scan_done { 1 } else { 0 },
                focus.last_todo_scan_at,
                serde_json::to_string(&focus.scan_cursors)?,
                focus.fadeout_candidate_since,
                focus.fadeout_prompted_at,
                focus.fadeout_cooldown_until,
                focus.created_at,
                focus.updated_at,
            ],
        )?;
        Ok(())
    }

    /// 更新高优主题状态（如降回普通 `downgraded` 或恢复 `active`）。
    pub fn set_priority_focus_state(&self, focus_id: &str, state: &str) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "UPDATE priority_focuses SET state = ?, fadeout_candidate_since = NULL, fadeout_prompted_at = NULL, updated_at = ? WHERE focus_id = ?",
            params![state, now_unix_ts(), focus_id],
        )?;
        Ok(())
    }

    /// 用户点击「保持高优」时刷新投入时间并设置淡出冷却期。
    pub fn keep_priority_focus_high(&self, focus_id: &str, cooldown_secs: u64) -> Result<()> {
        let conn = self.connect()?;
        let ts = now_unix_ts();
        conn.execute(
            "UPDATE priority_focuses
             SET state = 'active',
                 last_user_engagement_at = MAX(last_user_engagement_at, ?1),
                 fadeout_candidate_since = NULL,
                 fadeout_prompted_at = NULL,
                 fadeout_cooldown_until = ?2,
                 updated_at = ?1
             WHERE focus_id = ?3",
            params![ts, ts + cooldown_secs as i64, focus_id],
        )?;
        Ok(())
    }

    /// 更新高优主题的淡出消抖时间戳与推送时间。
    pub fn update_focus_fadeout(
        &self,
        focus_id: &str,
        latest_engagement: i64,
        candidate_since: Option<i64>,
        prompted_at: Option<i64>,
    ) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "UPDATE priority_focuses
             SET last_user_engagement_at = MAX(last_user_engagement_at, ?1),
                 fadeout_candidate_since = ?2,
                 fadeout_prompted_at = COALESCE(?3, fadeout_prompted_at),
                 updated_at = ?4
             WHERE focus_id = ?5",
            params![
                latest_engagement,
                candidate_since,
                prompted_at,
                now_unix_ts(),
                focus_id
            ],
        )?;
        Ok(())
    }

    /// 读取全量高优语义精判缓存，键为 `(focus_id, host_id, thread_id)`。
    pub fn get_priority_match_cache(
        &self,
    ) -> Result<HashMap<(String, String, String), PriorityMatchEntry>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare("SELECT * FROM priority_match_cache")?;
        let rows = stmt.query_map([], |row| {
            Ok(PriorityMatchEntry {
                focus_id: row.get("focus_id")?,
                host_id: row.get("host_id")?,
                thread_id: row.get("thread_id")?,
                verdict: row.get::<_, i64>("verdict")? != 0,
                confidence: row.get("confidence")?,
                reason: row.get("reason")?,
                input_fingerprint: row.get("input_fingerprint")?,
                judged_at: row.get("judged_at")?,
            })
        })?;
        let mut map = HashMap::new();
        for row in rows {
            let entry = row?;
            map.insert(
                (
                    entry.focus_id.clone(),
                    entry.host_id.clone(),
                    entry.thread_id.clone(),
                ),
                entry,
            );
        }
        Ok(map)
    }

    /// 批量写入或刷新高优语义精判缓存。
    pub fn upsert_priority_match_cache(&self, entries: &[PriorityMatchEntry]) -> Result<()> {
        if entries.is_empty() {
            return Ok(());
        }
        let mut conn = self.connect()?;
        let tx = conn.transaction()?;
        for entry in entries {
            tx.execute(
                "INSERT INTO priority_match_cache(focus_id, host_id, thread_id, verdict, confidence, reason, input_fingerprint, judged_at)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                 ON CONFLICT(focus_id, host_id, thread_id) DO UPDATE SET
                    verdict = excluded.verdict,
                    confidence = excluded.confidence,
                    reason = excluded.reason,
                    input_fingerprint = excluded.input_fingerprint,
                    judged_at = excluded.judged_at",
                params![
                    entry.focus_id,
                    entry.host_id,
                    entry.thread_id,
                    if entry.verdict { 1 } else { 0 },
                    entry.confidence,
                    entry.reason,
                    entry.input_fingerprint,
                    entry.judged_at,
                ],
            )?;
        }
        tx.commit()?;
        Ok(())
    }

    /// 列出候选 TODO（按创建时间倒序）。
    pub fn list_priority_todos(&self, states: Option<&[&str]>) -> Result<Vec<PriorityTodo>> {
        let conn = self.connect()?;
        let mut all = {
            let mut stmt =
                conn.prepare("SELECT * FROM priority_todos ORDER BY created_at DESC LIMIT 200")?;
            let rows = stmt.query_map([], Self::row_to_priority_todo)?;
            rows.collect::<std::result::Result<Vec<_>, _>>()?
        };
        if let Some(allowed) = states {
            all.retain(|t| allowed.contains(&t.state.as_str()));
        }
        Ok(all)
    }

    /// 写入一条新发现的高优候选 TODO（按指纹幂等去重）。
    pub fn create_priority_todo(&self, todo: &PriorityTodo) -> Result<bool> {
        let conn = self.connect()?;
        let exists: Option<String> = conn
            .query_row(
                "SELECT todo_id FROM priority_todos WHERE focus_id = ? AND fingerprint = ? LIMIT 1",
                params![todo.focus_id, todo.fingerprint],
                |row| row.get(0),
            )
            .optional()?;
        if exists.is_some() {
            return Ok(false);
        }
        conn.execute(
            "INSERT INTO priority_todos (
                todo_id, focus_id, host_id, source_thread_id, related_thread_ids_json,
                title, action_prompt, evidence, fingerprint, state, snoozed_until,
                prompted_at, resolved_at, source_turn_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params![
                todo.todo_id,
                todo.focus_id,
                todo.host_id,
                todo.source_thread_id,
                serde_json::to_string(&todo.related_thread_ids)?,
                todo.title,
                todo.action_prompt,
                todo.evidence,
                todo.fingerprint,
                todo.state,
                todo.snoozed_until,
                todo.prompted_at,
                todo.resolved_at,
                todo.source_turn_id,
                todo.created_at,
                todo.updated_at,
            ],
        )?;
        Ok(true)
    }

    /// 更新单条候选 TODO 状态（`proposed` / `accepted` / `snoozed` / `dismissed` / `done`）。
    pub fn update_priority_todo_state(
        &self,
        todo_id: &str,
        state: &str,
        snoozed_until: Option<i64>,
    ) -> Result<()> {
        let conn = self.connect()?;
        let ts = now_unix_ts();
        let resolved_at = matches!(state, "accepted" | "dismissed" | "done").then_some(ts);
        conn.execute(
            "UPDATE priority_todos SET state = ?, snoozed_until = ?, resolved_at = ?, updated_at = ? WHERE todo_id = ?",
            params![state, snoozed_until, resolved_at, ts, todo_id],
        )?;
        Ok(())
    }

    /// 唤醒已到暂缓截止时间的 `snoozed` TODO 重新进入待处理队列。
    pub fn wake_due_snoozed_todos(&self, now_ts: i64) -> Result<usize> {
        let conn = self.connect()?;
        let count = conn.execute(
            "UPDATE priority_todos
             SET state = 'proposed', snoozed_until = NULL, updated_at = ?1
             WHERE state = 'snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?1",
            params![now_ts],
        )?;
        Ok(count)
    }

    /// 读取全部通用定时/延迟任务。
    pub fn list_scheduled_tasks(&self) -> Result<Vec<ScheduledTask>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare("SELECT * FROM scheduled_tasks ORDER BY created_at DESC")?;
        let rows = stmt.query_map([], Self::row_to_schedule)?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .map_err(Into::into)
    }

    /// 写入或更新一条定时任务。
    pub fn upsert_scheduled_task(&self, task: &ScheduledTask) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "INSERT INTO scheduled_tasks (
                schedule_id, name, prompt, schedule_kind, interval_minutes, align_to_clock,
                daily_time, weekdays_json, run_at, only_if_active, enabled, state,
                next_run_at, pending_slot_key, pending_due_at, retry_count, next_retry_at,
                last_slot_key, last_run_at, last_turn_id, last_status, last_error, run_count,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(schedule_id) DO UPDATE SET
                name = excluded.name,
                prompt = excluded.prompt,
                schedule_kind = excluded.schedule_kind,
                interval_minutes = excluded.interval_minutes,
                align_to_clock = excluded.align_to_clock,
                daily_time = excluded.daily_time,
                weekdays_json = excluded.weekdays_json,
                run_at = excluded.run_at,
                only_if_active = excluded.only_if_active,
                enabled = excluded.enabled,
                state = excluded.state,
                next_run_at = excluded.next_run_at,
                pending_slot_key = excluded.pending_slot_key,
                pending_due_at = excluded.pending_due_at,
                retry_count = excluded.retry_count,
                next_retry_at = excluded.next_retry_at,
                last_slot_key = excluded.last_slot_key,
                last_run_at = excluded.last_run_at,
                last_turn_id = excluded.last_turn_id,
                last_status = excluded.last_status,
                last_error = excluded.last_error,
                run_count = excluded.run_count,
                updated_at = excluded.updated_at",
            params![
                task.schedule_id,
                task.name,
                task.prompt,
                task.schedule_kind.as_str(),
                task.interval_minutes.map(|v| v as i64),
                if task.align_to_clock { 1 } else { 0 },
                task.daily_time,
                serde_json::to_string(&task.weekdays)?,
                task.run_at,
                if task.only_if_active { 1 } else { 0 },
                if task.enabled { 1 } else { 0 },
                task.state,
                task.next_run_at,
                task.pending_slot_key,
                task.pending_due_at,
                task.retry_count as i64,
                task.next_retry_at,
                task.last_slot_key,
                task.last_run_at,
                task.last_turn_id,
                task.last_status,
                task.last_error,
                task.run_count as i64,
                task.created_at,
                task.updated_at,
            ],
        )?;
        Ok(())
    }

    /// 删除指定定时任务。
    pub fn delete_scheduled_task(&self, schedule_id: &str) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "DELETE FROM scheduled_tasks WHERE schedule_id = ?",
            params![schedule_id],
        )?;
        Ok(())
    }

    /// 持久化一条右侧 Router 对话消息（应用重启后保留对话历史）。
    pub fn save_router_message(&self, msg: &RouterChatMessage) -> Result<()> {
        let conn = self.connect()?;
        let role = match msg.role {
            RouterChatRole::User => "user",
            RouterChatRole::Assistant => "assistant",
            RouterChatRole::System => "system",
        };
        let proposal_json = msg
            .dispatch_proposal
            .as_ref()
            .map(serde_json::to_string)
            .transpose()?;
        conn.execute(
            "INSERT INTO router_chat_messages(message_id, role, content, dispatch_proposal_json, created_at)
             VALUES (?, ?, ?, ?, ?)
             ON CONFLICT(message_id) DO UPDATE SET
                content = excluded.content,
                dispatch_proposal_json = excluded.dispatch_proposal_json",
            params![msg.message_id, role, msg.content, proposal_json, msg.created_at],
        )?;
        Ok(())
    }

    /// 读取最近的右侧 Router 对话历史（正序返回）。
    pub fn list_router_messages(&self, limit: usize) -> Result<Vec<RouterChatMessage>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT message_id, role, content, dispatch_proposal_json, created_at
             FROM router_chat_messages ORDER BY created_at DESC LIMIT ?",
        )?;
        let mut items: Vec<RouterChatMessage> = stmt
            .query_map(params![limit as i64], |row| {
                let role_raw: String = row.get(1)?;
                let role = match role_raw.as_str() {
                    "user" => RouterChatRole::User,
                    "system" => RouterChatRole::System,
                    _ => RouterChatRole::Assistant,
                };
                let proposal_raw: Option<String> = row.get(3)?;
                let dispatch_proposal = proposal_raw
                    .as_deref()
                    .and_then(|s| serde_json::from_str(s).ok());
                Ok(RouterChatMessage {
                    message_id: row.get(0)?,
                    role,
                    content: row.get(2)?,
                    is_streaming: false,
                    dispatch_proposal,
                    created_at: row.get(4)?,
                })
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        items.reverse();
        Ok(items)
    }

    /// 清空右侧 Router 对话历史（重置 Router Thread 时使用）。
    pub fn clear_router_messages(&self) -> Result<()> {
        let conn = self.connect()?;
        conn.execute("DELETE FROM router_chat_messages", [])?;
        Ok(())
    }

    /// 从旧版 `devbox` Python Daemon 的 SQLite 库一次性幂等导入高优主题、TODO、语义匹配缓存与定时任务。
    ///
    /// `default_host_id` 指定旧单宿主数据应归属的新多宿主 ID（默认 `remote-ssh-discovered:devbox`）。
    pub fn import_from_legacy_sqlite(
        &self,
        legacy_path: &Path,
        default_host_id: &str,
    ) -> Result<LegacyImportReport> {
        let src = Connection::open_with_flags(legacy_path, OpenFlags::SQLITE_OPEN_READ_ONLY)
            .with_context(|| format!("只读打开旧版 SQLite 失败: {}", legacy_path.display()))?;
        let mut report = LegacyImportReport::default();

        // 1. 导入 priority_focuses
        if table_exists(&src, "priority_focuses")? {
            let has_scope = column_exists(&src, "priority_focuses", "scope")?;
            let sql = if has_scope {
                "SELECT focus_id, name, description, scope, projects_json, keywords_json,
                        pinned_thread_ids_json, excluded_thread_ids_json, state,
                        last_user_engagement_at, initial_scan_done, last_todo_scan_at,
                        scan_cursors_json, fadeout_candidate_since, fadeout_prompted_at,
                        fadeout_cooldown_until, created_at, updated_at
                 FROM priority_focuses"
            } else {
                "SELECT focus_id, name, description, 'topic' as scope, projects_json, keywords_json,
                        pinned_thread_ids_json, excluded_thread_ids_json, state,
                        last_user_engagement_at, initial_scan_done, last_todo_scan_at,
                        scan_cursors_json, fadeout_candidate_since, fadeout_prompted_at,
                        fadeout_cooldown_until, created_at, updated_at
                 FROM priority_focuses"
            };
            let mut stmt = src.prepare(sql)?;
            let rows = stmt.query_map([], Self::row_to_priority_focus)?;
            for row in rows {
                let focus = row?;
                self.upsert_priority_focus(&focus)?;
                report.focuses_imported += 1;
            }
        }

        // 2. 导入 priority_todos
        if table_exists(&src, "priority_todos")? {
            let mut stmt = src.prepare("SELECT * FROM priority_todos")?;
            let rows = stmt.query_map([], |row| {
                let related_raw: String = row.get("related_thread_ids_json")?;
                Ok(PriorityTodo {
                    todo_id: row.get("todo_id")?,
                    focus_id: row.get("focus_id")?,
                    host_id: default_host_id.to_string(),
                    source_thread_id: row.get("source_thread_id")?,
                    related_thread_ids: serde_json::from_str(&related_raw).unwrap_or_default(),
                    title: row.get("title")?,
                    action_prompt: row.get("action_prompt")?,
                    evidence: row.get::<_, Option<String>>("evidence")?.unwrap_or_default(),
                    fingerprint: row.get("fingerprint")?,
                    state: row.get("state")?,
                    snoozed_until: row.get("snoozed_until")?,
                    prompted_at: row.get("prompted_at")?,
                    resolved_at: row.get("resolved_at")?,
                    source_turn_id: row.get("source_turn_id")?,
                    created_at: row.get("created_at")?,
                    updated_at: row.get("updated_at")?,
                })
            })?;
            let mut conn = self.connect()?;
            let tx = conn.transaction()?;
            for row in rows {
                let todo = row?;
                tx.execute(
                    "INSERT INTO priority_todos (
                        todo_id, focus_id, host_id, source_thread_id, related_thread_ids_json,
                        title, action_prompt, evidence, fingerprint, state, snoozed_until,
                        prompted_at, resolved_at, source_turn_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(todo_id) DO UPDATE SET
                        state = excluded.state,
                        snoozed_until = excluded.snoozed_until,
                        resolved_at = excluded.resolved_at,
                        updated_at = excluded.updated_at",
                    params![
                        todo.todo_id,
                        todo.focus_id,
                        todo.host_id,
                        todo.source_thread_id,
                        serde_json::to_string(&todo.related_thread_ids)?,
                        todo.title,
                        todo.action_prompt,
                        todo.evidence,
                        todo.fingerprint,
                        todo.state,
                        todo.snoozed_until,
                        todo.prompted_at,
                        todo.resolved_at,
                        todo.source_turn_id,
                        todo.created_at,
                        todo.updated_at,
                    ],
                )?;
                report.todos_imported += 1;
            }
            tx.commit()?;
        }

        // 3. 导入 priority_match_cache
        if table_exists(&src, "priority_match_cache")? {
            let mut stmt = src.prepare("SELECT * FROM priority_match_cache")?;
            let entries: Vec<PriorityMatchEntry> = stmt
                .query_map([], |row| {
                    Ok(PriorityMatchEntry {
                        focus_id: row.get("focus_id")?,
                        host_id: default_host_id.to_string(),
                        thread_id: row.get("thread_id")?,
                        verdict: row.get::<_, i64>("verdict")? != 0,
                        confidence: row
                            .get::<_, Option<String>>("confidence")?
                            .unwrap_or_else(|| "medium".to_string()),
                        reason: row.get::<_, Option<String>>("reason")?.unwrap_or_default(),
                        input_fingerprint: row
                            .get::<_, Option<String>>("input_fingerprint")?
                            .unwrap_or_default(),
                        judged_at: row.get("judged_at")?,
                    })
                })?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            report.match_cache_imported = entries.len();
            self.upsert_priority_match_cache(&entries)?;
        }

        // 4. 导入 scheduled_tasks
        if table_exists(&src, "scheduled_tasks")? {
            let mut stmt = src.prepare("SELECT * FROM scheduled_tasks")?;
            let rows = stmt.query_map([], Self::row_to_schedule)?;
            for row in rows {
                let task = row?;
                self.upsert_scheduled_task(&task)?;
                report.schedules_imported += 1;
            }
        }

        Ok(report)
    }

    fn row_to_session(row: &rusqlite::Row<'_>) -> rusqlite::Result<SessionRecord> {
        let flags_raw: String = row.get("active_flags_json")?;
        let err_raw: Option<String> = row.get("latest_turn_error_json")?;
        let msgs_raw: String = row.get("recent_agent_msgs_json")?;
        let cmds_raw: String = row.get("recent_commands_json")?;
        let files_raw: String = row.get("recent_files_json")?;
        let anom_raw: String = row.get("anomalies_json")?;
        let glossary_raw: String = row.get("summary_glossary_json")?;

        Ok(SessionRecord {
            host_id: row.get("host_id")?,
            host_display_name: row.get("host_display_name")?,
            thread_id: row.get("thread_id")?,
            parent_thread_id: row.get("parent_thread_id")?,
            project_name: row.get("project_name")?,
            project_source: row
                .get::<_, String>("project_source")
                .unwrap_or_else(|_| "desktop".to_string()),
            project_host_id: row.get("project_host_id").unwrap_or(None),
            project_classify_fp: row
                .get::<_, String>("project_classify_fp")
                .unwrap_or_default(),
            name: row.get("name")?,
            display_title: row.get("display_title")?,
            title_source: row.get("title_source")?,
            preview: row.get("preview")?,
            cwd: row.get("cwd")?,
            git_branch: row.get("git_branch")?,
            rollout_path: row.get("rollout_path")?,
            source_kind: row.get("source_kind")?,
            is_automation: row.get::<_, i64>("is_automation")? != 0,
            status: row.get("status")?,
            active_flags: serde_json::from_str(&flags_raw).unwrap_or_default(),
            active_turn_id: row.get("active_turn_id")?,
            latest_turn_id: row.get("latest_turn_id")?,
            latest_turn_status: row.get("latest_turn_status")?,
            latest_turn_error: err_raw.as_deref().and_then(|s| serde_json::from_str(s).ok()),
            has_unread: row.get::<_, i64>("has_unread")? != 0,
            last_activity_at: row.get("last_activity_at")?,
            waiting_since_at: row.get("waiting_since_at")?,
            consecutive_fails: row.get::<_, i64>("consecutive_fails")? as u32,
            last_seen_item_id: row.get("last_seen_item_id")?,
            in_progress_detail: row.get("in_progress_detail")?,
            opening_user_prompt: row.get("opening_user_prompt")?,
            recent_agent_msgs: serde_json::from_str(&msgs_raw).unwrap_or_default(),
            recent_commands: serde_json::from_str(&cmds_raw).unwrap_or_default(),
            recent_files: serde_json::from_str(&files_raw).unwrap_or_default(),
            anomalies: serde_json::from_str::<Vec<AnomalyRecord>>(&anom_raw).unwrap_or_default(),
            bootstrap_done: row.get::<_, i64>("bootstrap_done")? != 0,
            summary: LivingSummary {
                mission: row.get("summary_mission")?,
                progress_short: row.get("summary_progress_short")?,
                progress_detail: row.get("summary_progress_detail")?,
                blocker_or_risk: row.get("summary_blocker")?,
                next_step: row.get("summary_next")?,
                followup_status: row.get("summary_followup_status")?,
                glossary: serde_json::from_str::<BTreeMap<String, String>>(&glossary_raw)
                    .unwrap_or_default(),
                updated_at: row.get("summary_updated_at")?,
            },
            followup: FollowupState {
                status: row.get("followup_status")?,
                completed_turn_id: row.get("completed_turn_id")?,
                completed_at: row.get("completed_at")?,
                read_at: row.get("read_at")?,
                suppressed_turn_id: row.get("followup_suppressed_turn_id")?,
                suppressed_forever: row.get::<_, i64>("followup_suppressed_forever")? != 0,
                read_idle_reminder_count: row.get::<_, i64>("read_idle_reminder_count")? as u32,
                read_idle_last_reminded_at: row.get("read_idle_last_reminded_at")?,
            },
            muted_until: row.get("muted_until")?,
            defer: SessionDeferState {
                resume_at: row.get("defer_resume_at")?,
                never_remind: row.get::<_, i64>("defer_never_remind").unwrap_or(0) != 0,
                condition_note: row.get("defer_condition_note")?,
                deferred_turn_id: row.get("defer_turn_id")?,
                deferred_at: row.get("defer_set_at")?,
                resumed_turn_id: row.get("defer_resumed_turn_id")?,
            },
            updated_at: row.get("updated_at")?,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        })
    }

    fn row_to_priority_focus(row: &rusqlite::Row<'_>) -> rusqlite::Result<PriorityFocus> {
        let projects_raw: String = row.get("projects_json")?;
        let keywords_raw: String = row.get("keywords_json")?;
        let pinned_raw: String = row.get("pinned_thread_ids_json")?;
        let excluded_raw: String = row.get("excluded_thread_ids_json")?;
        let cursors_raw: String = row.get("scan_cursors_json")?;
        Ok(PriorityFocus {
            focus_id: row.get("focus_id")?,
            name: row.get("name")?,
            description: row
                .get::<_, Option<String>>("description")?
                .unwrap_or_default(),
            scope: row
                .get::<_, Option<String>>("scope")?
                .unwrap_or_else(|| "topic".to_string()),
            projects: serde_json::from_str(&projects_raw).unwrap_or_default(),
            keywords: serde_json::from_str(&keywords_raw).unwrap_or_default(),
            pinned_thread_ids: serde_json::from_str(&pinned_raw).unwrap_or_default(),
            excluded_thread_ids: serde_json::from_str(&excluded_raw).unwrap_or_default(),
            state: row.get("state")?,
            last_user_engagement_at: row.get("last_user_engagement_at")?,
            initial_scan_done: row.get::<_, i64>("initial_scan_done")? != 0,
            last_todo_scan_at: row.get("last_todo_scan_at")?,
            scan_cursors: serde_json::from_str(&cursors_raw).unwrap_or_default(),
            fadeout_candidate_since: row.get("fadeout_candidate_since")?,
            fadeout_prompted_at: row.get("fadeout_prompted_at")?,
            fadeout_cooldown_until: row.get("fadeout_cooldown_until")?,
            created_at: row.get("created_at")?,
            updated_at: row.get("updated_at")?,
            matched_session_count: 0,
            open_todo_count: 0,
        })
    }

    fn row_to_priority_todo(row: &rusqlite::Row<'_>) -> rusqlite::Result<PriorityTodo> {
        let related_raw: String = row.get("related_thread_ids_json")?;
        Ok(PriorityTodo {
            todo_id: row.get("todo_id")?,
            focus_id: row.get("focus_id")?,
            host_id: row.get("host_id")?,
            source_thread_id: row.get("source_thread_id")?,
            related_thread_ids: serde_json::from_str(&related_raw).unwrap_or_default(),
            title: row.get("title")?,
            action_prompt: row.get("action_prompt")?,
            evidence: row.get::<_, Option<String>>("evidence")?.unwrap_or_default(),
            fingerprint: row.get("fingerprint")?,
            state: row.get("state")?,
            snoozed_until: row.get("snoozed_until")?,
            prompted_at: row.get("prompted_at")?,
            resolved_at: row.get("resolved_at")?,
            source_turn_id: row.get("source_turn_id")?,
            created_at: row.get("created_at")?,
            updated_at: row.get("updated_at")?,
        })
    }

    fn row_to_schedule(row: &rusqlite::Row<'_>) -> rusqlite::Result<ScheduledTask> {
        let kind_raw: String = row.get("schedule_kind")?;
        let weekdays_raw: String = row.get("weekdays_json")?;
        Ok(ScheduledTask {
            schedule_id: row.get("schedule_id")?,
            name: row.get("name")?,
            prompt: row.get("prompt")?,
            schedule_kind: ScheduleKind::from_str_lossy(&kind_raw),
            interval_minutes: row
                .get::<_, Option<i64>>("interval_minutes")?
                .map(|v| v as u32),
            align_to_clock: row.get::<_, i64>("align_to_clock")? != 0,
            daily_time: row.get("daily_time")?,
            weekdays: serde_json::from_str(&weekdays_raw).unwrap_or_default(),
            run_at: row.get("run_at")?,
            only_if_active: row.get::<_, i64>("only_if_active")? != 0,
            enabled: row.get::<_, i64>("enabled")? != 0,
            state: row.get("state")?,
            next_run_at: row.get("next_run_at")?,
            pending_slot_key: row.get("pending_slot_key")?,
            pending_due_at: row.get("pending_due_at")?,
            retry_count: row.get::<_, i64>("retry_count")? as u32,
            next_retry_at: row.get("next_retry_at")?,
            last_slot_key: row.get("last_slot_key")?,
            last_run_at: row.get("last_run_at")?,
            last_turn_id: row.get("last_turn_id")?,
            last_status: row.get("last_status")?,
            last_error: row.get("last_error")?,
            run_count: row.get::<_, i64>("run_count")? as u32,
            created_at: row.get("created_at")?,
            updated_at: row.get("updated_at")?,
        })
    }

    // -----------------------------------------------------------------------
    // 秘书长期偏好（secretary_preferences）与主动确认卡片（secretary_questions）
    // -----------------------------------------------------------------------

    /// 列出全部持久化的「秘书偏好」（按项目优先、最近更新降序排列）。
    pub fn list_secretary_preferences(&self) -> Result<Vec<SecretaryPreference>> {
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT pref_id, scope_project, category, rule_text, source, created_at, updated_at
             FROM secretary_preferences
             ORDER BY CASE WHEN scope_project IS NULL THEN 1 ELSE 0 END ASC,
                      scope_project ASC, updated_at DESC, pref_id ASC",
        )?;
        let rows = stmt
            .query_map([], |row| {
                let cat_raw: String = row.get("category")?;
                Ok(SecretaryPreference {
                    pref_id: row.get("pref_id")?,
                    scope_project: row.get("scope_project")?,
                    category: SecretaryPrefCategory::from_str_lossy(&cat_raw),
                    rule_text: row.get("rule_text")?,
                    source: row.get("source")?,
                    created_at: row.get("created_at")?,
                    updated_at: row.get("updated_at")?,
                })
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 新增或幂等更新一条「秘书偏好」（同作用域 + 同分类 + 同文本自动去重刷新）。
    pub fn upsert_secretary_preference(
        &self,
        scope_project: Option<&str>,
        category: SecretaryPrefCategory,
        rule_text: &str,
        source: &str,
    ) -> Result<SecretaryPreference> {
        let clean_rule = rule_text.trim();
        if clean_rule.is_empty() {
            anyhow::bail!("秘书偏好内容不能为空");
        }
        let clean_scope = scope_project
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string());
        let now = now_unix_ts();
        let cat_str = category.as_str();
        let clean_source = if source.trim().is_empty() {
            "manual"
        } else {
            source.trim()
        };

        let conn = self.connect()?;
        let existing_id: Option<(String, i64)> = conn
            .query_row(
                "SELECT pref_id, created_at FROM secretary_preferences
                 WHERE IFNULL(scope_project, '') = IFNULL(?1, '')
                   AND category = ?2
                   AND TRIM(rule_text) = ?3
                 LIMIT 1",
                params![clean_scope.as_deref(), cat_str, clean_rule],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;

        if let Some((pref_id, created_at)) = existing_id {
            conn.execute(
                "UPDATE secretary_preferences SET source = ?1, updated_at = ?2 WHERE pref_id = ?3",
                params![clean_source, now, pref_id],
            )?;
            return Ok(SecretaryPreference {
                pref_id,
                scope_project: clean_scope,
                category,
                rule_text: clean_rule.to_string(),
                source: clean_source.to_string(),
                created_at,
                updated_at: now,
            });
        }

        let pref_id = format!("pref-{}", &Uuid::new_v4().to_string()[..8]);
        conn.execute(
            "INSERT INTO secretary_preferences
             (pref_id, scope_project, category, rule_text, source, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                pref_id,
                clean_scope.as_deref(),
                cat_str,
                clean_rule,
                clean_source,
                now,
                now
            ],
        )?;
        Ok(SecretaryPreference {
            pref_id,
            scope_project: clean_scope,
            category,
            rule_text: clean_rule.to_string(),
            source: clean_source.to_string(),
            created_at: now,
            updated_at: now,
        })
    }

    /// 删除指定 `pref_id` 的「秘书偏好」。
    pub fn delete_secretary_preference(&self, pref_id: &str) -> Result<()> {
        let conn = self.connect()?;
        conn.execute(
            "DELETE FROM secretary_preferences WHERE pref_id = ?1",
            params![pref_id],
        )?;
        Ok(())
    }

    /// 列出「秘书确认」卡片；`include_closed == false` 仅返回当前 `open` 条目。
    pub fn list_secretary_questions(&self, include_closed: bool) -> Result<Vec<SecretaryQuestion>> {
        let conn = self.connect()?;
        let sql = if include_closed {
            "SELECT question_id, kind, host_id, project_name, thread_id, dedup_key,
                    question, context, current_guess, options_json, state, answer_text,
                    snoozed_until, created_at, updated_at
             FROM secretary_questions
             ORDER BY created_at ASC, question_id ASC"
        } else {
            "SELECT question_id, kind, host_id, project_name, thread_id, dedup_key,
                    question, context, current_guess, options_json, state, answer_text,
                    snoozed_until, created_at, updated_at
             FROM secretary_questions
             WHERE state = 'open'
             ORDER BY created_at ASC, question_id ASC"
        };
        let mut stmt = conn.prepare(sql)?;
        let rows = stmt
            .query_map([], Self::row_to_secretary_question)?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 读取单条「秘书确认」记录。
    pub fn get_secretary_question(&self, question_id: &str) -> Result<Option<SecretaryQuestion>> {
        let conn = self.connect()?;
        conn.query_row(
            "SELECT question_id, kind, host_id, project_name, thread_id, dedup_key,
                    question, context, current_guess, options_json, state, answer_text,
                    snoozed_until, created_at, updated_at
             FROM secretary_questions
             WHERE question_id = ?1",
            params![question_id],
            Self::row_to_secretary_question,
        )
        .optional()
        .map_err(Into::into)
    }

    /// 写入一条新的「秘书确认」卡片（调用方应先经 `can_create_secretary_question` 校验防打扰门槛）。
    pub fn insert_secretary_question(&self, q: &SecretaryQuestion) -> Result<()> {
        let conn = self.connect()?;
        let options_json = serde_json::to_string(&q.options)?;
        conn.execute(
            "INSERT OR REPLACE INTO secretary_questions (
                question_id, kind, host_id, project_name, thread_id, dedup_key,
                question, context, current_guess, options_json, state, answer_text,
                snoozed_until, created_at, updated_at
            ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15)",
            params![
                q.question_id,
                q.kind.as_str(),
                q.host_id,
                q.project_name,
                q.thread_id,
                q.dedup_key,
                q.question,
                q.context,
                q.current_guess,
                options_json,
                q.state,
                q.answer_text,
                q.snoozed_until,
                q.created_at,
                q.updated_at
            ],
        )?;
        Ok(())
    }

    /// 标记指定「秘书确认」为已回答，并返回更新后的记录（便于联动落库偏好或触发刷新）。
    pub fn answer_secretary_question(
        &self,
        question_id: &str,
        answer_text: &str,
    ) -> Result<Option<SecretaryQuestion>> {
        let now = now_unix_ts();
        let conn = self.connect()?;
        let updated = conn.execute(
            "UPDATE secretary_questions
             SET state = 'answered', answer_text = ?1, snoozed_until = NULL, updated_at = ?2
             WHERE question_id = ?3",
            params![answer_text.trim(), now, question_id],
        )?;
        if updated == 0 {
            return Ok(None);
        }
        conn.query_row(
            "SELECT question_id, kind, host_id, project_name, thread_id, dedup_key,
                    question, context, current_guess, options_json, state, answer_text,
                    snoozed_until, created_at, updated_at
             FROM secretary_questions
             WHERE question_id = ?1",
            params![question_id],
            Self::row_to_secretary_question,
        )
        .optional()
        .map_err(Into::into)
    }

    /// 标记指定「秘书确认」为跳过/别问这类，进入 14 天单题冷却与 7 天同类项目静默冷却。
    pub fn dismiss_secretary_question(&self, question_id: &str) -> Result<()> {
        let now = now_unix_ts();
        let conn = self.connect()?;
        conn.execute(
            "UPDATE secretary_questions
             SET state = 'dismissed', snoozed_until = NULL, updated_at = ?1
             WHERE question_id = ?2",
            params![now, question_id],
        )?;
        Ok(())
    }

    /// 暂缓指定「秘书确认」至给定时间戳后再重新浮现。
    pub fn snooze_secretary_question(&self, question_id: &str, snoozed_until: i64) -> Result<()> {
        let now = now_unix_ts();
        let conn = self.connect()?;
        conn.execute(
            "UPDATE secretary_questions
             SET state = 'snoozed', snoozed_until = ?1, updated_at = ?2
             WHERE question_id = ?3",
            params![snoozed_until, now, question_id],
        )?;
        Ok(())
    }

    /// 唤醒已到期的暂缓「秘书确认」，同时严格遵守全局最多 3 条 `open` 的上限。
    pub fn wake_due_snoozed_questions(&self, now_ts: i64) -> Result<usize> {
        let conn = self.connect()?;
        let open_count: i64 = conn.query_row(
            "SELECT COUNT(1) FROM secretary_questions WHERE state = 'open'",
            [],
            |row| row.get(0),
        )?;
        let capacity = MAX_OPEN_SECRETARY_QUESTIONS.saturating_sub(open_count.max(0) as usize);
        if capacity == 0 {
            return Ok(0);
        }
        let mut stmt = conn.prepare(
            "SELECT question_id FROM secretary_questions
             WHERE state = 'snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?1
             ORDER BY created_at ASC, question_id ASC
             LIMIT ?2",
        )?;
        let ids = stmt
            .query_map(params![now_ts, capacity as i64], |row| row.get::<_, String>(0))?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        drop(stmt);
        let mut woken = 0;
        for qid in ids {
            woken += conn.execute(
                "UPDATE secretary_questions
                 SET state = 'open', snoozed_until = NULL, updated_at = ?1
                 WHERE question_id = ?2",
                params![now_ts, qid],
            )?;
        }
        Ok(woken)
    }

    /// 清空已跳过的「秘书确认」冷却记录，允许在设置页按需恢复同类问题提问。
    pub fn clear_dismissed_secretary_questions(&self) -> Result<usize> {
        let conn = self.connect()?;
        let deleted = conn.execute(
            "DELETE FROM secretary_questions WHERE state = 'dismissed'",
            [],
        )?;
        Ok(deleted)
    }

    fn row_to_secretary_question(row: &rusqlite::Row<'_>) -> rusqlite::Result<SecretaryQuestion> {
        let kind_raw: String = row.get("kind")?;
        let options_json: String = row.get("options_json")?;
        let options: Vec<SecretaryQuestionOption> =
            serde_json::from_str(&options_json).unwrap_or_default();
        Ok(SecretaryQuestion {
            question_id: row.get("question_id")?,
            kind: SecretaryQuestionKind::from_str_lossy(&kind_raw),
            host_id: row.get("host_id")?,
            project_name: row.get("project_name")?,
            thread_id: row.get("thread_id")?,
            dedup_key: row.get("dedup_key")?,
            question: row.get("question")?,
            context: row.get("context")?,
            current_guess: row.get("current_guess")?,
            options,
            state: row.get("state")?,
            answer_text: row.get("answer_text")?,
            snoozed_until: row.get("snoozed_until")?,
            created_at: row.get("created_at")?,
            updated_at: row.get("updated_at")?,
        })
    }

    /// 列出跨会话「进度建议」卡片；`include_closed == false` 仅返回当前 `open` 条目。
    pub fn list_progress_suggestions(
        &self,
        include_closed: bool,
    ) -> Result<Vec<ProgressSuggestion>> {
        let conn = self.connect()?;
        let sql = if include_closed {
            "SELECT suggestion_id, kind, dedup_key, title, rationale,
                    suggested_resume_at, suggested_never_remind, suggested_condition_note,
                    items_json, state, created_at, updated_at
             FROM progress_suggestions
             ORDER BY created_at DESC, suggestion_id ASC"
        } else {
            "SELECT suggestion_id, kind, dedup_key, title, rationale,
                    suggested_resume_at, suggested_never_remind, suggested_condition_note,
                    items_json, state, created_at, updated_at
             FROM progress_suggestions
             WHERE state = 'open'
             ORDER BY created_at DESC, suggestion_id ASC"
        };
        let mut stmt = conn.prepare(sql)?;
        let rows = stmt
            .query_map([], Self::row_to_progress_suggestion)?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 读取单条跨会话「进度建议」记录。
    pub fn get_progress_suggestion(
        &self,
        suggestion_id: &str,
    ) -> Result<Option<ProgressSuggestion>> {
        let conn = self.connect()?;
        conn.query_row(
            "SELECT suggestion_id, kind, dedup_key, title, rationale,
                    suggested_resume_at, suggested_never_remind, suggested_condition_note,
                    items_json, state, created_at, updated_at
             FROM progress_suggestions
             WHERE suggestion_id = ?1",
            params![suggestion_id],
            Self::row_to_progress_suggestion,
        )
        .optional()
        .map_err(Into::into)
    }

    /// 校验当前是否允许写入一条新的「进度建议」卡片：遵守全局上限、去重键去重以及忽略/采纳冷却期。
    pub fn can_create_progress_suggestion(&self, dedup_key: &str, now_ts: i64) -> Result<bool> {
        let conn = self.connect()?;
        let open_count: i64 = conn.query_row(
            "SELECT COUNT(1) FROM progress_suggestions WHERE state = 'open'",
            [],
            |row| row.get(0),
        )?;
        if open_count as usize >= MAX_OPEN_PROGRESS_SUGGESTIONS {
            return Ok(false);
        }
        let existing: Option<(String, i64)> = conn
            .query_row(
                "SELECT state, updated_at FROM progress_suggestions
                 WHERE dedup_key = ?1
                 ORDER BY updated_at DESC
                 LIMIT 1",
                params![dedup_key],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        if let Some((state, updated_at)) = existing {
            match state.as_str() {
                "open" => return Ok(false),
                // 被用户忽略的建议进入 72 小时冷却，避免反复烦扰
                "dismissed" if now_ts - updated_at < 72 * 3600 => return Ok(false),
                // 已采纳的建议 24 小时内不重复生成
                "applied" if now_ts - updated_at < 24 * 3600 => return Ok(false),
                _ => {}
            }
        }
        Ok(true)
    }

    /// 写入或更新一条跨会话「进度建议」卡片。
    pub fn upsert_progress_suggestion(&self, suggestion: &ProgressSuggestion) -> Result<()> {
        let conn = self.connect()?;
        let items_json = serde_json::to_string(&suggestion.items)?;
        conn.execute(
            "INSERT OR REPLACE INTO progress_suggestions (
                suggestion_id, kind, dedup_key, title, rationale,
                suggested_resume_at, suggested_never_remind, suggested_condition_note,
                items_json, state, created_at, updated_at
            ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
            params![
                suggestion.suggestion_id,
                suggestion.kind.as_str(),
                suggestion.dedup_key,
                suggestion.title,
                suggestion.rationale,
                suggestion.suggested_resume_at,
                if suggestion.suggested_never_remind { 1 } else { 0 },
                suggestion.suggested_condition_note,
                items_json,
                suggestion.state,
                suggestion.created_at,
                suggestion.updated_at,
            ],
        )?;
        Ok(())
    }

    /// 标记指定「进度建议」已采纳执行。
    pub fn mark_progress_suggestion_applied(&self, suggestion_id: &str) -> Result<()> {
        let now = now_unix_ts();
        let conn = self.connect()?;
        conn.execute(
            "UPDATE progress_suggestions SET state = 'applied', updated_at = ?1 WHERE suggestion_id = ?2",
            params![now, suggestion_id],
        )?;
        Ok(())
    }

    /// 标记指定「进度建议」为已忽略，进入 72 小时同类冷却。
    pub fn dismiss_progress_suggestion(&self, suggestion_id: &str) -> Result<()> {
        let now = now_unix_ts();
        let conn = self.connect()?;
        conn.execute(
            "UPDATE progress_suggestions SET state = 'dismissed', updated_at = ?1 WHERE suggestion_id = ?2",
            params![now, suggestion_id],
        )?;
        Ok(())
    }

    /// 批量将多条会话设为「暂缓推进」，返回实际写入的条数。
    pub fn batch_defer_sessions(
        &self,
        targets: &[(String, String)],
        resume_at: Option<i64>,
        never_remind: bool,
        condition_note: Option<&str>,
    ) -> Result<usize> {
        let mut count = 0usize;
        for (host_id, thread_id) in targets {
            if self
                .defer_session(host_id, thread_id, resume_at, never_remind, condition_note)
                .is_ok()
            {
                count += 1;
            }
        }
        Ok(count)
    }

    /// 批量标记多条会话当前回合已完成跟进（复用单会话 `suppress_session_followup` 口径）。
    pub fn batch_mark_sessions_done(&self, targets: &[(String, String)]) -> Result<usize> {
        let mut count = 0usize;
        for (host_id, thread_id) in targets {
            if self
                .suppress_session_followup(host_id, thread_id, false)
                .is_ok()
            {
                count += 1;
            }
        }
        Ok(count)
    }

    /// 根据当前最新会话状态自动清理已失效的 `open` 进度建议（如目标会话已被用户手动暂缓或完结）。
    pub fn prune_stale_progress_suggestions(
        &self,
        sessions: &[SessionRecord],
        now_ts: i64,
    ) -> Result<usize> {
        let open_list = self.list_progress_suggestions(false)?;
        if open_list.is_empty() {
            return Ok(0);
        }
        let sess_map: HashMap<SessionKey, &SessionRecord> =
            sessions.iter().map(|s| (s.key(), s)).collect();
        let mut pruned = 0usize;
        let conn = self.connect()?;
        for sug in open_list {
            let remaining_items: Vec<ProgressSuggestionItem> = sug
                .items
                .iter()
                .filter(|item| {
                    let Some(sess) = sess_map.get(&SessionKey::new(
                        item.host_id.clone(),
                        item.thread_id.clone(),
                    )) else {
                        return false;
                    };
                    match sug.kind {
                        // 批量暂缓只保留当前仍未暂缓且不在运行中的会话
                        ProgressSuggestionKind::BatchDefer => {
                            !is_session_deferred(sess, now_ts) && !sess.is_running()
                        }
                        // 跨会话收尾只保留当前仍处于待用户跟进且未暂缓的会话
                        ProgressSuggestionKind::CrossSessionComplete => {
                            !is_session_deferred(sess, now_ts) && is_session_awaiting_user(sess)
                        }
                    }
                })
                .cloned()
                .collect();
            let still_valid = match sug.kind {
                ProgressSuggestionKind::BatchDefer => remaining_items.len() >= 2,
                ProgressSuggestionKind::CrossSessionComplete => !remaining_items.is_empty(),
            };
            if !still_valid {
                conn.execute(
                    "UPDATE progress_suggestions SET state = 'applied', updated_at = ?1 WHERE suggestion_id = ?2",
                    params![now_ts, sug.suggestion_id],
                )?;
                pruned += 1;
            } else if remaining_items.len() != sug.items.len() {
                let items_json = serde_json::to_string(&remaining_items)?;
                conn.execute(
                    "UPDATE progress_suggestions SET items_json = ?1, updated_at = ?2 WHERE suggestion_id = ?3",
                    params![items_json, now_ts, sug.suggestion_id],
                )?;
            }
        }
        Ok(pruned)
    }

    fn row_to_progress_suggestion(row: &rusqlite::Row<'_>) -> rusqlite::Result<ProgressSuggestion> {
        let kind_raw: String = row.get("kind")?;
        let items_json: String = row.get("items_json")?;
        let items: Vec<ProgressSuggestionItem> =
            serde_json::from_str(&items_json).unwrap_or_default();
        Ok(ProgressSuggestion {
            suggestion_id: row.get("suggestion_id")?,
            kind: ProgressSuggestionKind::from_str_lossy(&kind_raw),
            dedup_key: row.get("dedup_key")?,
            title: row.get("title")?,
            rationale: row.get("rationale")?,
            suggested_resume_at: row.get("suggested_resume_at")?,
            suggested_never_remind: row.get::<_, i64>("suggested_never_remind")? != 0,
            suggested_condition_note: row.get("suggested_condition_note")?,
            items,
            state: row.get("state")?,
            created_at: row.get("created_at")?,
            updated_at: row.get("updated_at")?,
        })
    }
}

fn table_exists(conn: &Connection, table_name: &str) -> Result<bool> {
    let exists: Option<i64> = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            params![table_name],
            |row| row.get(0),
        )
        .optional()?;
    Ok(exists.is_some())
}

fn column_exists(conn: &Connection, table_name: &str, col_name: &str) -> Result<bool> {
    let mut stmt = conn.prepare(&format!("PRAGMA table_info({table_name})"))?;
    let cols = stmt
        .query_map([], |row| row.get::<_, String>(1))?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    Ok(cols.iter().any(|c| c == col_name))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env;

    fn temp_db_path(tag: &str) -> PathBuf {
        env::temp_dir().join(format!("codex_router_test_{tag}_{}.sqlite", Uuid::new_v4()))
    }

    #[test]
    fn test_multihost_session_and_content_driven_title_evolution() {
        let path = temp_db_path("title");
        let store = RouterStore::open(&path).unwrap();

        let mut s = SessionRecord {
            host_id: "local".to_string(),
            host_display_name: "local".to_string(),
            thread_id: "tid-1".to_string(),
            parent_thread_id: None,
            project_name: "volc-tsa".to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: Some("procedure memory MCP 质量评估".to_string()),
            display_title: "procedure memory MCP 质量评估".to_string(),
            title_source: "user_manual".to_string(),
            preview: String::new(),
            cwd: Some("/Users/bytedance/volc-tsa".to_string()),
            git_branch: None,
            rollout_path: None,
            source_kind: "vscode".to_string(),
            is_automation: false,
            status: "idle".to_string(),
            active_flags: vec![],
            active_turn_id: None,
            latest_turn_id: Some("turn-1".to_string()),
            latest_turn_status: Some("completed".to_string()),
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: 1000,
            waiting_since_at: None,
            consecutive_fails: 0,
            last_seen_item_id: None,
            in_progress_detail: None,
            opening_user_prompt: String::new(),
            recent_agent_msgs: vec![],
            recent_commands: vec![],
            recent_files: vec![],
            anomalies: vec![],
            bootstrap_done: false,
            summary: LivingSummary::default(),
            followup: FollowupState::default(),
            muted_until: None,
            defer: SessionDeferState::default(),
            updated_at: 1000,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        };
        store.upsert_session_facts(&s).unwrap();

        // 1. 写入 Living Summary 并传入推荐标题：展示标题应跟随最新内容演进，原 Desktop 线程名保留在 name 字段
        store
            .save_session_summary(
                "local",
                "tid-1",
                &LivingSummary {
                    mission: "修复关闭内置 Memory 后的上下文残留".to_string(),
                    progress_short: "MR #857 CI 全绿且审查通过".to_string(),
                    progress_detail: "已完成 Namespace 关闭内置 Memory 后上下文与投影残留修复".to_string(),
                    blocker_or_risk: "无".to_string(),
                    next_step: "无".to_string(),
                    followup_status: Some("completed".to_string()),
                    glossary: BTreeMap::new(),
                    updated_at: Some(1010),
                },
                Some("修复关闭内置 Memory 后的上下文残留"),
            )
            .unwrap();

        let reloaded = store.get_session("local", "tid-1").unwrap().unwrap();
        assert_eq!(reloaded.display_title, "修复关闭内置 Memory 后的上下文残留");
        assert_eq!(reloaded.title_source, "router_auto");
        assert_eq!(reloaded.name.as_deref(), Some("procedure memory MCP 质量评估"));
        assert_eq!(reloaded.summary.mission, "修复关闭内置 Memory 后的上下文残留");

        // 2. 周期对账仍携带同一个未改动的旧 Desktop name 时，不应把内容标题回滚成过期旧标题
        s.last_activity_at = 1020;
        store.upsert_session_facts(&s).unwrap();
        let after_same_reconcile = store.get_session("local", "tid-1").unwrap().unwrap();
        assert_eq!(
            after_same_reconcile.display_title,
            "修复关闭内置 Memory 后的上下文残留"
        );
        assert_eq!(after_same_reconcile.title_source, "router_auto");

        // 3. 若用户在 Desktop 显式改名（name 发生变化，如加了【HOLD】前缀），立即采纳并在后续摘要保留【HOLD】前缀
        s.name = Some("【HOLD】等待线上发布".to_string());
        s.display_title = "【HOLD】等待线上发布".to_string();
        s.title_source = "user_manual".to_string();
        s.last_activity_at = 1030;
        store.upsert_session_facts(&s).unwrap();
        let after_rename = store.get_session("local", "tid-1").unwrap().unwrap();
        assert_eq!(after_rename.display_title, "【HOLD】等待线上发布");
        assert_eq!(after_rename.title_source, "user_manual");

        store
            .save_session_summary(
                "local",
                "tid-1",
                &LivingSummary {
                    mission: "等待线上发布窗口".to_string(),
                    progress_short: "改动已准备就绪，待发布窗口".to_string(),
                    progress_detail: "所有检查已通过，按计划暂缓至发布窗口".to_string(),
                    blocker_or_risk: "无".to_string(),
                    next_step: "无".to_string(),
                    followup_status: Some("on_hold".to_string()),
                    glossary: BTreeMap::new(),
                    updated_at: Some(1040),
                },
                Some("验证关闭内置 Memory 线上发布"),
            )
            .unwrap();
        let after_hold_summary = store.get_session("local", "tid-1").unwrap().unwrap();
        assert_eq!(
            after_hold_summary.display_title,
            "【HOLD】验证关闭内置 Memory 线上发布"
        );
        assert_eq!(after_hold_summary.title_source, "router_auto");

        // 同 thread_id 在不同宿主下可共存且互不覆盖
        s.host_id = "remote-ssh-discovered:devbox".to_string();
        s.host_display_name = "devbox".to_string();
        store.upsert_session_facts(&s).unwrap();
        assert_eq!(store.list_top_sessions().unwrap().len(), 2);

        let _ = fs::remove_file(&path);
    }

    #[test]
    fn test_import_from_legacy_devbox_sqlite() {
        let legacy_path = temp_db_path("legacy_src");
        let target_path = temp_db_path("legacy_dst");
        {
            let src = Connection::open(&legacy_path).unwrap();
            src.execute_batch(
                r#"
                CREATE TABLE priority_focuses (
                    focus_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT 'topic',
                    projects_json TEXT NOT NULL DEFAULT '[]',
                    keywords_json TEXT NOT NULL DEFAULT '[]',
                    pinned_thread_ids_json TEXT NOT NULL DEFAULT '[]',
                    excluded_thread_ids_json TEXT NOT NULL DEFAULT '[]',
                    state TEXT NOT NULL DEFAULT 'active',
                    last_user_engagement_at INTEGER NOT NULL,
                    initial_scan_done INTEGER NOT NULL DEFAULT 0,
                    last_todo_scan_at INTEGER,
                    scan_cursors_json TEXT NOT NULL DEFAULT '{}',
                    fadeout_candidate_since INTEGER,
                    fadeout_prompted_at INTEGER,
                    fadeout_cooldown_until INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE priority_todos (
                    todo_id TEXT PRIMARY KEY,
                    focus_id TEXT NOT NULL,
                    source_thread_id TEXT NOT NULL,
                    related_thread_ids_json TEXT NOT NULL DEFAULT '[]',
                    title TEXT NOT NULL,
                    action_prompt TEXT NOT NULL,
                    evidence TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'proposed',
                    snoozed_until INTEGER,
                    prompted_at INTEGER,
                    resolved_at INTEGER,
                    source_turn_id TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO priority_focuses VALUES (
                    'pf_fs', 'FaultScout Harness', '诊断链路优化', 'topic',
                    '["FaultScout"]', '["Harness"]', '["tid-abc"]', '[]', 'active',
                    1000, 1, 1000, '{}', NULL, NULL, NULL, 900, 1000
                );
                INSERT INTO priority_todos VALUES (
                    'todo_1', 'pf_fs', 'tid-abc', '[]', '补齐回归评测',
                    '跑通回归评测脚本', '来自最新回合计划', 'tfp_001', 'proposed',
                    NULL, NULL, NULL, 'turn-9', 950, 1000
                );
                "#,
            )
            .unwrap();
        }

        let store = RouterStore::open(&target_path).unwrap();
        let report = store
            .import_from_legacy_sqlite(&legacy_path, "remote-ssh-discovered:devbox")
            .unwrap();
        assert_eq!(report.focuses_imported, 1);
        assert_eq!(report.todos_imported, 1);

        let focuses = store.list_priority_focuses(true).unwrap();
        assert_eq!(focuses.len(), 1);
        assert_eq!(focuses[0].name, "FaultScout Harness");
        let todos = store.list_priority_todos(Some(&["proposed"])).unwrap();
        assert_eq!(todos.len(), 1);
        assert_eq!(todos[0].host_id, "remote-ssh-discovered:devbox");

        let _ = fs::remove_file(&legacy_path);
        let _ = fs::remove_file(&target_path);
    }

    #[test]
    fn test_prune_orphan_project_digests() {
        let path = temp_db_path("prune_orphan_digests");
        let store = RouterStore::open(&path).unwrap();

        let sess = SessionRecord {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            thread_id: "tid-1".to_string(),
            parent_thread_id: None,
            project_name: "RuntimeAgent提效和优化".to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: None,
            display_title: "procedure memory".to_string(),
            title_source: "preview".to_string(),
            preview: "整理线上 namespace".to_string(),
            cwd: Some("/data00/home/lizeyan.42/agent".to_string()),
            git_branch: None,
            rollout_path: None,
            source_kind: "vscode".to_string(),
            is_automation: false,
            status: "idle".to_string(),
            active_flags: vec![],
            active_turn_id: None,
            latest_turn_id: None,
            latest_turn_status: None,
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: 1000,
            waiting_since_at: None,
            consecutive_fails: 0,
            last_seen_item_id: None,
            in_progress_detail: None,
            opening_user_prompt: String::new(),
            recent_agent_msgs: vec![],
            recent_commands: vec![],
            recent_files: vec![],
            anomalies: vec![],
            bootstrap_done: false,
            summary: LivingSummary::default(),
            followup: FollowupState::default(),
            muted_until: None,
            defer: SessionDeferState::default(),
            updated_at: 1000,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        };
        store.upsert_session_facts(&sess).unwrap();

        store
            .upsert_project_digest(&ProjectDigest {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                project_name: "agent".to_string(),
                progress_summary: "旧名称残留摘要".to_string(),
                workstreams: vec![],
                key_todos: vec![],
                source_fingerprint: "old".to_string(),
                updated_at: 900,
                is_refreshing: false,
            })
            .unwrap();
        store
            .upsert_project_digest(&ProjectDigest {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                project_name: "RuntimeAgent提效和优化".to_string(),
                progress_summary: "新名称有效摘要".to_string(),
                workstreams: vec![],
                key_todos: vec![],
                source_fingerprint: "new".to_string(),
                updated_at: 1000,
                is_refreshing: false,
            })
            .unwrap();

        let removed = store.prune_orphan_project_digests().unwrap();
        assert_eq!(removed, 1);
        let digests = store.list_project_digests().unwrap();
        assert_eq!(digests.len(), 1);
        assert_eq!(digests[0].project_name, "RuntimeAgent提效和优化");

        let _ = fs::remove_file(&path);
    }

    #[test]
    fn test_project_digests_workstreams_roundtrip_and_migration() {
        let path = temp_db_path("workstreams_migration");
        // 先手工构造旧版无 workstreams_json 列的 project_digests 表
        {
            let conn = Connection::open(&path).unwrap();
            conn.execute_batch(
                r#"
                CREATE TABLE project_digests (
                    host_id             TEXT NOT NULL,
                    project_name        TEXT NOT NULL,
                    progress_summary    TEXT NOT NULL,
                    key_todos_json      TEXT NOT NULL DEFAULT '[]',
                    source_fingerprint  TEXT NOT NULL,
                    updated_at          INTEGER NOT NULL,
                    PRIMARY KEY (host_id, project_name)
                );
                INSERT INTO project_digests VALUES (
                    'local', 'FaultScout', '旧摘要', '[]', 'old_fp', 1000
                );
                "#,
            )
            .unwrap();
        }

        let store = RouterStore::open(&path).unwrap();
        let legacy_digests = store.list_project_digests().unwrap();
        assert_eq!(legacy_digests.len(), 1);
        assert!(legacy_digests[0].workstreams.is_empty());

        store
            .upsert_project_digest(&ProjectDigest {
                host_id: "local".to_string(),
                project_name: "FaultScout".to_string(),
                progress_summary: "【ACC CPU 根因定位】已落地：回归测试通过".to_string(),
                workstreams: vec![crate::models::ProjectWorkstreamSummary {
                    topic: "ACC CPU 根因定位".to_string(),
                    status: "in_progress".to_string(),
                    done_summary: "回归测试通过".to_string(),
                    active_summary: "正在跟踪发布流水线".to_string(),
                    source_thread_ids: vec!["tid-acc-1".to_string()],
                }],
                key_todos: vec![],
                source_fingerprint: "v2_fp".to_string(),
                updated_at: 2000,
                is_refreshing: false,
            })
            .unwrap();

        let upgraded = store.list_project_digests().unwrap();
        assert_eq!(upgraded.len(), 1);
        assert_eq!(upgraded[0].workstreams.len(), 1);
        assert_eq!(upgraded[0].workstreams[0].topic, "ACC CPU 根因定位");
        assert_eq!(upgraded[0].workstreams[0].done_summary, "回归测试通过");
        assert_eq!(
            upgraded[0].workstreams[0].active_summary,
            "正在跟踪发布流水线"
        );
        assert_eq!(
            upgraded[0].workstreams[0].source_thread_ids,
            vec!["tid-acc-1".to_string()]
        );

        let _ = fs::remove_file(&path);
    }

    #[test]
    fn test_concurrent_reads_during_write_lock_respect_busy_timeout() {
        let path = temp_db_path("concurrent_busy_timeout");
        let store = RouterStore::open(&path).unwrap();
        store
            .upsert_project_digest(&ProjectDigest {
                host_id: "local".to_string(),
                project_name: "FaultScout".to_string(),
                progress_summary: "【初始事项】已落地：通过".to_string(),
                workstreams: vec![crate::models::ProjectWorkstreamSummary {
                    topic: "初始事项".to_string(),
                    status: "done".to_string(),
                    done_summary: "通过".to_string(),
                    active_summary: String::new(),
                    source_thread_ids: Vec::new(),
                }],
                key_todos: vec![],
                source_fingerprint: "fp1".to_string(),
                updated_at: 1000,
                is_refreshing: false,
            })
            .unwrap();

        // 模拟另一连接短时持有写锁（约 120ms），验证 `connect()` 内的只读查询不会立即报 SQLITE_BUSY
        let lock_path = path.clone();
        let (tx, rx) = std::sync::mpsc::channel();
        let writer = std::thread::spawn(move || {
            let conn = Connection::open(&lock_path).unwrap();
            conn.pragma_update(None, "busy_timeout", 5000).unwrap();
            conn.execute_batch("BEGIN IMMEDIATE;").unwrap();
            conn.execute(
                "INSERT INTO router_meta(key, value, updated_at) VALUES ('lock_probe', '1', 1)
                 ON CONFLICT(key) DO UPDATE SET value = '1'",
                [],
            )
            .unwrap();
            let _ = tx.send(());
            std::thread::sleep(std::time::Duration::from_millis(120));
            conn.execute_batch("COMMIT;").unwrap();
        });
        rx.recv().unwrap();

        let read_start = std::time::Instant::now();
        let digests = store
            .list_project_digests()
            .expect("WAL 模式下并发只读查询不应触发 SQLITE_BUSY");
        assert!(
            read_start.elapsed() < std::time::Duration::from_millis(100),
            "WAL 模式下纯读查询不应被写事务阻塞，实际耗时: {:?}",
            read_start.elapsed()
        );
        assert_eq!(digests.len(), 1);
        assert_eq!(digests[0].workstreams.len(), 1);

        // 并发写入应由 busy_timeout 保护并在写锁释放后成功提交，而不是立即失败
        store
            .set_meta("concurrent_write_probe", "ok")
            .expect("busy_timeout 应保护并发写入成功完成");
        assert_eq!(
            store.get_meta("concurrent_write_probe").unwrap().as_deref(),
            Some("ok")
        );

        writer.join().unwrap();
        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(format!("{}-wal", path.display()));
        let _ = fs::remove_file(format!("{}-shm", path.display()));
    }

    #[test]
    fn test_defer_resume_wake_and_auto_clear_on_new_turn() {
        let path = temp_db_path("defer_lifecycle");
        let store = RouterStore::open(&path).unwrap();
        let make = |tid: &str, title: &str| SessionRecord {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            thread_id: tid.to_string(),
            parent_thread_id: None,
            project_name: "volc-tsa".to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: Some(title.to_string()),
            display_title: title.to_string(),
            title_source: "user_manual".to_string(),
            preview: "测试".to_string(),
            cwd: Some("/work/volc-tsa".to_string()),
            git_branch: None,
            rollout_path: None,
            source_kind: "vscode".to_string(),
            is_automation: false,
            status: "idle".to_string(),
            active_flags: vec![],
            active_turn_id: None,
            latest_turn_id: Some("turn-1".to_string()),
            latest_turn_status: Some("completed".to_string()),
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: 1_700_000_000,
            waiting_since_at: None,
            consecutive_fails: 0,
            last_seen_item_id: None,
            in_progress_detail: None,
            opening_user_prompt: String::new(),
            recent_agent_msgs: vec![],
            recent_commands: vec![],
            recent_files: vec![],
            anomalies: vec![],
            bootstrap_done: false,
            summary: LivingSummary::default(),
            followup: FollowupState::default(),
            muted_until: None,
            defer: SessionDeferState::default(),
            updated_at: 1_700_000_000,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        };

        let mut s_timed = make("t-timed", "【HOLD】定时恢复测试");
        let s_never = make("t-never", "永不提醒测试");
        store.upsert_session_facts(&s_timed).unwrap();
        store.upsert_session_facts(&s_never).unwrap();

        // 1. 分别设置定时恢复与永不提醒
        store
            .defer_session(
                "remote-ssh-discovered:devbox",
                "t-timed",
                Some(1_700_003_600),
                false,
                Some("等 CI 通过后再确认合并"),
            )
            .unwrap();
        store
            .defer_session(
                "remote-ssh-discovered:devbox",
                "t-never",
                None,
                true,
                Some("长期搁置"),
            )
            .unwrap();

        // 2. 空闲同回合对账不应冲掉暂缓态
        store.upsert_session_facts(&s_timed).unwrap();
        let loaded = store
            .get_session("remote-ssh-discovered:devbox", "t-timed")
            .unwrap()
            .unwrap();
        assert_eq!(loaded.defer.resume_at, Some(1_700_003_600));
        assert_eq!(
            loaded.defer.condition_note.as_deref(),
            Some("等 CI 通过后再确认合并")
        );
        assert_eq!(loaded.followup.status.as_deref(), Some("on_hold"));

        // 3. 到期唤醒仅唤醒定时会话，保留条件备注，且不影响「永不提醒」会话
        let woken = store.wake_due_deferred_sessions(1_700_003_600).unwrap();
        assert_eq!(woken.len(), 1);
        assert_eq!(woken[0].thread_id, "t-timed");
        assert_eq!(woken[0].followup.status.as_deref(), Some("awaiting_user"));
        assert_eq!(
            woken[0].defer.condition_note.as_deref(),
            Some("等 CI 通过后再确认合并")
        );
        assert!(!crate::rules::is_session_deferred(&woken[0], 1_700_003_600));

        let still_never = store
            .get_session("remote-ssh-discovered:devbox", "t-never")
            .unwrap()
            .unwrap();
        assert!(still_never.defer.never_remind);
        assert!(crate::rules::is_session_deferred(&still_never, 1_700_003_600));

        // 4. 手动恢复可解除永不提醒
        store
            .resume_session("remote-ssh-discovered:devbox", "t-never")
            .unwrap();
        let resumed = store
            .get_session("remote-ssh-discovered:devbox", "t-never")
            .unwrap()
            .unwrap();
        assert!(!resumed.defer.never_remind);
        assert!(!crate::rules::is_session_deferred(&resumed, 1_700_003_600));

        // 5. 若暂缓会话开启新回合（status == active），暂缓自动清除
        store
            .defer_session("remote-ssh-discovered:devbox", "t-timed", None, true, None)
            .unwrap();
        s_timed.status = "active".to_string();
        s_timed.latest_turn_id = Some("turn-2".to_string());
        store.upsert_session_facts(&s_timed).unwrap();
        let restarted = store
            .get_session("remote-ssh-discovered:devbox", "t-timed")
            .unwrap()
            .unwrap();
        assert!(!restarted.defer.never_remind);
        assert!(restarted.defer.resume_at.is_none());

        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(format!("{}-wal", path.display()));
        let _ = fs::remove_file(format!("{}-shm", path.display()));
    }

    #[test]
    fn test_list_priority_focuses_order_stays_stable_after_update() {
        let path = temp_db_path("stable_focus_order");
        let store = RouterStore::open(&path).unwrap();

        let mut f1 = PriorityFocus {
            focus_id: "pri_first".to_string(),
            name: "高优一".to_string(),
            description: String::new(),
            scope: "topic".to_string(),
            projects: vec!["api_server".to_string()],
            keywords: vec![],
            pinned_thread_ids: vec![],
            excluded_thread_ids: vec![],
            state: "active".to_string(),
            last_user_engagement_at: 1_700_000_100,
            initial_scan_done: true,
            last_todo_scan_at: None,
            scan_cursors: BTreeMap::new(),
            fadeout_candidate_since: None,
            fadeout_prompted_at: None,
            fadeout_cooldown_until: None,
            created_at: 1_700_000_100,
            updated_at: 1_700_000_100,
            matched_session_count: 0,
            open_todo_count: 0,
        };
        let mut f2 = PriorityFocus {
            focus_id: "pri_second".to_string(),
            name: "高优二".to_string(),
            created_at: 1_700_000_200,
            updated_at: 1_700_000_200,
            ..f1.clone()
        };
        store.upsert_priority_focus(&f1).unwrap();
        store.upsert_priority_focus(&f2).unwrap();

        // 后台扫描更新 f2 的 updated_at 后，高优主题展示顺序仍应锁定按 created_at 升序
        f2.updated_at = 1_700_009_999;
        store.upsert_priority_focus(&f2).unwrap();
        f1.updated_at = 1_700_000_500;
        store.upsert_priority_focus(&f1).unwrap();

        let focuses = store.list_priority_focuses(true).unwrap();
        let ids: Vec<&str> = focuses.iter().map(|f| f.focus_id.as_str()).collect();
        assert_eq!(ids, vec!["pri_first", "pri_second"]);

        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(format!("{}-wal", path.display()));
        let _ = fs::remove_file(format!("{}-shm", path.display()));
    }

    #[test]
    fn test_project_assignment_lifecycle_migration_and_cross_host_prune() {
        let path = temp_db_path("project_assignment");
        // 1. 预置旧版库中的「临时会话」行与旧 digest，验证 open() 幂等迁移
        {
            let store = RouterStore::open(&path).unwrap();
            let conn = store.connect().unwrap();
            conn.execute(
                "INSERT INTO managed_sessions (
                    host_id, thread_id, host_display_name, project_name, project_source,
                    display_title, status, last_activity_at, updated_at
                ) VALUES ('local', 'tid-legacy', 'local', '临时会话', 'desktop', '旧临时会话', 'idle', 1000, 1000)",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO project_digests (host_id, project_name, progress_summary, updated_at)
                 VALUES ('local', '临时会话', '旧临时汇总', 1000)",
                [],
            )
            .unwrap();
        }
        let store = RouterStore::open(&path).unwrap();
        let migrated = store.get_session("local", "tid-legacy").unwrap().unwrap();
        assert_eq!(migrated.project_name, OTHER_TASKS_PROJECT_NAME);
        assert_eq!(
            migrated.project_host_id.as_deref(),
            Some(CROSS_HOST_GROUP_ID)
        );
        assert_eq!(migrated.project_source, "unattached");
        assert!(store.list_project_digests().unwrap().is_empty());

        // 2. 自动语义归类为跨宿主专题，随后常规对账不应冲掉 auto_topic
        let moved = store
            .apply_auto_project_assignment(
                "local",
                "tid-legacy",
                "Codex Router",
                Some(CROSS_HOST_GROUP_ID),
                "fp-v1",
            )
            .unwrap()
            .unwrap();
        assert_eq!(moved.0, ProjectKey::new(CROSS_HOST_GROUP_ID, OTHER_TASKS_PROJECT_NAME));
        assert_eq!(moved.1, ProjectKey::new(CROSS_HOST_GROUP_ID, "Codex Router"));

        let mut incoming_reconcile = migrated.clone();
        incoming_reconcile.project_name = OTHER_TASKS_PROJECT_NAME.to_string();
        incoming_reconcile.project_host_id = Some(CROSS_HOST_GROUP_ID.to_string());
        incoming_reconcile.project_source = "unattached".to_string();
        store.upsert_session_facts(&incoming_reconcile).unwrap();
        let after_reconcile = store.get_session("local", "tid-legacy").unwrap().unwrap();
        assert_eq!(after_reconcile.project_name, "Codex Router");
        assert_eq!(after_reconcile.project_source, "auto_topic");
        assert_eq!(after_reconcile.project_classify_fp, "fp-v1");

        // 3. prune_orphan_project_digests 按 effective project_host_id（multi）保留有效汇总
        store
            .upsert_project_digest(&ProjectDigest {
                host_id: CROSS_HOST_GROUP_ID.to_string(),
                project_name: "Codex Router".to_string(),
                progress_summary: "有效跨宿主汇总".to_string(),
                workstreams: vec![],
                key_todos: vec![],
                source_fingerprint: "fp".to_string(),
                updated_at: 1100,
                is_refreshing: false,
            })
            .unwrap();
        store
            .upsert_project_digest(&ProjectDigest {
                host_id: CROSS_HOST_GROUP_ID.to_string(),
                project_name: "已空专题".to_string(),
                progress_summary: "孤立汇总".to_string(),
                workstreams: vec![],
                key_todos: vec![],
                source_fingerprint: "fp".to_string(),
                updated_at: 1100,
                is_refreshing: false,
            })
            .unwrap();
        assert_eq!(store.prune_orphan_project_digests().unwrap(), 1);
        let digests = store.list_project_digests().unwrap();
        assert_eq!(digests.len(), 1);
        assert_eq!(digests[0].project_name, "Codex Router");

        // 4. 手动改归属并锁定后，自动归类与 Desktop 对账均不得覆写
        store
            .set_manual_project_assignment(
                "local",
                "tid-legacy",
                "FaultScout",
                Some("remote-ssh-discovered:devbox"),
            )
            .unwrap();
        assert!(
            store
                .apply_auto_project_assignment("local", "tid-legacy", "其他", Some("multi"), "fp-2")
                .unwrap()
                .is_none()
        );
        incoming_reconcile.project_name = "LocalRepo".to_string();
        incoming_reconcile.project_host_id = None;
        incoming_reconcile.project_source = "desktop".to_string();
        store.upsert_session_facts(&incoming_reconcile).unwrap();
        let locked = store.get_session("local", "tid-legacy").unwrap().unwrap();
        assert_eq!(locked.project_name, "FaultScout");
        assert_eq!(
            locked.project_host_id.as_deref(),
            Some("remote-ssh-discovered:devbox")
        );
        assert_eq!(locked.project_source, "user_manual");

        // 5. 恢复自动识别后回到推理归属且清空分类指纹
        store
            .reset_session_project_to_auto(
                "local",
                "tid-legacy",
                OTHER_TASKS_PROJECT_NAME,
                Some(CROSS_HOST_GROUP_ID),
                "unattached",
            )
            .unwrap();
        let reset = store.get_session("local", "tid-legacy").unwrap().unwrap();
        assert_eq!(reset.project_name, OTHER_TASKS_PROJECT_NAME);
        assert_eq!(reset.project_source, "unattached");
        assert!(reset.project_classify_fp.is_empty());

        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(format!("{}-wal", path.display()));
        let _ = fs::remove_file(format!("{}-shm", path.display()));
    }

    #[test]
    fn test_upsert_session_facts_batch_and_list_all_recoveries() {
        let path = temp_db_path("batch_upsert_and_recoveries");
        let store = RouterStore::open(&path).unwrap();

        let mk_sess = |tid: &str, title: &str, title_source: &str| SessionRecord {
            host_id: "local".to_string(),
            host_display_name: "local".to_string(),
            thread_id: tid.to_string(),
            parent_thread_id: None,
            project_name: "api_server".to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: Some(title.to_string()),
            display_title: title.to_string(),
            title_source: title_source.to_string(),
            preview: String::new(),
            cwd: Some("/Users/bytedance/api_server".to_string()),
            git_branch: None,
            rollout_path: None,
            source_kind: "vscode".to_string(),
            is_automation: false,
            status: "idle".to_string(),
            active_flags: vec![],
            active_turn_id: None,
            latest_turn_id: Some("turn-1".to_string()),
            latest_turn_status: Some("completed".to_string()),
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: 1000,
            waiting_since_at: None,
            consecutive_fails: 0,
            last_seen_item_id: None,
            in_progress_detail: None,
            opening_user_prompt: String::new(),
            recent_agent_msgs: vec![],
            recent_commands: vec![],
            recent_files: vec![],
            anomalies: vec![],
            bootstrap_done: false,
            summary: LivingSummary::default(),
            followup: FollowupState::default(),
            defer: SessionDeferState::default(),
            muted_until: None,
            updated_at: 1000,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        };

        let s1 = mk_sess("tid-1", "人工锁定标题", "user_manual");
        let s2 = mk_sess("tid-2", "自动标题", "preview_fallback");
        store.upsert_session_facts_batch(&[s1, s2]).unwrap();

        // 二次批量写入应保留人工标题并更新状态字段
        let mut s1_next = mk_sess("tid-1", "预览覆盖尝试", "preview_fallback");
        s1_next.status = "active".to_string();
        let mut s2_next = mk_sess("tid-2", "新预览标题", "preview_fallback");
        s2_next.last_activity_at = 2000;
        store.upsert_session_facts_batch(&[s1_next, s2_next]).unwrap();

        let got1 = store.get_session("local", "tid-1").unwrap().unwrap();
        let got2 = store.get_session("local", "tid-2").unwrap().unwrap();
        assert_eq!(got1.display_title, "人工锁定标题");
        assert_eq!(got1.status, "active");
        assert_eq!(got2.display_title, "新预览标题");
        assert_eq!(got2.last_activity_at, 2000);

        // 批量读取自动恢复表应按 SessionKey 完整返回
        let rec = RecoveryState {
            host_id: "local".to_string(),
            thread_id: "tid-2".to_string(),
            error_class: "transient_network".to_string(),
            attempts: 1,
            chain_attempts: 1,
            phase: "waiting_backoff".to_string(),
            last_failed_turn_id: Some("turn-fail".to_string()),
            last_recovery_turn_id: None,
            last_action: Some("retry".to_string()),
            phase_started_at: 1500,
            next_retry_at: Some(1560.0),
            last_error_summary: Some("timeout".to_string()),
            history: vec![],
            updated_at: 1500,
        };
        store.upsert_recovery(&rec).unwrap();
        let all_rec = store.list_all_recoveries().unwrap();
        assert_eq!(all_rec.len(), 1);
        assert_eq!(
            all_rec
                .get(&SessionKey::new("local", "tid-2"))
                .map(|r| r.phase.as_str()),
            Some("waiting_backoff")
        );

        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(format!("{}-wal", path.display()));
        let _ = fs::remove_file(format!("{}-shm", path.display()));
    }

    #[test]
    fn test_secretary_preferences_and_questions_lifecycle() {
        let path = temp_db_path("secretary_store");
        let store = RouterStore::open(&path).unwrap();

        // 1. 偏好写入与同文本去重
        let p1 = store
            .upsert_secretary_preference(
                Some("FaultScout"),
                SecretaryPrefCategory::Terminology,
                "ACC 写为异常根因定位",
                "manual",
            )
            .unwrap();
        let p1_dup = store
            .upsert_secretary_preference(
                Some("FaultScout"),
                SecretaryPrefCategory::Terminology,
                "  ACC 写为异常根因定位  ",
                "clarification",
            )
            .unwrap();
        assert_eq!(p1.pref_id, p1_dup.pref_id);
        assert_eq!(store.list_secretary_preferences().unwrap().len(), 1);

        store.delete_secretary_preference(&p1.pref_id).unwrap();
        assert!(store.list_secretary_preferences().unwrap().is_empty());

        // 2. 秘书确认插入、暂缓、到期唤醒、回答与清空忽略冷却
        let q = SecretaryQuestion {
            question_id: "sq-1".to_string(),
            kind: SecretaryQuestionKind::Classification,
            host_id: Some("local".to_string()),
            project_name: Some("FaultScout".to_string()),
            thread_id: Some("tid-9".to_string()),
            dedup_key: "cls:local:tid-9".to_string(),
            question: "这条会话更偏向哪个项目？".to_string(),
            context: "当前先归入 FaultScout".to_string(),
            current_guess: "FaultScout".to_string(),
            options: vec![SecretaryQuestionOption {
                label: "留在 FaultScout".to_string(),
                pref_rule: Some("这类定位会话统一归入 FaultScout".to_string()),
                pref_category: Some(SecretaryPrefCategory::Grouping),
                action_kind: None,
                action_payload: None,
            }],
            state: "open".to_string(),
            answer_text: None,
            snoozed_until: None,
            created_at: 1000,
            updated_at: 1000,
        };
        store.insert_secretary_question(&q).unwrap();
        assert_eq!(store.list_secretary_questions(false).unwrap().len(), 1);

        store.snooze_secretary_question("sq-1", 2000).unwrap();
        assert_eq!(store.list_secretary_questions(false).unwrap().len(), 0);
        assert_eq!(store.wake_due_snoozed_questions(1500).unwrap(), 0);
        assert_eq!(store.wake_due_snoozed_questions(2500).unwrap(), 1);
        assert_eq!(store.list_secretary_questions(false).unwrap().len(), 1);

        let answered = store
            .answer_secretary_question("sq-1", "留在 FaultScout")
            .unwrap()
            .unwrap();
        assert_eq!(answered.state, "answered");
        assert_eq!(answered.answer_text.as_deref(), Some("留在 FaultScout"));
        assert_eq!(store.list_secretary_questions(false).unwrap().len(), 0);
        assert_eq!(store.list_secretary_questions(true).unwrap().len(), 1);

        let mut q2 = q.clone();
        q2.question_id = "sq-2".to_string();
        q2.dedup_key = "cls:local:tid-10".to_string();
        store.insert_secretary_question(&q2).unwrap();
        store.dismiss_secretary_question("sq-2").unwrap();
        assert_eq!(store.clear_dismissed_secretary_questions().unwrap(), 1);
        assert_eq!(store.list_secretary_questions(true).unwrap().len(), 1);

        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(format!("{}-wal", path.display()));
        let _ = fs::remove_file(format!("{}-shm", path.display()));
    }

    /// 验证跨会话「进度建议」的去重冷却、批量暂缓落库以及目标变更后的自动清理。
    #[test]
    fn test_progress_suggestions_lifecycle_and_batch_defer() {
        let path = temp_db_path("progress_suggestions");
        let store = RouterStore::open(&path).unwrap();
        let mk_sess = |tid: &str, title: &str| SessionRecord {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            thread_id: tid.to_string(),
            parent_thread_id: None,
            project_name: "ByteBrain Platform".to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: Some(title.to_string()),
            display_title: title.to_string(),
            title_source: "router_auto".to_string(),
            preview: String::new(),
            cwd: Some("/home/dev/bytebrain".to_string()),
            git_branch: None,
            rollout_path: None,
            source_kind: "vscode".to_string(),
            is_automation: false,
            status: "idle".to_string(),
            active_flags: vec![],
            active_turn_id: None,
            latest_turn_id: Some("turn-1".to_string()),
            latest_turn_status: Some("completed".to_string()),
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: 1000,
            waiting_since_at: None,
            consecutive_fails: 0,
            last_seen_item_id: None,
            in_progress_detail: None,
            opening_user_prompt: String::new(),
            recent_agent_msgs: vec![],
            recent_commands: vec![],
            recent_files: vec![],
            anomalies: vec![],
            bootstrap_done: true,
            summary: LivingSummary {
                followup_status: Some("awaiting_user".to_string()),
                ..LivingSummary::default()
            },
            followup: FollowupState::default(),
            defer: SessionDeferState::default(),
            muted_until: None,
            updated_at: 1000,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        };
        let s1 = mk_sess("tid-a", "平台升级 A");
        let s2 = mk_sess("tid-b", "平台升级 B");
        store.upsert_session_facts(&s1).unwrap();
        store.upsert_session_facts(&s2).unwrap();

        assert!(store.can_create_progress_suggestion("batch:bytebrain", 1000).unwrap());
        let sug = ProgressSuggestion {
            suggestion_id: "ps-1".to_string(),
            kind: ProgressSuggestionKind::BatchDefer,
            dedup_key: "batch:bytebrain".to_string(),
            title: "ByteBrain Platform 2 条会话同受上游窗口阻塞".to_string(),
            rationale: "共同等待上游发布窗口解除后再推进".to_string(),
            suggested_resume_at: Some(5000),
            suggested_never_remind: false,
            suggested_condition_note: "上游发布窗口恢复后再推进".to_string(),
            items: vec![
                ProgressSuggestionItem {
                    host_id: s1.host_id.clone(),
                    host_name: "devbox".to_string(),
                    thread_id: s1.thread_id.clone(),
                    project_name: s1.project_name.clone(),
                    session_title: s1.display_title.clone(),
                    reason_snippet: "等待同一发布窗口".to_string(),
                    evidence_thread_id: None,
                },
                ProgressSuggestionItem {
                    host_id: s2.host_id.clone(),
                    host_name: "devbox".to_string(),
                    thread_id: s2.thread_id.clone(),
                    project_name: s2.project_name.clone(),
                    session_title: s2.display_title.clone(),
                    reason_snippet: "等待同一发布窗口".to_string(),
                    evidence_thread_id: None,
                },
            ],
            state: "open".to_string(),
            created_at: 1000,
            updated_at: 1000,
        };
        store.upsert_progress_suggestion(&sug).unwrap();
        assert!(!store.can_create_progress_suggestion("batch:bytebrain", 1100).unwrap());
        assert_eq!(store.list_progress_suggestions(false).unwrap().len(), 1);

        let deferred = store
            .batch_defer_sessions(
                &[
                    (s1.host_id.clone(), s1.thread_id.clone()),
                    (s2.host_id.clone(), s2.thread_id.clone()),
                ],
                Some(5000),
                false,
                Some("上游发布窗口恢复后再推进"),
            )
            .unwrap();
        assert_eq!(deferred, 2);

        let refreshed = store.list_top_sessions().unwrap();
        let pruned = store.prune_stale_progress_suggestions(&refreshed, 2000).unwrap();
        assert_eq!(pruned, 1);
        assert_eq!(store.list_progress_suggestions(false).unwrap().len(), 0);

        let _ = fs::remove_file(&path);
        let _ = fs::remove_file(format!("{}-wal", path.display()));
        let _ = fs::remove_file(format!("{}-shm", path.display()));
    }
}
