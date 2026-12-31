//! Router Daemon 核心业务引擎集合：
//! 1. 项目级压缩汇总（Project Digest）60 秒防抖调度器；
//! 2. 两档「待我处理」卡片聚合与常规 macOS 通知生成器（严格遵守夜间静默）；
//! 3. 远端 SSH 宿主四级自动恢复（AutoRecovery）状态机（含启动基线保护、实时复核，本机 local 会话严格只读跳过）；
//! 4. 历史定时任务槽位推进辅助逻辑。

use crate::rpc::RpcClient;
use anyhow::{Context, Result};
use router_core::config::{LOCAL_HOST_ID, RouterConfig};
use router_core::models::{
    AttentionItem, AttentionKind, AttentionTier, NotificationEvent, NotificationPreferences,
    PriorityFocus, PriorityTodo, ProjectKey, RecoveryState, ScheduledTask, SessionKey,
    SessionRecord,
};
use router_core::rules::{
    FadeoutDecision, build_codex_deep_link, classify_turn_error, compute_next_schedule_run,
    detect_anomalies, evaluate_focus_fadeout,
    is_near_duplicate_action_text, is_now_quiet_hours, is_session_awaiting_user,
    is_session_deferred, next_read_idle_due_at, session_turn_marker, truncate_chars,
};
use router_core::store::RouterStore;
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;
use tracing::{info, warn};
use uuid::Uuid;

/// 项目级压缩汇总的事件驱动防抖调度器（默认 60 秒窗口合并，支持手动立刻刷新）。
#[derive(Debug, Default)]
pub struct ProjectDigestScheduler {
    /// 每个项目最近一次变脏后的计划执行时间戳（Unix 秒）。
    pending_due: HashMap<ProjectKey, i64>,
    /// 正在后台 LLM 刷新中的项目集合（避免同一项目并发重复请求）。
    in_flight: HashSet<ProjectKey>,
}

impl ProjectDigestScheduler {
    /// 标记指定项目为待刷新，并按防抖窗口重置到期时间（60s 内连续摘要更新自动合并为一次调用）。
    pub fn mark_dirty(&mut self, key: ProjectKey, now_ts: i64, debounce_secs: u64) {
        let due = now_ts + debounce_secs as i64;
        self.pending_due.insert(key, due);
    }

    /// 仅当项目当前尚未排队且未在刷新中时才排入防抖队列，避免周期性轮询不断推迟冷启动汇总。
    pub fn mark_dirty_if_absent(&mut self, key: ProjectKey, now_ts: i64, debounce_secs: u64) {
        if self.in_flight.contains(&key) || self.pending_due.contains_key(&key) {
            return;
        }
        self.pending_due.insert(key, now_ts + debounce_secs as i64);
    }

    /// 响应用户点击项目卡片「立刻刷新」按钮：跳过防抖，立刻排入下一轮执行。
    pub fn mark_immediate(&mut self, key: ProjectKey, now_ts: i64) {
        self.pending_due.insert(key, now_ts);
    }

    /// 取出当前已到达执行时间的项目键（过滤已在执行中的项目），限制单次并发批量上限。
    pub fn take_due(&mut self, now_ts: i64, max_batch: usize) -> Vec<ProjectKey> {
        let mut ready: Vec<(ProjectKey, i64)> = self
            .pending_due
            .iter()
            .filter(|(k, due)| **due <= now_ts && !self.in_flight.contains(*k))
            .map(|(k, due)| (k.clone(), *due))
            .collect();
        ready.sort_by_key(|(_, due)| *due);
        ready.truncate(max_batch);

        let mut picked = Vec::with_capacity(ready.len());
        for (key, _) in ready {
            self.pending_due.remove(&key);
            self.in_flight.insert(key.clone());
            picked.push(key);
        }
        picked
    }

    /// 标记某项目刷新完成（无论成功或失败），释放并发占位。
    pub fn mark_finished(&mut self, key: &ProjectKey) {
        self.in_flight.remove(key);
    }

    /// 判断项目当前是否处于刷新中状态，供卡片展示加载微标。
    pub fn is_refreshing(&self, key: &ProjectKey) -> bool {
        self.in_flight.contains(key)
    }

    /// 返回当前正在后台执行的项目汇总任务数量（供 ephemeral 子进程平滑回收门控使用）。
    pub fn in_flight_count(&self) -> usize {
        self.in_flight.len()
    }
}

