//! Router Daemon 主编排服务（纯 Rust 进程内托管，单 Tokio 运行时驱动多宿主与全量后台引擎）。
//!
//! 核心架构：
//! - 采用单向事件循环（`DaemonCommand` + `InternalEvent` + 周期定时器），所有耗时 RPC / LLM / SSH 操作
//!   均在异步子任务中执行并通过 `InternalEvent` 回传，确保前端任何点击操作毫秒级响应、绝不阻塞；
//! - 状态变更后实时生成不可变 `Arc<DashboardSnapshot>` 通过 `tokio::sync::watch` 零拷贝广播给 GPUI 前端；
//! - 常规 macOS 通知事件通过 `tokio::sync::broadcast` 发往系统通知桥接层（全局严格遵守夜间静默）。

use crate::engines::{
    AutoRecoveryEngine, ProjectDigestScheduler, build_attention_and_notifications,
    trigger_compact_and_continue, trigger_continue_turn,
};
use crate::ipc::{IpcIncomingRequest, remove_ipc_socket_if_exists, start_ipc_server};
use crate::llm::{
    ProgressCoordinationLlmOutput, ProjectCatalogEntry, SessionProjectAssignment,
    build_living_summary_reality_context, classify_unattached_sessions,
    compute_progress_coordination_fingerprint, generate_living_summary, generate_progress_suggestions,
    generate_project_digest, judge_priority_matches, scan_priority_todos,
};
use crate::local_adapter::{
    CodexModelDiscovery, DesktopGlobalDiscovery, read_codex_model_discovery,
    read_desktop_global_discovery, read_local_sessions, resolve_codex_binary,
};
use crate::remote_adapter::{import_legacy_sqlite_from_ssh, reconcile_remote_host};
use crate::router_chat::{
    META_ROUTER_THREAD_ID, ParsedFocusCreate, check_existing_pinned_superagent_thread_readonly,
    ensure_and_pin_superagent_thread, install_superagent_workspace,
};
use crate::rpc::{RpcClient, TransportErrorKind, classify_ssh_disconnect};
use anyhow::Result;
use router_core::config::{LOCAL_HOST_ID, OTHER_TASKS_PROJECT_NAME, RouterConfig};
use router_core::models::{
    AppActivationRequest, AttentionKind, AttentionTier, DashboardSnapshot, HostConnectionState,
    HostInfo, HostKind,
    ModelSettingsView, NotificationEvent, NotificationPreferences, PriorityFocus,
    PriorityMatchEntry, PriorityTodo, ProgressSuggestion, ProgressSuggestionKind, ProjectDigest,
    ProjectKey, SecretaryPrefCategory, SecretaryPreference,
    SecretaryQuestion, SecretaryQuestionKind, SecretaryQuestionOption, SessionKey,
    SessionPriorityBadge, SessionRecord,
};
use router_core::rules::{
    AGENT_MSG_PREVIEW_MAX_CHARS, SECRETARY_SNOOZE_DEFAULT_SECS, apply_active_subagent_activity,
    build_codex_deep_link, can_create_secretary_question, collapse_whitespace,
    compute_preferences_fingerprint, compute_priority_match_fingerprint,
    compute_project_digest_fingerprint, compute_session_classify_fingerprint,
    format_defer_badge_zh, format_local_time_context_zh, format_secretary_preferences_for_prompt,
    format_session_brief_state, infer_project_assignment, is_meaningful_summary_field,
    is_now_quiet_hours, is_session_awaiting_user, is_session_deferred, match_session_to_focus,
    normalize_multiline_preserving_head_tail, parse_flexible_resume_datetime,
    recall_focus_candidates, session_state_label_zh, truncate_chars,
};
use router_core::store::{LegacyImportReport, RouterStore, now_unix_ts};
use serde_json::{Value, json};
use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet};
use std::hash::Hasher;
use std::io::Write;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{broadcast, mpsc, watch};
use tracing::{debug, info, warn};
use uuid::Uuid;

const META_PROJECT_DIGEST_MODEL: &str = "model.project_digest_model";
const META_PROJECT_DIGEST_EFFORT: &str = "model.project_digest_effort";
const META_SUMMARY_MODEL: &str = "model.summary_model";
const META_SUMMARY_EFFORT: &str = "model.summary_effort";
const META_BACKGROUND_MODEL: &str = "model.background_model";
const META_BACKGROUND_EFFORT: &str = "model.background_effort";
const MODEL_META_DEFAULT_SENTINEL: &str = "__default__";
const META_NOTIFICATION_PREFS: &str = "notifications.preferences";
/// 高优升级候选检查的启动静默保护期（启动 5 分钟后再评估，避免刚打开 App 立刻提出问题）。
const PRIORITY_PROMO_STARTUP_DELAY_SECS: i64 = 5 * 60;
/// 高优升级候选检查周期（每 30 分钟最多检查一次）。
const PRIORITY_PROMO_CHECK_INTERVAL_SECS: i64 = 30 * 60;
/// 后台一次性 LLM 子进程累计调用达到该阈值后，等在途任务清空即平滑重启；
/// 用于规避 `codex app-server 0.179.0` 在 ephemeral 线程退出后仍残留 TCP socket（最终导致 os error 24）的问题。
const EPHEMERAL_RPC_RECYCLE_CALLS: u32 = 40;
/// 单会话 Living Summary 失败后的退避冷却秒数，防止坏上下文会话每 5 秒高频重试放大 FD 与 token 消耗。
const SUMMARY_FAILURE_COOLDOWN_SECS: i64 = 120;
/// Q3 一次性历史摘要回补基准时间戳（记录新版本首次启动时刻，避免每次重启重复回补）。
const META_SUMMARY_BACKFILL_V2_TS: &str = "migration.summary_backfill_v2_ts";
/// 跨会话进度统筹产出的全局排期简报（写入 `router_meta` 供 SuperAgent MCP 透出）。
const META_PACING_SUMMARY: &str = "progress.pacing_summary";
/// 跨会话进度统筹最近一次更新时间戳。
const META_PACING_UPDATED_AT: &str = "progress.pacing_updated_at";
/// 跨会话进度统筹常规事件防抖时长（3 分钟），平衡实时性与低 token 成本。
const PROGRESS_COORD_DEBOUNCE_SECS: i64 = 180;
/// 跨会话进度统筹首次冷启动（尚无排期简报时）的短防抖等待时长（20 秒，待本地与远端初始同步稳定）。
const PROGRESS_COORD_INITIAL_DEBOUNCE_SECS: i64 = 20;
/// 跨会话进度统筹调用失败后的退避冷却秒数。
const PROGRESS_COORD_FAILURE_COOLDOWN_SECS: i64 = 180;

/// 后台 ephemeral RPC 子进程回收状态机的三态决策。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum EphemeralRpcRecycleAction {
    /// 未达回收阈值或尚未启动，正常接收新任务。
    AcceptNew,
    /// 已达回收阈值但仍有在途任务，暂停新派发并等待自然排空。
    DrainOnly,
    /// 已达回收阈值且在途任务归零，可立刻关闭旧子进程以彻底释放残留 socket。
    RecycleNow,
}

/// 根据当前连接状态、累计调用次数与在途任务数决定 ephemeral RPC 是否进入排空或立即回收。
fn evaluate_ephemeral_rpc_recycle(
    has_client: bool,
    calls_since_spawn: u32,
    in_flight_count: usize,
    threshold: u32,
) -> EphemeralRpcRecycleAction {
    if !has_client || calls_since_spawn < threshold {
        EphemeralRpcRecycleAction::AcceptNew
    } else if in_flight_count > 0 {
        EphemeralRpcRecycleAction::DrainOnly
    } else {
        EphemeralRpcRecycleAction::RecycleNow
    }
}

/// 规范化用户选择的推理档位，防止非法值导致 `turn/start` 失败。
fn normalize_effort(raw: &str, fallback: &str) -> String {
    match raw.trim().to_ascii_lowercase().as_str() {
        "low" => "low".to_string(),
        "medium" => "medium".to_string(),
        "high" => "high".to_string(),
        _ => fallback.to_string(),
    }
}

/// 从 `router_meta` 恢复用户持久化过的夜间静默窗口设置。
fn apply_persisted_quiet_hours(config: &mut RouterConfig, store: &RouterStore) {
    if let Ok(Some(raw_quiet)) = store.get_meta("quiet_hours_setting") {
        if raw_quiet == "off" {
            config.quiet_hours = None;
        } else if let Some((s, e)) = raw_quiet.split_once('-') {
            if let (Ok(sh), Ok(eh)) = (s.parse::<u8>(), e.parse::<u8>()) {
                config.quiet_hours = Some((sh % 24, eh % 24));
            }
        }
    }
}

/// 从 `router_meta` 读取用户配置的常规系统通知事件开关（缺省全开）。
fn load_notification_prefs(store: &RouterStore) -> NotificationPreferences {
    store
        .get_meta(META_NOTIFICATION_PREFS)
        .ok()
        .flatten()
        .and_then(|raw| serde_json::from_str::<NotificationPreferences>(&raw).ok())
        .unwrap_or_default()
}

/// 将用户的常规系统通知事件开关持久化到 `router_meta`。
fn save_notification_prefs(store: &RouterStore, prefs: &NotificationPreferences) {
    if let Ok(raw) = serde_json::to_string(prefs) {
        let _ = store.set_meta(META_NOTIFICATION_PREFS, &raw);
    }
}

/// 计算融合「秘书偏好」后的项目汇总源指纹；无适用偏好时保持原指纹不变，避免冷升级无谓重算。
fn compute_project_digest_fingerprint_with_prefs(
    sessions: &[&SessionRecord],
    todos: &[&PriorityTodo],
    prefs: &[SecretaryPreference],
    project_name: &str,
) -> String {
    let base = compute_project_digest_fingerprint(sessions, todos);
    let pref_fp = compute_preferences_fingerprint(prefs, Some(project_name));
    if pref_fp == "none" {
        base
    } else {
        format!("{base}:{pref_fp}")
    }
}

/// 计算轻量短哈希用于生成稳定的秘书确认 `dedup_key`。
fn short_stable_hash(text: &str) -> String {
    let mut hasher = DefaultHasher::new();
    hasher.write(text.trim().to_ascii_lowercase().as_bytes());
    format!("{:012x}", hasher.finish() & 0xffff_ffff_ffff)
}

/// 零堆分配流式哈希写入器：配合 `serde_json::to_writer` 计算快照语义指纹，避免把整份快照序列化成大字符串。
struct HashWriter(DefaultHasher);