/// 聚合生成当前全局「待我处理」交互卡片列表，以及本次周期内新触发的常规 macOS 系统通知。
///
/// 设计约定（对齐产品决策 Q5 / Q12 / Q13）：
/// - 后台主动事件只进入「待我处理」卡片与 macOS 常规通知，绝不发往右侧 Router 对话流；
/// - 不设强通知，所有系统通知统一遵守夜间静默窗口（默认 `23:00–09:00`）；
/// - 仅当 `emit_notifications == true` 时才会写入通知冷却/已提醒记录并产出通知事件，
///   避免仅刷新 UI 快照时提前耗尽冷却导致后续周期广播吞掉通知；
/// - 仅对 `live_synced_hosts` 中已完成本轮实时对账的宿主计算实时红色阻塞/异常告警与回合完成提醒，
///   并以 `daemon_started_at` 作为启动基线防止重启时重放旧完成态通知。
#[allow(clippy::too_many_arguments)]
pub fn build_attention_and_notifications(
    sessions: &[SessionRecord],
    focuses: &[PriorityFocus],
    todos: &[PriorityTodo],
    live_synced_hosts: &HashSet<String>,
    store: &RouterStore,
    config: &RouterConfig,
    notif_prefs: &NotificationPreferences,
    emit_notifications: bool,
    daemon_started_at: i64,
    now_ts: i64,
) -> (Vec<AttentionItem>, Vec<NotificationEvent>) {
    let mut items = Vec::new();
    let mut notifications = Vec::new();
    let quiet_now = is_now_quiet_hours(config.quiet_hours);
    // 一次性批量拉取恢复状态表，避免在会话循环中 N+1 查库
    let recoveries = store.list_all_recoveries().unwrap_or_default();

    let session_map: HashMap<SessionKey, &SessionRecord> = sessions
        .iter()
        .map(|s| (SessionKey::new(&s.host_id, &s.thread_id), s))
        .collect();
    let hosts_with_sessions: HashSet<&str> =
        sessions.iter().map(|s| s.host_id.as_str()).collect();
    // 记录本轮已产出「待拍板/验收」的会话及其核心提示文案，用于同源高优 TODO 去重
    let mut awaiting_texts_by_session: HashMap<SessionKey, String> = HashMap::new();

    for sess in sessions {
        let is_muted = sess.is_muted(now_ts);
        let is_hp = sess.is_high_priority();
        let deep_link = build_codex_deep_link(&sess.host_id, &sess.thread_id);
        // 仅在宿主已完成当前连接周期的实时对账后，才触发实时阻塞与异常红卡
        let host_live_synced = live_synced_hosts.contains(&sess.host_id);

        // 1. 红色档：实时人工阻塞（等待审批 / 等待用户输入）
        if host_live_synced && !is_muted && sess.is_waiting_human() {
            let is_approval = sess
                .active_flags
                .iter()
                .any(|f| f == "waitingOnApproval");
            let kind = if is_approval {
                AttentionKind::WaitingApproval
            } else {
                AttentionKind::WaitingUserInput
            };
            let wait_secs = sess
                .waiting_since_at
                .map(|since| (now_ts - since).max(0))
                .unwrap_or(0);
            let timeout_secs = if is_hp {
                config.high_priority_approval_timeout_secs
            } else {
                config.approval_timeout_secs
            };
            let summary = if !sess.summary.progress_short.trim().is_empty() {
                sess.summary.progress_short.clone()
            } else {
                truncate_chars(&sess.preview, 72)
            };
            let detail = format!(
                "会话正在等待{}（已等待 {} 分钟）。",
                if is_approval { "人工审批" } else { "用户输入" },
                wait_secs / 60
            );
            items.push(AttentionItem {
                item_id: format!("wait:{}:{}", sess.host_id, sess.thread_id),
                tier: AttentionTier::Red,
                kind: kind.clone(),
                host_id: sess.host_id.clone(),
                host_display_name: sess.host_display_name.clone(),
                project_name: sess.project_name.clone(),
                project_host_id: sess.project_host_id.clone(),
                thread_id: Some(sess.thread_id.clone()),
                todo_id: None,
                focus_id: None,
                title: sess.display_title.clone(),
                summary: summary.clone(),
                detail: detail.clone(),
                action_prompt: None,
                deep_link: Some(deep_link.clone()),
                is_high_priority: is_hp,
                created_at: sess.waiting_since_at.unwrap_or(sess.last_activity_at),
            });

            // 超出阻塞等待阈值且非静默时段时，发送一次冷却去重的常规系统通知
            if emit_notifications
                && notif_prefs.block_and_anomalies
                && !quiet_now
                && wait_secs >= timeout_secs as i64
            {
                let dedup = format!(
                    "wait_timeout:{}:{}:{}",
                    sess.host_id,
                    sess.thread_id,
                    sess.active_turn_id.as_deref().unwrap_or("active")
                );
                if store
                    .record_event_if_cooled(
                        &sess.host_id,
                        &sess.thread_id,
                        "P0",
                        "human_block_timeout",
                        &dedup,
                        &json!({"detail": detail}),
                        config.alert_cooldown_secs,
                    )
                    .unwrap_or(false)
                {
                    notifications.push(NotificationEvent {
                        notification_id: format!("ntf_{}", &Uuid::new_v4().simple().to_string()[..10]),
                        title: format!("{} · {}", kind.label_zh(), sess.project_name),
                        subtitle: format!("{} ({})", sess.display_title, sess.host_display_name),
                        body: detail,
                        tier: AttentionTier::Red,
                        target_kind: "session".to_string(),
                        target_host_id: Some(sess.host_id.clone()),
                        target_project_name: Some(sess.project_name.clone()),
                        target_thread_id: Some(sess.thread_id.clone()),
                    });
                }
            }
        }

        // 2. 红色档：异常告警（hard_error / retry_loop / silent_hang）
        if host_live_synced && !is_muted {
            let anomalies = detect_anomalies(sess, config, now_ts);
            for anom in anomalies {
                // human_block_timeout 已在上方实时阻塞卡片里合并呈现，避免重复占两条红卡
                if anom.kind == "human_block_timeout" {
                    continue;
                }
                let kind = match anom.kind.as_str() {
                    "retry_loop" => AttentionKind::RetryLoop,
                    "silent_hang" => AttentionKind::SilentHang,
                    _ => AttentionKind::HardError,
                };
                // 如果该会话正处于自动恢复退避/执行中且尚未耗尽，则暂不弹红卡打扰用户
                if kind == AttentionKind::HardError {
                    if let Some(rec) = recoveries.get(&sess.key()) {
                        if matches!(
                            rec.phase.as_str(),
                            "waiting_backoff" | "compacting" | "continuing"
                        ) {
                            continue;
                        }
                    }
                }
                items.push(AttentionItem {
                    item_id: format!("anom:{}:{}:{}", sess.host_id, sess.thread_id, anom.kind),
                    tier: AttentionTier::Red,
                    kind: kind.clone(),
                    host_id: sess.host_id.clone(),
                    host_display_name: sess.host_display_name.clone(),
                    project_name: sess.project_name.clone(),
                    project_host_id: sess.project_host_id.clone(),
                    thread_id: Some(sess.thread_id.clone()),
                    todo_id: None,
                    focus_id: None,
                    title: sess.display_title.clone(),
                    summary: if !sess.summary.progress_short.trim().is_empty() {
                        sess.summary.progress_short.clone()
                    } else {
                        kind.label_zh().to_string()
                    },
                    detail: anom.detail.clone(),
                    action_prompt: Some("请检查上述报错原因，修复或改用更稳妥的方案继续推进。".to_string()),
                    deep_link: Some(deep_link.clone()),
                    is_high_priority: is_hp,
                    // 使用相对稳定的等待/活跃时间而非每次轮询都会刷新的 updated_at，防止告警条频繁换位
                    created_at: sess.waiting_since_at.unwrap_or(sess.last_activity_at),
                });

                if emit_notifications && notif_prefs.block_and_anomalies && !quiet_now {
                    let dedup = format!(
                        "anom:{}:{}:{}",
                        sess.host_id, sess.thread_id, anom.signature
                    );
                    if store
                        .record_event_if_cooled(
                            &sess.host_id,
                            &sess.thread_id,
                            &anom.level,
                            &anom.kind,
                            &dedup,
                            &json!({"detail": anom.detail}),
                            config.alert_cooldown_secs,
                        )
                        .unwrap_or(false)
                    {
                        notifications.push(NotificationEvent {
                            notification_id: format!(
                                "ntf_{}",
                                &Uuid::new_v4().simple().to_string()[..10]
                            ),
                            title: format!("{} · {}", kind.label_zh(), sess.project_name),
                            subtitle: format!(
                                "{} ({})",
                                sess.display_title, sess.host_display_name
                            ),
                            body: truncate_chars(&anom.detail, 120),
                            tier: AttentionTier::Red,
                            target_kind: "session".to_string(),
                            target_host_id: Some(sess.host_id.clone()),
                            target_project_name: Some(sess.project_name.clone()),
                            target_thread_id: Some(sess.thread_id.clone()),
                        });
                    }
                }
            }
        }

        // 3. 琥珀档：待验收 / 待决策（followup_status == "awaiting_user"，含读后停滞）
        //    已暂缓的会话从待处理与看板全面隐藏，直到到期唤醒或用户手动恢复。
        if !is_muted
            && !sess.is_running()
            && !sess.is_waiting_human()
            && !is_session_deferred(sess, now_ts)
        {
            if is_session_awaiting_user(sess) {
                let due_read_idle = next_read_idle_due_at(sess, config)
                    .map(|due| now_ts >= due)
                    .unwrap_or(false);
                let kind = if due_read_idle {
                    AttentionKind::ReadIdle
                } else {
                    AttentionKind::AwaitingUser
                };
                let base_next_step = if !sess.summary.next_step.trim().is_empty()
                    && sess.summary.next_step.trim() != "无"
                {
                    sess.summary.next_step.clone()
                } else {
                    "该会话已完成当前阶段，等待你验收结论或决定下一步。".to_string()
                };
                // 若该会话由定时暂缓到期自动唤醒且带有恢复条件备注，优先透出该条件方便立刻决策
                let next_step = match sess
                    .defer
                    .condition_note
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    Some(note) => format!("恢复条件：{note}；{base_next_step}"),
                    None => base_next_step.clone(),
                };
                awaiting_texts_by_session.insert(sess.key(), base_next_step);
                let summary = if !sess.summary.progress_short.trim().is_empty() {
                    sess.summary.progress_short.clone()
                } else {
                    truncate_chars(&sess.preview, 72)
                };
                items.push(AttentionItem {
                    item_id: format!("followup:{}:{}", sess.host_id, sess.thread_id),
                    tier: AttentionTier::Amber,
                    kind: kind.clone(),
                    host_id: sess.host_id.clone(),
                    host_display_name: sess.host_display_name.clone(),
                    project_name: sess.project_name.clone(),
                    project_host_id: sess.project_host_id.clone(),
                    thread_id: Some(sess.thread_id.clone()),
                    todo_id: None,
                    focus_id: None,
                    title: sess.display_title.clone(),
                    summary,
                    detail: next_step.clone(),
                    action_prompt: Some(next_step.clone()),
                    deep_link: Some(deep_link),
                    is_high_priority: is_hp,
                    created_at: sess.followup.completed_at.unwrap_or(sess.last_activity_at),
                });

                if emit_notifications
                    && notif_prefs.followup_and_defer
                    && config.enable_followup_reminders
                    && due_read_idle
                    && !quiet_now
                {
                    let _ = store.record_read_idle_reminded(&sess.host_id, &sess.thread_id, now_ts);
                    notifications.push(NotificationEvent {
                        notification_id: format!(
                            "ntf_{}",
                            &Uuid::new_v4().simple().to_string()[..10]
                        ),
                        title: format!("跟进提醒 · {}", sess.project_name),
                        subtitle: format!("{} ({})", sess.display_title, sess.host_display_name),
                        body: truncate_chars(&next_step, 120),
                        tier: AttentionTier::Amber,
                        target_kind: "session".to_string(),
                        target_host_id: Some(sess.host_id.clone()),
                        target_project_name: Some(sess.project_name.clone()),
                        target_thread_id: Some(sess.thread_id.clone()),
                    });
                } else if emit_notifications
                    && host_live_synced
                    && notif_prefs.high_priority_turn_done
                    && !quiet_now
                    && !due_read_idle
                {
                    // 新进入「待我拍板 / 验收」的会话（严格要求发生于进程启动基线之后，单回合仅提醒一次）
                    let turn_ts = sess
                        .followup
                        .completed_at
                        .or(sess.summary.updated_at)
                        .unwrap_or(sess.last_activity_at);
                    if turn_ts >= daemon_started_at {
                        let dedup = format!(
                            "awaiting_turn:{}:{}:{}",
                            sess.host_id,
                            sess.thread_id,
                            session_turn_marker(sess)
                        );
                        if store
                            .record_event_if_cooled(
                                &sess.host_id,
                                &sess.thread_id,
                                "P1",
                                "awaiting_user_turn",
                                &dedup,
                                &json!({"detail": next_step}),
                                7 * 86_400,
                            )
                            .unwrap_or(false)
                        {
                            notifications.push(NotificationEvent {
                                notification_id: format!(
                                    "ntf_{}",
                                    &Uuid::new_v4().simple().to_string()[..10]
                                ),
                                title: format!("待你拍板 · {}", sess.project_name),
                                subtitle: format!(
                                    "{} ({})",
                                    sess.display_title, sess.host_display_name
                                ),
                                body: truncate_chars(&next_step, 120),
                                tier: AttentionTier::Amber,
                                target_kind: "session".to_string(),
                                target_host_id: Some(sess.host_id.clone()),
                                target_project_name: Some(sess.project_name.clone()),
                                target_thread_id: Some(sess.thread_id.clone()),
                            });
                        }
                    }
                }
            } else if emit_notifications
                && host_live_synced
                && is_hp
                && notif_prefs.high_priority_turn_done
                && !quiet_now
                && sess.latest_turn_status.as_deref() == Some("completed")
                && sess.followup.status.is_some()
            {
                // 高优会话在当前运行期内完成一轮推进且非待拍板态：在摘要落库定性后发送一次常规完成通知
                let done_ts = sess
                    .followup
                    .completed_at
                    .unwrap_or(sess.last_activity_at);
                if done_ts >= daemon_started_at {
                    if let Some(turn_id) = sess
                        .latest_turn_id
                        .as_deref()
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                    {
                        let dedup =
                            format!("hp_turn_done:{}:{}:{}", sess.host_id, sess.thread_id, turn_id);
                        let progress_body = if !sess.summary.progress_short.trim().is_empty() {
                            sess.summary.progress_short.clone()
                        } else {
                            truncate_chars(&sess.preview, 96)
                        };
                        if store
                            .record_event_if_cooled(
                                &sess.host_id,
                                &sess.thread_id,
                                "P1",
                                "hp_turn_completed",
                                &dedup,
                                &json!({"progress": progress_body}),
                                7 * 86_400,
                            )
                            .unwrap_or(false)
                        {
                            notifications.push(NotificationEvent {
                                notification_id: format!(
                                    "ntf_{}",
                                    &Uuid::new_v4().simple().to_string()[..10]
                                ),
                                title: format!("高优回合完成 · {}", sess.project_name),
                                subtitle: format!(
                                    "{} ({})",
                                    sess.display_title, sess.host_display_name
                                ),
                                body: truncate_chars(&progress_body, 120),
                                tier: AttentionTier::Amber,
                                target_kind: "session".to_string(),
                                target_host_id: Some(sess.host_id.clone()),
                                target_project_name: Some(sess.project_name.clone()),
                                target_thread_id: Some(sess.thread_id.clone()),
                            });
                        }
                    }
                }
            }
        }
    }

    // 4. 琥珀档：高优深度扫描产出的待拍板 TODO（state == "proposed"）
    //    降噪规则：
    //    - 源会话正在运行中时不生成提醒，避免打断推进；
    //    - 宿主已完成实时对账且源会话已不在活跃列表（如已归档/删除）的孤儿 TODO 自动跳过，对齐 Q3 口径；
    //    - 若同源会话已经展示高度重合的「待拍板」提示，则去重避免在卡片上并排出现两条相同内容。
    for todo in todos.iter().filter(|t| t.state == "proposed") {
        let source_key = SessionKey::new(&todo.host_id, &todo.source_thread_id);
        let source_sess = session_map.get(&source_key).copied();
        if !todo.source_thread_id.is_empty()
            && source_sess.is_none()
            && (live_synced_hosts.contains(&todo.host_id)
                || hosts_with_sessions.contains(todo.host_id.as_str()))
        {
            continue;
        }
        if source_sess
            .map(|s| s.is_running() || is_session_deferred(s, now_ts))
            .unwrap_or(false)
        {
            continue;
        }
        if let Some(awaiting_text) = awaiting_texts_by_session.get(&source_key) {
            if is_near_duplicate_action_text(awaiting_text, &todo.title) {
                continue;
            }
        }
        let host_display = source_sess
            .map(|s| s.host_display_name.clone())
            .unwrap_or_else(|| {
                todo.host_id
                    .rsplit(':')
                    .next()
                    .unwrap_or(&todo.host_id)
                    .to_string()
            });
        let project_name = source_sess
            .map(|s| s.project_name.clone())
            .unwrap_or_else(|| "高优 TODO".to_string());
        let deep_link = if todo.source_thread_id.is_empty() {
            None
        } else {
            Some(build_codex_deep_link(&todo.host_id, &todo.source_thread_id))
        };
        items.push(AttentionItem {
            item_id: format!("todo:{}", todo.todo_id),
            tier: AttentionTier::Amber,
            kind: AttentionKind::DeepTodo,
            host_id: todo.host_id.clone(),
            host_display_name: host_display,
            project_name,
            project_host_id: source_sess.and_then(|s| s.project_host_id.clone()),
            thread_id: (!todo.source_thread_id.is_empty()).then(|| todo.source_thread_id.clone()),
            todo_id: Some(todo.todo_id.clone()),
            focus_id: Some(todo.focus_id.clone()),
            title: todo.title.clone(),
            summary: if todo.evidence.trim().is_empty() {
                truncate_chars(&todo.action_prompt, 88)
            } else {
                truncate_chars(&todo.evidence, 88)
            },
            detail: todo.action_prompt.clone(),
            action_prompt: Some(todo.action_prompt.clone()),
            deep_link,
            is_high_priority: true,
            created_at: todo.created_at,
        });
    }

    // 5. 琥珀档：高优主题自然淡出建议（已过 12h 消抖）
    for focus in focuses.iter().filter(|f| f.state == "active") {
        let matched: Vec<&SessionRecord> = sessions
            .iter()
            .filter(|s| s.priority_badges.iter().any(|b| b.focus_id == focus.focus_id))
            .collect();
        match evaluate_focus_fadeout(focus, &matched, sessions, config, now_ts) {
            FadeoutDecision::Active => {
                if focus.fadeout_candidate_since.is_some() {
                    let latest_eng = matched
                        .iter()
                        .map(|s| s.last_activity_at)
                        .max()
                        .unwrap_or(focus.last_user_engagement_at);
                    let _ = store.update_focus_fadeout(&focus.focus_id, latest_eng, None, None);
                }
            }
            FadeoutDecision::StartCandidate(since) => {
                let _ = store.update_focus_fadeout(
                    &focus.focus_id,
                    focus.last_user_engagement_at,
                    Some(since),
                    None,
                );
            }
            FadeoutDecision::WaitingDebounce => {}
            FadeoutDecision::PromptUser(reason) => {
                items.push(AttentionItem {
                    item_id: format!("fadeout:{}", focus.focus_id),
                    tier: AttentionTier::Amber,
                    kind: AttentionKind::PriorityFadeout,
                    host_id: LOCAL_HOST_ID.to_string(),
                    host_display_name: "全局高优".to_string(),
                    project_name: focus.name.clone(),
                    project_host_id: None,
                    thread_id: None,
                    todo_id: None,
                    focus_id: Some(focus.focus_id.clone()),
                    title: format!("高优主题「{}」建议淡出", focus.name),
                    summary: reason.clone(),
                    detail: format!("{reason}，请选择「保持高优（7天冷却）」或「确认淡出」。"),
                    action_prompt: None,
                    deep_link: None,
                    is_high_priority: true,
                    created_at: focus.fadeout_candidate_since.unwrap_or(now_ts),
                });

                if emit_notifications
                    && notif_prefs.todo_and_fadeout
                    && !quiet_now
                    && focus.fadeout_prompted_at.is_none()
                {
                    let _ = store.update_focus_fadeout(
                        &focus.focus_id,
                        focus.last_user_engagement_at,
                        focus.fadeout_candidate_since,
                        Some(now_ts),
                    );
                    notifications.push(NotificationEvent {
                        notification_id: format!(
                            "ntf_{}",
                            &Uuid::new_v4().simple().to_string()[..10]
                        ),
                        title: "高优主题淡出建议".to_string(),
                        subtitle: focus.name.clone(),
                        body: reason,
                        tier: AttentionTier::Amber,
                        target_kind: "attention".to_string(),
                        target_host_id: None,
                        target_project_name: None,
                        target_thread_id: None,
                    });
                }
            }
        }
    }

    // 稳定排序：红色优先于琥珀色 -> 高优优先 -> 语义类型固定序 -> 项目名 -> 不可变 item_id，
    // 不依赖随会话活跃时间波动的 created_at，避免「待我处理」页与项目待办行来回换位
    items.sort_by(|a, b| {
        let kind_rank = |k: &AttentionKind| -> u8 {
            match k {
                AttentionKind::WaitingApproval | AttentionKind::WaitingUserInput => 0,
                AttentionKind::HardError
                | AttentionKind::RetryLoop
                | AttentionKind::SilentHang => 1,
                AttentionKind::AwaitingUser | AttentionKind::ReadIdle => 2,
                AttentionKind::PriorityFadeout => 3,
                AttentionKind::DeepTodo => 4,
            }
        };
        a.tier
            .cmp(&b.tier)
            .then_with(|| b.is_high_priority.cmp(&a.is_high_priority))
            .then_with(|| kind_rank(&a.kind).cmp(&kind_rank(&b.kind)))
            .then_with(|| {
                a.project_name
                    .to_lowercase()
                    .cmp(&b.project_name.to_lowercase())
            })
            .then_with(|| a.item_id.cmp(&b.item_id))
    });

    (items, notifications)
}

/// 四级自动恢复引擎（保留启动基线历史失败防重放、执行前实时复核、本地 Desktop 锁避让）。
#[derive(Debug, Default)]
pub struct AutoRecoveryEngine {
    /// 进程启动时已在失败态的历史 `(host_id, thread_id, turn_id)`，防止重启后误重跑旧失败。
    startup_failed_baseline: HashSet<(String, String, String)>,
    initialized_baseline: bool,
}

impl AutoRecoveryEngine {
    /// 捕获首次同步时的历史失败基线（只在 Daemon 生命周期内执行一次）。
    pub fn capture_baseline_if_needed(&mut self, sessions: &[SessionRecord]) {
        if self.initialized_baseline {
            return;
        }
        for sess in sessions {
            if sess.status == "systemError" || sess.latest_turn_status.as_deref() == Some("failed")
            {
                let turn = sess
                    .latest_turn_id
                    .clone()
                    .unwrap_or_else(|| "legacy".to_string());
                self.startup_failed_baseline.insert((
                    sess.host_id.clone(),
                    sess.thread_id.clone(),
                    turn,
                ));
            }
        }
        self.initialized_baseline = true;
    }

    /// 执行一轮四级自动恢复状态机推进，返回需要触发常规通知的事件列表（仅在彻底耗尽升级 P0 时通知）。
    pub async fn tick(
        &mut self,
        sessions: &[SessionRecord],
        rpc_clients: &HashMap<String, Arc<RpcClient>>,
        store: &RouterStore,
        config: &RouterConfig,
        notif_prefs: &NotificationPreferences,
        now_ts: i64,
    ) -> Vec<NotificationEvent> {
        self.capture_baseline_if_needed(sessions);
        if !config.enable_auto_recovery {
            return Vec::new();
        }
        let mut notifications = Vec::new();
        let quiet_now = is_now_quiet_hours(config.quiet_hours);
        // 一次性读取全部会话恢复状态（通常仅 0~2 行），彻底消除每 5 秒对 100+ 会话的 N+1 SQLite 查询
        let recoveries = store.list_all_recoveries().unwrap_or_default();

        for sess in sessions {
            // 本机 local 会话严格保持只读：所有本地交互与续跑统一由 Codex Desktop 管理，Daemon 绝不写入或触发自动恢复
            if sess.host_id == LOCAL_HOST_ID {
                continue;
            }
            if sess.is_muted(now_ts) {
                continue;
            }
            let existing = recoveries.get(&sess.key()).cloned();

            // 如果会话已恢复为非失败态（如已完成或用户已手工接管），立刻清空旧恢复态
            let is_failed = sess.status == "systemError"
                || sess.latest_turn_status.as_deref() == Some("failed");
            if !is_failed {
                if let Some(rec) = existing {
                    if sess.latest_turn_status.as_deref() == Some("completed")
                        || (sess.is_running() && rec.phase == "waiting_backoff")
                    {
                        let _ = store.delete_recovery(&sess.host_id, &sess.thread_id);
                    }
                }
                continue;
            }

            // 跳过启动前已经处于失败态的旧回合
            let failed_turn_id = sess
                .latest_turn_id
                .clone()
                .unwrap_or_else(|| "unknown".to_string());
            if self.startup_failed_baseline.contains(&(
                sess.host_id.clone(),
                sess.thread_id.clone(),
                failed_turn_id.clone(),
            )) {
                continue;
            }

            let err_val = sess
                .latest_turn_error
                .clone()
                .unwrap_or_else(|| json!({"message": "turn failed"}));
            let cls = classify_turn_error(&err_val);
            if !cls.recoverable {
                continue;
            }

            let now_f = now_ts as f64;
            let mut state = existing.unwrap_or(RecoveryState {
                host_id: sess.host_id.clone(),
                thread_id: sess.thread_id.clone(),
                error_class: cls.error_class.clone(),
                attempts: 0,
                chain_attempts: 0,
                phase: "idle".to_string(),
                last_failed_turn_id: Some(failed_turn_id.clone()),
                last_recovery_turn_id: None,
                last_action: None,
                phase_started_at: now_ts,
                next_retry_at: None,
                last_error_summary: Some(cls.summary.clone()),
                history: Vec::new(),
                updated_at: now_ts,
            });

            if state.phase == "exhausted" {
                continue;
            }

            // 首次捕获到该失败回合：先进入短暂退避窗口（默认 8s），防止瞬断抖动连发
            if state.phase == "idle" {
                if state.attempts >= config.auto_recovery_max_attempts || state.chain_attempts >= 4 {
                    state.phase = "exhausted".to_string();
                    state.updated_at = now_ts;
                    let _ = store.upsert_recovery(&state);
                    if !quiet_now && notif_prefs.block_and_anomalies {
                        notifications.push(NotificationEvent {
                            notification_id: format!(
                                "ntf_{}",
                                &Uuid::new_v4().simple().to_string()[..10]
                            ),
                            title: format!("自动恢复已耗尽 · {}", sess.project_name),
                            subtitle: format!("{} ({})", sess.display_title, sess.host_display_name),
                            body: format!("连续重试 {} 次仍失败：{}", state.attempts, cls.summary),
                            tier: AttentionTier::Red,
                            target_kind: "session".to_string(),
                            target_host_id: Some(sess.host_id.clone()),
                            target_project_name: Some(sess.project_name.clone()),
                            target_thread_id: Some(sess.thread_id.clone()),
                        });
                    }
                    continue;
                }
                state.phase = "waiting_backoff".to_string();
                state.error_class = cls.error_class.clone();
                state.last_failed_turn_id = Some(failed_turn_id);
                state.last_error_summary = Some(cls.summary);
                state.phase_started_at = now_ts;
                state.next_retry_at = Some(now_f + config.auto_recovery_backoff_secs as f64);
                state.updated_at = now_ts;
                let _ = store.upsert_recovery(&state);
                continue;
            }

            if state.phase == "waiting_backoff" {
                if state.next_retry_at.unwrap_or(0.0) > now_f {
                    continue;
                }
                let Some(client) = rpc_clients.get(&sess.host_id) else {
                    continue;
                };
                if !client.is_connected() {
                    continue;
                }

                // 执行前做一次实时复核，确认会话期间没有被用户手工续跑或恢复
                if let Ok(live_turns) = client
                    .request(
                        "thread/turns/list",
                        json!({"threadId": sess.thread_id, "limit": 1, "sortDirection": "desc"}),
                        Duration::from_secs(10),
                    )
                    .await
                {
                    let live_status = live_turns
                        .get("data")
                        .and_then(Value::as_array)
                        .and_then(|a| a.first())
                        .and_then(|t| t.get("status"))
                        .and_then(Value::as_str);
                    if matches!(live_status, Some("inProgress") | Some("completed")) {
                        let _ = store.delete_recovery(&sess.host_id, &sess.thread_id);
                        continue;
                    }
                }

                let action_res = match cls.tier {
                    router_core::models::ErrorTier::Tier3Compact => {
                        trigger_compact_and_continue(client, &sess.thread_id, &cls.summary).await
                    }
                    _ => {
                        let prompt = match cls.tier {
                            router_core::models::ErrorTier::Tier2Sensitive => {
                                "刚才输出触发了敏感词/内容安全过滤导致中断，请调整表述方式并避免触发敏感词，接着完成之前未结束的任务。"
                            }
                            _ => {
                                "刚才连接/模型服务出现瞬时异常中断，请从上次中断处继续完成剩余工作。"
                            }
                        };
                        trigger_continue_turn(client, &sess.thread_id, prompt).await
                    }
                };

                state.attempts += 1;
                state.chain_attempts += 1;
                state.phase_started_at = now_ts;
                state.updated_at = now_ts;
                match action_res {
                    Ok((action_name, new_turn_id)) => {
                        info!(
                            "自动恢复已触发: host={} thread={} action={} attempt={}",
                            sess.host_id, sess.thread_id, action_name, state.attempts
                        );
                        state.phase = "continuing".to_string();
                        state.last_action = Some(action_name.clone());
                        state.last_recovery_turn_id = new_turn_id;
                        state.history.push(json!({
                            "ts": now_ts,
                            "action": action_name,
                            "ok": true,
                        }));
                        let _ = store.upsert_recovery(&state);
                    }
                    Err(err) => {
                        warn!(
                            "自动恢复触发失败: host={} thread={} err={err}",
                            sess.host_id, sess.thread_id
                        );
                        state.phase = if state.attempts >= config.auto_recovery_max_attempts {
                            "exhausted".to_string()
                        } else {
                            "idle".to_string()
                        };
                        state.history.push(json!({
                            "ts": now_ts,
                            "error": err.to_string(),
                            "ok": false,
                        }));
                        let _ = store.upsert_recovery(&state);
                    }
                }
            }
        }

        notifications
    }
}