impl Write for HashWriter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.write(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

/// 计算 `DashboardSnapshot` 的 UI 语义指纹，用于在后台 5s/15s 轮询无实质变化时跳过 `watch::Sender::send`，
/// 避免 GPUI 主线程在空闲期间反复全树重排与 Metal 重绘。
///
/// 设计权衡：
/// - 剔除每轮扫描都会刷新但 UI 从不展示的易变内部字段（`HostInfo.last_sync_at`、`SessionRecord.updated_at`、
///   `rollout_path`、`project_classify_fp`、`last_seen_item_id`、`in_progress_detail`、`opening_user_prompt`
///   及 `recent_*` 工具流缓存），避免任意运行中会话每 5 秒穿透去重触发整窗重绘；
/// - `generated_at` 与会话/子代理 `last_activity_at` 统一按分钟分桶（`/ 60`），保证「N 分钟前」平滑推进且不秒级抖动。
fn compute_snapshot_semantic_fingerprint(snapshot: &DashboardSnapshot) -> u64 {
    let mut hw = HashWriter(DefaultHasher::new());
    let DashboardSnapshot {
        generated_at,
        hosts,
        sessions,
        project_digests,
        priority_focuses,
        priority_todos,
        attention_items,
        scheduled_tasks,
        router_messages,
        router_is_busy,
        router_thread_id,
        is_quiet_hours,
        status_banner,
        model_settings,
        notification_prefs,
        secretary_questions,
        secretary_preferences,
        progress_suggestions,
    } = snapshot;

    hw.0.write_i64(*generated_at / 60);
    hw.0.write_usize(hosts.len());
    for host in hosts {
        let HostInfo {
            host_id,
            display_name,
            ssh_alias,
            kind,
            enabled,
            connection_state,
            last_sync_at: _,
            session_count,
            running_count,
        } = host;
        let _ = serde_json::to_writer(
            &mut hw,
            &(
                host_id,
                display_name,
                ssh_alias,
                kind,
                enabled,
                connection_state,
                session_count,
                running_count,
            ),
        );
    }
    hw.0.write_usize(sessions.len());
    for sess in sessions {
        let SessionRecord {
            host_id,
            host_display_name,
            thread_id,
            parent_thread_id,
            project_name,
            project_source,
            project_host_id,
            project_classify_fp: _,
            name,
            display_title,
            title_source,
            preview,
            cwd,
            git_branch,
            rollout_path: _,
            source_kind,
            is_automation,
            status,
            active_flags,
            active_turn_id,
            latest_turn_id,
            latest_turn_status,
            latest_turn_error,
            has_unread,
            last_activity_at,
            waiting_since_at,
            consecutive_fails,
            last_seen_item_id: _,
            in_progress_detail: _,
            opening_user_prompt: _,
            recent_agent_msgs: _,
            recent_commands: _,
            recent_files: _,
            anomalies,
            bootstrap_done,
            summary,
            followup,
            muted_until,
            defer,
            updated_at: _,
            subagents,
            priority_badges,
            folded_automation_count,
        } = sess;
        let last_activity_min = *last_activity_at / 60;
        let _ = serde_json::to_writer(
            &mut hw,
            &(
                host_id,
                host_display_name,
                thread_id,
                parent_thread_id,
                project_name,
                project_source,
                project_host_id,
                name,
                display_title,
                title_source,
                preview,
                cwd,
                git_branch,
                source_kind,
            ),
        );
        let _ = serde_json::to_writer(
            &mut hw,
            &(
                is_automation,
                status,
                active_flags,
                active_turn_id,
                latest_turn_id,
                latest_turn_status,
                latest_turn_error,
                has_unread,
                last_activity_min,
                waiting_since_at,
                consecutive_fails,
            ),
        );
        let _ = serde_json::to_writer(
            &mut hw,
            &(
                anomalies,
                bootstrap_done,
                summary,
                followup,
                muted_until,
                defer,
                priority_badges,
                folded_automation_count,
            ),
        );
        hw.0.write_usize(subagents.len());
        for sub in subagents {
            let router_core::models::SubagentRecord {
                host_id,
                thread_id,
                parent_thread_id,
                nickname,
                role,
                status,
                last_activity_at,
                preview,
            } = sub;
            let sub_activity_min = *last_activity_at / 60;
            let _ = serde_json::to_writer(
                &mut hw,
                &(
                    host_id,
                    thread_id,
                    parent_thread_id,
                    nickname,
                    role,
                    status,
                    sub_activity_min,
                    preview,
                ),
            );
        }
    }
    let _ = serde_json::to_writer(
        &mut hw,
        &(
            project_digests,
            priority_focuses,
            priority_todos,
            attention_items,
            scheduled_tasks,
            router_messages,
            router_is_busy,
            router_thread_id,
            is_quiet_hours,
            status_banner,
            model_settings,
            notification_prefs,
            secretary_questions,
            secretary_preferences,
            progress_suggestions,
        ),
    );
    hw.0.finish()
}

/// 按启用宿主集合过滤会话，并装配运行期子代理列表与高优主题命中徽章（供首帧快照与运行期快照复用）。
fn enrich_sessions_with_focus_badges(
    sessions: &mut Vec<SessionRecord>,
    active_focuses: &[PriorityFocus],
    match_cache: &HashMap<(String, String, String), PriorityMatchEntry>,
    live_subagents: Option<&HashMap<SessionKey, Vec<router_core::models::SubagentRecord>>>,
    enabled_hosts: &HashSet<String>,
) {
    sessions.retain(|s| enabled_hosts.contains(&s.host_id));
    for sess in sessions.iter_mut() {
        if let Some(sub_map) = live_subagents {
            if let Some(subs) = sub_map.get(&sess.key()) {
                sess.subagents = subs.clone();
                apply_active_subagent_activity(sess);
            }
        }
        let mut badges = Vec::new();
        for focus in active_focuses {
            let cache_entry = match_cache.get(&(
                focus.focus_id.clone(),
                sess.host_id.clone(),
                sess.thread_id.clone(),
            ));
            if let Some(reason) = match_session_to_focus(focus, sess, cache_entry) {
                badges.push(SessionPriorityBadge {
                    focus_id: focus.focus_id.clone(),
                    focus_name: focus.name.clone(),
                    scope: focus.scope.clone(),
                    reason,
                });
            }
        }
        sess.priority_badges = badges;
    }
}

/// 启动瞬间直接从持久化 SQLite 预构建完整首帧快照（零阻塞等待磁盘 rollout 扫描或 SSH 握手）。
///
/// 首帧传入空的 `live_synced_hosts`，确保在首次实时对账完成前绝不误报历史红色阻塞/异常。
fn build_initial_persisted_snapshot(
    store: &RouterStore,
    config: &RouterConfig,
    codex_models: &CodexModelDiscovery,
    discovery: &DesktopGlobalDiscovery,
) -> DashboardSnapshot {
    let now = now_unix_ts();
    let overrides = store.list_host_overrides().unwrap_or_default();
    let local_enabled = *overrides.get(LOCAL_HOST_ID).unwrap_or(&true);
    let mut enabled_hosts = HashSet::new();
    if local_enabled {
        enabled_hosts.insert(LOCAL_HOST_ID.to_string());
    }
    let mut remote_entries: Vec<(&crate::local_adapter::DiscoveredRemoteHost, bool)> = discovery
        .remote_hosts
        .iter()
        .map(|remote| {
            let enabled = *overrides
                .get(&remote.host_id)
                .unwrap_or(&remote.default_auto_connect);
            if enabled {
                enabled_hosts.insert(remote.host_id.clone());
            }
            (remote, enabled)
        })
        .collect();
    remote_entries.sort_by(|(a, _), (b, _)| a.display_name.cmp(&b.display_name));

    let mut sessions = store.list_top_sessions().unwrap_or_default();
    let mut focuses = store.list_priority_focuses(false).unwrap_or_default();
    let active_focuses: Vec<PriorityFocus> = focuses
        .iter()
        .filter(|f| f.state == "active")
        .cloned()
        .collect();
    let match_cache = store.get_priority_match_cache().unwrap_or_default();
    enrich_sessions_with_focus_badges(&mut sessions, &active_focuses, &match_cache, None, &enabled_hosts);

    let todos = store.list_priority_todos(None).unwrap_or_default();
    let live_synced_hosts = HashSet::new();
    let notification_prefs = load_notification_prefs(store);
    let (attention_items, _) = build_attention_and_notifications(
        &sessions,
        &focuses,
        &todos,
        &live_synced_hosts,
        store,
        config,
        &notification_prefs,
        false,
        now,
        now,
    );

    for focus in &mut focuses {
        focus.matched_session_count = sessions
            .iter()
            .filter(|s| {
                !is_session_deferred(s, now)
                    && s.priority_badges.iter().any(|b| b.focus_id == focus.focus_id)
            })
            .count();
        focus.open_todo_count = attention_items
            .iter()
            .filter(|it| {
                it.kind == AttentionKind::DeepTodo
                    && it.focus_id.as_deref() == Some(focus.focus_id.as_str())
            })
            .count();
    }

    let mut hosts = Vec::with_capacity(1 + remote_entries.len());
    let local_sessions = sessions.iter().filter(|s| s.host_id == LOCAL_HOST_ID).count();
    let local_running = sessions
        .iter()
        .filter(|s| s.host_id == LOCAL_HOST_ID && s.is_running())
        .count();
    hosts.push(HostInfo {
        host_id: LOCAL_HOST_ID.to_string(),
        display_name: "local".to_string(),
        ssh_alias: None,
        kind: HostKind::Local,
        enabled: local_enabled,
        connection_state: if local_enabled {
            HostConnectionState::Connected
        } else {
            HostConnectionState::Disabled
        },
        last_sync_at: None,
        session_count: local_sessions,
        running_count: local_running,
    });
    for (remote, enabled) in remote_entries {
        let count = sessions.iter().filter(|s| s.host_id == remote.host_id).count();
        let running = sessions
            .iter()
            .filter(|s| s.host_id == remote.host_id && s.is_running())
            .count();
        hosts.push(HostInfo {
            host_id: remote.host_id.clone(),
            display_name: remote.display_name.clone(),
            ssh_alias: Some(remote.ssh_alias.clone()),
            kind: HostKind::RemoteSsh,
            enabled,
            connection_state: if enabled {
                HostConnectionState::Connecting
            } else {
                HostConnectionState::Disabled
            },
            last_sync_at: None,
            session_count: count,
            running_count: running,
        });
    }
    // UI 前端不渲染 recent_agent_msgs，清空快照副本避免 20k 末条全文导致重复内存拷贝
    for sess in &mut sessions {
        sess.recent_agent_msgs.clear();
    }

    DashboardSnapshot {
        generated_at: now,
        hosts,
        sessions,
        project_digests: store.list_project_digests().unwrap_or_default(),
        priority_focuses: focuses,
        priority_todos: todos,
        attention_items,
        scheduled_tasks: store.list_scheduled_tasks().unwrap_or_default(),
        router_messages: store.list_router_messages(80).unwrap_or_default(),
        router_is_busy: false,
        router_thread_id: store.get_meta(META_ROUTER_THREAD_ID).ok().flatten(),
        is_quiet_hours: is_now_quiet_hours(config.quiet_hours),
        status_banner: None,
        model_settings: build_model_settings_view(config, codex_models),
        notification_prefs,
        secretary_questions: store.list_secretary_questions(false).unwrap_or_default(),
        secretary_preferences: store.list_secretary_preferences().unwrap_or_default(),
        progress_suggestions: store.list_progress_suggestions(false).unwrap_or_default(),
    }
}

/// 从 `router_meta` 恢复用户持久化过的模型与推理档位设置，并在默认轻量模型不可用时回退至 Codex 默认。
fn apply_persisted_model_settings(
    config: &mut RouterConfig,
    store: &RouterStore,
    discovery: &CodexModelDiscovery,
) {
    if let Ok(Some(raw)) = store.get_meta(META_PROJECT_DIGEST_MODEL) {
        let trimmed = raw.trim();
        config.project_digest_model = if trimmed.is_empty() || trimmed == MODEL_META_DEFAULT_SENTINEL
        {
            None
        } else {
            Some(trimmed.to_string())
        };
    }
    if let Ok(Some(raw)) = store.get_meta(META_PROJECT_DIGEST_EFFORT) {
        config.project_digest_effort = normalize_effort(&raw, &config.project_digest_effort);
    }

    let mut summary_overridden = false;
    if let Ok(Some(raw)) = store.get_meta(META_SUMMARY_MODEL) {
        summary_overridden = true;
        let trimmed = raw.trim();
        config.summary_model = if trimmed.is_empty() || trimmed == MODEL_META_DEFAULT_SENTINEL {
            None
        } else {
            Some(trimmed.to_string())
        };
    }
    // 若未手工指定且默认轻量模型不在当前本机 Codex 目录中，自动回退为跟随 Codex 默认模型，避免调用报错
    if !summary_overridden && !discovery.available_models.is_empty() {
        if let Some(slug) = config.summary_model.as_deref() {
            if !discovery.available_models.iter().any(|m| m.slug == slug) {
                config.summary_model = None;
            }
        }
    }
    if let Ok(Some(raw)) = store.get_meta(META_SUMMARY_EFFORT) {
        config.summary_effort = normalize_effort(&raw, &config.summary_effort);
    }

    if let Ok(Some(raw)) = store.get_meta(META_BACKGROUND_MODEL) {
        let trimmed = raw.trim();
        let bg_model = if trimmed.is_empty() || trimmed == MODEL_META_DEFAULT_SENTINEL {
            None
        } else {
            Some(trimmed.to_string())
        };
        config.priority_match_model = bg_model.clone();
        config.priority_todo_scan_model = bg_model;
    }
    if let Ok(Some(raw)) = store.get_meta(META_BACKGROUND_EFFORT) {
        let bg_effort = normalize_effort(&raw, &config.priority_match_effort);
        config.priority_match_effort = bg_effort.clone();
        config.priority_todo_scan_effort = bg_effort;
    }
}

/// 构造供快照和设置页展示的只读模型配置视图。
fn build_model_settings_view(
    config: &RouterConfig,
    discovery: &CodexModelDiscovery,
) -> ModelSettingsView {
    ModelSettingsView {
        codex_default_model: discovery.default_model.clone(),
        codex_provider_label: if discovery.provider_label.is_empty() {
            "Codex 默认配置".to_string()
        } else {
            discovery.provider_label.clone()
        },
        project_digest_model: config.project_digest_model.clone(),
        project_digest_effort: config.project_digest_effort.clone(),
        summary_model: config.summary_model.clone(),
        summary_effort: config.summary_effort.clone(),
        background_model: config.priority_match_model.clone(),
        background_effort: config.priority_match_effort.clone(),
        available_models: discovery.available_models.clone(),
    }
}

/// 前端或 CLI 发往 Daemon 的控制指令。
#[derive(Debug, Clone)]
pub enum DaemonCommand {
    /// 立即刷新全部宿主的会话状态并广播快照。
    RefreshNow,
    /// 手动重连指定 SSH 远端宿主（常用于 Kerberos / SSH 认证续期后一键恢复）。
    ReconnectHost { host_id: String },
    /// 在 App 设置页切换指定宿主的纳管开关。
    SetHostEnabled { host_id: String, enabled: bool },
    /// 在 App 设置页调整夜间静默窗口。
    SetQuietHours {
        enabled: bool,
        start_hour: u8,
        end_hour: u8,
    },
    /// 在设置页更新常规 macOS 系统通知的事件类别开关。
    UpdateNotificationPrefs { prefs: NotificationPreferences },
    /// 在设置页实时切换项目汇总、单会话摘要与后台归类/扫描的模型与推理档位
    /// （`None` 表示跟随 `~/.codex/config.toml` 默认主模型与 Provider）。
    UpdateModelSettings {
        project_digest_model: Option<String>,
        project_digest_effort: String,
        summary_model: Option<String>,
        summary_effort: String,
        background_model: Option<String>,
        background_effort: String,
    },
    /// 立即重算全部活跃项目的结构化汇总（切换模型或升级提示词后一键生效）。
    ForceRefreshAllProjectDigests,
    /// 点击项目卡片刷新按钮，跳过 60s 防抖立即重新合成该项目汇总。
    ForceRefreshProjectDigest {
        host_id: String,
        project_name: String,
    },
    /// 静音指定会话一段时长（秒）。
    MuteSession {
        host_id: String,
        thread_id: String,
        duration_secs: i64,
    },
    /// 标记指定会话当前回合（或永久）已完成跟进，消除琥珀待处理提醒。
    MarkSessionDone {
        host_id: String,
        thread_id: String,
        forever: bool,
    },
    /// 将指定会话标记为「暂缓推进」，从一屏总览隐藏并可设定到期提醒时间或永不提醒与推进条件。
    DeferSession {
        host_id: String,
        thread_id: String,
        resume_at: Option<i64>,
        never_remind: bool,
        condition_note: Option<String>,
    },
    /// 手动将已暂缓会话恢复到一屏总览。
    ResumeSession {
        host_id: String,
        thread_id: String,
    },
    /// 针对远端（如 `devbox`）异常会话手动一键触发续跑或压缩续跑；本地宿主已改为只读观测，调用时直接拒绝。
    RetrySession {
        host_id: String,
        thread_id: String,
        compact_first: bool,
    },
    /// 更新候选 TODO 状态（`done` / `dismissed` / `snoozed` / `accepted`）。
    UpdateTodoState {
        todo_id: String,
        state: String,
        snooze_secs: Option<i64>,
    },
    /// 对淡出建议点击「保持高优」（进入 7 天冷却）。
    KeepFocusHigh { focus_id: String },
    /// 对淡出建议点击「确认淡出」。
    DowngradeFocus { focus_id: String },
    /// 新建或更新一条高优主题。
    CreatePriorityFocus {
        name: String,
        description: String,
        scope: String,
        projects: Vec<String>,
        keywords: Vec<String>,
    },
    /// 确保 Codex Desktop 置顶 `SuperAgent` 线程已创建并置顶；当 `open_after == true` 时立即唤起跳转。
    EnsureSuperAgentThread { open_after: bool },
    /// 删除旧版遗留的定时任务记录（新建与调度已统一迁移至 Codex Desktop Automations）。
    DeleteSchedule { schedule_id: String },
    /// 从远端 `devbox` 一键导入旧版 SQLite 中的高优主题与 TODO。
    ImportLegacyFromDevbox {
        ssh_alias: String,
        target_host_id: String,
    },
    /// 手动修改并永久锁定会话的项目/专题归属（`project_source = "user_manual"`）。
    SetSessionProject {
        host_id: String,
        thread_id: String,
        project_name: String,
        project_host_id: Option<String>,
    },
    /// 解除手动归属锁定并恢复为自动识别（未归属会话将立即重新触发后台语义归类）。
    ResetSessionProject { host_id: String, thread_id: String },
    /// 回答一条「秘书确认」卡片，可选沉淀为长期「秘书偏好」并执行对应联动动作。
    AnswerSecretaryQuestion {
        question_id: String,
        answer_text: String,
        save_as_preference: bool,
        pref_category: Option<SecretaryPrefCategory>,
        scope_project: Option<String>,
        action_kind: Option<String>,
        action_payload: Option<serde_json::Value>,
    },
    /// 忽略一条「秘书确认」卡片（触发 14 天去重冷却 + 7 天同项目同类冷却）。
    DismissSecretaryQuestion { question_id: String },
    /// 暂缓一条「秘书确认」卡片（默认 48 小时后再浮出）。
    SnoozeSecretaryQuestion {
        question_id: String,
        duration_secs: Option<i64>,
    },
    /// 新增或更新一条「秘书偏好」（支持来自设置页或项目卡片「纠偏」弹窗，可选立即刷新对应项目汇总）。
    SaveSecretaryPreference {
        scope_project: Option<String>,
        category: SecretaryPrefCategory,
        rule_text: String,
        source: String,
        refresh_project: Option<ProjectKey>,
    },
    /// 删除一条「秘书偏好」并触发受影响活跃项目汇总自动重算。
    DeleteSecretaryPreference { pref_id: String },
    /// 清空已忽略的「秘书确认」冷却记录（允许后续重新提问）。
    ClearDismissedSecretaryQuestions,
    /// 采纳并执行一条跨会话「进度建议」（仅对用户勾选的会话批量写入暂缓或标记完成）。
    ApplyProgressSuggestion {
        suggestion_id: String,
        selected_targets: Vec<(String, String)>,
        resume_at: Option<i64>,
        never_remind: bool,
        condition_note: Option<String>,
    },
    /// 忽略一条跨会话「进度建议」（进入 72 小时同类去重冷却）。
    DismissProgressSuggestion { suggestion_id: String },
    /// 优雅退出后台 Daemon（应用真正退出时触发）。
    Shutdown,
}

/// 后台异步子任务回传给主编排循环的内部事件。
enum InternalEvent {
    /// 本机 `~/.codex/state_5.sqlite` 与 rollout 尾部异步扫描完成。
    LocalPollDone {
        now: i64,
        result: Result<Vec<SessionRecord>, String>,
    },
    /// 远端 SSH 宿主连接结果。
    RemoteConnectResult {
        host_id: String,
        result: Result<Arc<RpcClient>, String>,
    },
    /// 远端 SSH 实时事件到达（触发轻量化增量对账）。
    RemoteNotificationTick { host_id: String },
    /// 远端 SSH 对账完成。
    RemoteReconcileDone {
        host_id: String,
        result: Result<Vec<SessionRecord>, String>,
    },
    /// 单会话 Living Summary 生成完成。
    LivingSummaryDone {
        key: SessionKey,
        project_key: ProjectKey,
        result: Result<crate::llm::SummaryLlmOutput, String>,
    },
    /// 项目级压缩汇总生成完成。
    ProjectDigestDone {
        project_key: ProjectKey,
        fingerprint: String,
        active_session_count: usize,
        result: Result<crate::llm::ProjectDigestLlmOutput, String>,
    },
    /// 未归属会话批量语义归类完成。
    ProjectClassifyDone {
        fingerprints: HashMap<SessionKey, String>,
        result: Result<Vec<SessionProjectAssignment>, String>,
    },
    /// 全局跨会话现实态综合与进度统筹完成。
    ProgressCoordinationDone {
        fingerprint: String,
        result: Result<ProgressCoordinationLlmOutput, String>,
    },
    /// 高优二阶段语义精判完成。
    PriorityJudgeDone {
        focus_id: String,
        entries: Vec<PriorityMatchEntry>,
    },
    /// 高优 6h 深度 TODO 扫描完成。
    PriorityTodoScanDone {
        focus_id: String,
        result: Result<crate::llm::PriorityTodoScanOutput, String>,
    },
    /// SuperAgent 置顶线程初始化 / 自愈结果。
    SuperAgentThreadEnsured {
        open_after: bool,
        result: Result<String, String>,
    },
    /// 手动重试 / 压缩续跑完成。
    RetryFinished {
        host_id: String,
        result: Result<String, String>,
    },
    /// 旧版 devbox SQLite 导入完成。
    LegacyImportFinished {
        result: Result<LegacyImportReport, String>,
    },
    /// 来自本地 stdio MCP 进程 (`codex-router-cli mcp`) 的同步 IPC 请求。
    IpcRequest(IpcIncomingRequest),
}

/// 远端宿主运行期连接状态机记录。
struct RemoteHostRuntime {
    host_id: String,
    display_name: String,
    ssh_alias: String,
    enabled: bool,
    state: HostConnectionState,
    client: Option<Arc<RpcClient>>,
    connecting: bool,
    reconciling: bool,
    /// 当前连接建立后是否已完成至少一次实时对账（用于门控实时红色告警，避免断线重连瞬时误报）。
    synced_since_connect: bool,
    last_sync_at: Option<i64>,
    last_connect_attempt_at: i64,
    backoff_secs: i64,
}

/// 供 GPUI 主窗口、菜单栏与 CLI 持有的轻量 Daemon 控制句柄。
#[derive(Clone)]
pub struct RouterDaemonHandle {
    snapshot_rx: watch::Receiver<Arc<DashboardSnapshot>>,
    notification_tx: broadcast::Sender<NotificationEvent>,
    app_activation_tx: broadcast::Sender<AppActivationRequest>,
    command_tx: mpsc::UnboundedSender<DaemonCommand>,
    config: RouterConfig,
    store: RouterStore,
}

impl RouterDaemonHandle {
    /// 启动后台纯 Rust Daemon（自动创建独立多线程 Tokio 运行时，安全适配 GPUI 主线程调用）。
    pub fn start(mut config: RouterConfig) -> Result<Self> {
        let store = RouterStore::open(&config.db_path)?;
        let codex_models = read_codex_model_discovery(&config.codex_home);
        apply_persisted_model_settings(&mut config, &store, &codex_models);
        apply_persisted_quiet_hours(&mut config, &store);
        let discovery = read_desktop_global_discovery(&config.codex_home).unwrap_or_default();
        let initial_snapshot = Arc::new(build_initial_persisted_snapshot(
            &store,
            &config,
            &codex_models,
            &discovery,
        ));
        let initial_fp = compute_snapshot_semantic_fingerprint(&initial_snapshot);
        let (snapshot_tx, snapshot_rx) = watch::channel(initial_snapshot);
        let (notification_tx, _) = broadcast::channel(128);
        let (app_activation_tx, _) = broadcast::channel(32);
        let (command_tx, command_rx) = mpsc::unbounded_channel();

        let handle = Self {
            snapshot_rx,
            notification_tx: notification_tx.clone(),
            app_activation_tx: app_activation_tx.clone(),
            command_tx,
            config: config.clone(),
            store: store.clone(),
        };

        // 使用独立后台线程承载 Tokio 多线程运行时，与 macOS 主线程 AppKit/GPUI 事件循环完全解耦
        std::thread::Builder::new()
            .name("codex-router-daemon".to_string())
            .spawn(move || {
                let rt = tokio::runtime::Builder::new_multi_thread()
                    .worker_threads(4)
                    .enable_all()
                    .build()
                    .expect("创建 Router Daemon Tokio 运行时失败");
                rt.block_on(async move {
                    let mut daemon = DaemonRuntime::new(
                        config,
                        store,
                        snapshot_tx,
                        notification_tx,
                        app_activation_tx,
                        command_rx,
                        discovery,
                        codex_models,
                        initial_fp,
                    );
                    daemon.run().await;
                });
            })?;

        Ok(handle)
    }

    /// 向后台 Daemon 发送一条控制指令（非阻塞）。
    pub fn send(&self, cmd: DaemonCommand) {
        let _ = self.command_tx.send(cmd);
    }

    /// 获取当前最新只读全局快照。
    pub fn latest_snapshot(&self) -> Arc<DashboardSnapshot> {
        self.snapshot_rx.borrow().clone()
    }

    /// 订阅后续快照变更流（供 GPUI UI 与菜单栏徽标监听）。
    pub fn subscribe_snapshots(&self) -> watch::Receiver<Arc<DashboardSnapshot>> {
        self.snapshot_rx.clone()
    }

    /// 订阅常规 macOS 系统通知事件流。
    pub fn subscribe_notifications(&self) -> broadcast::Receiver<NotificationEvent> {
        self.notification_tx.subscribe()
    }

    /// 订阅来自本地 IPC 卡片回调的「拉起 Codex Router 窗口并导航」请求。
    pub fn subscribe_app_activations(&self) -> broadcast::Receiver<AppActivationRequest> {
        self.app_activation_tx.subscribe()
    }

    /// 返回当前生效配置副本。
    pub fn config(&self) -> &RouterConfig {
        &self.config
    }

    /// 返回底层 SQLite 存储句柄（供 CLI 快捷查询与导入使用）。
    pub fn store(&self) -> &RouterStore {
        &self.store
    }
}

/// Daemon 内部可变运行态（仅由单一主编排协程独占访问，零锁竞争）。
struct DaemonRuntime {
    config: RouterConfig,
    store: RouterStore,
    snapshot_tx: watch::Sender<Arc<DashboardSnapshot>>,
    notification_tx: broadcast::Sender<NotificationEvent>,
    app_activation_tx: broadcast::Sender<AppActivationRequest>,
    command_rx: mpsc::UnboundedReceiver<DaemonCommand>,
    internal_tx: mpsc::UnboundedSender<InternalEvent>,
    internal_rx: mpsc::UnboundedReceiver<InternalEvent>,
    discovery: DesktopGlobalDiscovery,
    codex_models: CodexModelDiscovery,
    local_enabled: bool,
    /// 本地扫描防重入标志（扫描逻辑在 `spawn_blocking` 中执行，避免阻塞 Tokio 事件循环）。
    local_polling: bool,
    local_last_sync_at: Option<i64>,
    /// 专供后台一次性 ephemeral 任务（摘要/汇总/归类/高优扫描）复用的隔离连接，达到调用阈值后空闲自动回收。
    ephemeral_rpc: Option<Arc<RpcClient>>,
    /// 当前 `ephemeral_rpc` 子进程自启动以来已派发的 ephemeral 调用累计次数。
    ephemeral_calls_since_spawn: u32,
    remote_hosts: HashMap<String, RemoteHostRuntime>,
    /// 内存聚合视图缓存：由 SQLite + 实时子代理列表合成。
    live_subagents: HashMap<SessionKey, Vec<router_core::models::SubagentRecord>>,
    /// 正在生成 Living Summary 的会话集合（防重入 + 限制并发）。
    summary_in_flight: HashSet<SessionKey>,
    /// 上次为该会话触发 Living Summary 时的 `(turn_id, last_activity_at)`，避免重复生成。
    summary_watermarks: HashMap<SessionKey, (Option<String>, i64)>,
    /// Living Summary 失败后的会话级冷却截止时间（秒），防止异常会话每 5s 反复重试。
    summary_failure_cooldowns: HashMap<SessionKey, i64>,
    /// Q3 一次性历史摘要回补基准时刻（旧摘要早于此时刻且满足截断/矛盾条件的会话补跑一次）。
    summary_backfill_v2_ts: i64,
    /// 本进程内已触发过 Q3 一次性回补的会话集合，确保绝不无限重复派发。
    summary_backfill_attempted: HashSet<SessionKey>,
    /// 60 秒防抖项目汇总调度器。
    digest_scheduler: ProjectDigestScheduler,
    /// 记录强制手动刷新请求的项目（忽略指纹去重）。
    force_digest_projects: HashSet<ProjectKey>,
    /// 正在执行高优精判或深度扫描的高优主题集合。
    focus_judge_in_flight: HashSet<String>,
    focus_scan_in_flight: HashSet<String>,
    /// 是否正在执行未归属会话批量语义归类（串行防重入，避免同一批重复推理）。
    classify_in_flight: bool,
    /// 语义归类出错后的退避冷却截止时间戳（秒）。
    classify_cooldown_until: i64,
    /// 是否正在执行全局跨会话进度统筹（串行防重入）。
    progress_coord_in_flight: bool,
    /// 跨会话进度统筹脏标记起始时间戳（用于事件驱动防抖合并）。
    progress_coord_dirty_since: Option<i64>,
    /// 上一次成功完成跨会话进度统筹时的全局语义指纹。
    progress_coord_last_fp: Option<String>,
    /// 跨会话进度统筹失败后的退避冷却截止时间戳（秒）。
    progress_coord_cooldown_until: i64,
    /// 四级自动恢复引擎。
    auto_recovery: AutoRecoveryEngine,
    /// 是否正在执行 SuperAgent 置顶线程初始化 / 自愈任务（防并发重入）。
    superagent_ensure_in_flight: bool,
    /// 本地 Unix Socket IPC 监听任务句柄。
    ipc_server_handle: Option<tokio::task::JoinHandle<()>>,
    /// 顶部短暂状态提示条（如派发回执、导入结果、报错说明）。
    status_banner: Option<(String, i64)>,
    /// 最近一次刷新全局发现与高优评估时间戳。
    last_discovery_at: i64,
    last_priority_eval_at: i64,
    /// 本次 Daemon 启动时间戳，用于保护高优完成通知与待拍板通知不回放历史状态。
    daemon_started_at: i64,
    /// 常规系统通知事件类别开关。
    notification_prefs: NotificationPreferences,
    /// 最近一次检查高频项目升级为高优主题的时间戳。
    last_priority_promo_check_at: i64,
    /// 最近一次广播给前端的快照语义指纹，用于跳过空闲期的无效重绘广播。
    last_snapshot_fp: Option<u64>,
}

impl DaemonRuntime {
    fn new(
        config: RouterConfig,
        store: RouterStore,
        snapshot_tx: watch::Sender<Arc<DashboardSnapshot>>,
        notification_tx: broadcast::Sender<NotificationEvent>,
        app_activation_tx: broadcast::Sender<AppActivationRequest>,
        command_rx: mpsc::UnboundedReceiver<DaemonCommand>,
        discovery: DesktopGlobalDiscovery,
        codex_models: CodexModelDiscovery,
        initial_fp: u64,
    ) -> Self {
        let (internal_tx, internal_rx) = mpsc::unbounded_channel();
        let now = now_unix_ts();
        let notification_prefs = load_notification_prefs(&store);
        // 首次启动新版时持久化回补基准时刻，确保 Q3 一次性回补在跨重启后依然幂等
        let summary_backfill_v2_ts = store
            .get_meta(META_SUMMARY_BACKFILL_V2_TS)
            .ok()
            .flatten()
            .and_then(|raw| raw.trim().parse::<i64>().ok())
            .unwrap_or_else(|| {
                let _ = store.set_meta(META_SUMMARY_BACKFILL_V2_TS, &now.to_string());
                now
            });
        let mut runtime = Self {
            config,
            store,
            snapshot_tx,
            notification_tx,
            app_activation_tx,
            command_rx,
            internal_tx,
            internal_rx,
            discovery: DesktopGlobalDiscovery::default(),
            codex_models,
            local_enabled: true,
            local_polling: false,
            local_last_sync_at: None,
            ephemeral_rpc: None,
            ephemeral_calls_since_spawn: 0,
            remote_hosts: HashMap::new(),
            live_subagents: HashMap::new(),
            summary_in_flight: HashSet::new(),
            summary_watermarks: HashMap::new(),
            summary_failure_cooldowns: HashMap::new(),
            summary_backfill_v2_ts,
            summary_backfill_attempted: HashSet::new(),
            digest_scheduler: ProjectDigestScheduler::default(),
            force_digest_projects: HashSet::new(),
            focus_judge_in_flight: HashSet::new(),
            focus_scan_in_flight: HashSet::new(),
            classify_in_flight: false,
            classify_cooldown_until: 0,
            progress_coord_in_flight: false,
            progress_coord_dirty_since: Some(now),
            progress_coord_last_fp: None,
            progress_coord_cooldown_until: 0,
            auto_recovery: AutoRecoveryEngine::default(),
            superagent_ensure_in_flight: false,
            ipc_server_handle: None,
            status_banner: None,
            last_discovery_at: now,
            last_priority_eval_at: 0,
            daemon_started_at: now,
            notification_prefs,
            last_priority_promo_check_at: 0,
            last_snapshot_fp: Some(initial_fp),
        };
        runtime.sync_hosts_from_discovery(discovery);
        runtime
    }

    /// 启动主事件循环。
    async fn run(&mut self) {
        info!(
            "Codex Router Rust Daemon 启动，状态库：{}",
            self.config.db_path.display()
        );
        // 1. 幂等同步 `~/.codex/router/` SuperAgent 工作区配置（AGENTS.md + .codex/config.toml + 项目信任）
        if let Err(err) = install_superagent_workspace(&self.config) {
            warn!("安装 SuperAgent 工作区配置失败: {err:#}");
        }
        // 2. 启动本地 Unix Domain Socket IPC 服务，供 Codex Desktop 挂载的 stdio MCP 直连执行卡片回调
        match start_ipc_server(
            self.config.ipc_socket_path.clone(),
            self.internal_tx.clone(),
            InternalEvent::IpcRequest,
        ) {
            Ok(handle) => {
                self.ipc_server_handle = Some(handle);
            }
            Err(err) => {
                warn!("启动本地 Daemon IPC 服务失败: {err:#}");
            }
        }
        // 3. 异步确保 Codex Desktop 置顶 SuperAgent 线程就绪（含一次性旧线程迁移解绑），不阻塞主循环首帧
        self.spawn_ensure_superagent_thread(false);
        // 首帧已由启动期持久化快照秒出，这里仅异步派发本地扫描与远端连接，绝不阻塞主事件循环
        if self.local_enabled {
            self.trigger_local_poll();
        }
        self.ensure_remote_connections(false);
        self.schedule_initial_missing_digests();
        self.publish_snapshot(false);

        let mut fast_tick = tokio::time::interval(Duration::from_secs(5));
        let mut reconcile_tick =
            tokio::time::interval(Duration::from_secs(self.config.reconcile_interval_secs.max(5)));
        fast_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        reconcile_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        // 消耗 Tokio interval 在 t=0 立刻触发的首个 tick，避免启动瞬间重复跑一轮 on_fast_tick / on_reconcile_tick
        fast_tick.tick().await;
        reconcile_tick.tick().await;

        loop {
            tokio::select! {
                Some(cmd) = self.command_rx.recv() => {
                    if matches!(cmd, DaemonCommand::Shutdown) {
                        info!("收到退出指令，正在关闭 Codex Router Daemon");
                        self.shutdown_clients().await;
                        break;
                    }
                    self.handle_command(cmd).await;
                }
                Some(evt) = self.internal_rx.recv() => {
                    self.handle_internal_event(evt).await;
                }
                _ = fast_tick.tick() => {
                    self.on_fast_tick().await;
                }
                _ = reconcile_tick.tick() => {
                    self.on_reconcile_tick().await;
                }
            }
        }
    }

    /// 每 5 秒执行一次的轻量周期任务：本地扫描、防抖汇总出队、自动恢复推进与定时调度检查。
    async fn on_fast_tick(&mut self) {
        let now = now_unix_ts();
        self.maybe_recycle_ephemeral_rpc().await;
        if now - self.last_discovery_at >= 60 {
            self.refresh_host_discovery();
        }
        if self.local_enabled {
            self.trigger_local_poll();
        }
        self.ensure_remote_connections(false);
        // 单次加载并复用到所有子引擎与快照发布，彻底消除原先每 5s 重复 6–7 次全表查询与徽章匹配
        let mut sessions = self.load_enriched_sessions();
        let _ = self.store.prune_stale_progress_suggestions(&sessions, now);
        self.dispatch_due_living_summaries(now, &sessions).await;
        self.dispatch_due_project_classifications(now, &sessions).await;
        self.dispatch_due_project_digests(now, &sessions).await;
        self.dispatch_due_progress_coordination(now, &sessions).await;
        self.run_auto_recovery_tick(now, &sessions).await;
        let woke_any = self.run_scheduler_and_snooze_tick(now);
        if woke_any {
            sessions = self.load_enriched_sessions();
        }
        if now - self.last_priority_eval_at >= 45 {
            self.last_priority_eval_at = now;
            self.run_priority_engines_tick(now, &sessions).await;
        }
        self.check_priority_promotion_candidates(now, &sessions);
        // 清理超过 18 秒的状态提示条
        if let Some((_, ts)) = self.status_banner {
            if now - ts > 18 {
                self.status_banner = None;
            }
        }
        self.publish_snapshot_with_sessions(sessions, true);
    }

    /// 每 15 秒执行一次的远端兜底对账。
    async fn on_reconcile_tick(&mut self) {
        self.trigger_all_remote_reconciles();
    }

    /// 读取 Codex Desktop 全局配置并合并 SQLite 宿主覆写开关。
    fn refresh_host_discovery(&mut self) {
        self.last_discovery_at = now_unix_ts();
        self.codex_models = read_codex_model_discovery(&self.config.codex_home);
        let discovery = read_desktop_global_discovery(&self.config.codex_home).unwrap_or_default();
        self.sync_hosts_from_discovery(discovery);
    }

    /// 根据最新全局发现结果同步本地与远端宿主运行态（复用在冷启动和每 60s 发现刷新）。
    fn sync_hosts_from_discovery(&mut self, discovery: DesktopGlobalDiscovery) {
        let overrides = self.store.list_host_overrides().unwrap_or_default();
        self.local_enabled = *overrides.get(LOCAL_HOST_ID).unwrap_or(&true);

        for remote in &discovery.remote_hosts {
            let enabled = *overrides
                .get(&remote.host_id)
                .unwrap_or(&remote.default_auto_connect);
            self.remote_hosts
                .entry(remote.host_id.clone())
                .and_modify(|rt| {
                    rt.display_name = remote.display_name.clone();
                    rt.ssh_alias = remote.ssh_alias.clone();
                    rt.enabled = enabled;
                    if !enabled {
                        rt.state = HostConnectionState::Disabled;
                        rt.synced_since_connect = false;
                    }
                })
                .or_insert_with(|| RemoteHostRuntime {
                    host_id: remote.host_id.clone(),
                    display_name: remote.display_name.clone(),
                    ssh_alias: remote.ssh_alias.clone(),
                    enabled,
                    state: if enabled {
                        HostConnectionState::Disconnected("等待连接".to_string())
                    } else {
                        HostConnectionState::Disabled
                    },
                    client: None,
                    connecting: false,
                    reconciling: false,
                    synced_since_connect: false,
                    last_sync_at: None,
                    last_connect_attempt_at: 0,
                    backoff_secs: 5,
                });
        }
        self.discovery = discovery;
    }

    /// 在后台阻塞线程池异步只读扫描本机 `~/.codex/state_5.sqlite` 与 rollout 尾部，完成后通过 `InternalEvent::LocalPollDone` 批量入库。
    fn trigger_local_poll(&mut self) {
        if !self.local_enabled || self.local_polling {
            return;
        }
        self.local_polling = true;
        let codex_home = self.config.codex_home.clone();
        let discovery = self.discovery.clone();
        let router_tid = self.store.get_meta(META_ROUTER_THREAD_ID).ok().flatten();
        let router_cwd = self.config.router_cwd.clone();
        let tx = self.internal_tx.clone();
        tokio::task::spawn_blocking(move || {
            let now = now_unix_ts();
            let res = read_local_sessions(
                &codex_home,
                &discovery,
                router_tid.as_deref(),
                Some(&router_cwd),
                now,
            )
            .map_err(|e| format!("{e:#}"));
            let _ = tx.send(InternalEvent::LocalPollDone { now, result: res });
        });
    }

    /// 返回当前运行在 `ephemeral_rpc` 上的所有后台 LLM 在途任务总数。
    fn ephemeral_in_flight_count(&self) -> usize {
        self.summary_in_flight.len()
            + usize::from(self.classify_in_flight)
            + usize::from(self.progress_coord_in_flight)
            + self.digest_scheduler.in_flight_count()
            + self.focus_judge_in_flight.len()
            + self.focus_scan_in_flight.len()
    }

    /// 判断当前是否允许向 `ephemeral_rpc` 派发新的后台一次性任务（处于排空回收期时返回 `false`）。
    fn can_dispatch_ephemeral(&self) -> bool {
        evaluate_ephemeral_rpc_recycle(
            self.ephemeral_rpc.is_some(),
            self.ephemeral_calls_since_spawn,
            self.ephemeral_in_flight_count(),
            EPHEMERAL_RPC_RECYCLE_CALLS,
        ) == EphemeralRpcRecycleAction::AcceptNew
    }

    /// 当 `ephemeral_rpc` 达到调用上限且在途任务全部排空（或连接已断开且无在途任务）时，立即关闭子进程释放全部 FD。
    async fn maybe_recycle_ephemeral_rpc(&mut self) {
        let in_flight = self.ephemeral_in_flight_count();
        let disconnected = self
            .ephemeral_rpc
            .as_ref()
            .is_some_and(|c| !c.is_connected());
        let action = evaluate_ephemeral_rpc_recycle(
            self.ephemeral_rpc.is_some(),
            self.ephemeral_calls_since_spawn,
            in_flight,
            EPHEMERAL_RPC_RECYCLE_CALLS,
        );
        if action == EphemeralRpcRecycleAction::RecycleNow || (disconnected && in_flight == 0) {
            if let Some(old) = self.ephemeral_rpc.take() {
                info!(
                    "回收后台 ephemeral app-server 子进程（累计 {} 次调用，已排空）",
                    self.ephemeral_calls_since_spawn
                );
                old.close().await;
            }
            self.ephemeral_calls_since_spawn = 0;
        }
    }

    /// 获取后台一次性 LLM 专用的隔离 `codex app-server --stdio` 连接；排空回收期间暂缓新派发。
    async fn ensure_ephemeral_rpc(&mut self) -> Result<Arc<RpcClient>> {
        self.maybe_recycle_ephemeral_rpc().await;
        if !self.can_dispatch_ephemeral() {
            anyhow::bail!("后台 ephemeral app-server 正在排空回收，稍后重试");
        }
        if let Some(client) = &self.ephemeral_rpc {
            if client.is_connected() {
                return Ok(client.clone());
            }
        }
        let bin = resolve_codex_binary();
        let client = Arc::new(RpcClient::spawn_local_stdio(&bin, "codex_router_ephemeral").await?);
        self.ephemeral_rpc = Some(client.clone());
        self.ephemeral_calls_since_spawn = 0;
        Ok(client)
    }

    /// 维护所有已启用远端 SSH 宿主的常驻连接（含退避重连与认证过期识别）。
    fn ensure_remote_connections(&mut self, force: bool) {
        let now = now_unix_ts();
        let host_ids: Vec<String> = self.remote_hosts.keys().cloned().collect();
        for host_id in host_ids {
            let Some(rt) = self.remote_hosts.get_mut(&host_id) else {
                continue;
            };
            if !rt.enabled {
                rt.state = HostConnectionState::Disabled;
                rt.synced_since_connect = false;
                continue;
            }
            if let Some(client) = &rt.client {
                if client.is_connected() {
                    rt.state = HostConnectionState::Connected;
                    continue;
                }
                // 连接已意外断开：清空句柄进入退避重连
                rt.client = None;
                rt.synced_since_connect = false;
                rt.state = HostConnectionState::Disconnected("连接已断开，准备重连".to_string());
            }
            if rt.connecting {
                continue;
            }
            if !force && now - rt.last_connect_attempt_at < rt.backoff_secs {
                continue;
            }
            rt.connecting = true;
            rt.last_connect_attempt_at = now;
            rt.state = HostConnectionState::Connecting;
            let ssh_alias = rt.ssh_alias.clone();
            let hid = host_id.clone();
            let tx = self.internal_tx.clone();

            tokio::spawn(async move {
                let res = RpcClient::spawn_ssh_proxy(&ssh_alias, "codex_router_macos")
                    .await
                    .map(Arc::new)
                    .map_err(|e| format!("{e:#}"));
                let _ = tx.send(InternalEvent::RemoteConnectResult {
                    host_id: hid,
                    result: res,
                });
            });
        }
    }

    /// 触发所有已连接远端宿主的异步只读对账。
    fn trigger_all_remote_reconciles(&mut self) {
        let host_ids: Vec<String> = self.remote_hosts.keys().cloned().collect();
        for hid in host_ids {
            self.trigger_remote_reconcile(&hid);
        }
    }

    /// 对单个已连接远端宿主发起异步只读对账（同一宿主同时只跑 1 个对账任务）。
    fn trigger_remote_reconcile(&mut self, host_id: &str) {
        let Some(rt) = self.remote_hosts.get_mut(host_id) else {
            return;
        };
        if !rt.enabled || rt.reconciling {
            return;
        }
        let Some(client) = rt.client.clone() else {
            return;
        };
        if !client.is_connected() {
            rt.client = None;
            rt.synced_since_connect = false;
            rt.state = HostConnectionState::Disconnected("连接已中断".to_string());
            return;
        }
        rt.reconciling = true;
        let hid = rt.host_id.clone();
        let display = rt.display_name.clone();
        let labels = self.discovery.workspace_labels_for_host(&hid);
        let thread_projects = self.discovery.thread_project_names_for_host(&hid);
        let manual = self.discovery.manually_named_threads.clone();
        let existing: HashMap<String, SessionRecord> = self
            .store
            .list_top_sessions()
            .unwrap_or_default()
            .into_iter()
            .filter(|s| s.host_id == hid)
            .map(|s| (s.thread_id.clone(), s))
            .collect();
        let tx = self.internal_tx.clone();

        tokio::spawn(async move {
            let now = now_unix_ts();
            let res = reconcile_remote_host(
                &client,
                &hid,
                &display,
                &labels,
                &thread_projects,
                &manual,
                &existing,
                now,
            )
            .await
            .map_err(|e| format!("{e:#}"));
            let _ = tx.send(InternalEvent::RemoteReconcileDone {
                host_id: hid,
                result: res,
            });
        });
    }

    /// 首次启动或对账后，把缺少结构化 `workstreams` 或输入指纹已过期（如已完结/超窗会话移出）的活跃项目尽快排入汇总队列。
    fn schedule_initial_missing_digests(&mut self) {
        if !self.config.enable_llm {
            return;
        }
        let sessions = self.load_enriched_sessions();
        self.schedule_initial_missing_digests_with_sessions(&sessions);
    }

    /// 复用已加载的会话列表检查并排入缺失或源指纹过期的项目汇总，避免重复全表读取。
    fn schedule_initial_missing_digests_with_sessions(&mut self, sessions: &[SessionRecord]) {
        if !self.config.enable_llm {
            return;
        }
        let now = now_unix_ts();
        let window_secs = self.config.project_digest_window_secs as i64;
        let existing_digests: HashMap<ProjectKey, ProjectDigest> = self
            .store
            .list_project_digests()
            .unwrap_or_else(|err| {
                warn!("读取项目汇总列表失败: {err}");
                Vec::new()
            })
            .into_iter()
            .map(|d| (ProjectKey::new(d.host_id.clone(), d.project_name.clone()), d))
            .collect();
        let todos = self
            .store
            .list_priority_todos(Some(&["proposed"]))
            .unwrap_or_default();
        let secretary_prefs = self
            .store
            .list_secretary_preferences()
            .unwrap_or_default();
        let open_todo_keys: HashSet<SessionKey> = todos
            .iter()
            .map(|t| SessionKey::new(&t.host_id, &t.source_thread_id))
            .collect();
        for pk in collect_overview_digest_projects(sessions, &open_todo_keys, now, window_secs) {
            let proj_sessions =
                select_project_digest_sessions(sessions, &pk, &open_todo_keys, now, window_secs);
            if proj_sessions.is_empty() {
                continue;
            }
            // 跨宿主合并卡片包含多个宿主的成员会话，按完整 SessionKey 匹配其关联 TODO
            let sess_keys: HashSet<SessionKey> = proj_sessions.iter().map(|s| s.key()).collect();
            let proj_todos: Vec<&PriorityTodo> = todos
                .iter()
                .filter(|t| sess_keys.contains(&SessionKey::new(&t.host_id, &t.source_thread_id)))
                .collect();
            let sess_refs: Vec<&SessionRecord> = proj_sessions.iter().collect();
            let current_fp = compute_project_digest_fingerprint_with_prefs(
                &sess_refs,
                &proj_todos,
                &secretary_prefs,
                &pk.project_name,
            );
            let is_fresh = existing_digests
                .get(&pk)
                .map(|d| !d.workstreams.is_empty() && d.source_fingerprint == current_fp)
                .unwrap_or(false);
            if !is_fresh {
                // 给 3 秒短合并窗，重启或活跃会话集合变化后快速对齐新版白话结构化汇总
                self.digest_scheduler.mark_dirty_if_absent(pk, now, 3);
            }
        }
    }

    /// 提取所有待处理（`proposed`）高优 TODO 对应的 `(host_id, thread_id)` 集合，供项目汇总调度对齐总览可见性。
    fn open_priority_todo_session_keys(&self) -> HashSet<SessionKey> {
        self.store
            .list_priority_todos(Some(&["proposed"]))
            .unwrap_or_default()
            .into_iter()
            .map(|t| SessionKey::new(t.host_id, t.source_thread_id))
            .collect()
    }

    /// 挑选需要生成或增量更新 Living Summary 的会话并并发上限控制为 2。
    async fn dispatch_due_living_summaries(&mut self, now_ts: i64, sessions: &[SessionRecord]) {
        if !self.config.enable_llm || self.summary_in_flight.len() >= 2 {
            return;
        }
        self.maybe_recycle_ephemeral_rpc().await;
        if !self.can_dispatch_ephemeral() {
            return;
        }
        let mut candidates: Vec<SessionRecord> = sessions
            .iter()
            .filter(|s| {
                // 只给近 7 天活跃或正在运行的会话刷新摘要，避免对陈旧历史浪费 token
                (s.is_running() || now_ts - s.last_activity_at <= 7 * 24 * 3600)
                    && !self.summary_in_flight.contains(&s.key())
                    && !self
                        .summary_failure_cooldowns
                        .get(&s.key())
                        .is_some_and(|until| now_ts < *until)
            })
            .filter(|s| {
                let key = s.key();
                let prev_wm = self.summary_watermarks.get(&key);
                if !s.bootstrap_done {
                    return true;
                }
                let updated_at = s.summary.updated_at.unwrap_or(0);
                let hb = if s.is_high_priority() {
                    self.config.high_priority_summary_heartbeat_secs as i64
                } else {
                    self.config.summary_heartbeat_secs as i64
                };
                // 1) 有新回合完成且摘要早于最后活动时间
                if !s.is_running() && s.last_activity_at > updated_at + 10 {
                    return prev_wm
                        .map(|(tid, ts)| tid != &s.latest_turn_id || *ts < s.last_activity_at)
                        .unwrap_or(true);
                }
                // 2) 运行中长任务到达心跳周期
                if s.is_running() && now_ts - updated_at >= hb {
                    return true;
                }
                // 3) Q3 一次性历史回补：待对应宿主完成实时拉取后，对旧 360 字截断已补齐全文或存在
                //    `completed + 未解决阻塞/下一步` 矛盾的近 7 天会话重算一次摘要
                let host_synced = if s.host_id == LOCAL_HOST_ID {
                    self.local_last_sync_at.is_some()
                } else {
                    self.remote_hosts
                        .get(&s.host_id)
                        .is_some_and(|rt| rt.synced_since_connect)
                };
                if host_synced
                    && updated_at < self.summary_backfill_v2_ts
                    && !self.summary_backfill_attempted.contains(&key)
                {
                    let latest_msg_len = s
                        .recent_agent_msgs
                        .last()
                        .map(|m| m.chars().count())
                        .unwrap_or(0);
                    let contradictory_completed =
                        s.summary.followup_status.as_deref() == Some("completed")
                            && (is_meaningful_summary_field(&s.summary.blocker_or_risk)
                                || is_meaningful_summary_field(&s.summary.next_step));
                    if latest_msg_len > 365 || contradictory_completed {
                        return true;
                    }
                }
                false
            })
            .cloned()
            .collect();

        if candidates.is_empty() {
            return;
        }
        // 高优 > 运行中 > 最近更新优先
        candidates.sort_by(|a, b| {
            b.is_high_priority()
                .cmp(&a.is_high_priority())
                .then_with(|| b.is_running().cmp(&a.is_running()))
                .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
        });

        let slots = 2usize.saturating_sub(self.summary_in_flight.len());
        let Ok(client) = self.ensure_ephemeral_rpc().await else {
            return;
        };

        let secretary_prefs = self
            .store
            .list_secretary_preferences()
            .unwrap_or_default();
        for sess in candidates.into_iter().take(slots) {
            if !self.can_dispatch_ephemeral() {
                break;
            }
            let key = sess.key();
            let pk = sess.project_key();
            if sess.summary.updated_at.unwrap_or(0) < self.summary_backfill_v2_ts {
                self.summary_backfill_attempted.insert(key.clone());
            }
            self.summary_in_flight.insert(key.clone());
            self.summary_watermarks
                .insert(key.clone(), (sess.latest_turn_id.clone(), sess.last_activity_at));
            self.ephemeral_calls_since_spawn = self.ephemeral_calls_since_spawn.saturating_add(1);
            let cfg = self.config.clone();
            let rpc = client.clone();
            let tx = self.internal_tx.clone();
            // 注入同项目活跃/暂缓兄弟会话与跨项目现实约束（只读提准，绝不静默改写暂缓态）
            let reality = build_living_summary_reality_context(&sess, sessions, now_ts);
            let prefs_block = format_secretary_preferences_for_prompt(
                &secretary_prefs,
                Some(&sess.project_name),
            );
            tokio::spawn(async move {
                let res =
                    generate_living_summary(&rpc, &cfg, &sess, &reality, &prefs_block, now_ts)
                    .await
                    .map_err(|e| format!("{e:#}"));
                let _ = tx.send(InternalEvent::LivingSummaryDone {
                    key,
                    project_key: pk,
                    result: res,
                });
            });
        }
    }

    /// 标记全局跨会话进度统筹为脏状态，待事件防抖窗口结束后由后台统一重算。
    fn mark_progress_coord_dirty(&mut self, now_ts: i64) {
        if self.progress_coord_dirty_since.is_none() {
            self.progress_coord_dirty_since = Some(now_ts);
        }
    }

    /// 事件驱动 + 防抖合并执行全局跨会话现实态综合与进度统筹。
    ///
    /// - 仅在输入指纹相对上次成功统筹发生变化且度过防抖窗口后触发；
    /// - 首次冷启动会等待本地/已启用远端宿主完成初始同步（最多等 25 秒），确保统筹视野涵盖全部宿主；
    /// - 产出的确认式建议卡不弹 macOS 系统通知、不计入红/琥珀徽标。
    async fn dispatch_due_progress_coordination(
        &mut self,
        now_ts: i64,
        sessions: &[SessionRecord],
    ) {
        if !self.config.enable_llm
            || self.progress_coord_in_flight
            || now_ts < self.progress_coord_cooldown_until
        {
            return;
        }
        if sessions.len() < 2 {
            return;
        }
        // 冷启动初期稍微等待各宿主完成首轮实时对账，避免只看到单侧宿主会话
        let waited_since_boot = now_ts.saturating_sub(self.daemon_started_at);
        let local_ready = !self.local_enabled || self.local_last_sync_at.is_some();
        let all_remotes_ready = self
            .remote_hosts
            .values()
            .filter(|rt| rt.enabled)
            .all(|rt| rt.synced_since_connect);
        if (!local_ready || !all_remotes_ready) && waited_since_boot < 25 {
            return;
        }
        let focuses = self.store.list_priority_focuses(false).unwrap_or_default();
        let fp = compute_progress_coordination_fingerprint(sessions, &focuses, now_ts);
        if self.progress_coord_last_fp.as_deref() == Some(fp.as_str()) {
            self.progress_coord_dirty_since = None;
            return;
        }
        let dirty_since = match self.progress_coord_dirty_since {
            Some(ts) => ts,
            None => {
                self.progress_coord_dirty_since = Some(now_ts);
                return;
            }
        };
        let has_persisted_pacing = self
            .store
            .get_meta(META_PACING_SUMMARY)
            .ok()
            .flatten()
            .is_some_and(|s| !s.trim().is_empty());
        let debounce = if self.progress_coord_last_fp.is_none() && !has_persisted_pacing {
            PROGRESS_COORD_INITIAL_DEBOUNCE_SECS
        } else {
            PROGRESS_COORD_DEBOUNCE_SECS
        };
        if now_ts.saturating_sub(dirty_since) < debounce {
            return;
        }
        self.maybe_recycle_ephemeral_rpc().await;
        if !self.can_dispatch_ephemeral() {
            return;
        }
        let Ok(client) = self.ensure_ephemeral_rpc().await else {
            return;
        };

        self.progress_coord_in_flight = true;
        self.progress_coord_dirty_since = None;
        self.ephemeral_calls_since_spawn = self.ephemeral_calls_since_spawn.saturating_add(1);
        let cfg = self.config.clone();
        let rpc = client.clone();
        let tx = self.internal_tx.clone();
        let sessions_owned = sessions.to_vec();
        let prefs = self
            .store
            .list_secretary_preferences()
            .unwrap_or_default();
        let prefs_block = format_secretary_preferences_for_prompt(&prefs, None);
        tokio::spawn(async move {
            let res = generate_progress_suggestions(
                &rpc,
                &cfg,
                &sessions_owned,
                &focuses,
                &prefs_block,
                now_ts,
            )
            .await
            .map_err(|e| format!("{e:#}"));
            let _ = tx.send(InternalEvent::ProgressCoordinationDone {
                fingerprint: fp,
                result: res,
            });
        });
    }

    /// 收集指纹变化或尚未分类的未归属会话，按单次批量调用模型完成语义归类（每批最多 15 条，绝不改动正式 Desktop 项目与用户手动锁定项）。
    async fn dispatch_due_project_classifications(
        &mut self,
        now_ts: i64,
        sessions: &[SessionRecord],
    ) {
        if !self.config.enable_llm
            || self.classify_in_flight
            || now_ts < self.classify_cooldown_until
        {
            return;
        }
        self.maybe_recycle_ephemeral_rpc().await;
        if !self.can_dispatch_ephemeral() {
            return;
        }
        let mut candidates: Vec<(SessionRecord, String)> = sessions
            .iter()
            .filter(|s| s.is_auto_classifiable())
            .filter_map(|s| {
                let fp = compute_session_classify_fingerprint(s);
                (fp != s.project_classify_fp).then(|| (s.clone(), fp))
            })
            .collect();
        if candidates.is_empty() {
            return;
        }

        // 优先归类近 7 天活跃、运行中或等待人工的未归属会话，使一屏总览最快完成收敛
        let recent_cutoff = now_ts - 7 * 86_400;
        candidates.sort_by(|(a, _), (b, _)| {
            let rank = |s: &SessionRecord| -> u8 {
                if s.is_running() || s.is_waiting_human() || s.last_activity_at >= recent_cutoff {
                    0
                } else {
                    1
                }
            };
            rank(a)
                .cmp(&rank(b))
                .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
        });
        candidates.truncate(15);

        let Ok(client) = self.ensure_ephemeral_rpc().await else {
            return;
        };
        let digests = self.store.list_project_digests().unwrap_or_default();
        let catalog = build_project_classification_catalog(sessions, &digests);
        let mut fingerprints = HashMap::with_capacity(candidates.len());
        let mut batch = Vec::with_capacity(candidates.len());
        for (sess, fp) in candidates {
            fingerprints.insert(sess.key(), fp);
            batch.push(sess);
        }

        self.classify_in_flight = true;
        self.ephemeral_calls_since_spawn = self.ephemeral_calls_since_spawn.saturating_add(1);
        let cfg = self.config.clone();
        let tx = self.internal_tx.clone();
        let secretary_prefs = self
            .store
            .list_secretary_preferences()
            .unwrap_or_default();
        let prefs_block = format_secretary_preferences_for_prompt(&secretary_prefs, None);
        tokio::spawn(async move {
            let res = classify_unattached_sessions(&client, &cfg, &batch, &catalog, &prefs_block)
                .await
                .map_err(|e| format!("{e:#}"));
            let _ = tx.send(InternalEvent::ProjectClassifyDone {
                fingerprints,
                result: res,
            });
        });
    }

    /// 取出防抖到期的项目并合成按独立事项拆条的白话项目汇总（聚焦默认 72h 活跃主线）。
    async fn dispatch_due_project_digests(&mut self, now_ts: i64, sessions: &[SessionRecord]) {
        if !self.config.enable_llm {
            return;
        }
        self.maybe_recycle_ephemeral_rpc().await;
        if !self.can_dispatch_ephemeral() {
            return;
        }
        let due_keys = self.digest_scheduler.take_due(now_ts, 3);
        if due_keys.is_empty() {
            return;
        }
        let Ok(client) = self.ensure_ephemeral_rpc().await else {
            for k in &due_keys {
                self.digest_scheduler.mark_finished(k);
            }
            return;
        };

        let todos = self
            .store
            .list_priority_todos(Some(&["proposed"]))
            .unwrap_or_default();
        let open_todo_keys: HashSet<SessionKey> = todos
            .iter()
            .map(|t| SessionKey::new(&t.host_id, &t.source_thread_id))
            .collect();
        let existing_digests: HashMap<ProjectKey, ProjectDigest> = self
            .store
            .list_project_digests()
            .unwrap_or_else(|err| {
                warn!("读取已有项目汇总失败: {err}");
                Vec::new()
            })
            .into_iter()
            .map(|d| (ProjectKey::new(d.host_id.clone(), d.project_name.clone()), d))
            .collect();
        let secretary_prefs = self
            .store
            .list_secretary_preferences()
            .unwrap_or_default();

        let window_secs = self.config.project_digest_window_secs as i64;
        for pk in due_keys {
            let forced = self.force_digest_projects.remove(&pk);
            let proj_sessions =
                select_project_digest_sessions(sessions, &pk, &open_todo_keys, now_ts, window_secs);
            if proj_sessions.is_empty() {
                self.digest_scheduler.mark_finished(&pk);
                continue;
            }
            // 跨宿主项目/专题可能汇总来自不同宿主的会话，按 SessionKey 精确关联 TODO
            let sess_keys: HashSet<SessionKey> = proj_sessions.iter().map(|s| s.key()).collect();
            let proj_todos: Vec<PriorityTodo> = todos
                .iter()
                .filter(|t| sess_keys.contains(&SessionKey::new(&t.host_id, &t.source_thread_id)))
                .cloned()
                .collect();
            let sess_refs: Vec<&SessionRecord> = proj_sessions.iter().collect();
            let todo_refs: Vec<&PriorityTodo> = proj_todos.iter().collect();
            let fingerprint = compute_project_digest_fingerprint_with_prefs(
                &sess_refs,
                &todo_refs,
                &secretary_prefs,
                &pk.project_name,
            );

            // 非手动强刷且源指纹未变且已有新版结构化 workstreams，直接跳过 LLM 调用，零浪费
            if !forced {
                if let Some(prev) = existing_digests.get(&pk) {
                    if prev.source_fingerprint == fingerprint
                        && !prev.workstreams.is_empty()
                        && !prev.progress_summary.trim().is_empty()
                    {
                        self.digest_scheduler.mark_finished(&pk);
                        continue;
                    }
                }
            }

            let mut host_labels: Vec<String> = Vec::new();
            for s in &proj_sessions {
                if !host_labels.iter().any(|h| h == &s.host_display_name) {
                    host_labels.push(s.host_display_name.clone());
                }
            }
            host_labels.sort_by(|a, b| (a != "local").cmp(&(b != "local")).then_with(|| a.cmp(b)));
            let host_display = if host_labels.is_empty() {
                pk.host_id.clone()
            } else {
                host_labels.join(" · ")
            };
            let cfg = self.config.clone();
            let rpc = client.clone();
            let tx = self.internal_tx.clone();
            let pk_clone = pk.clone();
            let active_session_count = proj_sessions.len();
            let prefs_block = format_secretary_preferences_for_prompt(
                &secretary_prefs,
                Some(&pk.project_name),
            );
            self.ephemeral_calls_since_spawn = self.ephemeral_calls_since_spawn.saturating_add(1);
            tokio::spawn(async move {
                let s_refs: Vec<&SessionRecord> = proj_sessions.iter().collect();
                let res = generate_project_digest(
                    &rpc,
                    &cfg,
                    &host_display,
                    &pk_clone.project_name,
                    &s_refs,
                    &prefs_block,
                    now_ts,
                )
                .await
                .map_err(|e| format!("{e:#}"));
                let _ = tx.send(InternalEvent::ProjectDigestDone {
                    project_key: pk_clone,
                    fingerprint,
                    active_session_count,
                    result: res,
                });
            });
        }
    }

    /// 推进四级自动恢复引擎。
    /// 仅覆盖远端宿主（如 `devbox`）；本地宿主为严格只读观测，绝不注入本地 RPC。
    async fn run_auto_recovery_tick(&mut self, now_ts: i64, sessions: &[SessionRecord]) {
        let mut clients: HashMap<String, Arc<RpcClient>> = HashMap::new();
        for (hid, rt) in &self.remote_hosts {
            if let Some(c) = &rt.client {
                clients.insert(hid.clone(), c.clone());
            }
        }
        let notifs = self
            .auto_recovery
            .tick(
                sessions,
                &clients,
                &self.store,
                &self.config,
                &self.notification_prefs,
                now_ts,
            )
            .await;
        for n in notifs {
            let _ = self.notification_tx.send(n);
        }
    }

    /// 推进高优主题二阶段语义精判与每 6h 深度 TODO 扫描（深度扫描严格避开夜间静默）。
    async fn run_priority_engines_tick(&mut self, now_ts: i64, sessions: &[SessionRecord]) {
        if !self.config.enable_llm {
            return;
        }
        self.maybe_recycle_ephemeral_rpc().await;
        if !self.can_dispatch_ephemeral() {
            return;
        }
        let focuses = self.store.list_priority_focuses(true).unwrap_or_default();
        if focuses.is_empty() {
            return;
        }
        let dispatches = self.store.list_recent_dispatches(100).unwrap_or_default();
        let cache = self.store.get_priority_match_cache().unwrap_or_default();
        let secretary_prefs = self
            .store
            .list_secretary_preferences()
            .unwrap_or_default();
        let mut ephemeral_client: Option<Arc<RpcClient>> = None;

        // 1. 二阶段语义精判：宽召回后对未命中缓存或指纹变更的候选调用轻量精判
        for focus in &focuses {
            if focus.scope == "project" || self.focus_judge_in_flight.contains(&focus.focus_id) {
                continue;
            }
            let candidates = recall_focus_candidates(
                focus,
                sessions,
                &dispatches,
                now_ts,
                self.config.priority_match_recent_fallback_secs,
                self.config.priority_match_max_candidates,
            );
            let uncached: Vec<SessionRecord> = candidates
                .into_iter()
                .filter(|s| {
                    let fp = compute_priority_match_fingerprint(focus, s);
                    cache
                        .get(&(
                            focus.focus_id.clone(),
                            s.host_id.clone(),
                            s.thread_id.clone(),
                        ))
                        .map(|entry| entry.input_fingerprint != fp)
                        .unwrap_or(true)
                })
                .cloned()
                .collect();
            if uncached.is_empty() {
                continue;
            }
            if !self.can_dispatch_ephemeral() {
                break;
            }
            let client = match ephemeral_client.as_ref() {
                Some(c) => c.clone(),
                None => match self.ensure_ephemeral_rpc().await {
                    Ok(c) => {
                        ephemeral_client = Some(c.clone());
                        c
                    }
                    Err(_) => return,
                },
            };
            self.focus_judge_in_flight.insert(focus.focus_id.clone());
            self.ephemeral_calls_since_spawn = self.ephemeral_calls_since_spawn.saturating_add(1);
            let focus_clone = focus.clone();
            let cfg = self.config.clone();
            let rpc = client.clone();
            let tx = self.internal_tx.clone();
            let focus_proj_scope = if focus.projects.len() == 1 {
                Some(focus.projects[0].as_str())
            } else {
                None
            };
            let prefs_block =
                format_secretary_preferences_for_prompt(&secretary_prefs, focus_proj_scope);
            tokio::spawn(async move {
                let refs: Vec<&SessionRecord> = uncached.iter().collect();
                let mut entries = Vec::new();
                if let Ok(verdicts) =
                    judge_priority_matches(&rpc, &cfg, &focus_clone, &refs, &prefs_block).await
                {
                    let ts = now_unix_ts();
                    for v in verdicts {
                        if let Some(sess) = uncached.iter().find(|s| s.thread_id == v.thread_id) {
                            entries.push(PriorityMatchEntry {
                                focus_id: focus_clone.focus_id.clone(),
                                host_id: sess.host_id.clone(),
                                thread_id: sess.thread_id.clone(),
                                verdict: v.verdict,
                                confidence: v.confidence,
                                reason: v.reason,
                                input_fingerprint: compute_priority_match_fingerprint(
                                    &focus_clone,
                                    sess,
                                ),
                                judged_at: ts,
                            });
                        }
                    }
                }
                let _ = tx.send(InternalEvent::PriorityJudgeDone {
                    focus_id: focus_clone.focus_id,
                    entries,
                });
            });
        }

        // 2. 每 6h 低频深度 TODO 扫描（夜间静默时段不打扰）
        if is_now_quiet_hours(self.config.quiet_hours) {
            return;
        }
        let open_todos = self
            .store
            .list_priority_todos(Some(&["proposed", "snoozed"]))
            .unwrap_or_default();
        for focus in focuses {
            if self.focus_scan_in_flight.contains(&focus.focus_id) {
                continue;
            }
            let interval = self.config.priority_todo_scan_interval_secs as i64;
            let due = focus
                .last_todo_scan_at
                .map(|last| now_ts - last >= interval)
                .unwrap_or(true);
            if !due {
                continue;
            }
            let matched: Vec<SessionRecord> = sessions
                .iter()
                .filter(|s| {
                    s.priority_badges
                        .iter()
                        .any(|b| b.focus_id == focus.focus_id)
                })
                .cloned()
                .collect();
            if matched.is_empty() {
                continue;
            }
            let settle_secs = self.config.priority_todo_session_settle_secs as i64;
            let mut settled = Vec::new();
            let mut hot = Vec::new();
            for s in matched {
                // 30 分钟保护窗：刚完成或运行中的热会话仅做 TODO 自动销项，不提炼新 TODO
                if s.is_running() || now_ts - s.last_activity_at < settle_secs {
                    hot.push(s);
                } else {
                    settled.push(s);
                }
            }
            let focus_todos: Vec<PriorityTodo> = open_todos
                .iter()
                .filter(|t| t.focus_id == focus.focus_id)
                .cloned()
                .collect();
            if !self.can_dispatch_ephemeral() {
                break;
            }
            let client = match ephemeral_client.as_ref() {
                Some(c) => c.clone(),
                None => match self.ensure_ephemeral_rpc().await {
                    Ok(c) => {
                        ephemeral_client = Some(c.clone());
                        c
                    }
                    Err(_) => return,
                },
            };
            self.focus_scan_in_flight.insert(focus.focus_id.clone());
            self.ephemeral_calls_since_spawn = self.ephemeral_calls_since_spawn.saturating_add(1);
            let cfg = self.config.clone();
            let rpc = client.clone();
            let tx = self.internal_tx.clone();
            let focus_id = focus.focus_id.clone();
            let focus_proj_scope = if focus.projects.len() == 1 {
                Some(focus.projects[0].as_str())
            } else {
                None
            };
            let prefs_block =
                format_secretary_preferences_for_prompt(&secretary_prefs, focus_proj_scope);
            tokio::spawn(async move {
                let s_refs: Vec<&SessionRecord> = settled.iter().collect();
                let h_refs: Vec<&SessionRecord> = hot.iter().collect();
                let t_refs: Vec<&PriorityTodo> = focus_todos.iter().collect();
                let res = scan_priority_todos(
                    &rpc,
                    &cfg,
                    &focus,
                    &s_refs,
                    &h_refs,
                    &t_refs,
                    &prefs_block,
                )
                .await
                    .map_err(|e| format!("{e:#}"));
                let _ = tx.send(InternalEvent::PriorityTodoScanDone {
                    focus_id,
                    result: res,
                });
            });
        }
    }

    /// 唤醒到期的暂缓 TODO、秘书确认卡片与暂缓会话。
    ///
    /// 返回值表示本轮是否唤醒了至少一个暂缓会话（用于提示调用方按需重载会话快照）。
    /// 注：旧版 Router 定时任务已退役，定时巡检统一由 Codex Desktop 原生 Automations 承载。
    fn run_scheduler_and_snooze_tick(&mut self, now_ts: i64) -> bool {
        let mut woke_any = false;
        let _ = self.store.wake_due_snoozed_todos(now_ts);
        let _ = self.store.wake_due_snoozed_questions(now_ts);
        if let Ok(woken_sessions) = self.store.wake_due_deferred_sessions(now_ts) {
            if !woken_sessions.is_empty() {
                woke_any = true;
                let quiet_now = is_now_quiet_hours(self.config.quiet_hours);
                for sess in &woken_sessions {
                    let pk = sess.project_key();
                    self.digest_scheduler.mark_dirty(pk, now_ts, 3);
                    if !quiet_now && self.notification_prefs.followup_and_defer {
                        let body = sess
                            .defer
                            .condition_note
                            .as_deref()
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                            .map(|note| format!("恢复条件：{}", truncate_chars(note, 110)))
                            .unwrap_or_else(|| {
                                "已到达设定的继续推进时间，可恢复跟进。".to_string()
                            });
                        let _ = self.notification_tx.send(NotificationEvent {
                            notification_id: format!(
                                "ntf_{}",
                                &Uuid::new_v4().simple().to_string()[..10]
                            ),
                            title: format!("暂缓到期 · {}", sess.project_name),
                            subtitle: format!(
                                "{} ({})",
                                sess.display_title, sess.host_display_name
                            ),
                            body,
                            tier: AttentionTier::Amber,
                            target_kind: "session".to_string(),
                            target_host_id: Some(sess.host_id.clone()),
                            target_project_name: Some(sess.project_name.clone()),
                            target_thread_id: Some(sess.thread_id.clone()),
                        });
                    }
                }
                if woken_sessions.len() == 1 {
                    self.set_banner(format!(
                        "暂缓到期，已恢复「{}」到一屏总览",
                        truncate_chars(&woken_sessions[0].display_title, 28)
                    ));
                } else {
                    self.set_banner(format!(
                        "已有 {} 个暂缓会话到期并恢复到一屏总览",
                        woken_sessions.len()
                    ));
                }
            }
        }
        woke_any
    }

    /// 处理来自 GPUI 前端或 CLI 的控制指令。
    async fn handle_command(&mut self, cmd: DaemonCommand) {
        let now = now_unix_ts();
        match cmd {
            DaemonCommand::RefreshNow => {
                self.refresh_host_discovery();
                if self.local_enabled {
                    self.trigger_local_poll();
                }
                self.ensure_remote_connections(true);
                self.trigger_all_remote_reconciles();
                self.set_banner("已触发全局刷新");
            }
            DaemonCommand::ReconnectHost { host_id } => {
                let banner_name = if let Some(rt) = self.remote_hosts.get_mut(&host_id) {
                    if let Some(old) = rt.client.take() {
                        tokio::spawn(async move { old.close().await });
                    }
                    rt.backoff_secs = 5;
                    rt.last_connect_attempt_at = 0;
                    rt.enabled = true;
                    Some(rt.display_name.clone())
                } else {
                    None
                };
                if let Some(name) = banner_name {
                    self.set_banner(format!("正在重新连接 {name}..."));
                }
                self.ensure_remote_connections(true);
            }
            DaemonCommand::SetHostEnabled { host_id, enabled } => {
                if host_id == LOCAL_HOST_ID {
                    self.local_enabled = enabled;
                    let _ = self
                        .store
                        .set_host_enabled(&host_id, "local", None, enabled);
                } else if let Some(rt) = self.remote_hosts.get_mut(&host_id) {
                    rt.enabled = enabled;
                    let _ = self.store.set_host_enabled(
                        &host_id,
                        &rt.display_name,
                        Some(&rt.ssh_alias),
                        enabled,
                    );
                    if !enabled {
                        if let Some(old) = rt.client.take() {
                            tokio::spawn(async move { old.close().await });
                        }
                        rt.synced_since_connect = false;
                        rt.state = HostConnectionState::Disabled;
                    } else {
                        rt.backoff_secs = 5;
                        rt.last_connect_attempt_at = 0;
                    }
                }
                self.ensure_remote_connections(true);
            }
            DaemonCommand::SetQuietHours {
                enabled,
                start_hour,
                end_hour,
            } => {
                if enabled {
                    let sh = start_hour % 24;
                    let eh = end_hour % 24;
                    self.config.quiet_hours = Some((sh, eh));
                    let _ = self
                        .store
                        .set_meta("quiet_hours_setting", &format!("{sh}-{eh}"));
                    self.set_banner(format!("夜间静默已设为 {sh:02}:00–{eh:02}:00"));
                } else {
                    self.config.quiet_hours = None;
                    let _ = self.store.set_meta("quiet_hours_setting", "off");
                    self.set_banner("已关闭夜间静默");
                }
            }
            DaemonCommand::UpdateNotificationPrefs { prefs } => {
                self.notification_prefs = prefs;
                save_notification_prefs(&self.store, &self.notification_prefs);
                self.set_banner("已更新系统通知分类开关");
            }
            DaemonCommand::UpdateModelSettings {
                project_digest_model,
                project_digest_effort,
                summary_model,
                summary_effort,
                background_model,
                background_effort,
            } => {
                let digest_model = project_digest_model
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty() && s != MODEL_META_DEFAULT_SENTINEL);
                let digest_effort =
                    normalize_effort(&project_digest_effort, &self.config.project_digest_effort);
                let sess_model = summary_model
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty() && s != MODEL_META_DEFAULT_SENTINEL);
                let sess_effort = normalize_effort(&summary_effort, &self.config.summary_effort);
                let bg_model = background_model
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty() && s != MODEL_META_DEFAULT_SENTINEL);
                let bg_effort =
                    normalize_effort(&background_effort, &self.config.priority_match_effort);

                self.config.project_digest_model = digest_model.clone();
                self.config.project_digest_effort = digest_effort.clone();
                self.config.summary_model = sess_model.clone();
                self.config.summary_effort = sess_effort.clone();
                self.config.priority_match_model = bg_model.clone();
                self.config.priority_match_effort = bg_effort.clone();
                self.config.priority_todo_scan_model = bg_model.clone();
                self.config.priority_todo_scan_effort = bg_effort.clone();

                let _ = self.store.set_meta(
                    META_PROJECT_DIGEST_MODEL,
                    digest_model.as_deref().unwrap_or(MODEL_META_DEFAULT_SENTINEL),
                );
                let _ = self
                    .store
                    .set_meta(META_PROJECT_DIGEST_EFFORT, &digest_effort);
                let _ = self.store.set_meta(
                    META_SUMMARY_MODEL,
                    sess_model.as_deref().unwrap_or(MODEL_META_DEFAULT_SENTINEL),
                );
                let _ = self.store.set_meta(META_SUMMARY_EFFORT, &sess_effort);
                let _ = self.store.set_meta(
                    META_BACKGROUND_MODEL,
                    bg_model.as_deref().unwrap_or(MODEL_META_DEFAULT_SENTINEL),
                );
                let _ = self.store.set_meta(META_BACKGROUND_EFFORT, &bg_effort);
                self.set_banner("已更新模型配置（立即对后续后台摘要、汇总与扫描生效）");
            }
            DaemonCommand::ForceRefreshAllProjectDigests => {
                let window_secs = self.config.project_digest_window_secs as i64;
                let sessions = self.load_enriched_sessions();
                let open_todo_keys = self.open_priority_todo_session_keys();
                let active_projects =
                    collect_overview_digest_projects(&sessions, &open_todo_keys, now, window_secs);
                let count = active_projects.len();
                for pk in active_projects {
                    self.force_digest_projects.insert(pk.clone());
                    self.digest_scheduler.mark_immediate(pk, now);
                }
                self.dispatch_due_project_digests(now, &sessions).await;
                self.set_banner(format!("正在重算 {count} 个活跃项目的白话汇总..."));
            }
            DaemonCommand::ForceRefreshProjectDigest {
                host_id,
                project_name,
            } => {
                let pk = ProjectKey::new(&host_id, &project_name);
                self.force_digest_projects.insert(pk.clone());
                self.digest_scheduler.mark_immediate(pk, now);
                let sessions = self.load_enriched_sessions();
                self.dispatch_due_project_digests(now, &sessions).await;
                self.set_banner(format!("正在刷新项目「{project_name}」汇总..."));
            }
            DaemonCommand::MuteSession {
                host_id,
                thread_id,
                duration_secs,
            } => {
                let _ = self
                    .store
                    .mute_session(&host_id, &thread_id, now + duration_secs);
                self.set_banner("已静音该会话提醒");
            }
            DaemonCommand::MarkSessionDone {
                host_id,
                thread_id,
                forever,
            } => {
                let _ = self
                    .store
                    .suppress_session_followup(&host_id, &thread_id, forever);
                // 若该会话移出「待拍板」导致项目可见会话集变化，排入防抖汇总以同步卡片工作流列表
                if let Ok(Some(sess)) = self.store.get_session(&host_id, &thread_id) {
                    let pk = sess.project_key();
                    self.digest_scheduler.mark_dirty(
                        pk,
                        now_unix_ts(),
                        self.config.project_digest_debounce_secs,
                    );
                }
                self.set_banner("已标记为完成跟进");
            }
            DaemonCommand::DeferSession {
                host_id,
                thread_id,
                resume_at,
                never_remind,
                condition_note,
            } => {
                if let Err(err) = self.store.defer_session(
                    &host_id,
                    &thread_id,
                    resume_at,
                    never_remind,
                    condition_note.as_deref(),
                ) {
                    warn!("暂缓会话写入失败 ({host_id}/{thread_id}): {err}");
                    self.set_banner("暂缓会话失败，请稍后重试");
                } else if let Ok(Some(sess)) = self.store.get_session(&host_id, &thread_id) {
                    let pk = sess.project_key();
                    self.digest_scheduler.mark_dirty(pk, now, 3);
                    let badge = format_defer_badge_zh(&sess, now)
                        .unwrap_or_else(|| "已暂缓".to_string());
                    self.set_banner(format!(
                        "已暂缓「{}」（{}）",
                        truncate_chars(&sess.display_title, 24),
                        badge
                    ));
                    self.mark_progress_coord_dirty(now);
                } else {
                    self.set_banner("已将该会话标记为暂缓");
                    self.mark_progress_coord_dirty(now);
                }
            }
            DaemonCommand::ResumeSession { host_id, thread_id } => {
                if let Err(err) = self.store.resume_session(&host_id, &thread_id) {
                    warn!("恢复暂缓会话失败 ({host_id}/{thread_id}): {err}");
                    self.set_banner("恢复会话失败，请稍后重试");
                } else if let Ok(Some(sess)) = self.store.get_session(&host_id, &thread_id) {
                    let pk = sess.project_key();
                    self.digest_scheduler.mark_dirty(pk, now, 3);
                    self.set_banner(format!(
                        "已将「{}」恢复到一屏总览",
                        truncate_chars(&sess.display_title, 24)
                    ));
                    self.mark_progress_coord_dirty(now);
                } else {
                    self.set_banner("已恢复该会话到一屏总览");
                    self.mark_progress_coord_dirty(now);
                }
            }
            DaemonCommand::RetrySession {
                host_id,
                thread_id,
                compact_first,
            } => {
                // 本地宿主严格只读，不再由 Daemon 写入或抢占 Codex Desktop 的本地线程锁
                if host_id == LOCAL_HOST_ID {
                    self.set_banner(
                        "本地会话已改为只读观测，请直接在 Codex Desktop 或通过 SuperAgent 原生派发继续",
                    );
                    self.publish_snapshot(false);
                    return;
                }
                let client = self
                    .remote_hosts
                    .get(&host_id)
                    .and_then(|rt| rt.client.clone());
                let Some(rpc) = client else {
                    self.set_banner("宿主尚未连接，无法触发重试");
                    self.publish_snapshot(false);
                    return;
                };
                let _ = self.store.delete_recovery(&host_id, &thread_id);
                let tx = self.internal_tx.clone();
                let hid = host_id.clone();
                let tid = thread_id.clone();
                self.set_banner(if compact_first {
                    "正在触发上下文压缩并续跑..."
                } else {
                    "正在触发会话重试续跑..."
                });
                tokio::spawn(async move {
                    let res = if compact_first {
                        trigger_compact_and_continue(&rpc, &tid, "用户手动压缩续跑")
                            .await
                            .map(|_| "已触发上下文压缩并续跑".to_string())
                    } else {
                        trigger_continue_turn(
                            &rpc,
                            &tid,
                            "请检查上轮失败原因并接着继续完成当前任务。",
                        )
                        .await
                        .map(|_| "已触发续跑".to_string())
                    }
                    .map_err(|e| format!("{e:#}"));
                    let _ = tx.send(InternalEvent::RetryFinished {
                        host_id: hid,
                        result: res,
                    });
                });
            }
            DaemonCommand::UpdateTodoState {
                todo_id,
                state,
                snooze_secs,
            } => {
                let snoozed_until = snooze_secs.map(|s| now + s);
                let _ = self
                    .store
                    .update_priority_todo_state(&todo_id, &state, snoozed_until);
                // TODO 状态变更后标记对应项目防抖重算
                if let Ok(todos) = self.store.list_priority_todos(None) {
                    if let Some(todo) = todos.iter().find(|t| t.todo_id == todo_id) {
                        if let Ok(Some(sess)) =
                            self.store.get_session(&todo.host_id, &todo.source_thread_id)
                        {
                            self.digest_scheduler.mark_dirty(
                                sess.project_key(),
                                now,
                                self.config.project_digest_debounce_secs,
                            );
                        }
                    }
                }
                self.set_banner("已更新 TODO 状态");
            }
            DaemonCommand::KeepFocusHigh { focus_id } => {
                let _ = self
                    .store
                    .keep_priority_focus_high(&focus_id, self.config.priority_fadeout_cooldown_secs);
                self.set_banner("已保持高优（7 天内不再提示淡出）");
            }
            DaemonCommand::DowngradeFocus { focus_id } => {
                let _ = self.store.set_priority_focus_state(&focus_id, "downgraded");
                self.set_banner("已将该高优主题淡出");
            }
            DaemonCommand::CreatePriorityFocus {
                name,
                description,
                scope,
                projects,
                keywords,
            } => {
                self.save_new_priority_focus(ParsedFocusCreate {
                    name,
                    description,
                    scope,
                    projects,
                    keywords,
                });
                self.set_banner("已创建高优主题");
            }
            DaemonCommand::EnsureSuperAgentThread { open_after } => {
                self.spawn_ensure_superagent_thread(open_after);
                self.set_banner("正在准备并置顶 Codex Desktop SuperAgent 会话...");
            }
            DaemonCommand::DeleteSchedule { schedule_id } => {
                let _ = self.store.delete_scheduled_task(&schedule_id);
                self.set_banner("已删除定时任务");
            }
            DaemonCommand::ImportLegacyFromDevbox {
                ssh_alias,
                target_host_id,
            } => {
                let store = self.store.clone();
                let tx = self.internal_tx.clone();
                self.set_banner(format!("正在从 {ssh_alias} 导入旧版高优主题与 TODO..."));
                tokio::spawn(async move {
                    let res = import_legacy_sqlite_from_ssh(&ssh_alias, &target_host_id, &store)
                        .await
                        .map_err(|e| format!("{e:#}"));
                    let _ = tx.send(InternalEvent::LegacyImportFinished { result: res });
                });
            }
            DaemonCommand::SetSessionProject {
                host_id,
                thread_id,
                project_name,
                project_host_id,
            } => {
                let clean_name = project_name.trim();
                if clean_name.is_empty() {
                    self.set_banner("项目/专题名称不能为空");
                } else {
                    match self.store.set_manual_project_assignment(
                        &host_id,
                        &thread_id,
                        clean_name,
                        project_host_id.as_deref(),
                    ) {
                        Ok(Some((old_pk, new_pk))) => {
                            if old_pk != new_pk {
                                self.digest_scheduler.mark_dirty(old_pk, now, 3);
                            }
                            self.digest_scheduler.mark_dirty(new_pk, now, 3);
                            let _ = self.store.prune_orphan_project_digests();
                            self.set_banner(format!(
                                "已将会话归属锁定到「{}」",
                                truncate_chars(clean_name, 24)
                            ));
                        }
                        Ok(None) => self.set_banner("未找到目标会话，归属未修改"),
                        Err(err) => {
                            warn!("手动锁定会话归属失败 ({host_id}/{thread_id}): {err}");
                            self.set_banner("修改会话归属失败，请稍后重试");
                        }
                    }
                }
            }
            DaemonCommand::ResetSessionProject { host_id, thread_id } => {
                match self.store.get_session(&host_id, &thread_id) {
                    Ok(Some(sess)) => {
                        let labels = self.discovery.workspace_labels_for_host(&host_id);
                        let explicit = self
                            .discovery
                            .explicit_project_for_thread(&host_id, &thread_id);
                        let (inferred_name, inferred_host, inferred_source) =
                            infer_project_assignment(sess.cwd.as_deref(), &labels, explicit);
                        match self.store.reset_session_project_to_auto(
                            &host_id,
                            &thread_id,
                            &inferred_name,
                            inferred_host.as_deref(),
                            inferred_source,
                        ) {
                            Ok(Some((old_pk, new_pk))) => {
                                if old_pk != new_pk {
                                    self.digest_scheduler.mark_dirty(old_pk, now, 3);
                                }
                                self.digest_scheduler.mark_dirty(new_pk, now, 3);
                                let _ = self.store.prune_orphan_project_digests();
                                if inferred_source == "unattached" {
                                    self.classify_cooldown_until = 0;
                                    let sessions = self.load_enriched_sessions();
                                    self.dispatch_due_project_classifications(now, &sessions).await;
                                }
                                self.set_banner("已解除锁定并恢复自动归属识别");
                            }
                            Ok(None) => self.set_banner("未找到目标会话"),
                            Err(err) => {
                                warn!("恢复自动归属失败 ({host_id}/{thread_id}): {err}");
                                self.set_banner("恢复自动归属失败，请稍后重试");
                            }
                        }
                    }
                    _ => self.set_banner("未找到目标会话"),
                }
            }
            DaemonCommand::AnswerSecretaryQuestion {
                question_id,
                answer_text,
                save_as_preference,
                pref_category,
                scope_project,
                action_kind,
                action_payload,
            } => {
                self.handle_answer_secretary_question(
                    &question_id,
                    &answer_text,
                    save_as_preference,
                    pref_category,
                    scope_project,
                    action_kind,
                    action_payload,
                    now,
                )
                .await;
            }
            DaemonCommand::DismissSecretaryQuestion { question_id } => {
                if let Err(err) = self.store.dismiss_secretary_question(&question_id) {
                    warn!("忽略秘书确认失败 ({question_id}): {err}");
                } else {
                    self.set_banner("已忽略该秘书确认（同类问题将进入静默冷却）");
                }
            }
            DaemonCommand::SnoozeSecretaryQuestion {
                question_id,
                duration_secs,
            } => {
                let secs = duration_secs.unwrap_or(SECRETARY_SNOOZE_DEFAULT_SECS).max(3600);
                if let Err(err) = self
                    .store
                    .snooze_secretary_question(&question_id, now + secs)
                {
                    warn!("暂缓秘书确认失败 ({question_id}): {err}");
                } else {
                    self.set_banner("已延后该秘书确认（到期后静默浮出）");
                }
            }
            DaemonCommand::SaveSecretaryPreference {
                scope_project,
                category,
                rule_text,
                source,
                refresh_project,
            } => {
                self.handle_save_secretary_preference(
                    scope_project.as_deref(),
                    category,
                    &rule_text,
                    &source,
                    refresh_project,
                    now,
                )
                .await;
            }
            DaemonCommand::DeleteSecretaryPreference { pref_id } => {
                if let Err(err) = self.store.delete_secretary_preference(&pref_id) {
                    warn!("删除秘书偏好失败 ({pref_id}): {err}");
                    self.set_banner("删除秘书偏好失败，请稍后重试");
                } else {
                    self.schedule_initial_missing_digests();
                    self.set_banner("已删除秘书偏好，受影响项目汇总将自动刷新");
                }
            }
            DaemonCommand::ClearDismissedSecretaryQuestions => {
                match self.store.clear_dismissed_secretary_questions() {
                    Ok(n) => self.set_banner(format!("已清空 {n} 条忽略冷却记录")),
                    Err(err) => warn!("清空秘书确认冷却记录失败: {err}"),
                }
            }
            DaemonCommand::ApplyProgressSuggestion {
                suggestion_id,
                selected_targets,
                resume_at,
                never_remind,
                condition_note,
            } => {
                if selected_targets.is_empty() {
                    self.set_banner("请至少勾选 1 条会话后再执行");
                } else if let Ok(Some(sug)) = self.store.get_progress_suggestion(&suggestion_id) {
                    let affected_projects = self.collect_project_keys_for_targets(&selected_targets);
                    match sug.kind {
                        ProgressSuggestionKind::BatchDefer => {
                            let effective_resume = if never_remind { None } else { resume_at };
                            let note = condition_note
                                .as_deref()
                                .map(str::trim)
                                .filter(|s| !s.is_empty());
                            match self.store.batch_defer_sessions(
                                &selected_targets,
                                effective_resume,
                                never_remind,
                                note,
                            ) {
                                Ok(cnt) => {
                                    let _ = self
                                        .store
                                        .mark_progress_suggestion_applied(&suggestion_id);
                                    for pk in affected_projects {
                                        self.digest_scheduler.mark_dirty(pk, now, 3);
                                    }
                                    self.mark_progress_coord_dirty(now);
                                    self.set_banner(format!(
                                        "已批量暂缓 {cnt} 条会话（到期或有新进展自动恢复）"
                                    ));
                                }
                                Err(err) => {
                                    warn!("批量暂缓执行失败 ({suggestion_id}): {err}");
                                    self.set_banner("批量暂缓执行失败，请稍后重试");
                                }
                            }
                        }
                        ProgressSuggestionKind::CrossSessionComplete => {
                            match self.store.batch_mark_sessions_done(&selected_targets) {
                                Ok(cnt) => {
                                    let _ = self
                                        .store
                                        .mark_progress_suggestion_applied(&suggestion_id);
                                    for pk in affected_projects {
                                        self.digest_scheduler.mark_dirty(pk, now, 3);
                                    }
                                    self.mark_progress_coord_dirty(now);
                                    self.set_banner(format!(
                                        "已批量标记 {cnt} 条会话为已完成跟进"
                                    ));
                                }
                                Err(err) => {
                                    warn!("批量收尾执行失败 ({suggestion_id}): {err}");
                                    self.set_banner("批量标记完成失败，请稍后重试");
                                }
                            }
                        }
                    }
                    let refreshed = self.load_enriched_sessions();
                    let _ = self.store.prune_stale_progress_suggestions(&refreshed, now);
                } else {
                    self.set_banner("该进度建议已过期或不存在");
                }
            }
            DaemonCommand::DismissProgressSuggestion { suggestion_id } => {
                if let Err(err) = self.store.dismiss_progress_suggestion(&suggestion_id) {
                    warn!("忽略进度建议失败 ({suggestion_id}): {err}");
                    self.set_banner("忽略进度建议失败");
                } else {
                    self.set_banner("已忽略该进度建议（72 小时内不再重复提示）");
                }
            }
            DaemonCommand::Shutdown => {}
        }
        self.publish_snapshot(false);
    }

    /// 异步确保 Codex Desktop 中已创建并置顶 `SuperAgent` 线程（非阻塞，不卡主循环）。
    ///
    /// 常规重启直接走 SQLite 只读快路径，零 `codex app-server` 子进程启动；仅首次初始化或置顶线程失效时才临时拉起并用完即关。
    fn spawn_ensure_superagent_thread(&mut self, open_after: bool) {
        if self.superagent_ensure_in_flight && !open_after {
            return;
        }
        self.superagent_ensure_in_flight = true;
        let store = self.store.clone();
        let cfg = self.config.clone();
        let codex_default_model = self.codex_models.default_model.clone();
        let tx = self.internal_tx.clone();

        tokio::spawn(async move {
            if let Err(err) = install_superagent_workspace(&cfg) {
                warn!("同步 SuperAgent 工作区配置失败: {err:#}");
            }
            if let Some(tid) =
                check_existing_pinned_superagent_thread_readonly(&store, &cfg.codex_home)
            {
                let _ = tx.send(InternalEvent::SuperAgentThreadEnsured {
                    open_after,
                    result: Ok(tid),
                });
                return;
            }
            let bin = resolve_codex_binary();
            let res = match RpcClient::spawn_local_stdio(&bin, "codex-router-superagent").await {
                Ok(c) => {
                    let out = ensure_and_pin_superagent_thread(
                        &c,
                        &store,
                        &cfg,
                        codex_default_model.as_deref(),
                    )
                    .await
                    .map_err(|e| format!("{e:#}"));
                    // 一次性初始化后无条件关闭临时子进程，绝不在本机常驻占用本地线程锁
                    c.close().await;
                    out
                }
                Err(err) => Err(format!("{err:#}")),
            };
            let _ = tx.send(InternalEvent::SuperAgentThreadEnsured {
                open_after,
                result: res,
            });
        });
    }

    /// 消费后台异步子任务回传的事件并刷新全局状态快照。
    async fn handle_internal_event(&mut self, evt: InternalEvent) {
        let now = now_unix_ts();
        match evt {
            InternalEvent::LocalPollDone { now: poll_now, result } => {
                self.local_polling = false;
                match result {
                    Ok(sessions) => {
                        let mut live_ids = Vec::with_capacity(sessions.len());
                        let mut prepared = Vec::with_capacity(sessions.len());
                        for mut sess in sessions {
                            live_ids.push(sess.thread_id.clone());
                            let key = sess.key();
                            self.live_subagents.insert(key, sess.subagents.clone());
                            apply_active_subagent_activity(&mut sess);
                            prepared.push(sess);
                        }
                        if let Err(err) = self.store.upsert_session_facts_batch(&prepared) {
                            warn!("批量写入本地会话事实失败: {err}");
                        }
                        let _ = self
                            .store
                            .prune_missing_sessions_for_host(LOCAL_HOST_ID, &live_ids);
                        let _ = self.store.prune_orphan_project_digests();
                        self.local_last_sync_at = Some(poll_now);
                        let enriched = self.load_enriched_sessions();
                        self.schedule_initial_missing_digests_with_sessions(&enriched);
                        self.publish_snapshot_with_sessions(enriched, false);
                        return;
                    }
                    Err(err) => {
                        warn!("扫描本地 state_5.sqlite 失败: {err}");
                        return;
                    }
                }
            }
            InternalEvent::RemoteConnectResult { host_id, result } => {
                let mut connected_client = None;
                if let Some(rt) = self.remote_hosts.get_mut(&host_id) {
                    rt.connecting = false;
                    match result {
                        Ok(client) => {
                            info!("远端 SSH 宿主已连接: {} ({})", rt.display_name, host_id);
                            rt.state = HostConnectionState::Connected;
                            rt.backoff_secs = 5;
                            rt.client = Some(client.clone());
                            rt.synced_since_connect = false;
                            connected_client = Some(client);
                        }
                        Err(err) => {
                            let kind = classify_ssh_disconnect(&err);
                            rt.state = match kind {
                                TransportErrorKind::AuthExpired(detail) => {
                                    HostConnectionState::AuthExpired(detail)
                                }
                                TransportErrorKind::Disconnected(detail) => {
                                    HostConnectionState::Disconnected(detail)
                                }
                            };
                            rt.backoff_secs = (rt.backoff_secs * 2).min(60);
                            warn!("远端宿主连接失败 ({host_id}): {err}");
                        }
                    }
                }
                // 连接成功后立刻启动实时通知监听并执行首轮对账
                if let Some(client) = connected_client {
                    let tx = self.internal_tx.clone();
                    let hid = host_id.clone();
                    let mut rx = client.subscribe_notifications();
                    tokio::spawn(async move {
                        let mut last_emit = std::time::Instant::now() - Duration::from_secs(10);
                        loop {
                            match rx.recv().await {
                                Ok(notif) => {
                                    let method =
                                        notif.get("method").and_then(|v| v.as_str()).unwrap_or("");
                                    let interesting = matches!(
                                        method,
                                        "turn/started"
                                            | "turn/completed"
                                            | "thread/status/changed"
                                            | "thread/name/updated"
                                            | "thread/archived"
                                            | "item/completed"
                                    );
                                    if interesting && last_emit.elapsed() >= Duration::from_secs(2)
                                    {
                                        last_emit = std::time::Instant::now();
                                        let _ = tx.send(InternalEvent::RemoteNotificationTick {
                                            host_id: hid.clone(),
                                        });
                                    }
                                }
                                Err(broadcast::error::RecvError::Lagged(_)) => continue,
                                Err(broadcast::error::RecvError::Closed) => break,
                            }
                        }
                    });
                    self.trigger_remote_reconcile(&host_id);
                }
            }
            InternalEvent::RemoteNotificationTick { host_id } => {
                self.trigger_remote_reconcile(&host_id);
                return;
            }
            InternalEvent::RemoteReconcileDone { host_id, result } => {
                let mut reconciled_ok = false;
                if let Some(rt) = self.remote_hosts.get_mut(&host_id) {
                    rt.reconciling = false;
                    match result {
                        Ok(sessions) => {
                            rt.last_sync_at = Some(now);
                            rt.synced_since_connect = true;
                            rt.state = HostConnectionState::Connected;
                            let mut live_ids = Vec::with_capacity(sessions.len());
                            let mut prepared = Vec::with_capacity(sessions.len());
                            for mut sess in sessions {
                                live_ids.push(sess.thread_id.clone());
                                self.live_subagents.insert(sess.key(), sess.subagents.clone());
                                apply_active_subagent_activity(&mut sess);
                                prepared.push(sess);
                            }
                            if let Err(err) = self.store.upsert_session_facts_batch(&prepared) {
                                warn!("批量写入远端会话事实失败 ({host_id}): {err}");
                            }
                            let _ = self.store.prune_missing_sessions_for_host(&host_id, &live_ids);
                            let _ = self.store.prune_orphan_project_digests();
                            reconciled_ok = true;
                        }
                        Err(err) => {
                            warn!("远端对账失败 ({host_id}): {err}");
                            if let Some(c) = &rt.client {
                                if !c.is_connected() {
                                    rt.client = None;
                                    rt.synced_since_connect = false;
                                    rt.state = HostConnectionState::Disconnected(
                                        "连接中断，等待重连".to_string(),
                                    );
                                }
                            }
                        }
                    }
                }
                if reconciled_ok {
                    let enriched = self.load_enriched_sessions();
                    self.schedule_initial_missing_digests_with_sessions(&enriched);
                    self.publish_snapshot_with_sessions(enriched, false);
                    return;
                }
            }
            InternalEvent::LivingSummaryDone {
                key,
                project_key,
                result,
            } => {
                self.summary_in_flight.remove(&key);
                match result {
                    Ok(out) => {
                        self.summary_failure_cooldowns.remove(&key);
                        let title_opt = (!out.recommended_title.trim().is_empty())
                            .then_some(out.recommended_title.as_str());
                        if let Err(err) = self.store.save_session_summary(
                            &key.host_id,
                            &key.thread_id,
                            &out.summary,
                            title_opt,
                        ) {
                            warn!("写回 Living Summary 失败: {err}");
                        } else {
                            // 事件驱动 + 60 秒防抖合并刷新所属项目汇总
                            self.digest_scheduler.mark_dirty(
                                project_key.clone(),
                                now,
                                self.config.project_digest_debounce_secs,
                            );
                            self.mark_progress_coord_dirty(now);
                            // 仅当模型对 followup 状态明显拿不准且给出了具体可复用疑问时，尝试低打扰入队「秘书确认」
                            if out.followup_confidence.eq_ignore_ascii_case("low")
                                && !out.followup_question.trim().is_empty()
                            {
                                if let Ok(Some(sess)) =
                                    self.store.get_session(&key.host_id, &key.thread_id)
                                {
                                    if !is_session_deferred(&sess, now)
                                        && now.saturating_sub(sess.last_activity_at) <= 72 * 3600
                                    {
                                        let current_guess = match out
                                            .summary
                                            .followup_status
                                            .as_deref()
                                            .unwrap_or("completed")
                                        {
                                            "awaiting_user" => "暂按「待你拍板」展示，方便你及时验收",
                                            "waiting_external" => "暂按「等外部结果」处理，不弹待办",
                                            _ => "暂按「本轮已收尾」处理，不打扰你",
                                        };
                                        self.maybe_enqueue_followup_question(
                                            &sess,
                                            &out.followup_question,
                                            current_guess,
                                            now,
                                        );
                                    }
                                }
                            }
                        }
                    }
                    Err(err) => {
                        self.summary_failure_cooldowns
                            .insert(key.clone(), now + SUMMARY_FAILURE_COOLDOWN_SECS);
                        warn!(
                            "Living Summary 生成失败 ({key})，{}s 后重试: {err}",
                            SUMMARY_FAILURE_COOLDOWN_SECS
                        );
                    }
                }
                self.maybe_recycle_ephemeral_rpc().await;
            }
            InternalEvent::ProjectDigestDone {
                project_key,
                fingerprint,
                active_session_count,
                result,
            } => {
                self.digest_scheduler.mark_finished(&project_key);
                match result {
                    Ok(out) => {
                        let sec_q = out.secretary_question;
                        let digest = ProjectDigest {
                            host_id: project_key.host_id.clone(),
                            project_name: project_key.project_name.clone(),
                            progress_summary: out.progress_summary,
                            workstreams: out.workstreams,
                            key_todos: out.key_todos,
                            source_fingerprint: fingerprint,
                            updated_at: now,
                            is_refreshing: false,
                        };
                        if let Err(err) = self.store.upsert_project_digest(&digest) {
                            warn!("写入项目汇总失败: {err}");
                        }
                        if active_session_count >= 2 {
                            if let Some(prop) = sec_q {
                                self.maybe_enqueue_digest_question(&project_key, prop, now);
                            }
                        }
                    }
                    Err(err) => {
                        warn!(
                            "项目汇总生成失败 ({}/{}): {err}",
                            project_key.host_id, project_key.project_name
                        );
                    }
                }
                self.maybe_recycle_ephemeral_rpc().await;
            }
            InternalEvent::ProjectClassifyDone {
                fingerprints,
                result,
            } => {
                self.classify_in_flight = false;
                match result {
                    Ok(assignments) => {
                        let mut dirty_pks: HashSet<ProjectKey> = HashSet::new();
                        for assign in assignments {
                            let skey = SessionKey::new(&assign.host_id, &assign.thread_id);
                            let fp = fingerprints.get(&skey).map(String::as_str).unwrap_or("");
                            match self.store.apply_auto_project_assignment(
                                &assign.host_id,
                                &assign.thread_id,
                                &assign.project_name,
                                assign.project_host_id.as_deref(),
                                fp,
                            ) {
                                Ok(Some((old_pk, new_pk))) => {
                                    if old_pk != new_pk {
                                        dirty_pks.insert(old_pk);
                                        dirty_pks.insert(new_pk);
                                    }
                                    if assign.confidence.eq_ignore_ascii_case("low") {
                                        self.maybe_enqueue_classify_question(&assign, now);
                                    }
                                }
                                Ok(None) => {}
                                Err(err) => {
                                    warn!(
                                        "写回会话语义归类失败 ({}/{}): {err}",
                                        assign.host_id, assign.thread_id
                                    );
                                }
                            }
                        }
                        for pk in dirty_pks {
                            self.digest_scheduler.mark_dirty(pk, now, 3);
                        }
                        let _ = self.store.prune_orphan_project_digests();
                        self.schedule_initial_missing_digests();
                    }
                    Err(err) => {
                        warn!("未归属会话批量语义归类失败: {err}");
                        self.classify_cooldown_until = now + 60;
                    }
                }
                self.maybe_recycle_ephemeral_rpc().await;
            }
            InternalEvent::ProgressCoordinationDone {
                fingerprint,
                result,
            } => {
                self.progress_coord_in_flight = false;
                match result {
                    Ok(out) => {
                        self.progress_coord_last_fp = Some(fingerprint);
                        self.progress_coord_cooldown_until = 0;
                        let pacing = out.pacing_summary.trim();
                        if !pacing.is_empty() {
                            let _ = self.store.set_meta(META_PACING_SUMMARY, pacing);
                            let _ = self
                                .store
                                .set_meta(META_PACING_UPDATED_AT, &now.to_string());
                        }
                        let mut created = 0usize;
                        for sug in out.suggestions {
                            if self
                                .store
                                .can_create_progress_suggestion(&sug.dedup_key, now)
                                .unwrap_or(false)
                            {
                                if let Err(err) = self.store.upsert_progress_suggestion(&sug) {
                                    warn!("写入跨会话进度建议失败: {err}");
                                } else {
                                    created += 1;
                                }
                            }
                        }
                        if created > 0 {
                            info!("跨会话进度统筹新增 {created} 条确认式进度建议卡（不弹系统通知）");
                        }
                    }
                    Err(err) => {
                        self.progress_coord_cooldown_until =
                            now + PROGRESS_COORD_FAILURE_COOLDOWN_SECS;
                        warn!(
                            "跨会话进度统筹失败，{}s 后重试: {err}",
                            PROGRESS_COORD_FAILURE_COOLDOWN_SECS
                        );
                    }
                }
                self.maybe_recycle_ephemeral_rpc().await;
            }
            InternalEvent::PriorityJudgeDone { focus_id, entries } => {
                self.focus_judge_in_flight.remove(&focus_id);
                if !entries.is_empty() {
                    let _ = self.store.upsert_priority_match_cache(&entries);
                }
                self.maybe_recycle_ephemeral_rpc().await;
            }
            InternalEvent::PriorityTodoScanDone { focus_id, result } => {
                self.focus_scan_in_flight.remove(&focus_id);
                if let Ok(mut focuses) = self.store.list_priority_focuses(false) {
                    if let Some(focus) = focuses.iter_mut().find(|f| f.focus_id == focus_id) {
                        focus.last_todo_scan_at = Some(now);
                        focus.initial_scan_done = true;
                        focus.updated_at = now;
                        let _ = self.store.upsert_priority_focus(focus);
                    }
                }
                match result {
                    Ok(out) => {
                        for resolved_id in out.resolved_todo_ids {
                            let _ = self
                                .store
                                .update_priority_todo_state(&resolved_id, "done", None);
                        }
                        let sessions = self.load_enriched_sessions();
                        let mut created_count = 0usize;
                        for prop in out.new_todos {
                            let src = sessions
                                .iter()
                                .find(|s| s.thread_id == prop.source_thread_id);
                            let host_id = src
                                .map(|s| s.host_id.clone())
                                .unwrap_or_else(|| LOCAL_HOST_ID.to_string());
                            let fp = format!(
                                "{}:{}:{}",
                                focus_id,
                                prop.source_thread_id,
                                prop.title.to_ascii_lowercase()
                            );
                            let todo = PriorityTodo {
                                todo_id: format!(
                                    "todo_{}",
                                    &Uuid::new_v4().simple().to_string()[..10]
                                ),
                                focus_id: focus_id.clone(),
                                host_id: host_id.clone(),
                                source_thread_id: prop.source_thread_id.clone(),
                                related_thread_ids: Vec::new(),
                                title: prop.title,
                                action_prompt: prop.action_prompt,
                                evidence: prop.evidence,
                                fingerprint: fp,
                                state: "proposed".to_string(),
                                snoozed_until: None,
                                prompted_at: Some(now),
                                resolved_at: None,
                                source_turn_id: src.and_then(|s| s.latest_turn_id.clone()),
                                created_at: now,
                                updated_at: now,
                            };
                            if self.store.create_priority_todo(&todo).unwrap_or(false) {
                                created_count += 1;
                                if let Some(s) = src {
                                    self.digest_scheduler.mark_dirty(
                                        s.project_key(),
                                        now,
                                        self.config.project_digest_debounce_secs,
                                    );
                                }
                            }
                        }
                        if created_count > 0
                            && self.notification_prefs.todo_and_fadeout
                            && !is_now_quiet_hours(self.config.quiet_hours)
                        {
                            let _ = self.notification_tx.send(NotificationEvent {
                                notification_id: format!(
                                    "ntf_{}",
                                    &Uuid::new_v4().simple().to_string()[..10]
                                ),
                                title: format!("发现 {created_count} 条高优 TODO"),
                                subtitle: "深度扫描建议".to_string(),
                                body: "点击进入「待我处理」一键派发或暂缓处理。".to_string(),
                                tier: router_core::models::AttentionTier::Amber,
                                target_kind: "attention".to_string(),
                                target_host_id: None,
                                target_project_name: None,
                                target_thread_id: None,
                            });
                        }
                    }
                    Err(err) => {
                        warn!("高优深度 TODO 扫描失败 ({focus_id}): {err}");
                    }
                }
                self.maybe_recycle_ephemeral_rpc().await;
            }
            InternalEvent::SuperAgentThreadEnsured { open_after, result } => {
                self.superagent_ensure_in_flight = false;
                match result {
                    Ok(thread_id) => {
                        info!("SuperAgent 置顶线程已就绪: {thread_id}");
                        if open_after {
                            let url = build_codex_deep_link(LOCAL_HOST_ID, &thread_id);
                            let _ = std::process::Command::new("open").arg(&url).spawn();
                            self.set_banner("已在 Codex Desktop 打开置顶 SuperAgent 会话");
                        }
                    }
                    Err(err) => {
                        warn!("确保 SuperAgent 置顶线程失败: {err}");
                        if open_after {
                            self.set_banner(format!("打开 SuperAgent 失败：{err}"));
                        }
                    }
                }
            }
            InternalEvent::RetryFinished {
                host_id,
                result,
            } => match result {
                Ok(msg) => {
                    self.set_banner(msg);
                    if host_id == LOCAL_HOST_ID {
                        self.trigger_local_poll();
                    } else {
                        self.trigger_remote_reconcile(&host_id);
                    }
                }
                Err(err) => {
                    self.set_banner(format!("重试失败：{err}"));
                }
            },
            InternalEvent::LegacyImportFinished { result } => match result {
                Ok(rep) => {
                    self.set_banner(format!(
                        "导入完成：{} 个高优主题、{} 条 TODO、{} 条匹配缓存、{} 条定时任务",
                        rep.focuses_imported,
                        rep.todos_imported,
                        rep.match_cache_imported,
                        rep.schedules_imported
                    ));
                }
                Err(err) => {
                    self.set_banner(format!("旧库导入失败：{err}"));
                }
            },
            InternalEvent::IpcRequest(req) => {
                self.handle_ipc_request(req).await;
                return;
            }
        }
        self.publish_snapshot(false);
    }

    /// 新建并落盘一条高优主题。
    fn save_new_priority_focus(&self, fc: ParsedFocusCreate) -> PriorityFocus {
        let now = now_unix_ts();
        let focus = PriorityFocus {
            focus_id: format!("focus_{}", &Uuid::new_v4().simple().to_string()[..10]),
            name: fc.name,
            description: fc.description,
            scope: fc.scope,
            projects: fc.projects,
            keywords: fc.keywords,
            pinned_thread_ids: Vec::new(),
            excluded_thread_ids: Vec::new(),
            state: "active".to_string(),
            last_user_engagement_at: now,
            initial_scan_done: false,
            last_todo_scan_at: None,
            scan_cursors: Default::default(),
            fadeout_candidate_since: None,
            fadeout_prompted_at: None,
            fadeout_cooldown_until: None,
            created_at: now,
            updated_at: now,
            matched_session_count: 0,
            open_todo_count: 0,
        };
        let _ = self.store.upsert_priority_focus(&focus);
        focus
    }

    /// 统一分发来自本地 stdio MCP 进程 (`codex-router-cli mcp`) 的 Unix Socket IPC 请求。
    ///
    /// 轻量读写在事件循环内即时完成并回包；涉及远端 RPC 的耗时动作（远端异常重试）
    /// 均异步 `tokio::spawn` 执行后直接回传 `reply_tx`，绝不阻塞 Daemon 主循环或前端快照更新。
    async fn handle_ipc_request(&mut self, req: IpcIncomingRequest) {
        let now = now_unix_ts();
        let IpcIncomingRequest {
            method,
            params,
            reply_tx,
        } = req;

        match method.as_str() {
            "ping" => {
                let snap = self.snapshot_tx.borrow().clone();
                let (red, amber) = snap.attention_counts();
                let _ = reply_tx.send(Ok(json!({
                    "ok": true,
                    "socket_path": self.config.ipc_socket_path.to_string_lossy(),
                    "superagent_thread_id": snap.router_thread_id,
                    "host_count": snap.hosts.len(),
                    "session_count": snap.sessions.len(),
                    "attention_counts": { "red": red, "amber": amber },
                })));
            }
            "sessions_list" => {
                let res = self.ipc_handle_sessions_list(&params, now);
                let _ = reply_tx.send(res);
            }
            "session_detail" => {
                let res = self.ipc_handle_session_detail(&params, now);
                let _ = reply_tx.send(res);
            }
            "priorities_control" => {
                let (res, mutated) = self.ipc_handle_priorities_control(&params, now);
                if mutated {
                    self.publish_snapshot(false);
                }
                let _ = reply_tx.send(res);
            }
            "alerts_control" => {
                self.ipc_handle_alerts_control(params, reply_tx, now).await;
            }
            "open_app" => {
                let target_kind = params
                    .get("target_kind")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .unwrap_or("overview")
                    .to_string();
                let host_id = params
                    .get("host_id")
                    .and_then(Value::as_str)
                    .and_then(|raw| self.resolve_host_id_param(Some(raw)));
                let project_name = params
                    .get("project_name")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(String::from);
                let thread_id = params
                    .get("thread_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(String::from);
                let act = AppActivationRequest {
                    target_kind: target_kind.clone(),
                    host_id,
                    project_name,
                    thread_id,
                };
                let receivers = self.app_activation_tx.send(act).unwrap_or(0);
                let _ = reply_tx.send(Ok(json!({
                    "ok": true,
                    "target_kind": target_kind,
                    "delivered_receivers": receivers,
                    "message": "已在 Codex Router 中打开并定位目标视图",
                })));
            }
            other => {
                let _ = reply_tx.send(Err(format!("未知 Daemon IPC 方法: {other}")));
            }
        }
    }

    /// 将用户或模型传入的宿主简称（如 `"local"` / `"devbox"`）或完整 `host_id` 解析为规范宿主 ID。
    fn resolve_host_id_param(&self, raw: Option<&str>) -> Option<String> {
        let text = raw?.trim();
        if text.is_empty() {
            return None;
        }
        if text.eq_ignore_ascii_case(LOCAL_HOST_ID) || text == "本机" || text == "本地" {
            return Some(LOCAL_HOST_ID.to_string());
        }
        if self.remote_hosts.contains_key(text) {
            return Some(text.to_string());
        }
        let lower = text.to_ascii_lowercase();
        for (hid, rt) in &self.remote_hosts {
            if rt.display_name.to_ascii_lowercase() == lower
                || rt.ssh_alias.to_ascii_lowercase() == lower
                || hid.to_ascii_lowercase().ends_with(&format!(":{lower}"))
            {
                return Some(hid.clone());
            }
        }
        Some(text.to_string())
    }

    /// 将规范 `host_id` 映射为简洁面向用户的宿主简称（如 `local` / `devbox`）。
    fn host_display_name_for(&self, host_id: &str) -> String {
        if host_id == LOCAL_HOST_ID {
            return LOCAL_HOST_ID.to_string();
        }
        if let Some(rt) = self.remote_hosts.get(host_id) {
            return rt.display_name.clone();
        }
        host_id
            .rsplit(':')
            .next()
            .filter(|s| !s.is_empty())
            .unwrap_or(host_id)
            .to_string()
    }

    /// 根据完整 `thread_id` 或唯一前缀定位纳管会话，支持可选宿主过滤。
    fn find_session_for_ipc<'a>(
        &self,
        sessions: &'a [SessionRecord],
        thread_id: &str,
        host_filter: Option<&str>,
    ) -> Result<&'a SessionRecord, String> {
        let needle = thread_id.trim();
        if needle.is_empty() {
            return Err("缺少有效的 thread_id".to_string());
        }
        let resolved_host = self.resolve_host_id_param(host_filter);
        if let Some(exact) = sessions.iter().find(|s| {
            s.thread_id == needle
                && resolved_host
                    .as_deref()
                    .map(|h| s.host_id == h)
                    .unwrap_or(true)
        }) {
            return Ok(exact);
        }
        if needle.len() >= 6 {
            let matches: Vec<&SessionRecord> = sessions
                .iter()
                .filter(|s| {
                    s.thread_id.starts_with(needle)
                        && resolved_host
                            .as_deref()
                            .map(|h| s.host_id == h)
                            .unwrap_or(true)
                })
                .collect();
            if matches.len() == 1 {
                return Ok(matches[0]);
            }
            if matches.len() > 1 {
                return Err(format!(
                    "thread_id 前缀 `{needle}` 命中了 {} 条会话，请提供完整 thread_id",
                    matches.len()
                ));
            }
        }
        Err(format!("未找到对应会话: {needle}"))
    }

    /// 收集一批 `(host_id, thread_id)` 对应的项目键，用于在批量操作后触发受影响项目摘要立即刷新。
    fn collect_project_keys_for_targets(&self, targets: &[(String, String)]) -> HashSet<ProjectKey> {
        let mut keys = HashSet::new();
        for (host_id, thread_id) in targets {
            if let Ok(Some(sess)) = self.store.get_session(host_id, thread_id) {
                keys.insert(sess.project_key());
            }
        }
        keys
    }

    /// 解析 MCP 批量接口的 `targets`（对象数组）或 `thread_ids`（字符串数组）参数为去重后的会话列表。
    fn resolve_ipc_batch_targets(
        &self,
        params: &Value,
        sessions: &[SessionRecord],
    ) -> Result<Vec<SessionRecord>, String> {
        let default_host = params
            .get("host_id")
            .or_else(|| params.get("host"))
            .and_then(Value::as_str);
        let mut resolved = Vec::new();
        let mut seen = HashSet::new();
        if let Some(arr) = params.get("targets").and_then(Value::as_array) {
            for item in arr {
                let tid = item
                    .get("thread_id")
                    .and_then(Value::as_str)
                    .or_else(|| item.as_str())
                    .unwrap_or("");
                let host_raw = item
                    .get("host_id")
                    .or_else(|| item.get("host"))
                    .and_then(Value::as_str)
                    .or(default_host);
                let sess = self.find_session_for_ipc(sessions, tid, host_raw)?;
                if seen.insert(sess.key()) {
                    resolved.push(sess.clone());
                }
            }
        } else if let Some(arr) = params.get("thread_ids").and_then(Value::as_array) {
            for item in arr {
                let tid = item.as_str().unwrap_or("");
                let sess = self.find_session_for_ipc(sessions, tid, default_host)?;
                if seen.insert(sess.key()) {
                    resolved.push(sess.clone());
                }
            }
        }
        if resolved.is_empty() {
            return Err("请提供非空的 targets 或 thread_ids 列表".to_string());
        }
        Ok(resolved)
    }

    /// IPC `sessions_list`：返回全局活跃项目、宿主状态与按条件过滤后的会话列表。
    fn ipc_handle_sessions_list(&self, params: &Value, now: i64) -> Result<Value, String> {
        let sessions = self.load_enriched_sessions();
        let digests = self.store.list_project_digests().unwrap_or_default();
        let focuses = self.store.list_priority_focuses(false).unwrap_or_default();
        let todos = self.store.list_priority_todos(None).unwrap_or_default();
        let live_synced_hosts = self.live_synced_host_ids();
        let (attention_items, _) = build_attention_and_notifications(
            &sessions,
            &focuses,
            &todos,
            &live_synced_hosts,
            &self.store,
            &self.config,
            &self.notification_prefs,
            false,
            self.daemon_started_at,
            now,
        );

        let host_filter = self.resolve_host_id_param(
            params
                .get("host_id")
                .or_else(|| params.get("host"))
                .and_then(Value::as_str),
        );
        let project_filter = params
            .get("project")
            .or_else(|| params.get("project_name"))
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty());
        let query_filter = params
            .get("query")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty());
        let state_filter = params
            .get("state")
            .and_then(Value::as_str)
            .unwrap_or("active")
            .trim()
            .to_ascii_lowercase();
        let window_secs: Option<i64> = match params
            .get("window")
            .and_then(Value::as_str)
            .unwrap_or("72h")
            .trim()
            .to_ascii_lowercase()
            .as_str()
        {
            "24h" => Some(24 * 3600),
            "72h" => Some(72 * 3600),
            "7d" => Some(7 * 24 * 3600),
            "all" => None,
            _ => Some(72 * 3600),
        };
        let limit = params
            .get("limit")
            .and_then(Value::as_u64)
            .map(|n| n.clamp(1, 200) as usize)
            .unwrap_or(50);

        let attention_keys: HashSet<SessionKey> = attention_items
            .iter()
            .filter_map(|a| {
                a.thread_id.as_ref().map(|tid| SessionKey {
                    host_id: a.host_id.clone(),
                    thread_id: tid.clone(),
                })
            })
            .collect();

        let mut filtered: Vec<&SessionRecord> = sessions
            .iter()
            .filter(|s| {
                if let Some(hf) = host_filter.as_deref() {
                    if s.host_id != hf {
                        return false;
                    }
                }
                if let Some(pf) = project_filter.as_deref() {
                    if !s.project_name.to_ascii_lowercase().contains(pf) {
                        return false;
                    }
                }
                let deferred = is_session_deferred(s, now);
                match state_filter.as_str() {
                    "running" => {
                        if !s.is_running() {
                            return false;
                        }
                    }
                    "attention" => {
                        if deferred
                            || (!attention_keys.contains(&s.key())
                                && !is_session_awaiting_user(s)
                                && s.anomalies.is_empty()
                                && !s.is_waiting_human())
                        {
                            return false;
                        }
                    }
                    "deferred" => {
                        if !deferred {
                            return false;
                        }
                    }
                    "all" => {}
                    _ => {
                        // 默认 active：排除已暂缓，并遵守时间窗（运行中/待处理/高优始终保留）
                        if deferred {
                            return false;
                        }
                        if let Some(ws) = window_secs {
                            let in_win = now.saturating_sub(s.last_activity_at) <= ws;
                            if !in_win
                                && !s.is_running()
                                && !s.is_waiting_human()
                                && !s.is_high_priority()
                                && !attention_keys.contains(&s.key())
                            {
                                return false;
                            }
                        }
                    }
                }
                if let Some(q) = query_filter.as_deref() {
                    let hay = format!(
                        "{} {} {} {} {}",
                        s.project_name,
                        s.display_title,
                        s.summary.progress_short,
                        s.summary.blocker_or_risk,
                        s.thread_id
                    )
                    .to_ascii_lowercase();
                    if !hay.contains(q) {
                        return false;
                    }
                }
                true
            })
            .collect();

        filtered.sort_by(|a, b| {
            b.is_running()
                .cmp(&a.is_running())
                .then_with(|| b.is_high_priority().cmp(&a.is_high_priority()))
                .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
        });
        let total_matched = filtered.len();
        filtered.truncate(limit);

        let red_count = attention_items
            .iter()
            .filter(|a| a.tier == AttentionTier::Red)
            .count();
        let amber_count = attention_items
            .iter()
            .filter(|a| a.tier == AttentionTier::Amber)
            .count();
        let deferred_count = sessions
            .iter()
            .filter(|s| is_session_deferred(s, now))
            .count();
        let running_count = sessions.iter().filter(|s| s.is_running()).count();

        let digest_map: HashMap<ProjectKey, &ProjectDigest> = digests
            .iter()
            .map(|d| (ProjectKey::new(d.host_id.clone(), d.project_name.clone()), d))
            .collect();
        let mut project_buckets: HashMap<ProjectKey, Vec<&SessionRecord>> = HashMap::new();
        for s in &filtered {
            project_buckets.entry(s.project_key()).or_default().push(s);
        }
        let mut active_projects: Vec<Value> = project_buckets
            .into_iter()
            .map(|(pk, list)| {
                let running = list.iter().filter(|s| s.is_running()).count();
                let latest_at = list.iter().map(|s| s.last_activity_at).max().unwrap_or(0);
                let digest = digest_map.get(&pk);
                let workstreams: Vec<Value> = digest
                    .map(|d| {
                        d.workstreams
                            .iter()
                            .map(|ws| {
                                json!({
                                    "title": ws.topic,
                                    "status": ws.status,
                                    "completed": ws.done_summary,
                                    "current": ws.active_summary,
                                    "thread_ids": ws.source_thread_ids,
                                })
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                let desktop_project_id = self
                    .discovery
                    .desktop_project_id_for_project(&pk.host_id, &pk.project_name)
                    .or_else(|| {
                        list.iter().find_map(|s| {
                            if s.host_id == pk.host_id {
                                self.discovery.desktop_project_id_for_session(
                                    &s.host_id,
                                    &s.thread_id,
                                    &s.project_name,
                                    s.cwd.as_deref(),
                                )
                            } else {
                                None
                            }
                        })
                    });
                json!({
                    "host_id": pk.host_id,
                    "host_name": self.host_display_name_for(&pk.host_id),
                    "project_name": pk.project_name,
                    "desktop_project_id": desktop_project_id,
                    "session_count": list.len(),
                    "running_count": running,
                    "latest_activity_at": latest_at,
                    "progress_summary": digest.map(|d| d.progress_summary.as_str()).unwrap_or(""),
                    "workstreams": workstreams,
                })
            })
            .collect();
        active_projects.sort_by(|a, b| {
            let la = a["latest_activity_at"].as_i64().unwrap_or(0);
            let lb = b["latest_activity_at"].as_i64().unwrap_or(0);
            lb.cmp(&la)
        });

        let session_rows: Vec<Value> = filtered
            .into_iter()
            .map(|s| {
                let deferred = is_session_deferred(s, now);
                json!({
                    "host_id": s.host_id,
                    "host_name": self.host_display_name_for(&s.host_id),
                    "thread_id": s.thread_id,
                    "project_name": s.project_name,
                    "desktop_project_id": self.discovery.desktop_project_id_for_session(
                        &s.host_id,
                        &s.thread_id,
                        &s.project_name,
                        s.cwd.as_deref(),
                    ),
                    "title": s.display_title,
                    "cwd": s.cwd,
                    "state_label": session_state_label_zh(s),
                    "brief_state": format_session_brief_state(s),
                    "is_running": s.is_running(),
                    "is_waiting_human": s.is_waiting_human(),
                    "is_high_priority": s.is_high_priority(),
                    "priority_names": s.priority_badges.iter().map(|b| b.focus_name.clone()).collect::<Vec<_>>(),
                    "is_deferred": deferred,
                    "defer_badge": if deferred { format_defer_badge_zh(s, now).unwrap_or_default() } else { String::new() },
                    "defer_resume_at": s.defer.resume_at,
                    "defer_never_remind": s.defer.never_remind,
                    "defer_condition_note": s.defer.condition_note,
                    "awaiting_user": is_session_awaiting_user(s),
                    "progress_short": s.summary.progress_short,
                    "blocker_or_risk": s.summary.blocker_or_risk,
                    "next_step": s.summary.next_step,
                    "anomalies": s.anomalies.iter().map(|a| format!("{:?}: {}", a.kind, a.detail)).collect::<Vec<_>>(),
                    "subagent_count": s.subagents.len(),
                    "last_activity_at": s.last_activity_at,
                    "deep_link": build_codex_deep_link(&s.host_id, &s.thread_id),
                })
            })
            .collect();

        let snap = self.snapshot_tx.borrow().clone();
        let pacing_summary = self
            .store
            .get_meta(META_PACING_SUMMARY)
            .ok()
            .flatten()
            .unwrap_or_default();
        let open_suggestions: Vec<Value> = self
            .store
            .list_progress_suggestions(false)
            .unwrap_or_default()
            .into_iter()
            .map(serialize_progress_suggestion_for_ipc)
            .collect();
        let hosts_val: Vec<Value> = snap
            .hosts
            .iter()
            .map(|h| {
                json!({
                    "host_id": h.host_id,
                    "display_name": h.display_name,
                    "enabled": h.enabled,
                    "state": h.connection_state.label_zh(),
                    "session_count": h.session_count,
                    "running_count": h.running_count,
                })
            })
            .collect();

        Ok(json!({
            "generated_at": now,
            "current_local_time": format_local_time_context_zh(now),
            "pacing_summary": pacing_summary,
            "open_progress_suggestions": open_suggestions,
            "hosts": hosts_val,
            "summary_counts": {
                "total_sessions": sessions.len(),
                "matched_sessions": total_matched,
                "running_sessions": running_count,
                "red_alerts": red_count,
                "amber_items": amber_count,
                "deferred_sessions": deferred_count,
                "active_focuses": focuses.iter().filter(|f| f.state == "active").count(),
            },
            "active_projects": active_projects,
            "sessions": session_rows,
        }))
    }

    /// IPC `session_detail`：返回单条会话的完整摘要、跟进/暂缓状态、子代理、异常与关联 TODO。
    fn ipc_handle_session_detail(&self, params: &Value, now: i64) -> Result<Value, String> {
        let thread_id = params
            .get("thread_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let host_filter = params
            .get("host_id")
            .or_else(|| params.get("host"))
            .and_then(Value::as_str);
        let sessions = self.load_enriched_sessions();
        let sess = self.find_session_for_ipc(&sessions, thread_id, host_filter)?;
        let todos = self.store.list_priority_todos(None).unwrap_or_default();
        let related_todos: Vec<Value> = todos
            .iter()
            .filter(|t| t.host_id == sess.host_id && t.source_thread_id == sess.thread_id)
            .map(|t| {
                json!({
                    "todo_id": t.todo_id,
                    "focus_id": t.focus_id,
                    "title": t.title,
                    "state": t.state,
                    "action_prompt": t.action_prompt,
                    "evidence": t.evidence,
                    "updated_at": t.updated_at,
                })
            })
            .collect();
        let deferred = is_session_deferred(sess, now);
        let latest_agent_reply_preview = sess
            .recent_agent_msgs
            .last()
            .map(|msg| normalize_multiline_preserving_head_tail(msg, AGENT_MSG_PREVIEW_MAX_CHARS))
            .unwrap_or_default();
        Ok(json!({
            "host_id": sess.host_id,
            "host_name": self.host_display_name_for(&sess.host_id),
            "thread_id": sess.thread_id,
            "project_name": sess.project_name,
            "desktop_project_id": self.discovery.desktop_project_id_for_session(
                &sess.host_id,
                &sess.thread_id,
                &sess.project_name,
                sess.cwd.as_deref(),
            ),
            "title": sess.display_title,
            "cwd": sess.cwd,
            "git_branch": sess.git_branch,
            "state_label": session_state_label_zh(sess),
            "brief_state": format_session_brief_state(sess),
            "is_running": sess.is_running(),
            "is_waiting_human": sess.is_waiting_human(),
            "awaiting_user": is_session_awaiting_user(sess),
            "is_deferred": deferred,
            "defer_badge": if deferred { format_defer_badge_zh(sess, now).unwrap_or_default() } else { String::new() },
            "defer": sess.defer,
            "summary": sess.summary,
            "latest_turn_user_prompt": sess.opening_user_prompt,
            "latest_agent_reply_preview": latest_agent_reply_preview,
            "followup": sess.followup,
            "anomalies": sess.anomalies,
            "subagents": sess.subagents,
            "priority_badges": sess.priority_badges,
            "last_activity_at": sess.last_activity_at,
            "deep_link": build_codex_deep_link(&sess.host_id, &sess.thread_id),
            "todos": related_todos,
        }))
    }

    /// IPC `priorities_control`：查询或原地处置高优主题与高优 TODO（返回 `(响应, 是否产生状态变更)`）。
    fn ipc_handle_priorities_control(
        &mut self,
        params: &Value,
        now: i64,
    ) -> (Result<Value, String>, bool) {
        let action = params
            .get("action")
            .and_then(Value::as_str)
            .unwrap_or("list")
            .trim()
            .to_ascii_lowercase();
        match action.as_str() {
            "list" => {
                let sessions = self.load_enriched_sessions();
                let sess_map: HashMap<SessionKey, &SessionRecord> =
                    sessions.iter().map(|s| (s.key(), s)).collect();
                let include_downgraded = params
                    .get("include_downgraded")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                let focuses = self
                    .store
                    .list_priority_focuses(!include_downgraded)
                    .unwrap_or_default();
                let todos = self
                    .store
                    .list_priority_todos(Some(&["proposed", "snoozed"]))
                    .unwrap_or_default();
                let live_synced_hosts = self.live_synced_host_ids();
                let focus_rows: Vec<Value> = focuses
                    .iter()
                    .map(|f| {
                        let matched = sessions
                            .iter()
                            .filter(|s| {
                                !is_session_deferred(s, now)
                                    && s.priority_badges.iter().any(|b| b.focus_id == f.focus_id)
                            })
                            .count();
                        let open_todos = todos
                            .iter()
                            .filter(|t| t.focus_id == f.focus_id && t.state == "proposed")
                            .count();
                        json!({
                            "focus_id": f.focus_id,
                            "name": f.name,
                            "description": f.description,
                            "scope": f.scope,
                            "state": f.state,
                            "projects": f.projects,
                            "keywords": f.keywords,
                            "matched_session_count": matched,
                            "open_todo_count": open_todos,
                            "fadeout_candidate": f.fadeout_candidate_since.is_some(),
                        })
                    })
                    .collect();
                let focus_name_map: HashMap<&str, &str> = focuses
                    .iter()
                    .map(|f| (f.focus_id.as_str(), f.name.as_str()))
                    .collect();
                let todo_rows: Vec<Value> = todos
                    .iter()
                    .filter(|t| {
                        // 过滤已归档孤儿会话产生的 TODO，与 App 首页严格一致
                        if !t.source_thread_id.is_empty()
                            && live_synced_hosts.contains(&t.host_id)
                        {
                            sess_map.contains_key(&SessionKey {
                                host_id: t.host_id.clone(),
                                thread_id: t.source_thread_id.clone(),
                            })
                        } else {
                            true
                        }
                    })
                    .map(|t| {
                        let src = sess_map.get(&SessionKey {
                            host_id: t.host_id.clone(),
                            thread_id: t.source_thread_id.clone(),
                        });
                        json!({
                            "todo_id": t.todo_id,
                            "focus_id": t.focus_id,
                            "focus_name": focus_name_map.get(t.focus_id.as_str()).copied().unwrap_or(""),
                            "host_id": t.host_id,
                            "host_name": self.host_display_name_for(&t.host_id),
                            "source_thread_id": t.source_thread_id,
                            "source_project_name": src.map(|s| s.project_name.as_str()).unwrap_or(""),
                            "source_session_title": src.map(|s| s.display_title.as_str()).unwrap_or(""),
                            "source_state_label": src.map(|s| session_state_label_zh(s)).unwrap_or("未知"),
                            "source_brief_state": src.map(|s| format_session_brief_state(s)).unwrap_or_default(),
                            "source_is_running": src.map(|s| s.is_running()).unwrap_or(false),
                            "source_deep_link": if t.source_thread_id.is_empty() {
                                Value::Null
                            } else {
                                json!(build_codex_deep_link(&t.host_id, &t.source_thread_id))
                            },
                            "title": t.title,
                            "action_prompt": t.action_prompt,
                            "evidence": t.evidence,
                            "state": t.state,
                            "snoozed_until": t.snoozed_until,
                        })
                    })
                    .collect();
                (
                    Ok(json!({
                        "card_type": "action",
                        "view": "priorities",
                        "focuses": focus_rows,
                        "todos": todo_rows,
                        "app_target": { "target_kind": "attention" },
                    })),
                    false,
                )
            }
            "create_focus" => {
                let name = params
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if name.is_empty() {
                    return (Err("创建高优主题需要提供 name".to_string()), false);
                }
                let description = params
                    .get("description")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                let scope = params
                    .get("scope")
                    .and_then(Value::as_str)
                    .map(|s| if s.trim() == "project" { "project" } else { "topic" })
                    .unwrap_or("topic")
                    .to_string();
                let projects = extract_string_list(params.get("projects"));
                let keywords = extract_string_list(params.get("keywords"));
                let created = self.save_new_priority_focus(ParsedFocusCreate {
                    name,
                    description,
                    scope,
                    projects,
                    keywords,
                });
                self.set_banner(format!("已创建高优主题：{}", created.name));
                (
                    Ok(json!({
                        "ok": true,
                        "action": "create_focus",
                        "focus": created,
                        "message": "已创建高优主题",
                    })),
                    true,
                )
            }
            "keep_high" => {
                let fid = params
                    .get("focus_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if fid.is_empty() {
                    return (Err("缺少 focus_id".to_string()), false);
                }
                let _ = self
                    .store
                    .keep_priority_focus_high(fid, self.config.priority_fadeout_cooldown_secs);
                self.set_banner("已保持高优（7 天内不再提示淡出）");
                (
                    Ok(json!({
                        "ok": true,
                        "focus_id": fid,
                        "state": "active",
                        "message": "已保持高优（7 天冷却期）",
                    })),
                    true,
                )
            }
            "downgrade" => {
                let fid = params
                    .get("focus_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if fid.is_empty() {
                    return (Err("缺少 focus_id".to_string()), false);
                }
                let _ = self.store.set_priority_focus_state(fid, "downgraded");
                self.set_banner("已将该高优主题淡出");
                (
                    Ok(json!({
                        "ok": true,
                        "focus_id": fid,
                        "state": "downgraded",
                        "message": "已确认淡出该高优主题",
                    })),
                    true,
                )
            }
            "todo_done" | "todo_dismiss" | "todo_snooze" => {
                let todo_id = params
                    .get("todo_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if todo_id.is_empty() {
                    return (Err("缺少 todo_id".to_string()), false);
                }
                let (new_state, snoozed_until, label) = match action.as_str() {
                    "todo_done" => ("done", None, "已标记完成"),
                    "todo_dismiss" => ("dismissed", None, "已忽略该待办"),
                    _ => {
                        let secs = params
                            .get("snooze_secs")
                            .and_then(Value::as_i64)
                            .unwrap_or(24 * 3600)
                            .max(300);
                        ("snoozed", Some(now + secs), "已暂缓该待办")
                    }
                };
                let _ = self
                    .store
                    .update_priority_todo_state(&todo_id, new_state, snoozed_until);
                if let Ok(todos) = self.store.list_priority_todos(None) {
                    if let Some(todo) = todos.iter().find(|t| t.todo_id == todo_id) {
                        if let Ok(Some(sess)) =
                            self.store.get_session(&todo.host_id, &todo.source_thread_id)
                        {
                            self.digest_scheduler.mark_dirty(
                                sess.project_key(),
                                now,
                                self.config.project_digest_debounce_secs,
                            );
                        }
                    }
                }
                self.set_banner(label);
                (
                    Ok(json!({
                        "ok": true,
                        "todo_id": todo_id,
                        "state": new_state,
                        "message": label,
                    })),
                    true,
                )
            }
            other => (
                Err(format!("未知 priorities_control action: {other}")),
                false,
            ),
        }
    }

    /// IPC `alerts_control`：查询或原地处置待我处理告警（静音、已处理、暂缓、恢复、重试/压缩续跑）。
    async fn ipc_handle_alerts_control(
        &mut self,
        params: Value,
        reply_tx: tokio::sync::oneshot::Sender<Result<Value, String>>,
        now: i64,
    ) {
        let action = params
            .get("action")
            .and_then(Value::as_str)
            .unwrap_or("list")
            .trim()
            .to_ascii_lowercase();
        match action.as_str() {
            "list" => {
                let sessions = self.load_enriched_sessions();
                let sess_map: HashMap<SessionKey, &SessionRecord> =
                    sessions.iter().map(|s| (s.key(), s)).collect();
                let focuses = self.store.list_priority_focuses(false).unwrap_or_default();
                let todos = self.store.list_priority_todos(None).unwrap_or_default();
                let live_synced_hosts = self.live_synced_host_ids();
                let (attention_items, _) = build_attention_and_notifications(
                    &sessions,
                    &focuses,
                    &todos,
                    &live_synced_hosts,
                    &self.store,
                    &self.config,
                    &self.notification_prefs,
                    false,
                    self.daemon_started_at,
                    now,
                );
                let red = attention_items
                    .iter()
                    .filter(|a| a.tier == AttentionTier::Red)
                    .count();
                let amber = attention_items
                    .iter()
                    .filter(|a| a.tier == AttentionTier::Amber)
                    .count();
                let deferred = sessions
                    .iter()
                    .filter(|s| is_session_deferred(s, now))
                    .count();
                let items: Vec<Value> = attention_items
                    .iter()
                    .map(|a| {
                        let src = a.thread_id.as_ref().and_then(|tid| {
                            sess_map.get(&SessionKey {
                                host_id: a.host_id.clone(),
                                thread_id: tid.clone(),
                            })
                        });
                        let kind_str = match a.kind {
                            AttentionKind::WaitingApproval => "waiting_approval",
                            AttentionKind::WaitingUserInput => "waiting_user_input",
                            AttentionKind::HardError
                            | AttentionKind::RetryLoop
                            | AttentionKind::SilentHang => "anomaly",
                            AttentionKind::AwaitingUser => "awaiting_user",
                            AttentionKind::ReadIdle => "read_idle",
                            AttentionKind::DeepTodo => "deep_todo",
                            AttentionKind::PriorityFadeout => "focus_fadeout",
                        };
                        let is_anomaly = matches!(
                            a.kind,
                            AttentionKind::HardError
                                | AttentionKind::RetryLoop
                                | AttentionKind::SilentHang
                        );
                        json!({
                            "id": a.item_id,
                            "tier": if a.tier == AttentionTier::Red { "red" } else { "amber" },
                            "kind": kind_str,
                            "host_id": a.host_id,
                            "host_name": self.host_display_name_for(&a.host_id),
                            "project_name": a.project_name,
                            "thread_id": a.thread_id,
                            "title": a.title,
                            "summary": a.summary,
                            "source_context": src.map(|s| format_session_brief_state(s)).unwrap_or_default(),
                            "is_running": src.map(|s| s.is_running()).unwrap_or(false),
                            "todo_id": a.todo_id,
                            "focus_id": a.focus_id,
                            "deep_link": a.deep_link,
                            "can_retry": is_anomaly && a.thread_id.is_some() && a.host_id != LOCAL_HOST_ID,
                            "can_mark_done": matches!(a.kind, AttentionKind::AwaitingUser | AttentionKind::ReadIdle) && a.thread_id.is_some(),
                            "can_defer": matches!(a.kind, AttentionKind::AwaitingUser | AttentionKind::ReadIdle) && a.thread_id.is_some(),
                        })
                    })
                    .collect();
                let _ = reply_tx.send(Ok(json!({
                    "card_type": "action",
                    "view": "alerts",
                    "current_local_time": format_local_time_context_zh(now),
                    "pacing_summary": self
                        .store
                        .get_meta(META_PACING_SUMMARY)
                        .ok()
                        .flatten()
                        .unwrap_or_default(),
                    "summary_counts": { "red": red, "amber": amber, "deferred": deferred },
                    "items": items,
                    "progress_suggestions": self
                        .store
                        .list_progress_suggestions(false)
                        .unwrap_or_default()
                        .into_iter()
                        .map(serialize_progress_suggestion_for_ipc)
                        .collect::<Vec<_>>(),
                    "app_target": { "target_kind": "attention" },
                })));
            }
            "batch_defer" | "batch_mark_done" => {
                let sessions = self.load_enriched_sessions();
                let resolved = match self.resolve_ipc_batch_targets(&params, &sessions) {
                    Ok(list) => list,
                    Err(err) => {
                        let _ = reply_tx.send(Err(err));
                        return;
                    }
                };
                let target_pairs: Vec<(String, String)> = resolved
                    .iter()
                    .map(|s| (s.host_id.clone(), s.thread_id.clone()))
                    .collect();
                let affected_projects: HashSet<ProjectKey> =
                    resolved.iter().map(|s| s.project_key()).collect();
                if action == "batch_defer" {
                    let never_remind = params
                        .get("never_remind")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    let resume_at = resolve_ipc_resume_at(&params, never_remind, now);
                    let note = params
                        .get("condition_note")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|s| !s.is_empty());
                    let count = self
                        .store
                        .batch_defer_sessions(&target_pairs, resume_at, never_remind, note)
                        .unwrap_or(0);
                    for pk in affected_projects {
                        self.digest_scheduler.mark_dirty(pk, now, 3);
                    }
                    self.mark_progress_coord_dirty(now);
                    let refreshed = self.load_enriched_sessions();
                    let _ = self.store.prune_stale_progress_suggestions(&refreshed, now);
                    let msg = format!("已批量暂缓 {count} 条会话");
                    self.set_banner(msg.clone());
                    self.publish_snapshot(false);
                    let _ = reply_tx.send(Ok(json!({
                        "ok": true,
                        "action": "batch_defer",
                        "count": count,
                        "resume_at": resume_at,
                        "never_remind": never_remind,
                        "condition_note": note,
                        "targets": target_pairs.iter().map(|(h, t)| json!({"host_id": h, "thread_id": t})).collect::<Vec<_>>(),
                        "message": msg,
                    })));
                } else {
                    let count = self
                        .store
                        .batch_mark_sessions_done(&target_pairs)
                        .unwrap_or(0);
                    for pk in affected_projects {
                        self.digest_scheduler.mark_dirty(pk, now, 3);
                    }
                    self.mark_progress_coord_dirty(now);
                    let refreshed = self.load_enriched_sessions();
                    let _ = self.store.prune_stale_progress_suggestions(&refreshed, now);
                    let msg = format!("已批量标记 {count} 条会话为已完成跟进");
                    self.set_banner(msg.clone());
                    self.publish_snapshot(false);
                    let _ = reply_tx.send(Ok(json!({
                        "ok": true,
                        "action": "batch_mark_done",
                        "count": count,
                        "targets": target_pairs.iter().map(|(h, t)| json!({"host_id": h, "thread_id": t})).collect::<Vec<_>>(),
                        "message": msg,
                    })));
                }
            }
            "apply_suggestion" => {
                let suggestion_id = params
                    .get("suggestion_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .unwrap_or("");
                if suggestion_id.is_empty() {
                    let _ = reply_tx.send(Err("缺少 suggestion_id".to_string()));
                    return;
                }
                let Some(sug) = self
                    .store
                    .get_progress_suggestion(suggestion_id)
                    .ok()
                    .flatten()
                else {
                    let _ = reply_tx.send(Err(format!("未找到进度建议: {suggestion_id}")));
                    return;
                };
                let sessions = self.load_enriched_sessions();
                let target_pairs: Vec<(String, String)> =
                    if params.get("targets").is_some() || params.get("thread_ids").is_some() {
                        match self.resolve_ipc_batch_targets(&params, &sessions) {
                            Ok(list) => list
                                .into_iter()
                                .map(|s| (s.host_id, s.thread_id))
                                .collect(),
                            Err(err) => {
                                let _ = reply_tx.send(Err(err));
                                return;
                            }
                        }
                    } else {
                        sug.items
                            .iter()
                            .map(|it| (it.host_id.clone(), it.thread_id.clone()))
                            .collect()
                    };
                let affected_projects = self.collect_project_keys_for_targets(&target_pairs);
                let (count, msg) = match sug.kind {
                    ProgressSuggestionKind::BatchDefer => {
                        let never_remind = params
                            .get("never_remind")
                            .and_then(Value::as_bool)
                            .unwrap_or(sug.suggested_never_remind);
                        let resume_at = if never_remind {
                            None
                        } else if params.get("resume_at").is_some()
                            || params.get("resume_at_iso").is_some()
                            || params.get("resume_at_text").is_some()
                            || params.get("defer_hours").is_some()
                        {
                            resolve_ipc_resume_at(&params, false, now)
                        } else {
                            sug.suggested_resume_at.or(Some(now + 24 * 3600))
                        };
                        let note = params
                            .get("condition_note")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                            .map(String::from)
                            .or_else(|| {
                                let s = sug.suggested_condition_note.trim();
                                (!s.is_empty()).then(|| s.to_string())
                            });
                        let c = self
                            .store
                            .batch_defer_sessions(&target_pairs, resume_at, never_remind, note.as_deref())
                            .unwrap_or(0);
                        (c, format!("已采纳进度建议并批量暂缓 {c} 条会话"))
                    }
                    ProgressSuggestionKind::CrossSessionComplete => {
                        let c = self
                            .store
                            .batch_mark_sessions_done(&target_pairs)
                            .unwrap_or(0);
                        (c, format!("已采纳进度建议并批量标记 {c} 条会话完成"))
                    }
                };
                let _ = self.store.mark_progress_suggestion_applied(suggestion_id);
                for pk in affected_projects {
                    self.digest_scheduler.mark_dirty(pk, now, 3);
                }
                self.mark_progress_coord_dirty(now);
                let refreshed = self.load_enriched_sessions();
                let _ = self.store.prune_stale_progress_suggestions(&refreshed, now);
                self.set_banner(msg.clone());
                self.publish_snapshot(false);
                let _ = reply_tx.send(Ok(json!({
                    "ok": true,
                    "action": "apply_suggestion",
                    "suggestion_id": suggestion_id,
                    "count": count,
                    "message": msg,
                })));
            }
            "dismiss_suggestion" => {
                let suggestion_id = params
                    .get("suggestion_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .unwrap_or("");
                if suggestion_id.is_empty() {
                    let _ = reply_tx.send(Err("缺少 suggestion_id".to_string()));
                    return;
                }
                let _ = self.store.dismiss_progress_suggestion(suggestion_id);
                let msg = "已忽略该进度建议（72 小时内不再重复提示）".to_string();
                self.set_banner(msg.clone());
                self.publish_snapshot(false);
                let _ = reply_tx.send(Ok(json!({
                    "ok": true,
                    "action": "dismiss_suggestion",
                    "suggestion_id": suggestion_id,
                    "message": msg,
                })));
            }
            "mute" | "mark_done" | "defer" | "resume" | "retry" | "compact_retry" => {
                let thread_id = params
                    .get("thread_id")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let host_raw = params
                    .get("host_id")
                    .or_else(|| params.get("host"))
                    .and_then(Value::as_str);
                let sessions = self.load_enriched_sessions();
                let sess = match self.find_session_for_ipc(&sessions, thread_id, host_raw) {
                    Ok(s) => s.clone(),
                    Err(err) => {
                        let _ = reply_tx.send(Err(err));
                        return;
                    }
                };
                match action.as_str() {
                    "mute" => {
                        let secs = params
                            .get("duration_secs")
                            .and_then(Value::as_i64)
                            .unwrap_or(4 * 3600)
                            .max(60);
                        let _ = self
                            .store
                            .mute_session(&sess.host_id, &sess.thread_id, now + secs);
                        let msg = format!("已静音会话 {}（{} 小时）", sess.display_title, secs / 3600);
                        self.set_banner(msg.clone());
                        self.publish_snapshot(false);
                        let _ = reply_tx.send(Ok(json!({
                            "ok": true,
                            "action": "mute",
                            "thread_id": sess.thread_id,
                            "message": msg,
                        })));
                    }
                    "mark_done" => {
                        let forever = params
                            .get("forever")
                            .and_then(Value::as_bool)
                            .unwrap_or(false);
                        let _ = self
                            .store
                            .suppress_session_followup(&sess.host_id, &sess.thread_id, forever);
                        self.digest_scheduler.mark_dirty(
                            sess.project_key(),
                            now,
                            self.config.project_digest_debounce_secs,
                        );
                        let msg = format!("已标记「{}」当前回合已处理", sess.display_title);
                        self.set_banner(msg.clone());
                        self.publish_snapshot(false);
                        let _ = reply_tx.send(Ok(json!({
                            "ok": true,
                            "action": "mark_done",
                            "thread_id": sess.thread_id,
                            "message": msg,
                        })));
                    }
                    "defer" => {
                        let never_remind = params
                            .get("never_remind")
                            .and_then(Value::as_bool)
                            .unwrap_or(false);
                        let resume_at = resolve_ipc_resume_at(&params, never_remind, now);
                        let note = params
                            .get("condition_note")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty());
                        let _ = self.store.defer_session(
                            &sess.host_id,
                            &sess.thread_id,
                            resume_at,
                            never_remind,
                            note,
                        );
                        self.digest_scheduler.mark_dirty(
                            sess.project_key(),
                            now,
                            self.config.project_digest_debounce_secs,
                        );
                        self.mark_progress_coord_dirty(now);
                        let msg = if never_remind {
                            format!("已暂缓「{}」（永不提醒，已从一屏总览隐藏）", sess.display_title)
                        } else {
                            format!("已暂缓「{}」（已从一屏总览隐藏，到期自动提醒）", sess.display_title)
                        };
                        self.set_banner(msg.clone());
                        self.publish_snapshot(false);
                        let _ = reply_tx.send(Ok(json!({
                            "ok": true,
                            "action": "defer",
                            "thread_id": sess.thread_id,
                            "resume_at": resume_at,
                            "never_remind": never_remind,
                            "message": msg,
                        })));
                    }
                    "resume" => {
                        let _ = self
                            .store
                            .resume_session(&sess.host_id, &sess.thread_id);
                        self.digest_scheduler.mark_dirty(
                            sess.project_key(),
                            now,
                            self.config.project_digest_debounce_secs,
                        );
                        let msg = format!("已恢复「{}」到一屏总览", sess.display_title);
                        self.set_banner(msg.clone());
                        self.publish_snapshot(false);
                        let _ = reply_tx.send(Ok(json!({
                            "ok": true,
                            "action": "resume",
                            "thread_id": sess.thread_id,
                            "message": msg,
                        })));
                    }
                    "retry" | "compact_retry" => {
                        let compact_first = action == "compact_retry";
                        // 本地宿主严格只读，不再由 Daemon 写入或抢占 Codex Desktop 锁
                        if sess.host_id == LOCAL_HOST_ID {
                            let _ = reply_tx.send(Err(
                                "本地会话已改为只读观测，不支持由 Codex Router 写入或重试；请直接在 Codex Desktop 操作，或由 SuperAgent 调用 codex_app 原生工具处理"
                                    .to_string(),
                            ));
                            return;
                        }
                        let client = self
                            .remote_hosts
                            .get(&sess.host_id)
                            .and_then(|rt| rt.client.clone());
                        let Some(rpc) = client else {
                            let _ = reply_tx.send(Err("目标宿主未连接，无法执行重试".to_string()));
                            return;
                        };
                        let tx = self.internal_tx.clone();
                        let hid = sess.host_id.clone();
                        let tid = sess.thread_id.clone();
                        tokio::spawn(async move {
                            let res = if compact_first {
                                trigger_compact_and_continue(&rpc, &tid, "用户在 SuperAgent 卡片中手动压缩续跑")
                                    .await
                            } else {
                                trigger_continue_turn(
                                    &rpc,
                                    &tid,
                                    "请检查上轮失败原因并接着继续完成当前任务。",
                                )
                                .await
                            }
                            .map(|_| {
                                if compact_first {
                                    "已触发上下文压缩并续跑".to_string()
                                } else {
                                    "已触发异常会话续跑".to_string()
                                }
                            })
                            .map_err(|e| format!("{e:#}"));
                            match &res {
                                Ok(msg) => {
                                    let _ = reply_tx.send(Ok(json!({
                                        "ok": true,
                                        "action": if compact_first { "compact_retry" } else { "retry" },
                                        "thread_id": tid,
                                        "message": msg,
                                    })));
                                }
                                Err(err) => {
                                    let _ = reply_tx.send(Err(err.clone()));
                                }
                            }
                            let _ = tx.send(InternalEvent::RetryFinished {
                                host_id: hid,
                                result: res,
                            });
                        });
                    }
                    _ => {}
                }
            }
            other => {
                let _ = reply_tx.send(Err(format!("未知 alerts_control action: {other}")));
            }
        }
    }

    /// 经由严格防打扰护栏尝试入队一条「秘书确认」卡片；超配额或处于冷却期时静默放弃（绝不发系统通知）。
    fn try_enqueue_secretary_question(&mut self, q: SecretaryQuestion, now_ts: i64) -> bool {
        let existing = self
            .store
            .list_secretary_questions(true)
            .unwrap_or_default();
        if !can_create_secretary_question(
            &existing,
            q.kind,
            q.project_name.as_deref(),
            &q.dedup_key,
            now_ts,
        ) {
            return false;
        }
        match self.store.insert_secretary_question(&q) {
            Ok(()) => {
                info!(
                    "新入队低打扰秘书确认: kind={} project={:?} key={}",
                    q.kind.as_str(),
                    q.project_name,
                    q.dedup_key
                );
                true
            }
            Err(err) => {
                warn!("写入秘书确认失败: {err}");
                false
            }
        }
    }

    /// 当单会话 Living Summary 对 `followup_status` 低置信度时，构造状态口径确认卡片。
    fn maybe_enqueue_followup_question(
        &mut self,
        sess: &SessionRecord,
        followup_question: &str,
        current_guess: &str,
        now_ts: i64,
    ) {
        let q_text = truncate_chars(followup_question.trim(), 120);
        if q_text.is_empty() {
            return;
        }
        let ctx = format!(
            "会话「{}」（{}）最近一轮已停下：{}",
            truncate_chars(&sess.display_title, 32),
            sess.project_name,
            truncate_chars(&sess.summary.progress_short, 90)
        );
        let q = SecretaryQuestion {
            question_id: format!("sq_{}", &Uuid::new_v4().simple().to_string()[..10]),
            kind: SecretaryQuestionKind::Followup,
            host_id: Some(sess.host_id.clone()),
            project_name: Some(sess.project_name.clone()),
            thread_id: Some(sess.thread_id.clone()),
            dedup_key: format!("followup:{}:{}", sess.host_id, sess.thread_id),
            question: q_text,
            context: ctx,
            current_guess: current_guess.to_string(),
            options: vec![
                SecretaryQuestionOption {
                    label: "这类算待我拍板".to_string(),
                    pref_rule: Some(format!(
                        "在「{}」中遇到此类需要我复核或确认方向的收尾时，判定为待拍板（awaiting_user）",
                        sess.project_name
                    )),
                    pref_category: Some(SecretaryPrefCategory::ProgressStyle),
                    action_kind: None,
                    action_payload: None,
                },
                SecretaryQuestionOption {
                    label: "算已收尾，别提醒".to_string(),
                    pref_rule: Some(format!(
                        "在「{}」中仅给出阶段汇报或可选建议的收尾，默认判定为已收尾（completed），不纳入待我处理",
                        sess.project_name
                    )),
                    pref_category: Some(SecretaryPrefCategory::ProgressStyle),
                    action_kind: Some("mark_session_done".to_string()),
                    action_payload: Some(serde_json::json!({
                        "host_id": sess.host_id,
                        "thread_id": sess.thread_id,
                    })),
                },
            ],
            state: "open".to_string(),
            answer_text: None,
            snoozed_until: None,
            created_at: now_ts,
            updated_at: now_ts,
        };
        self.try_enqueue_secretary_question(q, now_ts);
    }

    /// 将项目汇总产出的可选高杠杆疑问转换为「秘书确认」卡片。
    fn maybe_enqueue_digest_question(
        &mut self,
        project_key: &ProjectKey,
        prop: crate::llm::DigestSecretaryQuestionProposal,
        now_ts: i64,
    ) {
        let question = truncate_chars(prop.question.trim(), 120);
        if question.is_empty() || prop.options.is_empty() {
            return;
        }
        let kind = match prop.kind.trim().to_ascii_lowercase().as_str() {
            "classification" | "grouping" => SecretaryQuestionKind::Classification,
            _ => SecretaryQuestionKind::Phrasing,
        };
        let default_cat = match kind {
            SecretaryQuestionKind::Classification => SecretaryPrefCategory::Grouping,
            _ => SecretaryPrefCategory::Terminology,
        };
        let options: Vec<SecretaryQuestionOption> = prop
            .options
            .into_iter()
            .take(3)
            .filter_map(|(label, pref_rule)| {
                let clean_label = truncate_chars(label.trim(), 24);
                if clean_label.is_empty() {
                    return None;
                }
                let clean_rule = pref_rule.trim();
                Some(SecretaryQuestionOption {
                    label: clean_label,
                    pref_rule: (!clean_rule.is_empty()).then(|| truncate_chars(clean_rule, 160)),
                    pref_category: Some(default_cat),
                    action_kind: Some("refresh_project_digest".to_string()),
                    action_payload: Some(serde_json::json!({
                        "host_id": project_key.host_id,
                        "project_name": project_key.project_name,
                    })),
                })
            })
            .collect();
        if options.is_empty() {
            return;
        }
        let dedup_key = format!(
            "digest:{}:{}:{}",
            kind.as_str(),
            project_key.project_name,
            short_stable_hash(&question)
        );
        let q = SecretaryQuestion {
            question_id: format!("sq_{}", &Uuid::new_v4().simple().to_string()[..10]),
            kind,
            host_id: Some(project_key.host_id.clone()),
            project_name: Some(project_key.project_name.clone()),
            thread_id: None,
            dedup_key,
            question,
            context: truncate_chars(prop.context.trim(), 160),
            current_guess: truncate_chars(prop.current_guess.trim(), 100),
            options,
            state: "open".to_string(),
            answer_text: None,
            snoozed_until: None,
            created_at: now_ts,
            updated_at: now_ts,
        };
        self.try_enqueue_secretary_question(q, now_ts);
    }

    /// 当未归属会话语义归类为低置信度时，构造项目归属确认卡片（默认先落库，不阻塞看板）。
    fn maybe_enqueue_classify_question(&mut self, assign: &SessionProjectAssignment, now_ts: i64) {
        let Ok(Some(sess)) = self.store.get_session(&assign.host_id, &assign.thread_id) else {
            return;
        };
        if is_session_deferred(&sess, now_ts)
            || now_ts.saturating_sub(sess.last_activity_at) > 7 * 86_400
        {
            return;
        }
        let alt = assign.alternative_project.trim();
        let mut options = vec![SecretaryQuestionOption {
            label: format!("保持归入「{}」", truncate_chars(&assign.project_name, 12)),
            pref_rule: Some(format!(
                "类似「{}」的会话归入「{}」",
                truncate_chars(&sess.display_title, 24),
                assign.project_name
            )),
            pref_category: Some(SecretaryPrefCategory::Grouping),
            action_kind: None,
            action_payload: None,
        }];
        if !alt.is_empty() && alt != assign.project_name {
            options.push(SecretaryQuestionOption {
                label: format!("改归入「{}」", truncate_chars(alt, 12)),
                pref_rule: Some(format!(
                    "类似「{}」的会话应归入「{}」而非「{}」",
                    truncate_chars(&sess.display_title, 24),
                    alt,
                    assign.project_name
                )),
                pref_category: Some(SecretaryPrefCategory::Grouping),
                action_kind: Some("set_session_project".to_string()),
                action_payload: Some(serde_json::json!({
                    "host_id": assign.host_id,
                    "thread_id": assign.thread_id,
                    "project_name": alt,
                })),
            });
        }
        if assign.project_name != OTHER_TASKS_PROJECT_NAME && options.len() < 3 {
            options.push(SecretaryQuestionOption {
                label: format!("归到「{OTHER_TASKS_PROJECT_NAME}」"),
                pref_rule: None,
                pref_category: Some(SecretaryPrefCategory::Grouping),
                action_kind: Some("set_session_project".to_string()),
                action_payload: Some(serde_json::json!({
                    "host_id": assign.host_id,
                    "thread_id": assign.thread_id,
                    "project_name": OTHER_TASKS_PROJECT_NAME,
                })),
            });
        }
        let note = assign.uncertainty_note.trim();
        let ctx = if note.is_empty() {
            format!(
                "会话「{}」未绑定 Desktop 项目，秘书先按上下文语义猜归入「{}」。",
                truncate_chars(&sess.display_title, 32),
                assign.project_name
            )
        } else {
            format!(
                "会话「{}」：{}",
                truncate_chars(&sess.display_title, 28),
                truncate_chars(note, 110)
            )
        };
        let q = SecretaryQuestion {
            question_id: format!("sq_{}", &Uuid::new_v4().simple().to_string()[..10]),
            kind: SecretaryQuestionKind::Classification,
            host_id: Some(assign.host_id.clone()),
            project_name: Some(assign.project_name.clone()),
            thread_id: Some(assign.thread_id.clone()),
            dedup_key: format!("classify:{}:{}", assign.host_id, assign.thread_id),
            question: format!(
                "「{}」应该归到哪个项目或专题？",
                truncate_chars(&sess.display_title, 28)
            ),
            context: ctx,
            current_guess: format!("已先归入「{}」", assign.project_name),
            options,
            state: "open".to_string(),
            answer_text: None,
            snoozed_until: None,
            created_at: now_ts,
            updated_at: now_ts,
        };
        self.try_enqueue_secretary_question(q, now_ts);
    }

    /// 低频巡检近 72h 持续高频推进（>=3 条非暂缓活跃会话）且尚未纳入高优主题的项目，礼貌询问是否升级。
    fn check_priority_promotion_candidates(&mut self, now_ts: i64, sessions: &[SessionRecord]) {
        if now_ts.saturating_sub(self.daemon_started_at) < PRIORITY_PROMO_STARTUP_DELAY_SECS
            || now_ts.saturating_sub(self.last_priority_promo_check_at)
                < PRIORITY_PROMO_CHECK_INTERVAL_SECS
        {
            return;
        }
        self.last_priority_promo_check_at = now_ts;

        let active_focuses = self.store.list_priority_focuses(true).unwrap_or_default();
        let focused_projects: HashSet<String> = active_focuses
            .iter()
            .flat_map(|f| f.projects.iter().map(|p| p.to_ascii_lowercase()))
            .collect();

        let window_secs = self.config.project_digest_window_secs as i64;
        let mut by_project: HashMap<String, (String, usize, bool)> = HashMap::new();
        for sess in sessions {
            if is_session_deferred(sess, now_ts) {
                continue;
            }
            if sess.project_name == OTHER_TASKS_PROJECT_NAME || sess.project_name == "临时会话" {
                continue;
            }
            if !sess.is_running() && now_ts.saturating_sub(sess.last_activity_at) > window_secs {
                continue;
            }
            let entry = by_project
                .entry(sess.project_name.clone())
                .or_insert_with(|| (sess.host_id.clone(), 0, false));
            entry.1 += 1;
            if sess.is_high_priority() {
                entry.2 = true;
            }
        }

        let mut candidates: Vec<(String, String, usize)> = by_project
            .into_iter()
            .filter(|(name, (_, count, has_badge))| {
                *count >= 3 && !*has_badge && !focused_projects.contains(&name.to_ascii_lowercase())
            })
            .map(|(name, (host_id, count, _))| (name, host_id, count))
            .collect();
        candidates.sort_by(|a, b| b.2.cmp(&a.2).then_with(|| a.0.cmp(&b.0)));

        if let Some((proj_name, host_id, count)) = candidates.into_iter().next() {
            let q = SecretaryQuestion {
                question_id: format!("sq_{}", &Uuid::new_v4().simple().to_string()[..10]),
                kind: SecretaryQuestionKind::Priority,
                host_id: Some(host_id),
                project_name: Some(proj_name.clone()),
                thread_id: None,
                dedup_key: format!("priority_promo:{}", proj_name.to_ascii_lowercase()),
                question: format!("「{proj_name}」近 3 天已有 {count} 条活跃会话，要升级为高优主题吗？"),
                context: "升级为高优主题后，会在一屏总览置顶提醒，并开启回合完成通知与深度 TODO 扫描。"
                    .to_string(),
                current_guess: "当前按普通项目跟踪，未置顶".to_string(),
                options: vec![
                    SecretaryQuestionOption {
                        label: "升级为高优主题".to_string(),
                        pref_rule: None,
                        pref_category: None,
                        action_kind: Some("create_priority_focus".to_string()),
                        action_payload: Some(serde_json::json!({
                            "name": proj_name,
                            "project_name": proj_name,
                        })),
                    },
                    SecretaryQuestionOption {
                        label: "保持普通项目".to_string(),
                        pref_rule: Some(format!(
                            "项目「{proj_name}」保持按普通项目跟踪，无需再次建议升级为高优主题"
                        )),
                        pref_category: Some(SecretaryPrefCategory::Grouping),
                        action_kind: None,
                        action_payload: None,
                    },
                ],
                state: "open".to_string(),
                answer_text: None,
                snoozed_until: None,
                created_at: now_ts,
                updated_at: now_ts,
            };
            self.try_enqueue_secretary_question(q, now_ts);
        }
    }

    /// 处理用户回答「秘书确认」：持久化回答、按需沉淀长期偏好并执行关联动作（改归属/建高优/刷新汇总等）。
    #[allow(clippy::too_many_arguments)]
    async fn handle_answer_secretary_question(
        &mut self,
        question_id: &str,
        answer_text: &str,
        save_as_preference: bool,
        pref_category: Option<SecretaryPrefCategory>,
        scope_project: Option<String>,
        action_kind: Option<String>,
        action_payload: Option<serde_json::Value>,
        now: i64,
    ) {
        let clean_answer = answer_text.trim();
        if clean_answer.is_empty() {
            self.set_banner("回答内容不能为空");
            return;
        }
        let answered = match self
            .store
            .answer_secretary_question(question_id, clean_answer)
        {
            Ok(Some(q)) => q,
            Ok(None) => {
                self.set_banner("未找到该秘书确认记录");
                return;
            }
            Err(err) => {
                warn!("写回秘书确认回答失败 ({question_id}): {err}");
                self.set_banner("提交回答失败，请稍后重试");
                return;
            }
        };

        if save_as_preference {
            let cat = pref_category.unwrap_or(match answered.kind {
                SecretaryQuestionKind::Classification | SecretaryQuestionKind::Priority => {
                    SecretaryPrefCategory::Grouping
                }
                SecretaryQuestionKind::Phrasing => SecretaryPrefCategory::Terminology,
                SecretaryQuestionKind::Followup => SecretaryPrefCategory::ProgressStyle,
            });
            let scope = scope_project
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .or_else(|| answered.project_name.clone());
            if let Err(err) = self.store.upsert_secretary_preference(
                scope.as_deref(),
                cat,
                clean_answer,
                "clarification",
            ) {
                warn!("沉淀秘书偏好失败: {err}");
            }
        }

        let payload = action_payload.unwrap_or(serde_json::Value::Null);
        let mut refreshed_explicit = false;
        if let Some(kind) = action_kind.as_deref() {
            match kind {
                "set_session_project" => {
                    let hid = payload
                        .get("host_id")
                        .and_then(|v| v.as_str())
                        .or(answered.host_id.as_deref());
                    let tid = payload
                        .get("thread_id")
                        .and_then(|v| v.as_str())
                        .or(answered.thread_id.as_deref());
                    let proj = payload
                        .get("project_name")
                        .and_then(|v| v.as_str())
                        .map(str::trim)
                        .filter(|s| !s.is_empty());
                    let proj_hid = payload.get("project_host_id").and_then(|v| v.as_str());
                    if let (Some(h), Some(t), Some(p)) = (hid, tid, proj) {
                        if let Ok(Some((old_pk, new_pk))) =
                            self.store.set_manual_project_assignment(h, t, p, proj_hid)
                        {
                            if old_pk != new_pk {
                                self.digest_scheduler.mark_dirty(old_pk, now, 3);
                            }
                            self.digest_scheduler.mark_dirty(new_pk, now, 3);
                            let _ = self.store.prune_orphan_project_digests();
                        }
                    }
                }
                "create_priority_focus" => {
                    let proj = payload
                        .get("project_name")
                        .and_then(|v| v.as_str())
                        .or(answered.project_name.as_deref())
                        .unwrap_or("")
                        .trim()
                        .to_string();
                    let name = payload
                        .get("name")
                        .and_then(|v| v.as_str())
                        .unwrap_or(&proj)
                        .trim()
                        .to_string();
                    if !name.is_empty() {
                        self.save_new_priority_focus(ParsedFocusCreate {
                            name: name.clone(),
                            description: format!("由秘书确认升级的重点项目「{name}」"),
                            scope: "project".to_string(),
                            projects: if proj.is_empty() {
                                vec![name]
                            } else {
                                vec![proj]
                            },
                            keywords: Vec::new(),
                        });
                    }
                }
                "mark_session_done" => {
                    let hid = payload
                        .get("host_id")
                        .and_then(|v| v.as_str())
                        .or(answered.host_id.as_deref());
                    let tid = payload
                        .get("thread_id")
                        .and_then(|v| v.as_str())
                        .or(answered.thread_id.as_deref());
                    if let (Some(h), Some(t)) = (hid, tid) {
                        let _ = self.store.suppress_session_followup(h, t, false);
                        if let Ok(Some(sess)) = self.store.get_session(h, t) {
                            self.digest_scheduler.mark_dirty(sess.project_key(), now, 3);
                        }
                    }
                }
                "refresh_project_digest" => {
                    let hid = payload
                        .get("host_id")
                        .and_then(|v| v.as_str())
                        .or(answered.host_id.as_deref());
                    let proj = payload
                        .get("project_name")
                        .and_then(|v| v.as_str())
                        .or(answered.project_name.as_deref());
                    if let (Some(h), Some(p)) = (hid, proj) {
                        let pk = ProjectKey::new(h, p);
                        self.force_digest_projects.insert(pk.clone());
                        self.digest_scheduler.mark_immediate(pk, now);
                        let sessions = self.load_enriched_sessions();
                        self.dispatch_due_project_digests(now, &sessions).await;
                        refreshed_explicit = true;
                    }
                }
                _ => {}
            }
        }

        if save_as_preference && !refreshed_explicit {
            self.schedule_initial_missing_digests();
        }
        self.set_banner(if save_as_preference {
            "已确认并记住该秘书偏好，相关项目汇总将自动按新口径刷新"
        } else {
            "已处理该条秘书确认"
        });
    }

    /// 保存一条「秘书偏好」（支持来自设置页或项目卡片「纠偏」弹窗），并按需立即强制刷新对应项目汇总。
    async fn handle_save_secretary_preference(
        &mut self,
        scope_project: Option<&str>,
        category: SecretaryPrefCategory,
        rule_text: &str,
        source: &str,
        refresh_project: Option<ProjectKey>,
        now: i64,
    ) {
        let clean_rule = rule_text.trim();
        if clean_rule.is_empty() {
            self.set_banner("偏好规则内容不能为空");
            return;
        }
        if let Err(err) =
            self.store
                .upsert_secretary_preference(scope_project, category, clean_rule, source)
        {
            warn!("保存秘书偏好失败: {err}");
            self.set_banner("保存秘书偏好失败，请稍后重试");
            return;
        }
        if let Some(pk) = refresh_project {
            self.force_digest_projects.insert(pk.clone());
            self.digest_scheduler.mark_immediate(pk, now);
            let sessions = self.load_enriched_sessions();
            self.dispatch_due_project_digests(now, &sessions).await;
            self.set_banner("已记住偏好并正在按新口径刷新该项目汇总...");
        } else {
            self.schedule_initial_missing_digests();
            self.set_banner("已记住秘书偏好，受影响的项目汇总将自动按新口径刷新");
        }
    }

    /// 读取全部会话并装配子代理列表与高优主题命中徽章。
    fn load_enriched_sessions(&self) -> Vec<SessionRecord> {
        let mut sessions = self.store.list_top_sessions().unwrap_or_default();
        let active_focuses = self.store.list_priority_focuses(true).unwrap_or_default();
        let match_cache = self.store.get_priority_match_cache().unwrap_or_default();

        // 过滤已停用宿主的会话，避免被停用宿主的旧记录污染看板
        let enabled_hosts: HashSet<String> = {
            let mut set = HashSet::new();
            if self.local_enabled {
                set.insert(LOCAL_HOST_ID.to_string());
            }
            for (hid, rt) in &self.remote_hosts {
                if rt.enabled {
                    set.insert(hid.clone());
                }
            }
            set
        };
        enrich_sessions_with_focus_badges(
            &mut sessions,
            &active_focuses,
            &match_cache,
            Some(&self.live_subagents),
            &enabled_hosts,
        );
        sessions
    }

    /// 返回当前已连接且已完成本周期首次实时对账的宿主集合。
    ///
    /// 用于门控 `build_attention_and_notifications` 中的实时红色告警，避免冷启动或 SSH 重连完成首次对账前误报历史态。
    fn live_synced_host_ids(&self) -> HashSet<String> {
        let mut ids = HashSet::new();
        if self.local_enabled && self.local_last_sync_at.is_some() {
            ids.insert(LOCAL_HOST_ID.to_string());
        }
        for rt in self.remote_hosts.values() {
            if rt.enabled
                && rt.state == HostConnectionState::Connected
                && rt.synced_since_connect
            {
                ids.insert(rt.host_id.clone());
            }
        }
        ids
    }

    /// 汇总最新全局不可变快照并推送至前端；`emit_notifications` 控制是否对外广播常规系统通知。
    fn publish_snapshot(&mut self, emit_notifications: bool) {
        let sessions = self.load_enriched_sessions();
        self.publish_snapshot_with_sessions(sessions, emit_notifications);
    }

    /// 复用已加载会话列表构建不可变快照，并在语义指纹未变化时跳过无意义广播，避免前端空转重绘。
    fn publish_snapshot_with_sessions(
        &mut self,
        mut sessions: Vec<SessionRecord>,
        emit_notifications: bool,
    ) {
        let now = now_unix_ts();
        let mut focuses = self.store.list_priority_focuses(false).unwrap_or_default();
        let todos = self.store.list_priority_todos(None).unwrap_or_default();
        let live_synced_hosts = self.live_synced_host_ids();
        let (attention_items, notifications) = build_attention_and_notifications(
            &sessions,
            &focuses,
            &todos,
            &live_synced_hosts,
            &self.store,
            &self.config,
            &self.notification_prefs,
            emit_notifications,
            self.daemon_started_at,
            now,
        );

        if emit_notifications {
            for n in notifications {
                let _ = self.notification_tx.send(n);
            }
        }

        // 回填每个高优主题的实时命中会话数与待处理 TODO 数
        for focus in &mut focuses {
            focus.matched_session_count = sessions
                .iter()
                .filter(|s| {
                    !is_session_deferred(s, now)
                        && s.priority_badges.iter().any(|b| b.focus_id == focus.focus_id)
                })
                .count();
            // 与顶部「待我处理」与卡片完全同源：只计当前有效暴露的 DeepTodo，避免已归档/运行中/重复待办造成计数偏差
            focus.open_todo_count = attention_items
                .iter()
                .filter(|it| {
                    it.kind == AttentionKind::DeepTodo
                        && it.focus_id.as_deref() == Some(focus.focus_id.as_str())
                })
                .count();
        }

        let mut project_digests = self.store.list_project_digests().unwrap_or_else(|err| {
            warn!("构建快照时读取项目汇总失败: {err}");
            Vec::new()
        });
        for d in &mut project_digests {
            let pk = ProjectKey::new(&d.host_id, &d.project_name);
            d.is_refreshing = self.digest_scheduler.is_refreshing(&pk);
        }

        // 构建顶部宿主连接灯列表（local 固定首位，其余按名称排序）
        let mut hosts = Vec::new();
        let local_sessions = sessions
            .iter()
            .filter(|s| s.host_id == LOCAL_HOST_ID)
            .count();
        let local_running = sessions
            .iter()
            .filter(|s| s.host_id == LOCAL_HOST_ID && s.is_running())
            .count();
        hosts.push(HostInfo {
            host_id: LOCAL_HOST_ID.to_string(),
            display_name: "local".to_string(),
            ssh_alias: None,
            kind: HostKind::Local,
            enabled: self.local_enabled,
            connection_state: if self.local_enabled {
                HostConnectionState::Connected
            } else {
                HostConnectionState::Disabled
            },
            last_sync_at: self.local_last_sync_at,
            session_count: local_sessions,
            running_count: local_running,
        });
        let mut remote_list: Vec<&RemoteHostRuntime> = self.remote_hosts.values().collect();
        remote_list.sort_by(|a, b| a.display_name.cmp(&b.display_name));
        for rt in remote_list {
            let count = sessions.iter().filter(|s| s.host_id == rt.host_id).count();
            let running = sessions
                .iter()
                .filter(|s| s.host_id == rt.host_id && s.is_running())
                .count();
            hosts.push(HostInfo {
                host_id: rt.host_id.clone(),
                display_name: rt.display_name.clone(),
                ssh_alias: Some(rt.ssh_alias.clone()),
                kind: HostKind::RemoteSsh,
                enabled: rt.enabled,
                connection_state: rt.state.clone(),
                last_sync_at: rt.last_sync_at,
                session_count: count,
                running_count: running,
            });
        }

        let router_messages = self.store.list_router_messages(80).unwrap_or_default();
        // 仅裁剪广播给 GPUI 的快照副本，SQLite 与后台摘要链路仍保留完整 recent_agent_msgs
        for sess in &mut sessions {
            sess.recent_agent_msgs.clear();
        }

        let snapshot = DashboardSnapshot {
            generated_at: now,
            hosts,
            sessions,
            project_digests,
            priority_focuses: focuses,
            priority_todos: todos,
            attention_items,
            scheduled_tasks: self.store.list_scheduled_tasks().unwrap_or_default(),
            router_messages,
            router_is_busy: false,
            router_thread_id: self.store.get_meta(META_ROUTER_THREAD_ID).ok().flatten(),
            is_quiet_hours: is_now_quiet_hours(self.config.quiet_hours),
            status_banner: self.status_banner.as_ref().map(|(text, _)| text.clone()),
            model_settings: build_model_settings_view(&self.config, &self.codex_models),
            notification_prefs: self.notification_prefs.clone(),
            secretary_questions: self.store.list_secretary_questions(false).unwrap_or_default(),
            secretary_preferences: self.store.list_secretary_preferences().unwrap_or_default(),
            progress_suggestions: self.store.list_progress_suggestions(false).unwrap_or_default(),
        };
        let fp = compute_snapshot_semantic_fingerprint(&snapshot);
        if self.last_snapshot_fp == Some(fp) {
            return;
        }
        self.last_snapshot_fp = Some(fp);
        debug!(
            "publish_snapshot: ts={} hosts={:?} digests={} receivers={}",
            snapshot.generated_at,
            snapshot
                .hosts
                .iter()
                .map(|h| format!("{}:{}", h.display_name, h.connection_state.label_zh()))
                .collect::<Vec<_>>(),
            snapshot.project_digests.len(),
            self.snapshot_tx.receiver_count(),
        );
        let _ = self.snapshot_tx.send(Arc::new(snapshot));
    }

    /// 设置顶部短暂提示横幅。
    fn set_banner(&mut self, text: impl Into<String>) {
        self.status_banner = Some((text.into(), now_unix_ts()));
    }

    /// 关闭本地 IPC 监听、本机与所有远端 RPC 子进程。
    async fn shutdown_clients(&mut self) {
        if let Some(handle) = self.ipc_server_handle.take() {
            handle.abort();
        }
        remove_ipc_socket_if_exists(&self.config.ipc_socket_path);
        if let Some(c) = self.ephemeral_rpc.take() {
            c.close().await;
        }
        for (_, rt) in self.remote_hosts.iter_mut() {
            if let Some(c) = rt.client.take() {
                c.close().await;
            }
        }
    }
}

/// 从 JSON 数组或逗号分隔字符串提取去重非空字符串列表。
fn extract_string_list(val: Option<&Value>) -> Vec<String> {
    match val {
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .collect(),
        Some(Value::String(s)) => s
            .split([',', '，', ';', '；'])
            .map(str::trim)
            .filter(|item| !item.is_empty())
            .map(String::from)
            .collect(),
        _ => Vec::new(),
    }
}

/// 判断某会话是否处于「需用户介入或命中活跃高优主题」状态，用于把超过 72h 但仍在总览卡片上展示的项目纳入汇总。
fn session_needs_overview_visibility(
    sess: &SessionRecord,
    open_todo_keys: &HashSet<SessionKey>,
) -> bool {
    sess.is_high_priority()
        || !sess.anomalies.is_empty()
        || is_session_awaiting_user(sess)
        || open_todo_keys.contains(&sess.key())
}

/// 收集默认 72h「一屏总览」可见的全部项目键集合，确保高优主题与待处理项目（即便最新会话略超 72h）均能自动生成白话汇总。
fn collect_overview_digest_projects(
    sessions: &[SessionRecord],
    open_todo_keys: &HashSet<SessionKey>,
    now_ts: i64,
    window_secs: i64,
) -> HashSet<ProjectKey> {
    let mut out = HashSet::new();
    for sess in sessions {
        if is_session_deferred(sess, now_ts) {
            continue;
        }
        let within_window = now_ts.saturating_sub(sess.last_activity_at) <= window_secs;
        if sess.is_running()
            || sess.is_waiting_human()
            || within_window
            || session_needs_overview_visibility(sess, open_todo_keys)
        {
            out.insert(sess.project_key());
        }
    }
    out
}

/// 为单个项目挑选参与 Project Digest 的代表会话：
/// 1. 优先仅取当前运行中、等待人工或落在默认活跃窗口（72h）内的会话，避免把 4–7 天前已完结历史混入活跃项目；
/// 2. 若该项目在 72h 内无会话但因高优主题或待处理项仍展示在一屏总览（如 `volc-tsa`），则精确取这些可见会话；
/// 3. 若用户切到 `7d/全部` 手动刷新纯历史项目，最后再兜底取最近 3 条会话。
fn select_project_digest_sessions(
    sessions: &[SessionRecord],
    project_key: &ProjectKey,
    open_todo_keys: &HashSet<SessionKey>,
    now_ts: i64,
    window_secs: i64,
) -> Vec<SessionRecord> {
    let project_all: Vec<&SessionRecord> = sessions
        .iter()
        .filter(|s| {
            s.project_key() == *project_key && !is_session_deferred(s, now_ts)
        })
        .collect();
    if project_all.is_empty() {
        return Vec::new();
    }

    let recent: Vec<SessionRecord> = project_all
        .iter()
        .copied()
        .filter(|s| {
            s.is_running()
                || s.is_waiting_human()
                || now_ts.saturating_sub(s.last_activity_at) <= window_secs
        })
        .cloned()
        .collect();
    if !recent.is_empty() {
        return recent;
    }

    let mut overview_visible: Vec<SessionRecord> = project_all
        .iter()
        .copied()
        .filter(|s| session_needs_overview_visibility(s, open_todo_keys))
        .cloned()
        .collect();
    if !overview_visible.is_empty() {
        overview_visible.sort_by(|a, b| b.last_activity_at.cmp(&a.last_activity_at));
        overview_visible.truncate(5);
        return overview_visible;
    }

    let mut fallback: Vec<SessionRecord> = project_all.into_iter().cloned().collect();
    fallback.sort_by(|a, b| b.last_activity_at.cmp(&a.last_activity_at));
    fallback.truncate(3);
    fallback
}

/// 将单条会话格式化为项目目录中的代表性示例（优先附上简短任务目标，帮助分类器理解项目语义边界）。
fn format_catalog_sample_title(session: &SessionRecord) -> String {
    if !session.summary.mission.trim().is_empty() {
        format!(
            "{}（{}）",
            truncate_chars(&session.display_title, 28),
            truncate_chars(&session.summary.mission, 36)
        )
    } else {
        truncate_chars(&session.display_title, 42)
    }
}

/// 构建供未归属会话语义归类参考的已有项目与专题目录（正式 Desktop 项目最多 30 个 + 活跃专题最多 15 个）。
///
/// 每个项目最多附带 6 条最近活跃会话示例及截断后的项目汇总描述，减少因窗口过窄导致的误兜底到「其他事项」。
fn build_project_classification_catalog(
    sessions: &[SessionRecord],
    digests: &[ProjectDigest],
) -> Vec<ProjectCatalogEntry> {
    let digest_map: HashMap<ProjectKey, String> = digests
        .iter()
        .filter_map(|digest| {
            let cleaned = collapse_whitespace(&digest.progress_summary);
            if cleaned.is_empty() {
                None
            } else {
                Some((
                    ProjectKey::new(&digest.host_id, &digest.project_name),
                    truncate_chars(&cleaned, 140),
                ))
            }
        })
        .collect();
    let mut desktop_groups: HashMap<ProjectKey, Vec<&SessionRecord>> = HashMap::new();
    let mut topic_groups: HashMap<ProjectKey, Vec<&SessionRecord>> = HashMap::new();
    for s in sessions {
        if s.project_source == "desktop" {
            desktop_groups
                .entry(ProjectKey::new(&s.host_id, &s.project_name))
                .or_default()
                .push(s);
        } else if matches!(s.project_source.as_str(), "auto_topic" | "user_manual")
            && s.project_name != OTHER_TASKS_PROJECT_NAME
        {
            topic_groups.entry(s.project_key()).or_default().push(s);
        }
    }

    let mut entries = Vec::new();
    let mut desktop_list: Vec<(ProjectKey, Vec<&SessionRecord>)> = desktop_groups.into_iter().collect();
    desktop_list.sort_by(|(_, a), (_, b)| {
        let max_a = a.iter().map(|s| s.last_activity_at).max().unwrap_or(0);
        let max_b = b.iter().map(|s| s.last_activity_at).max().unwrap_or(0);
        max_b.cmp(&max_a)
    });
    let mut seen_keys: HashSet<ProjectKey> = HashSet::new();
    for (pk, mut members) in desktop_list.into_iter().take(30) {
        members.sort_by(|a, b| b.last_activity_at.cmp(&a.last_activity_at));
        let host_display = members
            .first()
            .map(|s| s.host_display_name.clone())
            .unwrap_or_else(|| pk.host_id.clone());
        let sample_titles = members
            .iter()
            .take(6)
            .map(|s| format_catalog_sample_title(s))
            .collect();
        let digest_summary = digest_map.get(&pk).cloned();
        seen_keys.insert(pk.clone());
        entries.push(ProjectCatalogEntry {
            host_id: pk.host_id,
            host_display,
            project_name: pk.project_name,
            source: "desktop".to_string(),
            sample_titles,
            digest_summary,
        });
    }

    let mut topic_list: Vec<(ProjectKey, Vec<&SessionRecord>)> = topic_groups
        .into_iter()
        .filter(|(pk, _)| !seen_keys.contains(pk))
        .collect();
    topic_list.sort_by(|(_, a), (_, b)| {
        let max_a = a.iter().map(|s| s.last_activity_at).max().unwrap_or(0);
        let max_b = b.iter().map(|s| s.last_activity_at).max().unwrap_or(0);
        max_b.cmp(&max_a)
    });
    for (pk, mut members) in topic_list.into_iter().take(15) {
        members.sort_by(|a, b| b.last_activity_at.cmp(&a.last_activity_at));
        let mut host_names: Vec<String> = Vec::new();
        for m in &members {
            if !host_names.iter().any(|h| h == &m.host_display_name) {
                host_names.push(m.host_display_name.clone());
            }
        }
        let sample_titles = members
            .iter()
            .take(6)
            .map(|s| format_catalog_sample_title(s))
            .collect();
        let digest_summary = digest_map.get(&pk).cloned();
        entries.push(ProjectCatalogEntry {
            host_id: pk.host_id,
            host_display: host_names.join(" · "),
            project_name: pk.project_name,
            source: "auto_topic".to_string(),
            sample_titles,
            digest_summary,
        });
    }
    entries
}

/// 解析 IPC 暂缓参数中的恢复时间戳：支持 `resume_at`（Unix 秒）、`resume_at_iso` / `resume_at_text`（灵活本地时间）与 `defer_hours`。
fn resolve_ipc_resume_at(params: &Value, never_remind: bool, now: i64) -> Option<i64> {
    if never_remind {
        return None;
    }
    if let Some(ts) = params.get("resume_at").and_then(Value::as_i64) {
        return Some(ts);
    }
    if let Some(text) = params
        .get("resume_at_iso")
        .or_else(|| params.get("resume_at_text"))
        .and_then(Value::as_str)
    {
        if let Some(ts) = parse_flexible_resume_datetime(text, now) {
            return Some(ts);
        }
    }
    let hours = params
        .get("defer_hours")
        .and_then(Value::as_i64)
        .unwrap_or(24)
        .max(1);
    Some(now + hours * 3600)
}

/// 将跨会话「进度建议」序列化为面向 MCP / SuperAgent 的简洁 JSON 结构。
fn serialize_progress_suggestion_for_ipc(sug: ProgressSuggestion) -> Value {
    json!({
        "suggestion_id": sug.suggestion_id,
        "kind": sug.kind.as_str(),
        "title": sug.title,
        "rationale": sug.rationale,
        "suggested_resume_at": sug.suggested_resume_at,
        "suggested_never_remind": sug.suggested_never_remind,
        "suggested_condition_note": sug.suggested_condition_note,
        "items": sug.items.into_iter().map(|it| json!({
            "host_id": it.host_id,
            "host_name": it.host_name,
            "thread_id": it.thread_id,
            "project_name": it.project_name,
            "session_title": it.session_title,
            "reason_snippet": it.reason_snippet,
            "evidence_thread_id": it.evidence_thread_id,
        })).collect::<Vec<_>>(),
        "created_at": sug.created_at,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use router_core::models::{
        FollowupState, LivingSummary, RouterChatMessage, RouterChatRole, SessionDeferState,
        SessionPriorityBadge,
    };

    fn make_session(
        project: &str,
        thread_id: &str,
        status: &str,
        age_hours: i64,
        now_ts: i64,
        followup: Option<&str>,
        high_priority: bool,
    ) -> SessionRecord {
        let mut followup_state = FollowupState::default();
        followup_state.status = followup.map(String::from);
        let mut priority_badges = Vec::new();
        if high_priority {
            priority_badges.push(SessionPriorityBadge {
                focus_id: "f1".to_string(),
                focus_name: "高优主题".to_string(),
                scope: "topic".to_string(),
                reason: "test".to_string(),
            });
        }
        SessionRecord {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            thread_id: thread_id.to_string(),
            parent_thread_id: None,
            project_name: project.to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: None,
            display_title: thread_id.to_string(),
            title_source: "user_manual".to_string(),
            preview: String::new(),
            cwd: None,
            git_branch: None,
            rollout_path: None,
            source_kind: "cli".to_string(),
            is_automation: false,
            status: status.to_string(),
            active_flags: Vec::new(),
            active_turn_id: None,
            latest_turn_id: None,
            latest_turn_status: None,
            latest_turn_error: None,
            has_unread: false,
            last_activity_at: now_ts - age_hours * 3600,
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
            followup: followup_state,
            defer: SessionDeferState::default(),
            muted_until: None,
            updated_at: now_ts,
            subagents: Vec::new(),
            priority_badges,
            folded_automation_count: 0,
        }
    }

    #[test]
    fn test_overview_digest_includes_priority_and_awaiting_project_beyond_72h() {
        let now = 2_000_000;
        let window_secs = 72 * 3600;
        // 模拟 volc-tsa：最新会话 77h 前（略超 72h），但命中高优主题且有 awaiting_user；另有一条 102h 前已完结旧会话
        let s1 = make_session("volc-tsa", "t-sync", "notLoaded", 77, now, Some("awaiting_user"), true);
        let s2 = make_session("volc-tsa", "t-spike", "notLoaded", 102, now, Some("awaiting_user"), false);
        let s3 = make_session("volc-tsa", "t-done", "notLoaded", 103, now, Some("completed"), false);
        let sessions = vec![s1, s2, s3];
        let open_todos: HashSet<SessionKey> =
            [SessionKey::new("remote-ssh-discovered:devbox", "t-sync")].into_iter().collect();

        let projects = collect_overview_digest_projects(&sessions, &open_todos, now, window_secs);
        let pk = ProjectKey::new("remote-ssh-discovered:devbox", "volc-tsa");
        assert!(projects.contains(&pk));

        let picked = select_project_digest_sessions(&sessions, &pk, &open_todos, now, window_secs);
        let picked_ids: Vec<&str> = picked.iter().map(|s| s.thread_id.as_str()).collect();
        // 仅纳入可见的高优/待拍板会话，不混入已完结的历史会话
        assert_eq!(picked_ids, vec!["t-sync", "t-spike"]);
    }

    #[test]
    fn test_active_project_digest_stays_scoped_to_72h_window() {
        let now = 2_000_000;
        let window_secs = 72 * 3600;
        // 模拟 FaultScout：既有 1h 活跃主线，又有 6 天前 awaiting_user 旧会话，汇总时只应聚焦 72h 主线
        let active = make_session("FaultScout", "t-mcp", "active", 1, now, Some("waiting_external"), true);
        let old_awaiting = make_session("FaultScout", "t-arch", "notLoaded", 147, now, Some("awaiting_user"), true);
        let sessions = vec![active, old_awaiting];
        let open_todos = HashSet::new();
        let pk = ProjectKey::new("remote-ssh-discovered:devbox", "FaultScout");

        let picked = select_project_digest_sessions(&sessions, &pk, &open_todos, now, window_secs);
        let picked_ids: Vec<&str> = picked.iter().map(|s| s.thread_id.as_str()).collect();
        assert_eq!(picked_ids, vec!["t-mcp"]);
    }

    #[test]
    fn test_overview_digest_excludes_completed_session_with_stale_summary_awaiting() {
        let now = 2_000_000;
        let window_secs = 72 * 3600;
        let s1 = make_session("volc-tsa", "t-sync", "notLoaded", 77, now, Some("awaiting_user"), true);
        let mut s2 = make_session("volc-tsa", "t-spike", "notLoaded", 102, now, Some("completed"), false);
        // 模拟历史旧 summary 残留 awaiting_user，但 followup.status 已显式标为 completed
        s2.summary.followup_status = Some("awaiting_user".to_string());
        let sessions = vec![s1, s2];
        let open_todos: HashSet<SessionKey> =
            [SessionKey::new("remote-ssh-discovered:devbox", "t-sync")].into_iter().collect();
        let pk = ProjectKey::new("remote-ssh-discovered:devbox", "volc-tsa");

        let picked = select_project_digest_sessions(&sessions, &pk, &open_todos, now, window_secs);
        let picked_ids: Vec<&str> = picked.iter().map(|s| s.thread_id.as_str()).collect();
        assert_eq!(picked_ids, vec!["t-sync"]);
    }

    #[test]
    fn test_overview_digest_excludes_deferred_and_hold_sessions() {
        let now = 2_000_000;
        let window_secs = 72 * 3600;
        let active = make_session("tsa", "t-active", "idle", 2, now, Some("completed"), false);
        let on_hold = make_session("tsa", "t-onhold", "notLoaded", 4, now, Some("on_hold"), false);
        let mut hold_prefix = make_session("volc-tsa", "t-hold", "idle", 1, now, Some("completed"), true);
        hold_prefix.display_title = "【HOLD】确认 P0 通知接收器生效条件".to_string();
        let mut timed = make_session("tsa", "t-timed", "idle", 1, now, Some("awaiting_user"), false);
        timed.defer.resume_at = Some(now + 3600);
        let mut never = make_session("tsa", "t-never", "idle", 1, now, Some("awaiting_user"), false);
        never.defer.never_remind = true;

        let sessions = vec![active, on_hold, hold_prefix, timed, never];
        let open_todos = HashSet::new();

        let projects = collect_overview_digest_projects(&sessions, &open_todos, now, window_secs);
        let pk_tsa = ProjectKey::new("remote-ssh-discovered:devbox", "tsa");
        let pk_volc = ProjectKey::new("remote-ssh-discovered:devbox", "volc-tsa");
        assert!(projects.contains(&pk_tsa));
        assert!(
            !projects.contains(&pk_volc),
            "仅含【HOLD】暂缓会话的项目不应进入一屏总览汇总"
        );

        let picked = select_project_digest_sessions(&sessions, &pk_tsa, &open_todos, now, window_secs);
        let picked_ids: Vec<&str> = picked.iter().map(|s| s.thread_id.as_str()).collect();
        assert_eq!(picked_ids, vec!["t-active"]);
    }

    #[test]
    fn test_overview_digest_merges_cross_host_topic_sessions() {
        let now = 2_000_000;
        let window_secs = 72 * 3600;
        let mut local_s = make_session("Codex Router", "t-local", "active", 1, now, None, false);
        local_s.host_id = LOCAL_HOST_ID.to_string();
        local_s.host_display_name = "local".to_string();
        local_s.project_source = "auto_topic".to_string();
        local_s.project_host_id = Some(router_core::config::CROSS_HOST_GROUP_ID.to_string());

        let mut remote_s = make_session("Codex Router", "t-remote", "idle", 2, now, Some("awaiting_user"), false);
        remote_s.project_source = "auto_topic".to_string();
        remote_s.project_host_id = Some(router_core::config::CROSS_HOST_GROUP_ID.to_string());

        let sessions = vec![local_s, remote_s];
        let open_todos = HashSet::new();
        let pk = ProjectKey::new(router_core::config::CROSS_HOST_GROUP_ID, "Codex Router");
        let projects = collect_overview_digest_projects(&sessions, &open_todos, now, window_secs);
        assert!(projects.contains(&pk));

        let picked = select_project_digest_sessions(&sessions, &pk, &open_todos, now, window_secs);
        assert_eq!(picked.len(), 2);
        assert!(picked.iter().any(|s| s.host_id == LOCAL_HOST_ID && s.thread_id == "t-local"));
        assert!(picked.iter().any(|s| s.host_id == "remote-ssh-discovered:devbox" && s.thread_id == "t-remote"));
    }

    #[test]
    fn test_project_classification_catalog_includes_six_samples_and_digest_summary() {
        let now = 2_000_000;
        let mut sessions = Vec::new();
        for idx in 1..=8 {
            let mut sess = make_session(
                "volc-tsa",
                &format!("t-{idx}"),
                "idle",
                (10 - idx) as i64,
                now,
                Some("completed"),
                false,
            );
            sess.display_title = format!("告警事项 #{idx}");
            if idx == 8 {
                sess.summary.mission = "控制 MaaS 与 PaaS 告警投递开关".to_string();
            }
            sessions.push(sess);
        }
        let digests = vec![ProjectDigest {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            project_name: "volc-tsa".to_string(),
            progress_summary: "已完成内网同步架构改造，正在核验 MaaS/PaaS 告警投递开关。".to_string(),
            workstreams: Vec::new(),
            key_todos: Vec::new(),
            source_fingerprint: "fp-1".to_string(),
            updated_at: now,
            is_refreshing: false,
        }];

        let catalog = build_project_classification_catalog(&sessions, &digests);
        assert_eq!(catalog.len(), 1);
        let entry = &catalog[0];
        assert_eq!(entry.project_name, "volc-tsa");
        assert_eq!(entry.sample_titles.len(), 6);
        assert_eq!(
            entry.sample_titles[0],
            "告警事项 #8（控制 MaaS 与 PaaS 告警投递开关）"
        );
        assert_eq!(entry.sample_titles[5], "告警事项 #3");
        assert_eq!(
            entry.digest_summary.as_deref(),
            Some("已完成内网同步架构改造，正在核验 MaaS/PaaS 告警投递开关。")
        );
    }

    #[test]
    fn test_initial_persisted_snapshot_preloads_sqlite_without_false_red_alerts() {
        let now = now_unix_ts();
        let dir = std::env::temp_dir().join(format!(
            "codex_router_init_snap_{}_{}",
            std::process::id(),
            now
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let db_path = dir.join("state.sqlite");
        let store = RouterStore::open(&db_path).unwrap();

        // 预写入 1 条历史硬错误会话（启动尚未完成实时对账前不应误报红级告警）、1 条待拍板会话、项目汇总、高优主题与 Router 对话
        let mut err_sess = make_session(
            "volc-tsa",
            "t-old-err",
            "systemError",
            2,
            now,
            None,
            false,
        );
        err_sess.host_id = LOCAL_HOST_ID.to_string();
        err_sess.host_display_name = "local".to_string();
        err_sess.active_flags = vec!["waitingOnApproval".to_string()];
        err_sess.latest_turn_error = Some(serde_json::json!({"message": "historical disconnect"}));
        store.upsert_session_facts(&err_sess).unwrap();

        let mut awaiting_sess = make_session(
            "volc-tsa",
            "t-await",
            "idle",
            1,
            now,
            Some("awaiting_user"),
            false,
        );
        awaiting_sess.host_id = LOCAL_HOST_ID.to_string();
        awaiting_sess.host_display_name = "local".to_string();
        awaiting_sess.summary.followup_status = Some("awaiting_user".to_string());
        store.upsert_session_facts(&awaiting_sess).unwrap();
        store
            .save_session_summary(
                LOCAL_HOST_ID,
                "t-await",
                &awaiting_sess.summary,
                None,
            )
            .unwrap();

        store
            .upsert_project_digest(&ProjectDigest {
                host_id: LOCAL_HOST_ID.to_string(),
                project_name: "volc-tsa".to_string(),
                progress_summary: "已有持久化项目进展".to_string(),
                workstreams: Vec::new(),
                key_todos: Vec::new(),
                source_fingerprint: "fp-init".to_string(),
                updated_at: now - 120,
                is_refreshing: false,
            })
            .unwrap();
        store
            .upsert_priority_focus(&PriorityFocus {
                focus_id: "focus-1".to_string(),
                name: "核心专项".to_string(),
                description: "测试".to_string(),
                scope: "topic".to_string(),
                projects: vec!["volc-tsa".to_string()],
                keywords: vec!["volc-tsa".to_string()],
                pinned_thread_ids: Vec::new(),
                excluded_thread_ids: Vec::new(),
                state: "active".to_string(),
                last_user_engagement_at: now - 100,
                initial_scan_done: true,
                last_todo_scan_at: None,
                scan_cursors: std::collections::BTreeMap::new(),
                fadeout_candidate_since: None,
                fadeout_prompted_at: None,
                fadeout_cooldown_until: None,
                created_at: now - 3600,
                updated_at: now - 100,
                matched_session_count: 0,
                open_todo_count: 0,
            })
            .unwrap();
        store
            .save_router_message(&RouterChatMessage {
                message_id: "msg-1".to_string(),
                role: RouterChatRole::Assistant,
                content: "历史对话已落盘".to_string(),
                created_at: now - 60,
                is_streaming: false,
                dispatch_proposal: None,
            })
            .unwrap();

        let mut config = RouterConfig::default();
        config.codex_home = dir.clone();
        config.db_path = db_path;
        let codex_models = CodexModelDiscovery::default();
        let discovery = DesktopGlobalDiscovery::default();

        let snap = build_initial_persisted_snapshot(&store, &config, &codex_models, &discovery);
        assert_eq!(snap.sessions.len(), 2, "启动首帧必须立即包含持久化会话");
        assert_eq!(snap.project_digests.len(), 1, "启动首帧必须立即包含持久化项目汇总");
        assert_eq!(snap.priority_focuses.len(), 1, "启动首帧必须立即包含持久化高优主题");
        assert_eq!(snap.router_messages.len(), 1, "启动首帧必须立即包含历史 Router 对话");
        let (red_cnt, amber_cnt) = snap.attention_counts();
        assert_eq!(red_cnt, 0, "实时对账完成前不得对历史会话误报红级告警");
        assert_eq!(amber_cnt, 1, "持久化待拍板项应在首帧立即可见");

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_snapshot_semantic_fingerprint_dedups_within_same_minute() {
        let base_ts = 1_700_000_040; // 恰好为 60 的整数倍
        let mut snap = DashboardSnapshot {
            generated_at: base_ts,
            hosts: Vec::new(),
            sessions: Vec::new(),
            project_digests: Vec::new(),
            priority_focuses: Vec::new(),
            priority_todos: Vec::new(),
            attention_items: Vec::new(),
            scheduled_tasks: Vec::new(),
            router_messages: Vec::new(),
            router_is_busy: false,
            router_thread_id: None,
            is_quiet_hours: false,
            status_banner: None,
            model_settings: ModelSettingsView::default(),
            notification_prefs: NotificationPreferences::default(),
            secretary_questions: Vec::new(),
            secretary_preferences: Vec::new(),
            progress_suggestions: Vec::new(),
        };
        snap.hosts.push(HostInfo {
            host_id: LOCAL_HOST_ID.to_string(),
            display_name: "local".to_string(),
            ssh_alias: None,
            kind: HostKind::Local,
            enabled: true,
            connection_state: HostConnectionState::Connected,
            last_sync_at: Some(base_ts),
            session_count: 1,
            running_count: 0,
        });
        snap.sessions.push(make_session(
            "volc-tsa",
            "t-1",
            "idle",
            1,
            base_ts,
            None,
            false,
        ));
        snap.sessions[0].subagents.push(router_core::models::SubagentRecord {
            host_id: LOCAL_HOST_ID.to_string(),
            thread_id: "sub-1".to_string(),
            parent_thread_id: "t-1".to_string(),
            nickname: "helper".to_string(),
            role: Some("explorer".to_string()),
            status: "active".to_string(),
            last_activity_at: base_ts,
            preview: "scan".to_string(),
        });

        let fp1 = compute_snapshot_semantic_fingerprint(&snap);

        // 同一分钟内推进 generated_at、last_sync_at 和 session.updated_at，不应触发无意义 UI 重绘
        let mut same_min = snap.clone();
        same_min.generated_at = base_ts + 59;
        same_min.hosts[0].last_sync_at = Some(base_ts + 59);
        same_min.sessions[0].updated_at = base_ts + 59;
        // 运行中会话每 5 秒刷新的秒级活跃时间与 UI 不展示的内部工具流字段也不应穿透去重
        same_min.sessions[0].last_activity_at = snap.sessions[0].last_activity_at + 25;
        same_min.sessions[0].subagents[0].last_activity_at = base_ts + 25;
        same_min.sessions[0].last_seen_item_id = Some("item-99".to_string());
        same_min.sessions[0].in_progress_detail = Some("running cargo test".to_string());
        same_min.sessions[0].recent_agent_msgs = vec!["step 2".to_string()];
        same_min.sessions[0].recent_commands = vec![serde_json::json!({"cmd": "rg foo"})];
        same_min.sessions[0].recent_files = vec!["src/main.rs".to_string()];
        same_min.sessions[0].opening_user_prompt = "prompt".to_string();
        same_min.sessions[0].project_classify_fp = "fp-new".to_string();
        same_min.sessions[0].rollout_path = Some("/tmp/rollout.jsonl".to_string());
        assert_eq!(compute_snapshot_semantic_fingerprint(&same_min), fp1);

        // 子代理状态发生真实变化时必须刷新 UI
        let mut sub_changed = snap.clone();
        sub_changed.sessions[0].subagents[0].status = "idle".to_string();
        assert_ne!(compute_snapshot_semantic_fingerprint(&sub_changed), fp1);

        // 跨分钟边界后需刷新相对时间（如「1 分钟前」→「2 分钟前」）
        let mut next_min = snap.clone();
        next_min.generated_at = base_ts + 60;
        assert_ne!(compute_snapshot_semantic_fingerprint(&next_min), fp1);

        // 同分钟内发生实质状态变化必须立即触发广播
        let mut changed_status = snap.clone();
        changed_status.sessions[0].status = "active".to_string();
        assert_ne!(compute_snapshot_semantic_fingerprint(&changed_status), fp1);

        let mut changed_banner = snap.clone();
        changed_banner.status_banner = Some("正在刷新...".to_string());
        assert_ne!(compute_snapshot_semantic_fingerprint(&changed_banner), fp1);
    }

    /// 验证持久化模型设置恢复可正确覆盖 Router 对话、项目汇总、单会话摘要与后台归类/扫描模型和档位。
    #[test]
    fn test_apply_persisted_model_settings_restores_router_and_background_overrides() {
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_model_meta_test_{}.sqlite",
            Uuid::new_v4().simple()
        ));
        let store = RouterStore::open(&tmp).expect("打开临时库");
        store
            .set_meta(META_BACKGROUND_MODEL, "auto/deepseek-v4.1-flash")
            .expect("写入 bg model");
        store
            .set_meta(META_BACKGROUND_EFFORT, "high")
            .expect("写入 bg effort");

        let mut cfg = RouterConfig::default();
        let discovery = CodexModelDiscovery {
            default_model: Some("group/gemini-4-neon".to_string()),
            provider_label: "default".to_string(),
            available_models: Vec::new(),
        };
        apply_persisted_model_settings(&mut cfg, &store, &discovery);
        assert_eq!(
            cfg.priority_match_model.as_deref(),
            Some("auto/deepseek-v4.1-flash")
        );
        assert_eq!(
            cfg.priority_todo_scan_model.as_deref(),
            Some("auto/deepseek-v4.1-flash")
        );
        assert_eq!(cfg.priority_match_effort, "high");
        assert_eq!(cfg.priority_todo_scan_effort, "high");

        let view = build_model_settings_view(&cfg, &discovery);
        assert_eq!(
            view.background_model.as_deref(),
            Some("auto/deepseek-v4.1-flash")
        );
        assert_eq!(view.background_effort, "high");

        // 切回 __default__ 哨兵值后应恢复为 None（跟随本机 Codex 默认）
        store
            .set_meta(META_BACKGROUND_MODEL, MODEL_META_DEFAULT_SENTINEL)
            .expect("复位 bg model");
        apply_persisted_model_settings(&mut cfg, &store, &discovery);
        assert_eq!(cfg.priority_match_model, None);
        assert_eq!(cfg.priority_todo_scan_model, None);
        let _ = std::fs::remove_file(&tmp);
    }

    /// 验证 ephemeral RPC 回收状态机：未达阈值继续接单、达阈值且有在途时只排空、在途归零后立刻回收。
    #[test]
    fn test_evaluate_ephemeral_rpc_recycle_state_machine() {
        assert_eq!(
            evaluate_ephemeral_rpc_recycle(false, 99, 0, 40),
            EphemeralRpcRecycleAction::AcceptNew
        );
        assert_eq!(
            evaluate_ephemeral_rpc_recycle(true, 39, 2, 40),
            EphemeralRpcRecycleAction::AcceptNew
        );
        assert_eq!(
            evaluate_ephemeral_rpc_recycle(true, 40, 1, 40),
            EphemeralRpcRecycleAction::DrainOnly
        );
        assert_eq!(
            evaluate_ephemeral_rpc_recycle(true, 40, 0, 40),
            EphemeralRpcRecycleAction::RecycleNow
        );
    }

    /// 验证常规系统通知开关持久化，以及秘书偏好变化仅使受影响项目的汇总源指纹失效。
    #[test]
    fn test_notification_prefs_persistence_and_digest_fingerprint_invalidation() {
        let now = now_unix_ts();
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_notif_pref_{}_{}.sqlite",
            std::process::id(),
            now
        ));
        let store = RouterStore::open(&tmp).expect("打开临时库");
        assert_eq!(load_notification_prefs(&store), NotificationPreferences::default());

        let mut custom = NotificationPreferences::default();
        custom.scheduled_tasks = false;
        custom.todo_and_fadeout = false;
        save_notification_prefs(&store, &custom);
        assert_eq!(load_notification_prefs(&store), custom);

        let sess = make_session("FaultScout", "t-1", "idle", 1, now, Some("completed"), false);
        let base_fp = compute_project_digest_fingerprint_with_prefs(&[&sess], &[], &[], "FaultScout");
        let other_pref = store
            .upsert_secretary_preference(
                Some("volc-tsa"),
                SecretaryPrefCategory::Terminology,
                "使用内网数据同步表述",
                "manual",
            )
            .expect("写入其他项目偏好");
        let unaffected_fp = compute_project_digest_fingerprint_with_prefs(
            &[&sess],
            &[],
            &[other_pref.clone()],
            "FaultScout",
        );
        assert_eq!(
            base_fp, unaffected_fp,
            "其他项目的专属偏好不应导致 FaultScout 汇总指纹失效"
        );

        let matching_pref = store
            .upsert_secretary_preference(
                Some("FaultScout"),
                SecretaryPrefCategory::Terminology,
                "用中文直呼命名空间远端 MCP，不写英文简称",
                "inline_correction",
            )
            .expect("写入本项目偏好");
        let changed_fp = compute_project_digest_fingerprint_with_prefs(
            &[&sess],
            &[],
            &[other_pref, matching_pref],
            "FaultScout",
        );
        assert_ne!(
            base_fp, changed_fp,
            "命中本项目的偏好写入后必须变化指纹以触发项目汇总刷新"
        );
        let _ = std::fs::remove_file(&tmp);
    }

    /// 验证回答秘书确认能正确沉淀长期偏好并执行联动动作（如升级为高优主题）。
    #[tokio::test]
    async fn test_answer_secretary_question_saves_pref_and_executes_action() {
        let now = now_unix_ts();
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_sec_ans_{}_{}.sqlite",
            std::process::id(),
            now
        ));
        let store = RouterStore::open(&tmp).expect("打开临时库");
        let mut cfg = RouterConfig::default();
        cfg.db_path = tmp.clone();
        cfg.enable_llm = false;

        let (snap_tx, _snap_rx) = watch::channel(Arc::new(DashboardSnapshot::default()));
        let (notif_tx, _notif_rx) = broadcast::channel(16);
        let (act_tx, _act_rx) = broadcast::channel(16);
        let (_cmd_tx, cmd_rx) = mpsc::unbounded_channel();
        let mut runtime = DaemonRuntime::new(
            cfg,
            store.clone(),
            snap_tx,
            notif_tx,
            act_tx,
            cmd_rx,
            DesktopGlobalDiscovery::default(),
            CodexModelDiscovery::default(),
            0,
        );

        let q = SecretaryQuestion {
            question_id: "sq_test_1".to_string(),
            kind: SecretaryQuestionKind::Priority,
            host_id: Some("remote-ssh-discovered:devbox".to_string()),
            project_name: Some("time_series".to_string()),
            thread_id: None,
            dedup_key: "priority_promo:time_series".to_string(),
            question: "要将 time_series 升级为高优主题吗？".to_string(),
            context: "近 3 天已有 3 条活跃会话".to_string(),
            current_guess: "暂按普通项目跟踪".to_string(),
            options: Vec::new(),
            state: "open".to_string(),
            answer_text: None,
            snoozed_until: None,
            created_at: now,
            updated_at: now,
        };
        assert!(runtime.try_enqueue_secretary_question(q, now));

        runtime
            .handle_answer_secretary_question(
                "sq_test_1",
                "time_series 作为近期核心项目重点跟踪",
                true,
                Some(SecretaryPrefCategory::Grouping),
                Some("time_series".to_string()),
                Some("create_priority_focus".to_string()),
                Some(serde_json::json!({"name": "time_series", "project_name": "time_series"})),
                now + 5,
            )
            .await;

        assert!(store.list_secretary_questions(false).unwrap().is_empty());
        let prefs = store.list_secretary_preferences().unwrap();
        assert_eq!(prefs.len(), 1);
        assert_eq!(prefs[0].scope_project.as_deref(), Some("time_series"));
        let focuses = store.list_priority_focuses(true).unwrap();
        assert_eq!(focuses.len(), 1);
        assert_eq!(focuses[0].name, "time_series");
        let _ = std::fs::remove_file(&tmp);
    }

    /// 验证进度建议采纳（批量暂缓）以及 IPC `session_detail` 末条回复预览与 `alerts_control(batch_defer)` 链路。
    #[tokio::test]
    async fn test_apply_progress_suggestion_and_ipc_detail_preview() {
        let now = now_unix_ts();
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_prog_sug_{}_{}.sqlite",
            std::process::id(),
            now
        ));
        let store = RouterStore::open(&tmp).expect("打开临时库");
        let mut cfg = RouterConfig::default();
        cfg.db_path = tmp.clone();
        cfg.enable_llm = false;

        let mut s1 = make_session(
            "ByteBrain",
            "thr_bb_1",
            "idle",
            2,
            now,
            Some("awaiting_user"),
            false,
        );
        s1.host_id = LOCAL_HOST_ID.to_string();
        s1.host_display_name = "local".to_string();
        s1.recent_agent_msgs = vec!["第一段分析\n\n最终结论：等待上游发布窗口解除后再验证。".to_string()];
        s1.opening_user_prompt = "帮我看下线上是否能直接发布".to_string();
        let mut s2 = make_session(
            "ByteBrain",
            "thr_bb_2",
            "idle",
            3,
            now,
            Some("awaiting_user"),
            false,
        );
        s2.host_id = LOCAL_HOST_ID.to_string();
        s2.host_display_name = "local".to_string();
        store.upsert_session_facts(&s1).unwrap();
        store.upsert_session_facts(&s2).unwrap();

        let sug = ProgressSuggestion {
            suggestion_id: "ps_demo_1".to_string(),
            kind: ProgressSuggestionKind::BatchDefer,
            dedup_key: "batch_defer:window_1".to_string(),
            title: "上游发布窗口开启前暂缓 2 条相关会话".to_string(),
            rationale: "两条会话都受同一上游变更窗口阻塞".to_string(),
            suggested_resume_at: Some(now + 48 * 3600),
            suggested_never_remind: false,
            suggested_condition_note: "上游窗口解除后再继续".to_string(),
            items: vec![
                router_core::models::ProgressSuggestionItem {
                    host_id: s1.host_id.clone(),
                    host_name: s1.host_display_name.clone(),
                    thread_id: s1.thread_id.clone(),
                    project_name: s1.project_name.clone(),
                    session_title: s1.display_title.clone(),
                    reason_snippet: "等待窗口".to_string(),
                    evidence_thread_id: None,
                },
                router_core::models::ProgressSuggestionItem {
                    host_id: s2.host_id.clone(),
                    host_name: s2.host_display_name.clone(),
                    thread_id: s2.thread_id.clone(),
                    project_name: s2.project_name.clone(),
                    session_title: s2.display_title.clone(),
                    reason_snippet: "等待窗口".to_string(),
                    evidence_thread_id: None,
                },
            ],
            state: "open".to_string(),
            created_at: now,
            updated_at: now,
        };
        store.upsert_progress_suggestion(&sug).unwrap();

        let (snap_tx, _snap_rx) = watch::channel(Arc::new(DashboardSnapshot::default()));
        let (notif_tx, _notif_rx) = broadcast::channel(16);
        let (act_tx, _act_rx) = broadcast::channel(16);
        let (_cmd_tx, cmd_rx) = mpsc::unbounded_channel();
        let mut runtime = DaemonRuntime::new(
            cfg,
            store.clone(),
            snap_tx,
            notif_tx,
            act_tx,
            cmd_rx,
            DesktopGlobalDiscovery::default(),
            CodexModelDiscovery::default(),
            0,
        );

        // 验证 session_detail 返回末条回复预览与末轮用户输入
        let detail = runtime
            .ipc_handle_session_detail(&json!({"thread_id": "thr_bb_1"}), now)
            .expect("查询详情");
        assert!(
            detail["latest_agent_reply_preview"]
                .as_str()
                .unwrap_or("")
                .contains("最终结论")
        );
        assert_eq!(
            detail["latest_turn_user_prompt"].as_str(),
            Some("帮我看下线上是否能直接发布")
        );

        // 验证仅对用户勾选的 1 条执行 ApplyProgressSuggestion
        runtime
            .handle_command(DaemonCommand::ApplyProgressSuggestion {
                suggestion_id: "ps_demo_1".to_string(),
                selected_targets: vec![(s1.host_id.clone(), s1.thread_id.clone())],
                resume_at: Some(now + 72 * 3600),
                never_remind: false,
                condition_note: Some("改为等 3 天后复查".to_string()),
            })
            .await;

        let after1 = store.get_session(&s1.host_id, &s1.thread_id).unwrap().unwrap();
        let after2 = store.get_session(&s2.host_id, &s2.thread_id).unwrap().unwrap();
        assert!(is_session_deferred(&after1, now));
        assert_eq!(after1.defer.condition_note.as_deref(), Some("改为等 3 天后复查"));
        assert!(!is_session_deferred(&after2, now));
        assert!(store.list_progress_suggestions(false).unwrap().is_empty());

        let _ = std::fs::remove_file(&tmp);
    }

    #[tokio::test]
    async fn test_ipc_exposes_desktop_project_id_for_local_and_remote_hosts() {
        let now = now_unix_ts();
        let tmp = std::env::temp_dir().join(format!(
            "router-service-desktop-pid-{}.sqlite",
            Uuid::new_v4()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.db_path = tmp.clone();

        let mut local_sess = make_session("codex-router", "thr_local_1", "idle", 1, now, None, false);
        local_sess.host_id = LOCAL_HOST_ID.to_string();
        local_sess.host_display_name = "local".to_string();
        local_sess.cwd = Some("/Users/bytedance/codex-router-session".to_string());

        let mut remote_sess = make_session("FaultScout", "thr_remote_1", "active", 1, now, None, false);
        remote_sess.cwd = Some("/data00/home/tiger/FaultScout/sub".to_string());

        store.upsert_session_facts(&local_sess).unwrap();
        store.upsert_session_facts(&remote_sess).unwrap();

        let mut discovery = DesktopGlobalDiscovery::default();
        discovery.remote_hosts.push(crate::local_adapter::DiscoveredRemoteHost {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            display_name: "devbox".to_string(),
            ssh_alias: "devbox".to_string(),
            default_auto_connect: true,
        });
        discovery.thread_project_ids.insert(
            (LOCAL_HOST_ID.to_string(), "thr_local_1".to_string()),
            "proj_local_router".to_string(),
        );
        discovery
            .host_project_ids_by_name
            .entry(LOCAL_HOST_ID.to_string())
            .or_default()
            .insert("codex-router".to_string(), "proj_local_router".to_string());
        discovery
            .host_project_ids_by_root
            .entry("remote-ssh-discovered:devbox".to_string())
            .or_default()
            .insert("/home/tiger/FaultScout".to_string(), "proj_devbox_fs".to_string());
        discovery
            .host_project_ids_by_name
            .entry("remote-ssh-discovered:devbox".to_string())
            .or_default()
            .insert("FaultScout".to_string(), "proj_devbox_fs".to_string());

        let (snap_tx, _snap_rx) = watch::channel(Arc::new(DashboardSnapshot::default()));
        let (notif_tx, _notif_rx) = broadcast::channel(16);
        let (act_tx, _act_rx) = broadcast::channel(16);
        let (_cmd_tx, cmd_rx) = mpsc::unbounded_channel();
        let runtime = DaemonRuntime::new(
            cfg,
            store,
            snap_tx,
            notif_tx,
            act_tx,
            cmd_rx,
            discovery,
            CodexModelDiscovery::default(),
            0,
        );

        let list = runtime
            .ipc_handle_sessions_list(&json!({"scope": "all"}), now)
            .expect("sessions_list 成功");
        let sessions_arr = list["sessions"].as_array().unwrap();
        let local_row = sessions_arr
            .iter()
            .find(|r| r["thread_id"] == "thr_local_1")
            .unwrap();
        let remote_row = sessions_arr
            .iter()
            .find(|r| r["thread_id"] == "thr_remote_1")
            .unwrap();
        assert_eq!(local_row["desktop_project_id"].as_str(), Some("proj_local_router"));
        assert_eq!(remote_row["desktop_project_id"].as_str(), Some("proj_devbox_fs"));

        let projects_arr = list["active_projects"].as_array().unwrap();
        let fs_proj = projects_arr
            .iter()
            .find(|p| p["project_name"] == "FaultScout")
            .unwrap();
        assert_eq!(fs_proj["desktop_project_id"].as_str(), Some("proj_devbox_fs"));

        let detail = runtime
            .ipc_handle_session_detail(&json!({"thread_id": "thr_remote_1"}), now)
            .expect("session_detail 成功");
        assert_eq!(detail["desktop_project_id"].as_str(), Some("proj_devbox_fs"));

        let _ = std::fs::remove_file(&tmp);
    }

    #[tokio::test]
    async fn test_alerts_control_enforces_local_readonly_and_allows_remote_retry_flag() {
        let now = now_unix_ts();
        let tmp = std::env::temp_dir().join(format!(
            "router-service-local-ro-{}.sqlite",
            Uuid::new_v4()
        ));
        let store = RouterStore::open(&tmp).unwrap();
        let mut cfg = RouterConfig::default();
        cfg.db_path = tmp.clone();

        let mut local_sess = make_session("local-proj", "thr_loc_err", "idle", 0, now, None, false);
        local_sess.host_id = LOCAL_HOST_ID.to_string();
        local_sess.host_display_name = "local".to_string();
        local_sess.status = "systemError".to_string();
        local_sess.latest_turn_id = Some("turn_loc_1".to_string());
        local_sess.latest_turn_status = Some("failed".to_string());
        local_sess.latest_turn_error = Some(json!({"message": "local turn failed"}));

        let mut remote_sess = make_session("FaultScout", "thr_rem_err", "systemError", 0, now, None, false);
        remote_sess.latest_turn_id = Some("turn_rem_1".to_string());
        remote_sess.latest_turn_status = Some("failed".to_string());
        remote_sess.latest_turn_error = Some(json!({"message": "remote turn failed"}));

        store.upsert_session_facts(&local_sess).unwrap();
        store.upsert_session_facts(&remote_sess).unwrap();

        let (snap_tx, _snap_rx) = watch::channel(Arc::new(DashboardSnapshot::default()));
        let (notif_tx, _notif_rx) = broadcast::channel(16);
        let (act_tx, _act_rx) = broadcast::channel(16);
        let (_cmd_tx, cmd_rx) = mpsc::unbounded_channel();
        let mut runtime = DaemonRuntime::new(
            cfg,
            store,
            snap_tx,
            notif_tx,
            act_tx,
            cmd_rx,
            DesktopGlobalDiscovery::default(),
            CodexModelDiscovery::default(),
            0,
        );
        runtime.local_last_sync_at = Some(now);
        // 标记 devbox 已完成一次实时同步以放出其红色异常条目
        if let Some(rt) = runtime.remote_hosts.get_mut("remote-ssh-discovered:devbox") {
            rt.synced_since_connect = true;
        } else {
            runtime.remote_hosts.insert(
                "remote-ssh-discovered:devbox".to_string(),
                RemoteHostRuntime {
                    host_id: "remote-ssh-discovered:devbox".to_string(),
                    display_name: "devbox".to_string(),
                    ssh_alias: "devbox".to_string(),
                    enabled: true,
                    state: HostConnectionState::Connected,
                    client: None,
                    connecting: false,
                    reconciling: false,
                    synced_since_connect: true,
                    last_sync_at: Some(now),
                    last_connect_attempt_at: now,
                    backoff_secs: 5,
                },
            );
        }

        let (tx_list, rx_list) = tokio::sync::oneshot::channel();
        runtime
            .ipc_handle_alerts_control(json!({"action": "list"}), tx_list, now)
            .await;
        let list_val = rx_list.await.unwrap().expect("alerts list 成功");
        let items = list_val["items"].as_array().unwrap();
        let local_item = items.iter().find(|it| it["thread_id"] == "thr_loc_err").unwrap();
        let remote_item = items.iter().find(|it| it["thread_id"] == "thr_rem_err").unwrap();
        assert_eq!(local_item["can_retry"].as_bool(), Some(false));
        assert_eq!(remote_item["can_retry"].as_bool(), Some(true));

        let (tx_retry, rx_retry) = tokio::sync::oneshot::channel();
        runtime
            .ipc_handle_alerts_control(
                json!({"action": "retry", "host_id": "local", "thread_id": "thr_loc_err"}),
                tx_retry,
                now,
            )
            .await;
        let retry_res = rx_retry.await.unwrap();
        assert!(retry_res.is_err());
        assert!(retry_res.unwrap_err().contains("只读观测"));

        // 同时验证 DaemonCommand::RetrySession 对本地宿主直接返回只读引导且不触发本地 RPC
        runtime
            .handle_command(DaemonCommand::RetrySession {
                host_id: LOCAL_HOST_ID.to_string(),
                thread_id: "thr_loc_err".to_string(),
                compact_first: false,
            })
            .await;
        assert!(
            runtime
                .status_banner
                .as_ref()
                .map(|(text, _)| text.contains("只读观测"))
                .unwrap_or(false)
        );

        let _ = std::fs::remove_file(&tmp);
    }
}