/// 向指定会话触发一条续跑回合（支持手动点击「重试」按钮与自动恢复复用）。
pub async fn trigger_continue_turn(
    client: &RpcClient,
    thread_id: &str,
    prompt: &str,
) -> Result<(String, Option<String>)> {
    let _ = client
        .request(
            "thread/resume",
            json!({"threadId": thread_id, "excludeTurns": true}),
            Duration::from_secs(15),
        )
        .await;
    let resp = client
        .request(
            "turn/start",
            json!({
                "threadId": thread_id,
                "input": [{"type": "text", "text": prompt, "text_elements": []}]
            }),
            Duration::from_secs(20),
        )
        .await
        .context("turn/start 续跑失败")?;
    let turn_id = resp
        .get("turn")
        .and_then(|t| t.get("id"))
        .and_then(Value::as_str)
        .map(String::from);
    Ok(("continue_turn".to_string(), turn_id))
}

/// 先对上下文超限的会话执行 `thread/compact/start`，完成后自动发起续跑。
pub async fn trigger_compact_and_continue(
    client: &RpcClient,
    thread_id: &str,
    reason: &str,
) -> Result<(String, Option<String>)> {
    let _ = client
        .request(
            "thread/resume",
            json!({"threadId": thread_id, "excludeTurns": true}),
            Duration::from_secs(15),
        )
        .await;
    let _ = client
        .request(
            "thread/compact/start",
            json!({"threadId": thread_id}),
            Duration::from_secs(25),
        )
        .await
        .context("thread/compact/start 触发失败")?;

    // 留出短暂窗口等待压缩提交，再续跑
    tokio::time::sleep(Duration::from_secs(2)).await;
    let prompt = format!(
        "刚才因上下文超限（{reason}）已自动执行压缩，请基于压缩后的上下文继续完成未结束的工作。"
    );
    let (_, turn_id) = trigger_continue_turn(client, thread_id, &prompt).await?;
    Ok(("compact_and_continue".to_string(), turn_id))
}

/// 定时任务执行完成后推进槽位状态（成功则计算下一次触发时间；失败则按阶梯退避重试）。
pub fn advance_schedule_after_run(
    task: &ScheduledTask,
    slot_key: &str,
    ok: bool,
    turn_id: Option<String>,
    err_msg: Option<String>,
    config: &RouterConfig,
    now_ts: i64,
) -> ScheduledTask {
    let mut next = task.clone();
    next.updated_at = now_ts;
    if ok {
        next.last_slot_key = Some(slot_key.to_string());
        next.last_run_at = Some(now_ts);
        next.last_turn_id = turn_id;
        next.last_status = Some("ok".to_string());
        next.last_error = None;
        next.pending_slot_key = None;
        next.pending_due_at = None;
        next.retry_count = 0;
        next.next_retry_at = None;
        next.run_count += 1;

        match compute_next_schedule_run(&next, now_ts + 1) {
            Some((next_at, _)) => {
                next.next_run_at = Some(next_at);
            }
            None => {
                // 一次性任务执行完成后自动归档停用
                next.enabled = false;
                next.state = "completed".to_string();
                next.next_run_at = None;
            }
        }
    } else {
        let idx = next.retry_count as usize;
        next.last_status = Some("error".to_string());
        next.last_error = err_msg;
        if idx < config.schedule_retry_backoffs.len() {
            let backoff = config.schedule_retry_backoffs[idx];
            next.pending_slot_key = Some(slot_key.to_string());
            next.pending_due_at = Some(now_ts as f64);
            next.retry_count += 1;
            next.next_retry_at = Some((now_ts + backoff as i64) as f64);
        } else {
            // 本槽位重试全部耗尽，放弃该槽位并推进到下一周期
            next.last_slot_key = Some(slot_key.to_string());
            next.pending_slot_key = None;
            next.pending_due_at = None;
            next.retry_count = 0;
            next.next_retry_at = None;
            next.next_run_at = compute_next_schedule_run(&next, now_ts + 1).map(|(ts, _)| ts);
        }
    }
    next
}

#[cfg(test)]
mod tests {
    use super::*;
    use router_core::models::{FollowupState, LivingSummary, ScheduleKind, SessionDeferState};
    use router_core::store::now_unix_ts;

    fn dummy_session(id: &str, status: &str) -> SessionRecord {
        let ts = now_unix_ts();
        SessionRecord {
            host_id: LOCAL_HOST_ID.to_string(),
            host_display_name: "local".to_string(),
            thread_id: id.to_string(),
            parent_thread_id: None,
            project_name: "FaultScout".to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: Some("测试会话".to_string()),
            display_title: "测试会话".to_string(),
            title_source: "user_manual".to_string(),
            preview: "preview".to_string(),
            cwd: Some("/tmp/repo".to_string()),
            git_branch: Some("main".to_string()),
            rollout_path: None,
            source_kind: "vscode".to_string(),
            is_automation: false,
            status: status.to_string(),
            active_flags: Vec::new(),
            active_turn_id: None,
            latest_turn_id: Some("turn-1".to_string()),
            latest_turn_status: Some("completed".to_string()),
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: ts,
            waiting_since_at: None,
            consecutive_fails: 0,
            last_seen_item_id: None,
            in_progress_detail: None,
            opening_user_prompt: String::new(),
            recent_agent_msgs: Vec::new(),
            recent_commands: Vec::new(),
            recent_files: Vec::new(),
            anomalies: Vec::new(),
            bootstrap_done: true,
            summary: LivingSummary::default(),
            followup: FollowupState::default(),
            defer: SessionDeferState::default(),
            muted_until: None,
            updated_at: ts,
            subagents: Vec::new(),
            priority_badges: Vec::new(),
            folded_automation_count: 0,
        }
    }

    #[test]
    fn test_project_digest_scheduler_debounce_and_immediate() {
        let mut sched = ProjectDigestScheduler::default();
        let key = ProjectKey::new("local", "FaultScout");
        sched.mark_dirty(key.clone(), 1000, 60);
        assert!(sched.take_due(1030, 4).is_empty());
        // 30s 后又脏了，重新向后防抖 60s
        sched.mark_dirty(key.clone(), 1030, 60);
        assert!(sched.take_due(1070, 4).is_empty());
        assert_eq!(sched.take_due(1090, 4), vec![key.clone()]);
        assert!(sched.is_refreshing(&key));
        // 刷新中不会重复取出
        sched.mark_immediate(key.clone(), 1091);
        assert!(sched.take_due(1091, 4).is_empty());
        sched.mark_finished(&key);
        assert_eq!(sched.take_due(1092, 4), vec![key]);
    }

    #[test]
    fn test_attention_two_tier_sorting() {
        let tmp = std::env::temp_dir().join(format!("cr_eng_{}.sqlite", Uuid::new_v4().simple()));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.quiet_hours = None;
        let now = now_unix_ts();

        let mut waiting = dummy_session("t-red", "active");
        waiting.active_flags = vec!["waitingOnApproval".to_string()];
        waiting.waiting_since_at = Some(now - 600);

        let mut awaiting = dummy_session("t-amber", "idle");
        awaiting.summary.followup_status = Some("awaiting_user".to_string());
        awaiting.summary.next_step = "请确认是否合并 PR".to_string();
        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);
        let prefs = NotificationPreferences::default();

        let (items, _) = build_attention_and_notifications(
            &[awaiting, waiting],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            now,
            now,
        );
        assert_eq!(items.len(), 2);
        assert_eq!(items[0].tier, AttentionTier::Red);
        assert_eq!(items[1].tier, AttentionTier::Amber);
        let _ = std::fs::remove_file(&tmp);
    }

    #[test]
    fn test_attention_suppresses_deep_todo_when_source_session_running() {
        let tmp = std::env::temp_dir().join(format!("cr_eng_todo_{}.sqlite", Uuid::new_v4().simple()));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.quiet_hours = None;
        let now = now_unix_ts();

        let running_sess = dummy_session("t-running", "active");
        let idle_sess = dummy_session("t-idle", "idle");

        let mk_todo = |id: &str, tid: &str, title: &str| PriorityTodo {
            todo_id: id.to_string(),
            focus_id: "focus-1".to_string(),
            host_id: LOCAL_HOST_ID.to_string(),
            source_thread_id: tid.to_string(),
            related_thread_ids: Vec::new(),
            title: title.to_string(),
            action_prompt: "去执行".to_string(),
            evidence: String::new(),
            fingerprint: format!("fp-{id}"),
            state: "proposed".to_string(),
            snoozed_until: None,
            prompted_at: None,
            resolved_at: None,
            source_turn_id: None,
            created_at: now - 60,
            updated_at: now - 60,
        };

        let todos = vec![
            mk_todo("todo-run", "t-running", "运行中会话的待办"),
            mk_todo("todo-idle", "t-idle", "空闲会话的待办"),
        ];
        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);
        let prefs = NotificationPreferences::default();

        let (items, _) = build_attention_and_notifications(
            &[running_sess, idle_sess],
            &[],
            &todos,
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            now,
            now,
        );
        let _ = std::fs::remove_file(&tmp);
        assert_eq!(items.len(), 1);
        assert_eq!(items[0].todo_id.as_deref(), Some("todo-idle"));
        assert_eq!(items[0].kind, AttentionKind::DeepTodo);
    }

    #[test]
    fn test_attention_skips_realtime_red_alerts_for_unsynced_hosts() {
        let tmp = std::env::temp_dir().join(format!(
            "cr_eng_unsynced_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.quiet_hours = None;
        let now = now_unix_ts();

        // 模拟冷启动时从 SQLite 读出的远端历史态（等审批 + 静默挂起），尚未完成首次实时对账
        let mut stale_wait = dummy_session("remote-stale-wait", "active");
        stale_wait.host_id = "remote-ssh:devbox".to_string();
        stale_wait.host_display_name = "devbox".to_string();
        stale_wait.active_flags = vec!["waitingOnApproval".to_string()];
        stale_wait.waiting_since_at = Some(now - 3600);
        stale_wait.last_activity_at = now - 3600;

        let mut stale_hang = dummy_session("remote-stale-hang", "active");
        stale_hang.host_id = "remote-ssh:devbox".to_string();
        stale_hang.host_display_name = "devbox".to_string();
        stale_hang.last_activity_at = now - 3600;

        // 同远端宿主的持久化琥珀待决策项，冷启动首帧仍应保留展示
        let mut durable_amber = dummy_session("remote-amber", "idle");
        durable_amber.host_id = "remote-ssh:devbox".to_string();
        durable_amber.host_display_name = "devbox".to_string();
        durable_amber.summary.followup_status = Some("awaiting_user".to_string());
        durable_amber.summary.next_step = "请确认发布方案".to_string();

        // 本地宿主已完成同步，其红色等待审批告警应正常保留
        let mut synced_local_wait = dummy_session("local-wait", "active");
        synced_local_wait.active_flags = vec!["waitingOnApproval".to_string()];
        synced_local_wait.waiting_since_at = Some(now - 60);

        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);
        let prefs = NotificationPreferences::default();
        let (items, notifications) = build_attention_and_notifications(
            &[stale_wait, stale_hang, durable_amber, synced_local_wait],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            now,
            now,
        );
        let _ = std::fs::remove_file(&tmp);
        assert!(
            items
                .iter()
                .filter(|it| it.host_id == "remote-ssh:devbox")
                .all(|it| it.tier != AttentionTier::Red),
            "未完成首次实时对账的远端宿主不应产出红色实时告警，实际: {items:?}"
        );
        assert!(
            notifications.is_empty(),
            "未完成首次实时对账的远端宿主不应触发红色通知，实际: {notifications:?}"
        );
        assert_eq!(items.len(), 2);
        assert_eq!(items[0].thread_id.as_deref(), Some("local-wait"));
        assert_eq!(items[0].tier, AttentionTier::Red);
        assert_eq!(items[1].thread_id.as_deref(), Some("remote-amber"));
        assert_eq!(items[1].tier, AttentionTier::Amber);
    }

    #[test]
    fn test_attention_skips_completed_followup_duplicate_todo_and_orphan_todo() {
        let tmp = std::env::temp_dir().join(format!(
            "cr_eng_dedup_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.quiet_hours = None;
        let now = now_unix_ts();

        // 1) 已显式标记 completed 且带 baseline 抑制的会话，不得被旧 summary_followup_status 复活
        let mut completed_ghost = dummy_session("t-ghost", "idle");
        completed_ghost.latest_turn_id = None;
        completed_ghost.followup.status = Some("completed".to_string());
        completed_ghost.followup.suppressed_turn_id = Some("baseline:1797924157".to_string());
        completed_ghost.summary.followup_status = Some("awaiting_user".to_string());
        completed_ghost.summary.next_step = "加载会话并读取飞书文档".to_string();

        // 2) 真实待拍板会话，同时关联 1 条高度重复待办 + 1 条独立待办
        let mut awaiting_sess = dummy_session("t-sync", "notLoaded");
        awaiting_sess.project_name = "volc-tsa".to_string();
        awaiting_sess.followup.status = Some("awaiting_user".to_string());
        awaiting_sess.summary.followup_status = Some("awaiting_user".to_string());
        awaiting_sess.summary.next_step =
            "确认CLB接口与任务协议后，细化规则同步和结果回传流程".to_string();

        let mk_todo = |id: &str, tid: &str, title: &str| PriorityTodo {
            todo_id: id.to_string(),
            focus_id: "focus-1".to_string(),
            host_id: LOCAL_HOST_ID.to_string(),
            source_thread_id: tid.to_string(),
            related_thread_ids: Vec::new(),
            title: title.to_string(),
            action_prompt: "去执行".to_string(),
            evidence: String::new(),
            fingerprint: format!("fp-{id}"),
            state: "proposed".to_string(),
            snoozed_until: None,
            prompted_at: None,
            resolved_at: None,
            source_turn_id: None,
            created_at: now - 60,
            updated_at: now - 60,
        };

        let todos = vec![
            mk_todo(
                "todo-dup",
                "t-sync",
                "确认内网同步CLB接口与任务协议并细化规则同步及结果回传流程",
            ),
            mk_todo(
                "todo-distinct",
                "t-sync",
                "创建海外双区TCE服务并推进Redis与流水线核对",
            ),
            // 3) 源会话已被归档清理的孤儿 TODO
            mk_todo(
                "todo-orphan",
                "t-archived-gone",
                "排查海外Lark图片代理504并补采样本",
            ),
        ];

        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);
        let prefs = NotificationPreferences::default();
        let (items, _) = build_attention_and_notifications(
            &[completed_ghost, awaiting_sess],
            &[],
            &todos,
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            now,
            now,
        );
        let _ = std::fs::remove_file(&tmp);

        assert_eq!(items.len(), 2, "实际待处理项: {items:?}");
        assert!(
            items
                .iter()
                .any(|it| it.kind == AttentionKind::AwaitingUser && it.thread_id.as_deref() == Some("t-sync")),
            "应保留 t-sync 的待拍板项: {items:?}"
        );
        assert!(
            items
                .iter()
                .any(|it| it.kind == AttentionKind::DeepTodo && it.todo_id.as_deref() == Some("todo-distinct")),
            "应保留非重复的独立待办 todo-distinct: {items:?}"
        );
    }

    #[test]
    fn test_attention_hides_deferred_sessions_and_surfaces_woken_condition_note() {
        let tmp = std::env::temp_dir().join(format!(
            "cr_eng_defer_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let cfg = RouterConfig::default();
        let now = now_unix_ts();

        // 1) 定时暂缓未到期的会话：既不产出 AwaitingUser，也隐藏同源 DeepTodo
        let mut deferred = dummy_session("t-deferred", "idle");
        deferred.followup.status = Some("awaiting_user".to_string());
        deferred.summary.next_step = "等待开关方案定稿".to_string();
        deferred.defer.resume_at = Some(now + 7200);
        deferred.defer.condition_note = Some("下周一确认开关口径".to_string());

        // 2) 已到期唤醒的会话：重新进入待我处理并透出用户备注的恢复条件
        let mut woken = dummy_session("t-woken", "idle");
        woken.followup.status = Some("awaiting_user".to_string());
        woken.summary.next_step = "确认开关是否停用".to_string();
        woken.defer.resumed_turn_id = Some("turn-1".to_string());
        woken.defer.condition_note = Some("等线上压测结束后再拍板".to_string());

        let todo_for_deferred = PriorityTodo {
            todo_id: "todo-deferred".to_string(),
            focus_id: "focus-1".to_string(),
            host_id: LOCAL_HOST_ID.to_string(),
            source_thread_id: "t-deferred".to_string(),
            related_thread_ids: Vec::new(),
            title: "补齐告警开关回归用例".to_string(),
            action_prompt: "补齐测试".to_string(),
            evidence: String::new(),
            fingerprint: "fp-deferred".to_string(),
            state: "proposed".to_string(),
            snoozed_until: None,
            prompted_at: None,
            resolved_at: None,
            source_turn_id: None,
            created_at: now - 60,
            updated_at: now - 60,
        };

        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);
        let prefs = NotificationPreferences::default();
        let (items, _) = build_attention_and_notifications(
            &[deferred, woken],
            &[],
            &[todo_for_deferred],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            now,
            now,
        );
        let _ = std::fs::remove_file(&tmp);

        assert_eq!(items.len(), 1, "实际待处理项: {items:?}");
        assert_eq!(items[0].kind, AttentionKind::AwaitingUser);
        assert_eq!(items[0].thread_id.as_deref(), Some("t-woken"));
        assert!(
            items[0]
                .detail
                .contains("恢复条件：等线上压测结束后再拍板"),
            "到期唤醒后应展示恢复条件: {:?}",
            items[0].detail
        );
    }

    #[test]
    fn test_schedule_advance_once_and_retry() {
        let cfg = RouterConfig::default();
        let now = 2_000_000;
        let task = ScheduledTask {
            schedule_id: "sch-1".to_string(),
            name: "测试一次性任务".to_string(),
            prompt: "汇总进度".to_string(),
            schedule_kind: ScheduleKind::Once,
            interval_minutes: None,
            align_to_clock: false,
            daily_time: None,
            weekdays: Vec::new(),
            run_at: Some(now - 10),
            only_if_active: false,
            enabled: true,
            state: "active".to_string(),
            next_run_at: Some((now - 10) as f64),
            pending_slot_key: None,
            pending_due_at: None,
            retry_count: 0,
            next_retry_at: None,
            last_slot_key: None,
            last_run_at: None,
            last_turn_id: None,
            last_status: None,
            last_error: None,
            run_count: 0,
            created_at: now - 100,
            updated_at: now - 100,
        };

        let failed = advance_schedule_after_run(
            &task,
            "slot-1",
            false,
            None,
            Some("timeout".to_string()),
            &cfg,
            now,
        );
        assert_eq!(failed.retry_count, 1);
        assert_eq!(failed.next_retry_at, Some((now + 30) as f64));

        let done = advance_schedule_after_run(
            &failed,
            "slot-1",
            true,
            Some("turn-ok".to_string()),
            None,
            &cfg,
            now + 35,
        );
        assert!(!done.enabled);
        assert_eq!(done.state, "completed");
        assert_eq!(done.run_count, 1);
    }

    #[test]
    fn test_attention_list_order_ignores_volatile_last_activity_churn() {
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_eng_sort_test_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let cfg = RouterConfig::default();
        let now = 2_000_000;
        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);
        let prefs = NotificationPreferences::default();

        let mk_await = |tid: &str, last_act: i64| {
            let mut s = dummy_session(tid, "idle");
            s.project_name = "api_server".to_string();
            s.followup.status = Some("awaiting_user".to_string());
            s.summary.next_step = format!("请确认 {tid}");
            s.last_activity_at = last_act;
            s
        };

        let (items_1, _) = build_attention_and_notifications(
            &[mk_await("01a21000", now - 300), mk_await("01a22000", now - 20)],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            false,
            now,
            now,
        );
        let (items_2, _) = build_attention_and_notifications(
            &[mk_await("01a21000", now - 10), mk_await("01a22000", now - 500)],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            false,
            now,
            now,
        );
        let _ = std::fs::remove_file(&tmp);

        let ids_1: Vec<&str> = items_1.iter().map(|i| i.item_id.as_str()).collect();
        let ids_2: Vec<&str> = items_2.iter().map(|i| i.item_id.as_str()).collect();
        assert_eq!(ids_1, ids_2, "全局待处理列表同档内不应因活跃时间戳波动跳动");
    }

    /// 复现通知冷却被提前耗尽 Bug：模拟仅刷新快照（不发通知）后紧接着执行定时通知广播时，
    /// 不应因前一次非通知刷新提前落库冷却/提醒计数而吞掉真实系统通知。
    #[test]
    fn test_non_emitting_snapshot_does_not_burn_notification_cooldown() {
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_notif_burn_test_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.quiet_hours = None;
        let now = 2_000_000;
        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);
        let prefs = NotificationPreferences::default();

        let mut s = dummy_session("01a29999", "active");
        s.consecutive_fails = cfg.retry_loop_threshold;
        s.last_activity_at = now - 30;

        // 第一次模拟 publish_snapshot(false) 仅构建前端状态，不对外广播通知
        let (_, skipped) = build_attention_and_notifications(
            &[s.clone()],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            false,
            now,
            now,
        );
        assert!(skipped.is_empty(), "非通知刷新不应产出系统通知");

        // 第二次模拟 5s 周期 tick 真正对外派发通知，应仍能发出这条重试死循环告警通知
        let (_, notifs) = build_attention_and_notifications(
            &[s],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            now,
            now + 2,
        );
        let _ = std::fs::remove_file(&tmp);
        assert_eq!(
            notifs.len(),
            1,
            "仅刷新快照的调用不应提前耗尽通知冷却，后续真实通知广播必须产出 1 条通知"
        );
    }

    #[test]
    fn test_high_priority_and_awaiting_user_notifications_honor_startup_baseline_and_prefs() {
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_hp_notif_test_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.quiet_hours = None;
        let started_at = 2_000_000;
        let now = started_at + 120;
        let live_hosts = HashSet::from([LOCAL_HOST_ID.to_string()]);

        // 1) 启动前的旧待拍板会话：受启动基线保护，绝不重放通知
        let mut old_awaiting = dummy_session("t-old", "idle");
        old_awaiting.followup.status = Some("awaiting_user".to_string());
        old_awaiting.followup.completed_at = Some(started_at - 600);
        old_awaiting.summary.next_step = "历史遗留确认".to_string();

        // 2) 启动后新进入待拍板的会话：应产出 1 条通知且同回合不重复
        let mut fresh_awaiting = dummy_session("t-fresh-await", "idle");
        fresh_awaiting.latest_turn_id = Some("turn-new-1".to_string());
        fresh_awaiting.followup.status = Some("awaiting_user".to_string());
        fresh_awaiting.followup.completed_at = Some(started_at + 30);
        fresh_awaiting.summary.next_step = "请拍板是否灰度上线".to_string();

        // 3) 启动后完成回合的高优会话（已完成非待拍板）：应产出 1 条完成通知
        let mut fresh_hp_done = dummy_session("t-fresh-hp", "idle");
        fresh_hp_done.latest_turn_id = Some("turn-hp-2".to_string());
        fresh_hp_done.latest_turn_status = Some("completed".to_string());
        fresh_hp_done.followup.status = Some("completed".to_string());
        fresh_hp_done.followup.completed_at = Some(started_at + 45);
        fresh_hp_done.summary.progress_short = "单测与发布前验已全部通过".to_string();
        fresh_hp_done.priority_badges = vec![router_core::models::SessionPriorityBadge {
            focus_id: "f1".to_string(),
            focus_name: "核心主线".to_string(),
            scope: "topic".to_string(),
            reason: "high".to_string(),
        }];

        // 开关关闭时不发送通知也不烧冷却
        let mut muted_prefs = NotificationPreferences::default();
        muted_prefs.high_priority_turn_done = false;
        let (_, none_notifs) = build_attention_and_notifications(
            &[
                old_awaiting.clone(),
                fresh_awaiting.clone(),
                fresh_hp_done.clone(),
            ],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &muted_prefs,
            true,
            started_at,
            now,
        );
        assert!(none_notifs.is_empty());

        // 开关打开后应精准发出 2 条通知（排除启动前旧会话），第二次同回合不再重复
        let prefs = NotificationPreferences::default();
        let (_, first_notifs) = build_attention_and_notifications(
            &[
                old_awaiting.clone(),
                fresh_awaiting.clone(),
                fresh_hp_done.clone(),
            ],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            started_at,
            now,
        );
        assert_eq!(first_notifs.len(), 2, "实际通知: {first_notifs:?}");

        let (_, second_notifs) = build_attention_and_notifications(
            &[old_awaiting, fresh_awaiting, fresh_hp_done],
            &[],
            &[],
            &live_hosts,
            &store,
            &cfg,
            &prefs,
            true,
            started_at,
            now + 10,
        );
        let _ = std::fs::remove_file(&tmp);
        assert!(second_notifs.is_empty(), "同回合不应重复发送通知");
    }

    #[tokio::test]
    async fn test_auto_recovery_unconditionally_skips_local_sessions() {
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_eng_local_ro_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let cfg = RouterConfig::default();
        let prefs = NotificationPreferences::default();
        let now = 2_000_000_000i64;

        let mut engine = AutoRecoveryEngine::default();
        // 先用空列表初始化启动基线，确保后续新增的本地失败会话不会被基线吞掉
        engine.capture_baseline_if_needed(&[]);

        let mut local_failed = dummy_session("tid-local-failed", "systemError");
        local_failed.display_title = "本地失败会话".to_string();
        local_failed.host_id = LOCAL_HOST_ID.to_string();
        local_failed.latest_turn_id = Some("turn-fresh-fail".to_string());
        local_failed.latest_turn_status = Some("failed".to_string());
        local_failed.latest_turn_error =
            Some(json!({"message": "network timeout, transient failure"}));

        let mut remote_failed = dummy_session("tid-remote-failed", "systemError");
        remote_failed.display_title = "远端失败会话".to_string();
        remote_failed.host_id = "remote-ssh-discovered:devbox".to_string();
        remote_failed.latest_turn_id = Some("turn-remote-fail".to_string());
        remote_failed.latest_turn_status = Some("failed".to_string());
        remote_failed.latest_turn_error =
            Some(json!({"message": "network timeout, transient failure"}));

        let rpc_clients: HashMap<String, Arc<RpcClient>> = HashMap::new();
        let _ = engine
            .tick(
                &[local_failed, remote_failed],
                &rpc_clients,
                &store,
                &cfg,
                &prefs,
                now,
            )
            .await;

        let recoveries = store.list_all_recoveries().unwrap();
        assert!(
            !recoveries.contains_key(&SessionKey::new(LOCAL_HOST_ID, "tid-local-failed")),
            "本机 local 会话绝不能进入 AutoRecovery 状态机"
        );
        assert!(
            recoveries.contains_key(&SessionKey::new(
                "remote-ssh-discovered:devbox",
                "tid-remote-failed"
            )),
            "远端 devbox 会话应正常进入 AutoRecovery 退避窗口"
        );
        let _ = std::fs::remove_file(&tmp);
    }
}
