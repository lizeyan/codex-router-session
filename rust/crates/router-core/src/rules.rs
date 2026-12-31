//! Codex Router 纯确定性业务规则（无 IO、可离线单测）。
//!
//! 将项目归属、静默窗口、四级错误分类、异常检测、自动化会话折叠、
//! 一屏项目卡片聚合、高优召回/淡出以及定时任务槽位推进集中在此，
//! 保证后台 daemon 与 GPUI 前端使用完全一致的判定口径。

use crate::config::{
    CROSS_HOST_GROUP_ID, LOCAL_HOST_ID, OTHER_TASKS_PROJECT_NAME, RouterConfig, TEMP_PROJECT_NAME,
};
use crate::models::{
    ActiveWindow, AnomalyRecord, AttentionItem, AttentionKind, AttentionTier, DispatchAuditRecord,
    ErrorClassification, ErrorTier, PriorityFocus, PriorityMatchEntry, PriorityTodo,
    ProjectActionItem, ProjectCardView, ProjectDigest, ProjectKey, ProjectTodoItem,
    ProjectWorkstreamSummary, ScheduleKind, ScheduledTask, SecretaryPrefCategory,
    SecretaryPreference, SecretaryQuestion, SecretaryQuestionKind, SessionKey, SessionRecord,
};
use crate::store::now_unix_ts;
use chrono::{Datelike, Local, NaiveTime, TimeZone, Timelike};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;

/// 判断工作目录是否属于 Codex Router 内部运行目录（用于排除当前与历史 Router 自身线程）。
///
/// 仅精确匹配 `router_cwd`、`codex_home/router` 或 `/.codex/router` 末段，
/// 绝不误杀 `/.codex/router/worktrees/...` 下派发出去的业务工作树会话。
pub fn is_router_internal_cwd(
    cwd: &str,
    codex_home: Option<&Path>,
    router_cwd: Option<&Path>,
) -> bool {
    let normalized = cwd.trim().trim_end_matches('/');
    if normalized.is_empty() {
        return false;
    }
    if let Some(rc) = router_cwd {
        let rc_norm = rc.to_string_lossy();
        let rc_clean = rc_norm.trim().trim_end_matches('/');
        if !rc_clean.is_empty() && normalized == rc_clean {
            return true;
        }
    }
    if let Some(ch) = codex_home {
        let ch_router = ch.join("router");
        let ch_norm = ch_router.to_string_lossy();
        let ch_clean = ch_norm.trim().trim_end_matches('/');
        if !ch_clean.is_empty() && normalized == ch_clean {
            return true;
        }
    }
    normalized == ".codex/router" || normalized.ends_with("/.codex/router")
}

/// 判断归一化路径是否为裸家目录（例如 `/Users/<user>`、`/home/<user>`、`/data00/home/<user>`、`/root`）。
///
/// 这类目录本身不是代码仓库，应视作未归属会话交由后台语义归类，而非直接把用户名展示成项目名。
pub fn is_bare_home_dir(normalized_path: &str) -> bool {
    let trimmed = normalized_path.trim().trim_end_matches('/');
    if trimmed == "/root" {
        return true;
    }
    for prefix in ["/Users/", "/home/", "/data00/home/"] {
        if let Some(rest) = trimmed.strip_prefix(prefix) {
            if !rest.is_empty() && !rest.contains('/') {
                return true;
            }
        }
    }
    false
}

/// 推导会话的规范项目归属：返回 `(project_name, project_host_id, project_source)`。
///
/// 优先级：Desktop 项目表显式项目名 > 全局 workspace root 自定义标签 > 常规仓库目录名（`desktop`）
/// > 空目录 / `~/Documents/Codex/...` / 裸家目录（`unattached`，默认暂落入跨宿主「其他事项」等待后台语义归类）。
pub fn infer_project_assignment(
    cwd: Option<&str>,
    workspace_labels: &HashMap<String, String>,
    explicit_project_name: Option<&str>,
) -> (String, Option<String>, &'static str) {
    if let Some(name) = explicit_project_name {
        let trimmed = name.trim();
        if !trimmed.is_empty() {
            return (trimmed.to_string(), None, "desktop");
        }
    }

    let Some(raw_cwd) = cwd.map(str::trim).filter(|s| !s.is_empty()) else {
        return (
            OTHER_TASKS_PROJECT_NAME.to_string(),
            Some(CROSS_HOST_GROUP_ID.to_string()),
            "unattached",
        );
    };
    let normalized = raw_cwd.trim_end_matches('/');

    // 优先匹配最长的 workspace root / Desktop project_roots 标签，避免父目录吞掉子项目，
    // 同时保留被显式登记为项目的 `~/Documents/Codex/...` 自动化目录。
    if let Some(label) = match_longest_workspace_label(normalized, workspace_labels) {
        return (label, None, "desktop");
    }

    // 次优匹配：devbox 等远端机器常见 `/data00/home/<user>` 与 `/home/<user>` 软链等价，
    // 仅在精确路径未命中时尝试等价路径，避免覆盖同一仓库双路径分别命名的项目（如 LogParseV2 vs log_parse_v2）。
    if let Some(alt_path) = swap_remote_home_symlink_prefix(normalized) {
        if let Some(label) = match_longest_workspace_label(&alt_path, workspace_labels) {
            return (label, None, "desktop");
        }
    }

    // 再次匹配：位于 `.codex/worktrees/<id>/<repo>` 下的新建 worktree 若尚未写入线程归属表，
    // 当末段仓库名在当前宿主项目根中唯一对应一个 Desktop 项目名时，沿用该展示名。
    if normalized.contains("/.codex/worktrees/") {
        if let Some(repo_base) = Path::new(normalized).file_name().and_then(|os| os.to_str()) {
            if let Some(unique_label) = match_unique_basename_label(repo_base, workspace_labels) {
                return (unique_label, None, "desktop");
            }
        }
    }

    // 未命中显式项目根且落在 Desktop 无项目默认目录（~/Documents/Codex/...）或裸家目录时，
    // 标记为 `unattached`，交由后台语义归类合入正式项目/专题，一次性任务则留底在「其他事项」。
    if normalized.contains("/Documents/Codex/")
        || normalized.ends_with("/Documents/Codex")
        || is_bare_home_dir(normalized)
    {
        return (
            OTHER_TASKS_PROJECT_NAME.to_string(),
            Some(CROSS_HOST_GROUP_ID.to_string()),
            "unattached",
        );
    }

    // 兜底提取目录末段名；若位于 Codex worktree 路径下则取仓库末段名。
    let path = Path::new(normalized);
    if let Some(name) = path.file_name().and_then(|os| os.to_str()) {
        let trimmed = name.trim();
        if !trimmed.is_empty() && trimmed != "." && trimmed != "/" {
            return (trimmed.to_string(), None, "desktop");
        }
    }

    (
        OTHER_TASKS_PROJECT_NAME.to_string(),
        Some(CROSS_HOST_GROUP_ID.to_string()),
        "unattached",
    )
}

/// 推导会话的规范项目名（薄包装，委托给 `infer_project_assignment`）。
pub fn infer_project_name(
    cwd: Option<&str>,
    workspace_labels: &HashMap<String, String>,
    explicit_project_name: Option<&str>,
) -> String {
    infer_project_assignment(cwd, workspace_labels, explicit_project_name).0
}

/// 为未归属会话计算语义归类输入指纹，避免日常回合更新导致重复调用模型或分类抖动。
///
/// 刻意不纳入 `progress_short` / `next_step`，仅依赖 `bootstrap_done`、标题、工作目录、
/// `mission`（以及首次引导前的 `preview`），使每条会话最多在冷启动与首次摘要后归类 1~2 次。
pub fn compute_session_classify_fingerprint(session: &SessionRecord) -> String {
    let mut hasher = Sha256::new();
    hasher.update(b"v1-classify|");
    hasher.update(if session.bootstrap_done { b"1|" } else { b"0|" });
    hasher.update(session.display_title.trim().as_bytes());
    hasher.update(b"|");
    hasher.update(session.cwd.as_deref().unwrap_or("").trim().as_bytes());
    hasher.update(b"|");
    hasher.update(session.summary.mission.trim().as_bytes());
    if !session.bootstrap_done {
        hasher.update(b"|");
        hasher.update(session.preview.trim().as_bytes());
    }
    format!("{:x}", hasher.finalize())
}

/// 在给定路径标签表中查找命中最长前缀的项目展示名。
fn match_longest_workspace_label(
    normalized_path: &str,
    workspace_labels: &HashMap<String, String>,
) -> Option<String> {
    let mut best_label: Option<(usize, &str)> = None;
    for (root, label) in workspace_labels {
        let clean_root = root.trim_end_matches('/');
        let trimmed_label = label.trim();
        if clean_root.is_empty() || trimmed_label.is_empty() {
            continue;
        }
        if normalized_path == clean_root
            || normalized_path.starts_with(&format!("{clean_root}/"))
        {
            let score = clean_root.len();
            if best_label.map(|(best, _)| score > best).unwrap_or(true) {
                best_label = Some((score, trimmed_label));
            }
        }
    }
    best_label.map(|(_, label)| label.to_string())
}

/// 在 `/data00/home/...` 与 `/home/...` 两种常见远端家目录软链前缀之间做互换，供精确路径未命中时兜底。
fn swap_remote_home_symlink_prefix(normalized_path: &str) -> Option<String> {
    if let Some(rest) = normalized_path.strip_prefix("/data00/home/") {
        Some(format!("/home/{rest}"))
    } else {
        normalized_path
            .strip_prefix("/home/")
            .map(|rest| format!("/data00/home/{rest}"))
    }
}

/// 当 worktree 仓库末段名在 `workspace_labels` 中唯一映射到一个项目名时返回该名称，存在歧义则返回 `None`。
fn match_unique_basename_label(
    repo_basename: &str,
    workspace_labels: &HashMap<String, String>,
) -> Option<String> {
    let target = repo_basename.trim();
    if target.is_empty() {
        return None;
    }
    let mut matched: Option<&str> = None;
    for (root, label) in workspace_labels {
        let clean_root = root.trim_end_matches('/');
        let trimmed_label = label.trim();
        if trimmed_label.is_empty() {
            continue;
        }
        let Some(base) = Path::new(clean_root).file_name().and_then(|os| os.to_str()) else {
            continue;
        };
        if base == target {
            match matched {
                None => matched = Some(trimmed_label),
                Some(prev) if prev == trimmed_label => {}
                Some(_) => return None,
            }
        }
    }
    matched.map(String::from)
}

/// 生成会话兜底展示标题（人工标题最高优先级，其次首段用户指令，最后短 ID）。
pub fn derive_fallback_title(name: Option<&str>, preview: &str, thread_id: &str) -> (String, String) {
    if let Some(raw) = name {
        let clean = collapse_whitespace(raw);
        if !clean.is_empty() {
            return (truncate_chars(&clean, 48), "user_manual".to_string());
        }
    }
    let clean_preview = collapse_whitespace(preview);
    if !clean_preview.is_empty() {
        return (truncate_chars(&clean_preview, 44), "preview".to_string());
    }
    let short: String = thread_id.chars().take(8).collect();
    (format!("会话 {short}"), "unknown".to_string())
}

/// 判断给定本地小时数是否处于夜间静默窗口内（支持跨午夜区间，如 23:00–09:00）。
pub fn is_in_quiet_hours(quiet_hours: Option<(u8, u8)>, local_hour: u8) -> bool {
    let Some((start, end)) = quiet_hours else {
        return false;
    };
    if start == end {
        return false;
    }
    if start < end {
        local_hour >= start && local_hour < end
    } else {
        local_hour >= start || local_hour < end
    }
}

/// 使用当前本机时区判断是否处于静默窗口内。
pub fn is_now_quiet_hours(quiet_hours: Option<(u8, u8)>) -> bool {
    let hour = Local::now().hour() as u8;
    is_in_quiet_hours(quiet_hours, hour)
}

/// 构造 `codex://` 深度链接，用于一键跳回 Codex Desktop 对应本地或 SSH 远端线程。
pub fn build_codex_deep_link(host_id: &str, thread_id: &str) -> String {
    if host_id == LOCAL_HOST_ID || host_id.trim().is_empty() {
        format!("codex://threads/{thread_id}")
    } else {
        let encoded_host = percent_encode_query_component(host_id);
        format!("codex://threads/{thread_id}?hostId={encoded_host}")
    }
}

/// 判断某会话当前是否处于有效「待用户拍板/验收」状态。
///
/// 规则：
/// - 永久静音、当前回合已显式标记完成，或处于启动基线抑制且尚无新回合的会话一律不进入待处理；
/// - 当 `followup.status` 已落盘显式状态（如 `"completed"` / `"waiting_external"`）时以它为准，
///   防止历史旧摘要的 `summary.followup_status == "awaiting_user"` 把已完结会话重新复活。
pub fn is_session_awaiting_user(sess: &SessionRecord) -> bool {
    if sess.followup.suppressed_forever {
        return false;
    }
    if let Some(sup_turn) = sess.followup.suppressed_turn_id.as_deref() {
        if sess.latest_turn_id.as_deref() == Some(sup_turn)
            || (sup_turn.starts_with("baseline:") && sess.latest_turn_id.is_none())
        {
            return false;
        }
    }
    match sess.followup.status.as_deref() {
        Some("awaiting_user") => true,
        Some(_) => false,
        None => sess.summary.followup_status.as_deref() == Some("awaiting_user"),
    }
}

/// 返回用于对齐「暂缓 / 恢复」边界的当前回合稳定标识。
pub fn session_turn_marker(sess: &SessionRecord) -> String {
    sess.latest_turn_id
        .clone()
        .or_else(|| sess.followup.completed_turn_id.clone())
        .unwrap_or_else(|| format!("activity:{}", sess.last_activity_at))
}

/// 判断会话标题是否带有人工「暂缓」约定前缀（如 `【HOLD】` / `[HOLD]`）。
pub fn has_hold_title_prefix(title: &str) -> bool {
    let trimmed = title.trim_start();
    let upper = trimmed.to_ascii_uppercase();
    trimmed.starts_with("【HOLD】")
        || upper.starts_with("【HOLD】")
        || upper.starts_with("[HOLD]")
}

/// 基于最新内容推荐标题生成最终展示标题，并保留人工 `【HOLD】` 暂缓前缀。
///
/// 设计权衡：Codex Desktop 会为几乎每条线程自动生成初始 `name`，若因为 `name` 非空就永久锁死标题，
/// 长会话在转向新问题/新 MR 后展示标题会严重滞后并误导项目汇总；因此展示标题始终跟随最新内容演进，
/// 但若当前展示标题或原始 Desktop `name` 带有 `【HOLD】`/`[HOLD]` 人工暂缓标记，则自动保留前缀。
pub fn apply_content_driven_title(
    recommended_title: &str,
    existing_display_title: &str,
    raw_name: Option<&str>,
) -> Option<String> {
    let cleaned = collapse_whitespace(recommended_title);
    if cleaned.is_empty() {
        return None;
    }
    let should_keep_hold = has_hold_title_prefix(existing_display_title)
        || raw_name.is_some_and(has_hold_title_prefix);
    let merged = if should_keep_hold && !has_hold_title_prefix(&cleaned) {
        format!("【HOLD】{cleaned}")
    } else {
        cleaned
    };
    Some(truncate_chars(&merged, 48))
}

/// 判断会话当前是否处于「暂缓推进」状态。
///
/// 判定优先级：
/// 1. 正在运行、等待人工审批/输入或存在异常告警的会话永不视为暂缓，避免埋没真实活跃或阻塞；
/// 2. 用户显式标记「永不提醒」或设定了尚未到期的恢复时间（`resume_at > now_ts`）→ 暂缓；
/// 3. 若用户已在当前回合显式点过「恢复」或定时暂缓刚到期唤醒（`resumed_turn_id` 匹配当前回合），
///    则覆盖标题 `【HOLD】` 与旧 `on_hold` 的自动暂缓判定；
/// 4. 其余空闲会话若跟进状态为 `on_hold` 或标题带 `【HOLD】`/`[HOLD]` 前缀 → 暂缓。
pub fn is_session_deferred(sess: &SessionRecord, now_ts: i64) -> bool {
    if sess.is_running() || sess.is_waiting_human() || !sess.anomalies.is_empty() {
        return false;
    }
    if sess.defer.never_remind {
        return true;
    }
    if sess.defer.resume_at.map(|ts| ts > now_ts).unwrap_or(false) {
        return true;
    }
    let turn_marker = session_turn_marker(sess);
    if sess.defer.resumed_turn_id.as_deref() == Some(turn_marker.as_str()) {
        return false;
    }
    let effective_followup = sess
        .followup
        .status
        .as_deref()
        .or(sess.summary.followup_status.as_deref());
    let has_hold_prefix = has_hold_title_prefix(&sess.display_title)
        || sess.name.as_deref().is_some_and(has_hold_title_prefix);
    effective_followup == Some("on_hold") || has_hold_prefix
}

/// 生成暂缓会话的简洁中文状态徽章文案（用于「全部会话 / 项目下钻」清晰呈现恢复条件）。
pub fn format_defer_badge_zh(sess: &SessionRecord, now_ts: i64) -> Option<String> {
    if !is_session_deferred(sess, now_ts) {
        return None;
    }
    if sess.defer.never_remind {
        return Some("已暂缓 · 永不提醒".to_string());
    }
    if let Some(ts) = sess.defer.resume_at.filter(|ts| *ts > now_ts) {
        if let (Some(target), Some(now_dt)) = (
            Local.timestamp_opt(ts, 0).single(),
            Local.timestamp_opt(now_ts, 0).single(),
        ) {
            let today = now_dt.date_naive();
            let tomorrow = today + chrono::Duration::days(1);
            let t_date = target.date_naive();
            let label = if t_date == today {
                format!("今天 {:02}:{:02}", target.hour(), target.minute())
            } else if t_date == tomorrow {
                format!("明天 {:02}:{:02}", target.hour(), target.minute())
            } else {
                format!(
                    "{:02}-{:02} {:02}:{:02}",
                    target.month(),
                    target.day(),
                    target.hour(),
                    target.minute()
                )
            };
            return Some(format!("已暂缓 · {label} 恢复"));
        }
        return Some("已暂缓 · 定时恢复".to_string());
    }
    if has_hold_title_prefix(&sess.display_title)
        || sess.name.as_deref().is_some_and(has_hold_title_prefix)
    {
        return Some("已暂缓 · HOLD".to_string());
    }
    Some("已暂缓".to_string())
}

/// 过滤缓存项目汇总中已全部归属于暂缓或超窗会话的事项条目，确保标记暂缓后首帧即从看板隐藏。
pub fn filter_active_workstreams(
    digest_workstreams: &[ProjectWorkstreamSummary],
    active_sessions: &[SessionRecord],
) -> Vec<ProjectWorkstreamSummary> {
    if active_sessions.is_empty() {
        return Vec::new();
    }
    let active_tids: HashSet<&str> = active_sessions
        .iter()
        .map(|s| s.thread_id.as_str())
        .collect();
    let filtered: Vec<ProjectWorkstreamSummary> = digest_workstreams
        .iter()
        .filter(|w| {
            w.source_thread_ids.is_empty()
                || w.source_thread_ids
                    .iter()
                    .any(|tid| active_tids.contains(tid.as_str()))
        })
        .cloned()
        .collect();
    if filtered.is_empty() {
        build_fallback_workstreams(active_sessions)
    } else {
        filtered
    }
}

/// 判断两条行动项文案（例如同会话的「待拍板」与高优「待办」）是否实质重复。
///
/// 去除空白与标点后按子串包含或字符二元组重叠率（>= 0.55）判定，
/// 既能去重措辞略异的同源重复提醒，又不会误合并同一会话下不同的子任务待办。
pub fn is_near_duplicate_action_text(a: &str, b: &str) -> bool {
    let norm = |s: &str| -> Vec<char> {
        s.chars()
            .filter(|c| c.is_alphanumeric())
            .flat_map(|c| c.to_lowercase())
            .collect()
    };
    let ca = norm(a);
    let cb = norm(b);
    if ca.len() < 6 || cb.len() < 6 {
        return !ca.is_empty() && ca == cb;
    }
    let sa: String = ca.iter().collect();
    let sb: String = cb.iter().collect();
    if sa.contains(&sb) || sb.contains(&sa) {
        return true;
    }
    let bigrams = |chars: &[char]| -> HashSet<(char, char)> {
        chars.windows(2).map(|w| (w[0], w[1])).collect()
    };
    let ba = bigrams(&ca);
    let bb = bigrams(&cb);
    let min_len = ba.len().min(bb.len());
    if min_len == 0 {
        return false;
    }
    let overlap = ba.intersection(&bb).count();
    (overlap as f64) / (min_len as f64) >= 0.55
}

/// 四级自动恢复错误分类器（对齐 v1.10 分类边界）。
///
/// - Tier 1（瞬态网络/限流/5xx）：安全自动续跑
/// - Tier 2（敏感错误，如部分中途超时或未知服务端故障）：可保守尝试续跑但严格限次
/// - Tier 3（上下文窗口超限）：先执行 `thread/compact/start` 再续跑
/// - Tier 4（鉴权失败/余额不足/非法参数/用户主动取消）：不可自动恢复，直接升红提醒
pub fn classify_turn_error(error: &serde_json::Value) -> ErrorClassification {
    let raw_text = extract_error_text(error);
    let lower = raw_text.to_ascii_lowercase();
    let summary = truncate_chars(&collapse_whitespace(&raw_text), 140);

    // Tier 4：不可恢复错误（优先判定，避免误重试导致扣费或循环报错）
    let non_recoverable_markers = [
        "invalid_api_key",
        "authentication",
        "unauthorized",
        "401",
        "403",
        "forbidden",
        "insufficient_quota",
        "billing",
        "account_deactivated",
        "permission denied",
        "model_not_found",
        "invalid_request_error",
        "unsupported",
        "interrupted",
        "cancelled",
        "canceled",
        "aborted by user",
    ];
    for marker in non_recoverable_markers {
        if lower.contains(marker) {
            return ErrorClassification {
                tier: ErrorTier::Tier4NonRecoverable,
                recoverable: false,
                error_class: format!("non_recoverable:{marker}"),
                summary,
            };
        }
    }

    // Tier 3：上下文超限，需要先压缩再继续
    let compact_markers = [
        "context_length_exceeded",
        "maximum context length",
        "context window",
        "too many tokens",
        "prompt is too long",
        "token limit",
    ];
    for marker in compact_markers {
        if lower.contains(marker) {
            return ErrorClassification {
                tier: ErrorTier::Tier3Compact,
                recoverable: true,
                error_class: "context_length_exceeded".to_string(),
                summary,
            };
        }
    }

    // Tier 1：明确可安全续跑的瞬态断流、限流、上游 5xx 或超时
    let transient_markers = [
        "stream disconnected",
        "connection reset",
        "connection closed",
        "broken pipe",
        "unexpected eof",
        "eof",
        "rate_limit",
        "rate limit",
        "429",
        "500",
        "502",
        "503",
        "504",
        "bad gateway",
        "service unavailable",
        "gateway timeout",
        "overloaded",
        "temporarily unavailable",
        "timed out",
        "timeout",
        "network error",
        "dns",
    ];
    for marker in transient_markers {
        if lower.contains(marker) {
            return ErrorClassification {
                tier: ErrorTier::Tier1Transient,
                recoverable: true,
                error_class: format!("transient:{marker}"),
                summary,
            };
        }
    }

    // Tier 2：其他未分类运行时错误，允许保守受限自动恢复
    ErrorClassification {
        tier: ErrorTier::Tier2Sensitive,
        recoverable: true,
        error_class: "sensitive:unknown_turn_error".to_string(),
        summary: if summary.is_empty() {
            "回合执行异常".to_string()
        } else {
            summary
        },
    }
}

/// 若父会话存在活跃子代理，将其最新活跃时间向上传导，防止父会话在等待子代理时被误判为 `silent_hang`。
pub fn apply_active_subagent_activity(session: &mut SessionRecord) {
    let mut latest = session.last_activity_at;
    for sub in &session.subagents {
        if sub.status == "active" && sub.last_activity_at > latest {
            latest = sub.last_activity_at;
        }
    }
    session.last_activity_at = latest;
}

/// Layer 1 纯确定性异常检测器。
///
/// 检测四类异常：`hard_error`、`retry_loop`、`human_block_timeout`、`silent_hang`。
/// 高优会话自动收紧阻塞与静默卡滞阈值。
pub fn detect_anomalies(
    session: &SessionRecord,
    config: &RouterConfig,
    now_ts: i64,
) -> Vec<AnomalyRecord> {
    let mut anomalies = Vec::new();
    let is_hp = session.is_high_priority();

    // 1. 显式错误态或失败回合
    if session.status == "systemError" || session.latest_turn_status.as_deref() == Some("failed") {
        let detail = session
            .latest_turn_error
            .as_ref()
            .map(extract_error_text)
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "最近回合执行失败或系统报错".to_string());
        let turn_anchor = session
            .latest_turn_id
            .as_deref()
            .unwrap_or("unknown_turn");
        anomalies.push(AnomalyRecord {
            level: "P0".to_string(),
            kind: "hard_error".to_string(),
            signature: format!("hard_error:{turn_anchor}"),
            detail: truncate_chars(&collapse_whitespace(&detail), 180),
        });
    }

    // 2. 连续工具/命令失败触发重试死循环
    if session.consecutive_fails >= config.retry_loop_threshold {
        anomalies.push(AnomalyRecord {
            level: "P1".to_string(),
            kind: "retry_loop".to_string(),
            signature: format!("retry_loop:{}", session.consecutive_fails),
            detail: format!(
                "连续 {} 次命令/工具调用失败，可能陷入重试死循环",
                session.consecutive_fails
            ),
        });
    }

    // 3. 等待审批/用户输入超时
    if session.is_waiting_human() {
        let threshold = if is_hp {
            config.high_priority_approval_timeout_secs
        } else {
            config.approval_timeout_secs
        } as i64;
        let since = session.waiting_since_at.unwrap_or(session.last_activity_at);
        let elapsed = (now_ts - since).max(0);
        if elapsed >= threshold {
            let mins = elapsed / 60;
            anomalies.push(AnomalyRecord {
                level: "P0".to_string(),
                kind: "human_block_timeout".to_string(),
                signature: format!(
                    "human_block_timeout:{}",
                    session.active_turn_id.as_deref().unwrap_or("active")
                ),
                detail: format!("等待审批/人工输入已达 {} 分钟", mins.max(1)),
            });
        }
    } else if session.is_running() {
        // 4. 运行态但长时间没有任何新输出（排除活跃子代理与等待人工态）
        let has_fresh_subagent = session
            .subagents
            .iter()
            .any(|sub| sub.status == "active" && (now_ts - sub.last_activity_at) < 120);
        if !has_fresh_subagent {
            let threshold = if is_hp {
                config.high_priority_silent_hang_secs
            } else {
                config.silent_hang_secs
            } as i64;
            let idle = (now_ts - session.last_activity_at).max(0);
            if idle >= threshold {
                anomalies.push(AnomalyRecord {
                    level: "P1".to_string(),
                    kind: "silent_hang".to_string(),
                    signature: format!(
                        "silent_hang:{}",
                        session.active_turn_id.as_deref().unwrap_or("active")
                    ),
                    detail: format!("运行中但已静默 {} 分钟无新输出", (idle / 60).max(1)),
                });
            }
        }
    }

    anomalies
}

/// 计算「已读未续（read_idle）」下一次应该提醒的时间戳；若无需提醒返回 `None`。
pub fn next_read_idle_due_at(session: &SessionRecord, config: &RouterConfig) -> Option<i64> {
    if !config.enable_followup_reminders {
        return None;
    }
    if session.is_running() || session.followup.suppressed_forever {
        return None;
    }
    if session.followup.status.as_deref() != Some("awaiting_user") {
        return None;
    }
    // 同一回合已被用户主动标记处理/抑制
    if session.followup.suppressed_turn_id.is_some()
        && session.followup.suppressed_turn_id == session.followup.completed_turn_id
    {
        return None;
    }
    // 尚未已读时不按 read_idle 计时（读前由 awaiting_user 卡片直接展示）
    let read_at = session.followup.read_at?;

    let is_hp = session.is_high_priority();
    let max_reminders = if is_hp {
        config.high_priority_read_idle_max_reminders
    } else {
        config.read_idle_max_reminders
    };
    let count = session.followup.read_idle_reminder_count;
    if count >= max_reminders {
        return None;
    }

    if count == 0 {
        let initial_secs = if is_hp {
            config.high_priority_read_idle_secs
        } else {
            config.read_idle_secs
        } as i64;
        return Some(read_at + initial_secs);
    }

    let backoffs = if is_hp {
        &config.high_priority_read_idle_repeat_backoffs
    } else {
        &config.read_idle_repeat_backoffs
    };
    let idx = ((count - 1) as usize).min(backoffs.len().saturating_sub(1));
    let backoff_secs = backoffs.get(idx).copied().unwrap_or(3600) as i64;
    let base = session.followup.read_idle_last_reminded_at.unwrap_or(read_at);
    Some(base + backoff_secs)
}

/// 按 Q10 口径折叠同项目下的重复定时自动化会话。
///
/// 规则：仅当定时自动化会话处于「非阻塞、无异常、非运行中」常规状态时，
/// 在同一 `(host_id, project_name, 归一化名称)` 分组下只保留最新 1 条参与主列表与项目汇总，
/// 其余历史重复条折叠并累加到最新条的 `folded_automation_count`。
pub fn fold_automation_sessions(sessions: &[SessionRecord]) -> Vec<SessionRecord> {
    let mut non_foldable: Vec<SessionRecord> = Vec::new();
    let mut auto_groups: BTreeMap<(String, String, String), Vec<SessionRecord>> = BTreeMap::new();

    for session in sessions {
        let is_plain_automation = session.is_automation
            && !session.is_running()
            && !session.is_waiting_human()
            && session.anomalies.is_empty();
        if !is_plain_automation {
            non_foldable.push(session.clone());
            continue;
        }
        let norm_key = normalize_automation_group_key(&session.display_title);
        auto_groups
            .entry((
                session.host_id.clone(),
                session.project_name.clone(),
                norm_key,
            ))
            .or_default()
            .push(session.clone());
    }

    for (_, mut group) in auto_groups {
        let group_len = group.len();
        group.sort_by(|a, b| {
            b.last_activity_at
                .cmp(&a.last_activity_at)
                .then_with(|| a.thread_id.cmp(&b.thread_id))
        });
        if let Some(mut newest) = group.into_iter().next() {
            newest.folded_automation_count = group_len.saturating_sub(1);
            non_foldable.push(newest);
        }
    }

    non_foldable.sort_by(|a, b| {
        b.last_activity_at
            .cmp(&a.last_activity_at)
            .then_with(|| a.thread_id.cmp(&b.thread_id))
    });
    non_foldable
}

/// 判断会话在给定时间范围窗口（24h / 72h / 7d / 全部）下是否应展示。
///
/// 对齐 Q10：运行中、处于「待我处理」或命中活跃高优主题的会话，无视时间窗口始终保留。
pub fn session_matches_window(
    session: &SessionRecord,
    window: ActiveWindow,
    attention_session_keys: &HashSet<SessionKey>,
    now_ts: i64,
) -> bool {
    let Some(secs) = window.duration_secs() else {
        return true;
    };
    if session.is_running()
        || session.is_waiting_human()
        || session.is_high_priority()
        || attention_session_keys.contains(&session.key())
    {
        return true;
    }
    now_ts.saturating_sub(session.last_activity_at) <= secs
}

/// 为指定项目计算 Project Digest 缓存指纹，用于 60s 防抖后判断是否真的需要触发轻量 LLM 合成。
pub fn compute_project_digest_fingerprint(
    project_sessions: &[&SessionRecord],
    project_todos: &[&PriorityTodo],
) -> String {
    let mut hasher = Sha256::new();
    // v4-content-driven-title 前缀确保升级到内容驱动标题与 progress_detail 纳入指纹后，旧缓存自动失效重算
    hasher.update(b"v4-content-driven-title|");
    let mut sorted_sessions: Vec<&SessionRecord> = project_sessions.to_vec();
    sorted_sessions.sort_by(|a, b| {
        a.host_id
            .cmp(&b.host_id)
            .then_with(|| a.thread_id.cmp(&b.thread_id))
    });
    for sess in sorted_sessions {
        hasher.update(sess.host_id.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.thread_id.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.status.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.active_flags.join(",").as_bytes());
        hasher.update(b"|");
        hasher.update(sess.display_title.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.summary.mission.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.summary.progress_short.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.summary.progress_detail.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.summary.next_step.as_bytes());
        hasher.update(b"|");
        hasher.update(sess.summary.blocker_or_risk.as_bytes());
        hasher.update(b"|");
        hasher.update(
            sess.followup
                .status
                .as_deref()
                .or(sess.summary.followup_status.as_deref())
                .unwrap_or("")
                .as_bytes(),
        );
        hasher.update(b"|");
        hasher.update(sess.summary.updated_at.unwrap_or(0).to_string().as_bytes());
        hasher.update(b"\n");
    }
    let mut sorted_todos: Vec<&PriorityTodo> = project_todos.to_vec();
    sorted_todos.sort_by(|a, b| a.todo_id.cmp(&b.todo_id));
    for todo in sorted_todos {
        hasher.update(todo.todo_id.as_bytes());
        hasher.update(b"|");
        hasher.update(todo.state.as_bytes());
        hasher.update(b"|");
        hasher.update(todo.title.as_bytes());
        hasher.update(b"\n");
    }
    format!("{:x}", hasher.finalize())
}

/// 聚合生成「一屏总览」的项目速览卡片列表。
///
/// 进展按独立事项（`workstreams`）清晰分条；行动项（`action_items`）严格强降噪，仅保留真正需要人工介入的项。
pub fn build_project_cards(
    sessions: &[SessionRecord],
    digests: &[ProjectDigest],
    attention_items: &[AttentionItem],
    priority_todos: &[PriorityTodo],
    window: ActiveWindow,
    now_ts: i64,
) -> Vec<ProjectCardView> {
    let attention_session_keys: HashSet<SessionKey> = attention_items
        .iter()
        .filter_map(|item| {
            item.thread_id
                .as_ref()
                .map(|tid| SessionKey::new(&item.host_id, tid))
        })
        .collect();

    // 先做自动化会话降噪折叠，再按活跃时间窗口过滤
    let folded = fold_automation_sessions(sessions);
    let visible: Vec<SessionRecord> = folded
        .into_iter()
        // 暂缓推进的会话不展示在一屏总览中，仅保留在「全部会话 / 项目下钻」中供随时查看与恢复
        .filter(|sess| !is_session_deferred(sess, now_ts))
        .filter(|sess| session_matches_window(sess, window, &attention_session_keys, now_ts))
        .collect();

    let digest_map: HashMap<ProjectKey, &ProjectDigest> = digests
        .iter()
        .map(|d| (ProjectKey::new(&d.host_id, &d.project_name), d))
        .collect();

    // 建立 (host_id, thread_id) -> ProjectKey 索引，支持把跨宿主成员会话的 priority_todos 正确归属到合卡项目
    let session_project_map: HashMap<SessionKey, ProjectKey> = sessions
        .iter()
        .map(|s| (s.key(), s.project_key()))
        .collect();

    let mut grouped: BTreeMap<ProjectKey, Vec<SessionRecord>> = BTreeMap::new();
    for sess in visible {
        let key = sess.project_key();
        grouped.entry(key).or_default().push(sess);
    }

    let mut cards_with_meta: Vec<(ProjectCardView, bool)> = Vec::with_capacity(grouped.len());
    for (proj_key, mut proj_sessions) in grouped {
        proj_sessions.sort_by(|a, b| {
            b.last_activity_at
                .cmp(&a.last_activity_at)
                .then_with(|| a.thread_id.cmp(&b.thread_id))
        });
        let all_automation =
            !proj_sessions.is_empty() && proj_sessions.iter().all(|s| s.is_automation);

        // 汇总成员会话的所有真实宿主徽章（local 优先，其余按字母序，确保跨宿主卡片显式展示全部宿主）
        let mut host_pairs: Vec<(String, String)> = Vec::new();
        for sess in &proj_sessions {
            if !host_pairs.iter().any(|(hid, _)| hid == &sess.host_id) {
                host_pairs.push((sess.host_id.clone(), sess.host_display_name.clone()));
            }
        }
        host_pairs.sort_by(|a, b| {
            (a.0 != LOCAL_HOST_ID)
                .cmp(&(b.0 != LOCAL_HOST_ID))
                .then_with(|| a.1.to_lowercase().cmp(&b.1.to_lowercase()))
                .then_with(|| a.0.cmp(&b.0))
        });
        let member_host_ids: Vec<String> = host_pairs.iter().map(|(hid, _)| hid.clone()).collect();
        let mut host_badges: Vec<String> = Vec::new();
        for (_, label) in &host_pairs {
            if !host_badges.iter().any(|b| b == label) {
                host_badges.push(label.clone());
            }
        }
        let host_display_name = if host_badges.is_empty() {
            proj_key.host_id.clone()
        } else {
            host_badges.join(" · ")
        };
        // 优先取主宿主（正式项目自身宿主）的工作目录，避免跨宿主合入的本机临时目录覆盖远端仓库路径
        let primary_cwd = proj_sessions
            .iter()
            .find(|s| s.host_id == proj_key.host_id && s.cwd.is_some())
            .and_then(|s| s.cwd.clone())
            .or_else(|| proj_sessions.iter().find_map(|s| s.cwd.clone()));
        let running_session_count = proj_sessions.iter().filter(|s| s.is_running()).count();
        let total_session_count = proj_sessions.len();
        let folded_automation_count: usize =
            proj_sessions.iter().map(|s| s.folded_automation_count).sum();
        let subagent_count: usize = proj_sessions.iter().map(|s| s.subagents.len()).sum();
        let last_activity_at = proj_sessions
            .iter()
            .map(|s| s.last_activity_at)
            .max()
            .unwrap_or(0);

        // 卡片右上角计数严格从去噪后的 `action_items` 派生，保证「徽章计数 == 卡片展示项 + 折叠余量」
        let action_items = build_project_action_items(&proj_key, sessions, attention_items);
        let mut red_attention_count = 0usize;
        let mut amber_attention_count = 0usize;
        let mut pending_todo_count = 0usize;
        let mut awaiting_user_count = 0usize;
        for item in &action_items {
            match item.tier {
                AttentionTier::Red => red_attention_count += 1,
                AttentionTier::Amber => {
                    amber_attention_count += 1;
                    if item.kind == AttentionKind::DeepTodo {
                        pending_todo_count += 1;
                    } else {
                        awaiting_user_count += 1;
                    }
                }
            }
        }

        let mut focus_names_set: BTreeMap<String, String> = BTreeMap::new();
        for sess in &proj_sessions {
            for badge in &sess.priority_badges {
                focus_names_set.insert(badge.focus_id.clone(), badge.focus_name.clone());
            }
        }
        let priority_focus_ids: Vec<String> = focus_names_set.keys().cloned().collect();
        let priority_focus_names: Vec<String> = focus_names_set.values().cloned().collect();

        // 持久化 TODO 仅保留真实 `proposed` 项（彻底移除 LLM 合成的灰色「建议」行）
        let key_todos = reconcile_project_key_todos(
            &proj_key,
            &proj_sessions,
            None,
            priority_todos,
            &session_project_map,
            8,
        );

        // 优先使用后台 LLM 生成的按事项结构化白话进展；尚未生成时回退确定性按事项兜底
        let (workstreams, progress_summary, digest_updated_at, is_digest_refreshing) =
            if let Some(digest) = digest_map.get(&proj_key) {
                let mut ws = if !digest.workstreams.is_empty() {
                    filter_active_workstreams(&digest.workstreams, &proj_sessions)
                } else {
                    build_fallback_workstreams(&proj_sessions)
                };
                enrich_workstreams_with_sessions(&mut ws, &proj_sessions);
                sort_workstreams_stably(&mut ws);
                let plain = if !digest.workstreams.is_empty() {
                    format_workstreams_plain_text(&ws)
                } else if !digest.progress_summary.trim().is_empty() {
                    digest.progress_summary.clone()
                } else {
                    format_workstreams_plain_text(&ws)
                };
                (ws, plain, Some(digest.updated_at), digest.is_refreshing)
            } else {
                let mut ws = build_fallback_workstreams(&proj_sessions);
                enrich_workstreams_with_sessions(&mut ws, &proj_sessions);
                sort_workstreams_stably(&mut ws);
                let plain = if ws.is_empty() {
                    build_fallback_project_progress(&proj_sessions)
                    } else {
                    format_workstreams_plain_text(&ws)
                };
                (ws, plain, None, false)
            };

        cards_with_meta.push((
            ProjectCardView {
                host_id: proj_key.host_id,
                host_display_name,
                host_badges,
                member_host_ids,
                project_name: proj_key.project_name,
                primary_cwd,
                progress_summary,
                workstreams,
                action_items,
                key_todos,
                digest_updated_at,
                is_digest_refreshing,
                red_attention_count,
                amber_attention_count,
                pending_todo_count,
                awaiting_user_count,
                running_session_count,
                total_session_count,
                folded_automation_count,
                subagent_count,
                last_activity_at,
                priority_focus_names,
                priority_focus_ids,
            },
            all_automation,
        ));
    }

    // 稳定网格排序（彻底消除秒级 last_activity_at、运行态切换、琥珀待办或瞬时红级告警导致卡片整屏跳动）：
    // 1. 瞬时红级阻塞/异常改由顶部紧急横幅、卡片红边与红徽标高亮提示，不再把整张卡片瞬移到网格首位导致其他卡片错位；
    // 2. 固定结构分档：高优主题项目(0) > 常规正式项目与持续专题(1) > 历史临时会话(2) > 纯定时巡检项目(3) > 底部兜底「其他事项」(4)；
    // 3. 在「全部」长窗口下将超过 7 天未活跃的历史项目沉到同档末尾（24h/72h/7d 窗口内全为 0，零抖动）；
    // 4. 活跃同档内严格按固定身份键 `(项目名小写, 宿主显示名小写, host_id)` 升序锁定空间位置。
    let recent_cutoff = now_ts - 7 * 86_400;
    cards_with_meta.sort_by(|(a, a_auto), (b, b_auto)| {
        let structural_tier = |c: &ProjectCardView, all_auto: bool| -> u8 {
            if c.project_name == OTHER_TASKS_PROJECT_NAME {
                4
            } else if !c.priority_focus_ids.is_empty() {
                0
            } else if c.project_name == TEMP_PROJECT_NAME {
                2
            } else if all_auto {
                3
            } else {
                1
            }
        };
        let archive_bucket = |c: &ProjectCardView| -> u8 {
            if window == ActiveWindow::All && c.last_activity_at < recent_cutoff {
                1
            } else {
                0
            }
        };
        let a_arch = archive_bucket(a);
        let b_arch = archive_bucket(b);

        structural_tier(a, *a_auto)
            .cmp(&structural_tier(b, *b_auto))
            .then_with(|| a_arch.cmp(&b_arch))
            .then_with(|| {
                // 仅在「全部」窗口的陈旧历史区按天粒度倒序，活跃区不碰 last_activity_at
                if a_arch == 1 && b_arch == 1 {
                    (b.last_activity_at / 86_400).cmp(&(a.last_activity_at / 86_400))
                } else {
                    std::cmp::Ordering::Equal
                }
            })
            .then_with(|| {
                a.project_name
                    .to_lowercase()
                    .cmp(&b.project_name.to_lowercase())
            })
            .then_with(|| {
                a.host_display_name
                    .to_lowercase()
                    .cmp(&b.host_display_name.to_lowercase())
            })
            .then_with(|| a.host_id.cmp(&b.host_id))
    });

    cards_with_meta.into_iter().map(|(card, _)| card).collect()
}

/// 对单个项目卡片内的并行事项执行严格稳定的空间排序，消除刷新汇总或状态流转导致的上下跳动。
///
/// 稳定性取舍：
/// - 不按 `in_progress / awaiting_user / done` 动态重排，否则单个事项刚跑完一轮进入 `done`
///   或重新激活为 `in_progress` 时就会与同卡内其他事项频繁上下换位；
/// - 改为以关联会话中字典序最早的 `thread_id`（UUIDv7 编码创建时间，全生命周期不变）作为固定锚点升序排列，
///   无绑定 `thread_id` 的旧缓存兜底按小写 `topic` 升序排列。
pub fn sort_workstreams_stably(workstreams: &mut [ProjectWorkstreamSummary]) {
    workstreams.sort_by(|a, b| {
        let a_anchor = a.source_thread_ids.iter().min().map(String::as_str);
        let b_anchor = b.source_thread_ids.iter().min().map(String::as_str);
        match (a_anchor, b_anchor) {
            (Some(ta), Some(tb)) => ta.cmp(tb),
            (Some(_), None) => std::cmp::Ordering::Less,
            (None, Some(_)) => std::cmp::Ordering::Greater,
            (None, None) => std::cmp::Ordering::Equal,
        }
        .then_with(|| a.topic.to_lowercase().cmp(&b.topic.to_lowercase()))
    });
}

/// 将按独立事项拆分的结构化进展拼接为可读纯文本，供搜索、CLI 与 Router 上下文复用。
pub fn format_workstreams_plain_text(workstreams: &[ProjectWorkstreamSummary]) -> String {
    let mut segments = Vec::new();
    for ws in workstreams {
        let topic = collapse_whitespace(&ws.topic);
        if topic.is_empty() {
            continue;
        }
        let done = collapse_whitespace(&ws.done_summary);
        let active = collapse_whitespace(&ws.active_summary);
        let active_label = match ws.status.as_str() {
            "blocked" => "阻塞",
            "awaiting_user" => "待拍板",
            _ => "进行中",
        };
        let body = match (done.is_empty(), active.is_empty()) {
            (false, false) => format!("已落地：{done}；{active_label}：{active}"),
            (false, true) => format!("已落地：{done}"),
            (true, false) => format!("{active_label}：{active}"),
            (true, true) => "最近有活跃进展".to_string(),
        };
        segments.push(format!("【{topic}】{body}"));
    }
    if segments.is_empty() {
        "暂无活跃进展。".to_string()
    } else {
        segments.join(" | ")
    }
}

/// 冷启动或尚未完成 LLM 项目汇总时，按会话确定性构造最多 3 条带明确事项名的结构化兜底进展。
pub fn build_fallback_workstreams(
    project_sessions: &[SessionRecord],
) -> Vec<ProjectWorkstreamSummary> {
    if project_sessions.is_empty() {
        return Vec::new();
    }
    // 优先展示阻塞/待拍板/运行中会话，其次按最近活跃时间倒序，最多取 3 条避免一屏过长
    let mut ordered: Vec<&SessionRecord> = project_sessions.iter().collect();
    ordered.sort_by(|a, b| {
        let rank = |s: &SessionRecord| -> u8 {
            if s.is_waiting_human() || !s.anomalies.is_empty() {
                0
            } else if is_session_awaiting_user(s) {
                1
            } else if s.is_running() {
                2
            } else {
                3
            }
        };
        rank(a)
            .cmp(&rank(b))
            .then_with(|| b.last_activity_at.cmp(&a.last_activity_at))
            .then_with(|| a.thread_id.cmp(&b.thread_id))
    });

    let mut out = Vec::new();
    let mut seen_topics: HashSet<String> = HashSet::new();
    for sess in ordered {
        let raw_topic = if !sess.display_title.trim().is_empty() {
            sess.display_title.trim()
        } else if !sess.summary.mission.trim().is_empty() {
            sess.summary.mission.trim()
        } else {
            sess.preview.trim()
        };
        let topic = truncate_chars(&collapse_whitespace(raw_topic), 24);
        let norm = normalize_dedup_key(&topic);
        if topic.is_empty() || !seen_topics.insert(norm) {
            continue;
        }

        let is_blocked = sess.is_waiting_human() || !sess.anomalies.is_empty();
        let is_awaiting = !sess.is_running() && is_session_awaiting_user(sess);
        let status = if is_blocked {
            "blocked"
        } else if is_awaiting {
            "awaiting_user"
        } else if sess.is_running() {
            "in_progress"
        } else {
            "done"
        };

        let done_summary = if !sess.summary.progress_short.trim().is_empty() {
            truncate_chars(&collapse_whitespace(&sess.summary.progress_short), 64)
        } else if !sess.preview.trim().is_empty() {
            truncate_chars(&collapse_whitespace(&sess.preview), 64)
        } else {
            String::new()
        };

        let clean_blocker = collapse_whitespace(&sess.summary.blocker_or_risk);
        let clean_next = collapse_whitespace(&sess.summary.next_step);
        let has_blocker =
            !clean_blocker.is_empty() && clean_blocker != "无" && clean_blocker != "暂无";
        let has_next = !clean_next.is_empty() && clean_next != "无" && clean_next != "暂无";

        let active_summary = if is_blocked && has_blocker {
            truncate_chars(&clean_blocker, 68)
        } else if (is_blocked || is_awaiting || sess.is_running()) && has_next {
            truncate_chars(&clean_next, 68)
        } else {
            String::new()
        };

        out.push(ProjectWorkstreamSummary {
            topic,
            status: status.to_string(),
            done_summary,
            active_summary,
            source_thread_ids: vec![sess.thread_id.clone()],
        });
        if out.len() >= 3 {
            break;
        }
    }
    sort_workstreams_stably(&mut out);
    out
}

/// 将项目卡片上的行动项绑定到可见事项（原地挂载按钮避免重复框）与底部剩余待办区。
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct WorkstreamActionBinding {
    /// 与可见 `workstreams` 等长，每项保存直接内联到该事项块内的 `action_items` 下标。
    pub inline_by_workstream: Vec<Vec<usize>>,
    /// 未归属到任何可见事项、需在卡片底部独立展示的 `action_items` 下标。
    pub remaining_indices: Vec<usize>,
}

/// 计算两段中英文短文本的字符二元组重合度（取值 `0.0..=1.0`），用于兼容旧版无 `source_thread_ids` 缓存的事项映射。
fn text_overlap_score(a: &str, b: &str) -> f64 {
    let norm = |s: &str| -> Vec<char> {
        s.chars()
            .filter(|c| c.is_alphanumeric())
            .flat_map(|c| c.to_lowercase())
            .collect()
    };
    let ca = norm(a);
    let cb = norm(b);
    if ca.is_empty() || cb.is_empty() {
        return 0.0;
    }
    if ca.len() < 2 || cb.len() < 2 {
        return if ca == cb { 1.0 } else { 0.0 };
    }
    let sa: String = ca.iter().collect();
    let sb: String = cb.iter().collect();
    if ca.len().min(cb.len()) >= 4 && (sa.contains(&sb) || sb.contains(&sa)) {
        return 0.90;
    }
    let ba: HashSet<(char, char)> = ca.windows(2).map(|w| (w[0], w[1])).collect();
    let bb: HashSet<(char, char)> = cb.windows(2).map(|w| (w[0], w[1])).collect();
    let min_len = ba.len().min(bb.len());
    if min_len == 0 {
        return 0.0;
    }
    (ba.intersection(&bb).count() as f64) / (min_len as f64)
}

/// 为项目事项列表校验并补全 `source_thread_ids`。
///
/// - 对 LLM 已返回的 `source_thread_ids`：过滤掉已归档/不在当前项目的失效 ID，并按「阻塞 > 待拍板 > 运行中 > 最近活跃」排序；
/// - 对旧版缓存或缺失 `source_thread_ids` 的事项：用保守的文本相似度贪心补齐，避免把不相关会话错绑到其他事项。
pub fn enrich_workstreams_with_sessions(
    workstreams: &mut [ProjectWorkstreamSummary],
    project_sessions: &[SessionRecord],
) {
    if workstreams.is_empty() || project_sessions.is_empty() {
        return;
    }

    let session_by_id: HashMap<&str, &SessionRecord> = project_sessions
        .iter()
        .map(|s| (s.thread_id.as_str(), s))
        .collect();
    let session_rank = |s: &SessionRecord| -> (u8, std::cmp::Reverse<i64>) {
        let tier = if s.is_waiting_human() || !s.anomalies.is_empty() {
            0
        } else if is_session_awaiting_user(s) {
            1
        } else if s.is_running() {
            2
        } else {
            3
        };
        (tier, std::cmp::Reverse(s.last_activity_at))
    };

    let mut used_tids: HashSet<String> = HashSet::new();
    for ws in workstreams.iter_mut() {
        let mut filtered: Vec<String> = Vec::new();
        for tid in &ws.source_thread_ids {
            if session_by_id.contains_key(tid.as_str())
                && !filtered.iter().any(|existing| existing == tid)
            {
                filtered.push(tid.clone());
            }
        }
        filtered.sort_by_key(|tid| session_rank(session_by_id[tid.as_str()]));
        for tid in &filtered {
            used_tids.insert(tid.clone());
        }
        ws.source_thread_ids = filtered;
    }

    // 单事项单会话时无需文本猜测，直接确定性绑定
    if workstreams.len() == 1 && project_sessions.len() == 1 {
        if workstreams[0].source_thread_ids.is_empty() {
            workstreams[0]
                .source_thread_ids
                .push(project_sessions[0].thread_id.clone());
        }
        return;
    }

    let mut candidates: Vec<(f64, usize, usize)> = Vec::new();
    for (ws_idx, ws) in workstreams.iter().enumerate() {
        if !ws.source_thread_ids.is_empty() {
            continue;
        }
        let ws_full = format!("{} {} {}", ws.topic, ws.done_summary, ws.active_summary);
        for (sess_idx, sess) in project_sessions.iter().enumerate() {
            if used_tids.contains(&sess.thread_id) {
                continue;
            }
            let topic_score = text_overlap_score(&ws.topic, &sess.display_title)
                .max(text_overlap_score(&ws.topic, &sess.summary.mission));
            let sess_full = format!(
                "{} {} {} {} {}",
                sess.display_title,
                sess.summary.mission,
                sess.summary.progress_short,
                sess.summary.next_step,
                sess.summary.blocker_or_risk
            );
            let full_score = text_overlap_score(&ws_full, &sess_full);
            if topic_score < 0.22 && full_score < 0.28 {
                continue;
            }
            let sess_status = if sess.is_waiting_human() || !sess.anomalies.is_empty() {
                "blocked"
            } else if is_session_awaiting_user(sess) {
                "awaiting_user"
            } else if sess.is_running() {
                "in_progress"
            } else {
                "done"
            };
            let status_bonus = if ws.status == sess_status { 0.05 } else { 0.0 };
            let score = 0.65 * topic_score + 0.35 * full_score + status_bonus;
            if score >= 0.24 {
                candidates.push((score, ws_idx, sess_idx));
            }
        }
    }

    candidates.sort_by(|a, b| b.0.total_cmp(&a.0));
    for (_, ws_idx, sess_idx) in candidates {
        let tid = &project_sessions[sess_idx].thread_id;
        if workstreams[ws_idx].source_thread_ids.is_empty() && !used_tids.contains(tid) {
            workstreams[ws_idx].source_thread_ids.push(tid.clone());
            used_tids.insert(tid.clone());
        }
    }
}

/// 将项目卡片上的行动项绑定到对应的可见事项内原地展示，消除「上方已写待拍板/阻塞、下方又重复卡片」的视觉噪音。
///
/// 绑定边界：
/// - 会话级动作（实时阻塞 / 异常 / 待拍板 / 读后停滞）：若能匹配到任一可见事项，直接内联到该事项内，不再重复渲染底部框；
/// - 高优持久化 TODO（`DeepTodo`）：仅当与事项的当前主线文案实质重复时内联，否则保留为底部独立 `[待办]` 任务；
/// - 高优淡出（`PriorityFadeout`）及未匹配到可见事项的行动项：保留在 `remaining_indices` 中确保零遗漏。
pub fn bind_card_actions_to_workstreams(
    workstreams: &[ProjectWorkstreamSummary],
    action_items: &[ProjectActionItem],
    max_visible_workstreams: usize,
) -> WorkstreamActionBinding {
    let visible_len = workstreams.len().min(max_visible_workstreams);
    let mut binding = WorkstreamActionBinding {
        inline_by_workstream: vec![Vec::new(); visible_len],
        remaining_indices: Vec::new(),
    };
    if visible_len == 0 {
        binding.remaining_indices = (0..action_items.len()).collect();
        return binding;
    }

    for (action_idx, item) in action_items.iter().enumerate() {
        if item.kind == AttentionKind::PriorityFadeout {
            binding.remaining_indices.push(action_idx);
            continue;
        }

        // 1. 优先按权威 thread_id 精确归属
        let mut matched_ws = item.thread_id.as_deref().and_then(|tid| {
            workstreams[..visible_len]
                .iter()
                .position(|ws| ws.source_thread_ids.iter().any(|id| id == tid))
        });

        // 2. 兼容尚未完成 v3 汇总刷新的旧缓存：对会话级动作做保守文本回退匹配
        if matched_ws.is_none() && item.kind != AttentionKind::DeepTodo {
            matched_ws = workstreams[..visible_len]
                .iter()
                .enumerate()
                .filter_map(|(ws_idx, ws)| {
                    let subj_score = text_overlap_score(&ws.topic, &item.subject);
                    let dup_active = !ws.active_summary.trim().is_empty()
                        && is_near_duplicate_action_text(&item.summary, &ws.active_summary);
                    if subj_score >= 0.45 || dup_active {
                        let score = if dup_active {
                            subj_score.max(0.85)
                        } else {
                            subj_score
                        };
                        Some((score, ws_idx))
                    } else {
                        None
                    }
                })
                .max_by(|a, b| a.0.total_cmp(&b.0))
                .map(|(_, ws_idx)| ws_idx);
        }

        match item.kind {
            AttentionKind::WaitingApproval
            | AttentionKind::WaitingUserInput
            | AttentionKind::HardError
            | AttentionKind::RetryLoop
            | AttentionKind::SilentHang
            | AttentionKind::AwaitingUser
            | AttentionKind::ReadIdle => {
                if let Some(ws_idx) = matched_ws {
                    binding.inline_by_workstream[ws_idx].push(action_idx);
                } else {
                    binding.remaining_indices.push(action_idx);
                }
            }
            AttentionKind::DeepTodo => {
                if let Some(ws_idx) = matched_ws {
                    let ws = &workstreams[ws_idx];
                    let ws_context = format!("{} {}", ws.topic, ws.active_summary);
                    let repeats_active = !ws.active_summary.trim().is_empty()
                        && (is_near_duplicate_action_text(&item.summary, &ws.active_summary)
                            || is_near_duplicate_action_text(&item.summary, &ws_context));
                    if repeats_active {
                        binding.inline_by_workstream[ws_idx].push(action_idx);
                    } else {
                        binding.remaining_indices.push(action_idx);
                    }
                } else {
                    binding.remaining_indices.push(action_idx);
                }
            }
            AttentionKind::PriorityFadeout => {
                binding.remaining_indices.push(action_idx);
            }
        }
    }

    binding
}

/// 构建单张项目卡片中「真正需要用户现在介入」的强降噪行动项列表。
/// 返回会话当前所处阶段的白话中文状态标签（用于待办前情与派发弹窗头部）。
pub fn session_state_label_zh(sess: &SessionRecord) -> &'static str {
    if sess.is_waiting_human() {
        "等人工介入"
    } else if !sess.anomalies.is_empty() {
        "异常"
    } else if sess.is_running() {
        "运行中"
    } else if is_session_deferred(sess, now_unix_ts()) {
        "已暂缓"
    } else if is_session_awaiting_user(sess) {
        "待确认"
    } else {
        match sess.followup.status.as_deref() {
            Some("waiting_external") => "等外部结果",
            Some("on_hold") => "暂缓",
            Some("completed") => "上轮已完结",
            _ => "空闲",
        }
    }
}

/// 拼装源会话的一句话现状（阶段标签 + 最近进展），用于在不跳进会话的情况下判断待办是否还需要派发。
pub fn format_session_brief_state(sess: &SessionRecord) -> String {
    let state = session_state_label_zh(sess);
    let progress = if !sess.summary.progress_short.trim().is_empty() {
        collapse_whitespace(&sess.summary.progress_short)
    } else if !sess.summary.mission.trim().is_empty() {
        collapse_whitespace(&sess.summary.mission)
    } else {
        collapse_whitespace(&sess.preview)
    };
    if progress.is_empty() {
        state.to_string()
    } else {
        format!("{state} · {}", truncate_chars(&progress, 56))
    }
}

/// 构建单张项目卡片中「真正需要用户现在介入」的强降噪行动项列表。
///
/// 严格遵循以下降噪规则：
/// 1. 仅从权威 `attention_items` 抽取，绝不包含 LLM 合成的灰色建议；
/// 2. 对应会话当前正在运行中（`is_running()`）的 `DeepTodo` 一律抑制，绝不催促用户「去做」；
/// 3. 明确按「🔴 实时阻塞/异常 > 🟡 待拍板/验收（写清事项与等决内容） > 🟡 高优淡出 > 🟡 非运行中持久化 TODO」排序。
pub fn build_project_action_items(
    project_key: &ProjectKey,
    all_sessions: &[SessionRecord],
    attention_items: &[AttentionItem],
) -> Vec<ProjectActionItem> {
    let session_map: HashMap<SessionKey, &SessionRecord> = all_sessions
        .iter()
        .map(|s| (s.key(), s))
        .collect();

    let mut items = Vec::new();
    for item in attention_items {
        if item.project_key() != *project_key {
            continue;
        }
        let source_sess = item
            .thread_id
            .as_deref()
            .and_then(|tid| session_map.get(&SessionKey::new(&item.host_id, tid)).copied());
        if item.kind == AttentionKind::DeepTodo {
            if source_sess.map(|s| s.is_running()).unwrap_or(false) {
                continue;
            }
        }

        let (subject, summary, source_context) = match item.kind {
            AttentionKind::DeepTodo => (
                source_sess
                    .map(|s| truncate_chars(&collapse_whitespace(&s.display_title), 28))
                    .unwrap_or_default(),
                truncate_chars(&collapse_whitespace(&item.title), 72),
                source_sess.map(format_session_brief_state),
            ),
            AttentionKind::PriorityFadeout => (
                truncate_chars(&collapse_whitespace(&item.title), 32),
                truncate_chars(&collapse_whitespace(&item.summary), 72),
                None,
            ),
            // 阻塞/异常/待验收：先标清具体会话事项名，再直接说明卡点或等你拍板的具体问题
            _ => {
                let clean_detail = collapse_whitespace(&item.detail);
                let clean_summary = collapse_whitespace(&item.summary);
                let body = if !clean_detail.is_empty() {
                    clean_detail
                } else {
                    clean_summary
                };
                let summary_text = truncate_chars(&body, 76);
                let ctx = source_sess.and_then(|s| {
                    let prog = collapse_whitespace(&s.summary.progress_short);
                    if prog.is_empty() || is_near_duplicate_action_text(&prog, &summary_text) {
                        None
                    } else {
                        Some(format!("已进展：{}", truncate_chars(&prog, 56)))
                    }
                });
                (
                    truncate_chars(&collapse_whitespace(&item.title), 28),
                    summary_text,
                    ctx,
                )
            }
        };

        items.push(ProjectActionItem {
            host_id: item.host_id.clone(),
            item_id: item.item_id.clone(),
            tier: item.tier,
            kind: item.kind.clone(),
            subject,
            summary,
            source_context,
            thread_id: item.thread_id.clone(),
            todo_id: item.todo_id.clone(),
            focus_id: item.focus_id.clone(),
            action_prompt: item.action_prompt.clone(),
            deep_link: item.deep_link.clone(),
            created_at: item.created_at,
        });
    }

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
        // 同级别行动项按不可变 item_id 升序锁定，避免 created_at 随会话活跃时间刷新导致待办行来回跳动
        a.tier
            .cmp(&b.tier)
            .then_with(|| kind_rank(&a.kind).cmp(&kind_rank(&b.kind)))
            .then_with(|| a.item_id.cmp(&b.item_id))
    });
    items
}

/// 当尚未生成 LLM 项目汇总时，压缩同一项目下的多条会话为「单一一句整体进展」。
pub fn build_fallback_project_progress(project_sessions: &[SessionRecord]) -> String {
    if project_sessions.is_empty() {
        return "暂无活跃进展。".to_string();
    }
    let running = project_sessions.iter().filter(|s| s.is_running()).count();
    let blocked = project_sessions
        .iter()
        .filter(|s| s.is_waiting_human() || !s.anomalies.is_empty())
        .count();

    let lead = &project_sessions[0];
    let lead_text = if !lead.summary.progress_short.trim().is_empty() {
        lead.summary.progress_short.trim().to_string()
    } else if !lead.display_title.trim().is_empty() {
        format!("当前主线围绕「{}」推进", lead.display_title.trim())
    } else {
        "最近有新对话活动".to_string()
    };

    if project_sessions.len() == 1 {
        return truncate_chars(&collapse_whitespace(&lead_text), 110);
    }

    let mut status_parts = Vec::new();
    if blocked > 0 {
        status_parts.push(format!("{blocked} 个待处理阻塞"));
    }
    if running > 0 {
        status_parts.push(format!("{running} 个运行中"));
    }
    let prefix = if status_parts.is_empty() {
        format!("共 {} 条活跃会话：", project_sessions.len())
    } else {
        format!(
            "共 {} 条活跃会话（{}）：",
            project_sessions.len(),
            status_parts.join("，")
        )
    };
    truncate_chars(&format!("{prefix}{}", collapse_whitespace(&lead_text)), 120)
}

/// 冷启动或无 LLM 汇总时，从高优候选 TODO 与会话 next_step 中提取并去重最多 3 条关键 TODO。
pub fn build_fallback_project_todos(
    project_key: &ProjectKey,
    project_sessions: &[SessionRecord],
    priority_todos: &[PriorityTodo],
    session_project_map: &HashMap<SessionKey, ProjectKey>,
) -> Vec<ProjectTodoItem> {
    reconcile_project_key_todos(
        project_key,
        project_sessions,
        None,
        priority_todos,
        session_project_map,
        3,
    )
}

/// 提取项目下真实处于 `proposed` 状态的持久化高优 TODO（去重后返回）。
///
/// 为避免界面被模型合成的灰色「建议」和会话 `next_step` 刷屏，
/// 本函数严格只返回权威 `priority_todos` 中尚未关闭的条目，不再注入合成建议或兜底句。
pub fn reconcile_project_key_todos(
    project_key: &ProjectKey,
    _project_sessions: &[SessionRecord],
    _digest_todos: Option<&[ProjectTodoItem]>,
    priority_todos: &[PriorityTodo],
    session_project_map: &HashMap<SessionKey, ProjectKey>,
    max_items: usize,
) -> Vec<ProjectTodoItem> {
    if max_items == 0 {
        return Vec::new();
    }
    let mut todos = Vec::new();
    let mut seen_norm: HashSet<String> = HashSet::new();

    for todo in priority_todos {
        if todo.state != "proposed" {
            continue;
        }
        let source_pk =
            session_project_map.get(&SessionKey::new(&todo.host_id, &todo.source_thread_id));
        if source_pk != Some(project_key) {
            continue;
        }
        let norm = normalize_dedup_key(&todo.title);
        if norm.is_empty() || !seen_norm.insert(norm) {
            continue;
        }
        todos.push(ProjectTodoItem {
            todo_id: Some(todo.todo_id.clone()),
            title: truncate_chars(&collapse_whitespace(&todo.title), 68),
            action_prompt: todo.action_prompt.clone(),
            source_host_id: Some(todo.host_id.clone()),
            source_thread_id: Some(todo.source_thread_id.clone()),
            is_urgent: true,
        });
        if todos.len() >= max_items {
            return todos;
        }
    }
    todos
}

/// 高优主题第一阶段宽召回（对齐 v1.10 两阶段语义精判架构）。
///
/// 召回源：显式钉选 > 同项目 / 关键词命中 > 派发血缘 > 近 72h 兜底，自动排除 `excluded_thread_ids`。
pub fn recall_focus_candidates<'a>(
    focus: &PriorityFocus,
    sessions: &'a [SessionRecord],
    dispatches: &[DispatchAuditRecord],
    now_ts: i64,
    fallback_secs: u64,
    max_candidates: usize,
) -> Vec<&'a SessionRecord> {
    let excluded: HashSet<&str> = focus
        .excluded_thread_ids
        .iter()
        .map(String::as_str)
        .collect();
    let pinned: HashSet<&str> = focus.pinned_thread_ids.iter().map(String::as_str).collect();
    let projects_lower: Vec<String> = focus
        .projects
        .iter()
        .map(|p| p.trim().to_ascii_lowercase())
        .filter(|p| !p.is_empty())
        .collect();
    let keywords_lower: Vec<String> = focus
        .keywords
        .iter()
        .map(|k| k.trim().to_ascii_lowercase())
        .filter(|k| !k.is_empty())
        .collect();

    // 血缘：与已钉选会话有过派发/fork 关联的会话也纳入召回
    let mut lineage_ids: HashSet<&str> = HashSet::new();
    for audit in dispatches {
        if pinned.contains(audit.target_thread_id.as_str()) {
            if let Some(res) = audit.result_thread_id.as_deref() {
                lineage_ids.insert(res);
            }
        }
        if let Some(res) = audit.result_thread_id.as_deref() {
            if pinned.contains(res) {
                lineage_ids.insert(audit.target_thread_id.as_str());
            }
        }
    }

    let mut scored: Vec<(i32, i64, &SessionRecord)> = Vec::new();
    for sess in sessions {
        if excluded.contains(sess.thread_id.as_str()) {
            continue;
        }
        let mut score = 0i32;
        if pinned.contains(sess.thread_id.as_str()) {
            score += 100;
        }
        if lineage_ids.contains(sess.thread_id.as_str()) {
            score += 60;
        }
        let proj_l = sess.project_name.to_ascii_lowercase();
        let cwd_l = sess.cwd.as_deref().unwrap_or("").to_ascii_lowercase();
        if projects_lower
            .iter()
            .any(|p| proj_l == *p || proj_l.contains(p) || cwd_l.contains(p))
        {
            score += 40;
        }
        let haystack = format!(
            "{} {} {} {}",
            sess.display_title,
            sess.preview,
            sess.summary.mission,
            sess.summary.progress_short
        )
        .to_ascii_lowercase();
        if keywords_lower.iter().any(|k| haystack.contains(k)) {
            score += 35;
        }
        if score == 0
            && (sess.is_running()
                || now_ts.saturating_sub(sess.last_activity_at) <= fallback_secs as i64)
        {
            score += 10;
        }
        if score > 0 {
            scored.push((score, sess.last_activity_at, sess));
        }
    }

    scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));
    scored
        .into_iter()
        .take(max_candidates)
        .map(|(_, _, s)| s)
        .collect()
}

/// 计算单会话对指定高优主题的输入指纹（用于判断二阶段 LLM 语义精判缓存是否仍有效）。
pub fn compute_priority_match_fingerprint(focus: &PriorityFocus, session: &SessionRecord) -> String {
    let mut hasher = Sha256::new();
    hasher.update(focus.name.as_bytes());
    hasher.update(b"|");
    hasher.update(focus.description.as_bytes());
    hasher.update(b"|");
    hasher.update(focus.keywords.join(",").as_bytes());
    hasher.update(b"|");
    hasher.update(session.project_name.as_bytes());
    hasher.update(b"|");
    hasher.update(session.display_title.as_bytes());
    hasher.update(b"|");
    hasher.update(session.summary.mission.as_bytes());
    hasher.update(b"|");
    hasher.update(session.summary.progress_short.as_bytes());
    format!("{:x}", hasher.finalize())
}

/// 综合确定性规则与二阶段 LLM 精判缓存，判断单会话是否命中指定高优主题。
pub fn match_session_to_focus(
    focus: &PriorityFocus,
    session: &SessionRecord,
    cache_entry: Option<&PriorityMatchEntry>,
) -> Option<String> {
    if focus.state != "active" {
        return None;
    }
    if focus
        .excluded_thread_ids
        .iter()
        .any(|id| id == &session.thread_id)
    {
        return None;
    }
    if focus
        .pinned_thread_ids
        .iter()
        .any(|id| id == &session.thread_id)
    {
        return Some("显式钉选".to_string());
    }
    // `scope == "project"` 时，同项目直通
    if focus.scope == "project" {
        let proj_l = session.project_name.to_ascii_lowercase();
        let cwd_l = session.cwd.as_deref().unwrap_or("").to_ascii_lowercase();
        if focus.projects.iter().any(|p| {
            let pl = p.trim().to_ascii_lowercase();
            !pl.is_empty() && (proj_l == pl || cwd_l.ends_with(&format!("/{pl}")))
        }) {
            return Some("项目直通匹配".to_string());
        }
    }
    if let Some(entry) = cache_entry {
        if entry.verdict {
            return Some(if entry.reason.trim().is_empty() {
                "语义精判命中".to_string()
            } else {
                entry.reason.clone()
            });
        }
    }
    None
}

/// 高优主题行为淡出判定结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FadeoutDecision {
    /// 保持活跃且清除淡出观察计时。
    Active,
    /// 进入 12 小时消抖观察期（记录首次候选时间戳）。
    StartCandidate(i64),
    /// 仍在 12 小时消抖观察期内，继续等待。
    WaitingDebounce,
    /// 已通过 12 小时消抖，应当在「待我处理」展示淡出确认卡。
    PromptUser(String),
}

/// 评估高优主题是否满足自然淡出条件（3 天精力转移 / 7 天静默 + 12 小时消抖 + 7 天保高冷却）。
pub fn evaluate_focus_fadeout(
    focus: &PriorityFocus,
    matched_sessions: &[&SessionRecord],
    all_sessions: &[SessionRecord],
    config: &RouterConfig,
    now_ts: i64,
) -> FadeoutDecision {
    if focus.state != "active" {
        return FadeoutDecision::Active;
    }
    if focus
        .fadeout_cooldown_until
        .map(|until| until > now_ts)
        .unwrap_or(false)
    {
        return FadeoutDecision::Active;
    }
    // 只要还有命中的会话正在运行，绝不淡出
    if matched_sessions.iter().any(|s| s.is_running()) {
        return FadeoutDecision::Active;
    }

    let latest_matched_activity = matched_sessions
        .iter()
        .map(|s| s.last_activity_at)
        .max()
        .unwrap_or(0);
    let last_touch = focus.last_user_engagement_at.max(latest_matched_activity);
    let idle_secs = now_ts.saturating_sub(last_touch);

    let matched_keys: HashSet<SessionKey> = matched_sessions.iter().map(|s| s.key()).collect();
    let other_recent_active = all_sessions
        .iter()
        .filter(|s| {
            !matched_keys.contains(&s.key())
                && !s.is_automation
                && now_ts.saturating_sub(s.last_activity_at)
                    <= config.priority_fadeout_shift_idle_secs as i64
        })
        .count();

    let reason = if idle_secs >= config.priority_fadeout_default_idle_secs as i64 {
        Some(format!("已超过 {} 天无新活动", idle_secs / 86400))
    } else if idle_secs >= config.priority_fadeout_shift_idle_secs as i64
        && other_recent_active >= config.priority_fadeout_other_active_min_sessions
    {
        Some(format!(
            "已静默 {} 天，且近期精力集中在其他 {} 个活跃会话",
            idle_secs / 86400,
            other_recent_active
        ))
    } else {
        None
    };

    let Some(reason_text) = reason else {
        return FadeoutDecision::Active;
    };

    let Some(since) = focus.fadeout_candidate_since else {
        return FadeoutDecision::StartCandidate(now_ts);
    };

    if now_ts.saturating_sub(since) < config.priority_fadeout_debounce_secs as i64 {
        return FadeoutDecision::WaitingDebounce;
    }

    FadeoutDecision::PromptUser(reason_text)
}

/// 计算通用定时任务的下一次触发时间戳与去重槽位键（支持 `once` / `interval` / `daily`）。
pub fn compute_next_schedule_run(task: &ScheduledTask, now_ts: i64) -> Option<(f64, String)> {
    if !task.enabled || task.state == "completed" {
        return None;
    }
    match task.schedule_kind {
        ScheduleKind::Once => {
            let run_at = task.run_at?;
            if task.run_count > 0 {
                return None;
            }
            Some((run_at as f64, format!("once:{run_at}")))
        }
        ScheduleKind::Interval => {
            let mins = task.interval_minutes.unwrap_or(60).max(1) as i64;
            let step = mins * 60;
            let next_ts = if task.align_to_clock {
                ((now_ts / step) + 1) * step
            } else {
                let base = task.last_run_at.unwrap_or(now_ts);
                let mut candidate = base + step;
                // 断网/合盖重启后直接跳到未来最近槽位，避免积压补跑刷屏
                if candidate <= now_ts {
                    let skips = ((now_ts - candidate) / step) + 1;
                    candidate += skips * step;
                }
                candidate
            };
            Some((next_ts as f64, format!("interval:{next_ts}")))
        }
        ScheduleKind::Daily => {
            let time_str = task.daily_time.as_deref().unwrap_or("09:00");
            let parsed = NaiveTime::parse_from_str(time_str, "%H:%M")
                .or_else(|_| NaiveTime::parse_from_str(time_str, "%H:%M:%S"))
                .unwrap_or_else(|_| NaiveTime::from_hms_opt(9, 0, 0).expect("valid fallback time"));

            let allowed_days: HashSet<u32> = task
                .weekdays
                .iter()
                .filter_map(|w| parse_weekday_num(w))
                .collect();

            let local_now = Local::now();
            for day_offset in 0..=8 {
                let target_date = local_now.date_naive() + chrono::Duration::days(day_offset);
                if !allowed_days.is_empty()
                    && !allowed_days.contains(&target_date.weekday().number_from_monday())
                {
                    continue;
                }
                let naive_dt = target_date.and_time(parsed);
                if let Some(local_dt) = Local.from_local_datetime(&naive_dt).earliest() {
                    let ts = local_dt.timestamp();
                    if ts > now_ts {
                        let slot = format!(
                            "daily:{:04}-{:02}-{:02}_{:02}:{:02}",
                            target_date.year(),
                            target_date.month(),
                            target_date.day(),
                            parsed.hour(),
                            parsed.minute()
                        );
                        return Some((ts as f64, slot));
                    }
                }
            }
            None
        }
    }
}

/// 将跨会话引用以 `codex://` Markdown 链接附加到派发给目标会话的用户提示词顶部。
pub fn format_prompt_with_references(prompt: &str, ref_sessions: &[&SessionRecord]) -> String {
    if ref_sessions.is_empty() {
        return prompt.trim().to_string();
    }
    let mut lines = vec!["参考相关会话：".to_string()];
    for sess in ref_sessions {
        let link = build_codex_deep_link(&sess.host_id, &sess.thread_id);
        lines.push(format!(
            "- [{} ({} / {})]({})",
            sess.display_title, sess.project_name, sess.host_display_name, link
        ));
    }
    format!("{}\n\n{}", lines.join("\n"), prompt.trim())
}

/// 构造注入给目标线程（`thread/inject_items`）的跨会话结构化只读参考上下文。
pub fn format_reference_developer_context(ref_sessions: &[&SessionRecord]) -> String {
    let mut blocks = Vec::new();
    for sess in ref_sessions {
        let link = build_codex_deep_link(&sess.host_id, &sess.thread_id);
        let summary_text = if !sess.summary.progress_detail.trim().is_empty() {
            sess.summary.progress_detail.trim()
        } else if !sess.summary.progress_short.trim().is_empty() {
            sess.summary.progress_short.trim()
        } else {
            sess.preview.trim()
        };
        let next_step = if sess.summary.next_step.trim().is_empty() {
            "无"
        } else {
            sess.summary.next_step.trim()
        };
        blocks.push(format!(
            "### 参考会话：{title} ({project} @ {host})\n- 链接：{link}\n- 状态：{status}\n- 摘要：{summary}\n- 下一步：{next_step}",
            title = sess.display_title,
            project = sess.project_name,
            host = sess.host_display_name,
            status = sess.status,
            summary = truncate_chars(&collapse_whitespace(summary_text), 500),
        ));
    }
    format!(
        "[Codex Router 跨会话参考上下文（只读参考，勿重复执行已完成步骤）]\n\n{}",
        blocks.join("\n\n")
    )
}

/// 按项目下钻页规定顺序对会话排序：`待我处理(红 -> 琥珀) -> 运行中 -> 高优 -> 最近活跃`。
pub fn sort_sessions_for_drilldown(
    sessions: &mut [SessionRecord],
    attention_items: &[AttentionItem],
) {
    let mut best_tier: HashMap<SessionKey, AttentionTier> = HashMap::new();
    for item in attention_items {
        if let Some(tid) = item.thread_id.as_ref() {
            let key = SessionKey::new(&item.host_id, tid);
            best_tier
                .entry(key)
                .and_modify(|cur| {
                    if item.tier < *cur {
                        *cur = item.tier;
                    }
                })
                .or_insert(item.tier);
        }
    }

    let now_ts = now_unix_ts();
    sessions.sort_by(|a, b| {
        let rank = |s: &SessionRecord| -> u8 {
            match best_tier.get(&s.key()) {
                Some(AttentionTier::Red) => 0,
                Some(AttentionTier::Amber) => 1,
                None if s.is_waiting_human() || !s.anomalies.is_empty() => 0,
                None if s.is_running() => 2,
                None if is_session_deferred(s, now_ts) => 5,
                None if s.is_high_priority() => 3,
                None => 4,
            }
        };
        let ra = rank(a);
        let rb = rank(b);
        ra.cmp(&rb).then_with(|| {
            // 红级阻塞、琥珀待处理与运行中会话的 last_activity_at 会高频变化，
            // 同档内按不可变 thread_id 升序锁定，避免下钻列表与全部会话频繁换位
            if ra <= 2 {
                a.thread_id.cmp(&b.thread_id)
            } else {
                b.last_activity_at
                    .cmp(&a.last_activity_at)
                    .then_with(|| a.thread_id.cmp(&b.thread_id))
            }
        })
    });
}

/// 递归提取 JSON 错误对象中的可读文本。
pub fn extract_error_text(value: &serde_json::Value) -> String {
    match value {
        serde_json::Value::Null => String::new(),
        serde_json::Value::String(s) => s.clone(),
        serde_json::Value::Object(map) => {
            let mut parts = Vec::new();
            for key in ["message", "code", "type", "error", "detail", "codexErrorInfo"] {
                if let Some(val) = map.get(key) {
                    let sub = extract_error_text(val);
                    if !sub.trim().is_empty() {
                        parts.push(sub);
                    }
                }
            }
            if parts.is_empty() {
                value.to_string()
            } else {
                parts.join(" | ")
            }
        }
        other => other.to_string(),
    }
}

/// 将任意空白折叠为单空格。
pub fn collapse_whitespace(input: &str) -> String {
    input.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// 按字符数安全截断 UTF-8 文本，避免切半个中文字符导致 panic。
pub fn truncate_chars(input: &str, max_chars: usize) -> String {
    let mut chars = input.chars();
    let collected: String = chars.by_ref().take(max_chars).collect();
    if chars.next().is_some() {
        format!("{collected}…")
    } else {
        collected
    }
}

/// 摘要器输入中「最新一条助手回复」的安全兜底上限（保留全文与 Markdown 结构，防极端日志 dump）。
pub const LATEST_AGENT_MSG_MAX_CHARS: usize = 20_000;
/// 摘要器输入中「较早历史助手回复」的轻量截断上限。
pub const OLDER_AGENT_MSG_MAX_CHARS: usize = 400;
/// 摘要器输入中「最新回合用户提示词」的截断上限。
pub const LATEST_USER_PROMPT_MAX_CHARS: usize = 2_000;
/// MCP `session_detail` 返回末条助手回复预览的安全上限。
pub const AGENT_MSG_PREVIEW_MAX_CHARS: usize = 1_500;
/// 全局允许同时存在的待确认「进度建议」卡片上限（低打扰）。
pub const MAX_OPEN_PROGRESS_SUGGESTIONS: usize = 4;

/// 保留 Markdown 换行与段落结构的头尾安全裁剪。
///
/// 对最新一条助手回复不再使用 `collapse_whitespace` 拍扁，避免表格/列表结构丢失；
/// 仅当超过 `max_chars` 安全上限时按 60% 头部 + 40% 尾部保留，确保末尾的结论、修复方案和反问永不丢失。
pub fn normalize_multiline_preserving_head_tail(input: &str, max_chars: usize) -> String {
    let normalized_crlf = input.replace("\r\n", "\n").replace('\r', "\n");
    let mut compact_lines = Vec::new();
    let mut blank_run = 0usize;
    for line in normalized_crlf.lines() {
        let trimmed_end = line.trim_end();
        if trimmed_end.trim().is_empty() {
            blank_run += 1;
            if blank_run <= 1 && !compact_lines.is_empty() {
                compact_lines.push("");
            }
        } else {
            blank_run = 0;
            compact_lines.push(trimmed_end);
        }
    }
    while compact_lines.last().is_some_and(|l| l.is_empty()) {
        compact_lines.pop();
    }
    let cleaned = compact_lines.join("\n").trim().to_string();
    if cleaned.is_empty() || max_chars == 0 {
        return String::new();
    }
    let total_chars = cleaned.chars().count();
    if total_chars <= max_chars {
        return cleaned;
    }
    // 保留 60% 头部与 40% 尾部，确保超长分析或日志输出末尾的总结、方案和追问完整可读
    let head_keep = (max_chars * 6 / 10).max(1);
    let tail_keep = max_chars.saturating_sub(head_keep).max(1);
    let omitted = total_chars.saturating_sub(head_keep + tail_keep);
    let head: String = cleaned.chars().take(head_keep).collect();
    let tail: String = cleaned
        .chars()
        .skip(total_chars.saturating_sub(tail_keep))
        .collect();
    format!(
        "{}\n…(中间省略 {} 字)…\n{}",
        head.trim_end(),
        omitted,
        tail.trim_start()
    )
}

/// 规范化按时间正序排列的近期助手回复列表：去重连续重复项、较早消息轻量截断、末条保留全文（至多 20,000 字）。
///
/// 本地 rollout 中 `event_msg/agent_message` 与 `response_item/message(assistant)` 有时会先后推送完全一致的文本，
/// 因此先按去空白内容做相邻去重，再截出最后 `max_count` 条。
pub fn format_recent_agent_messages(raw_chronological: &[String], max_count: usize) -> Vec<String> {
    if max_count == 0 {
        return Vec::new();
    }
    let mut deduped: Vec<String> = Vec::new();
    let mut last_norm = String::new();
    for raw in raw_chronological {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }
        let norm = collapse_whitespace(trimmed);
        if norm.is_empty() || norm == last_norm {
            continue;
        }
        last_norm = norm;
        deduped.push(trimmed.to_string());
    }
    if deduped.len() > max_count {
        let start = deduped.len() - max_count;
        deduped.drain(0..start);
    }
    let total = deduped.len();
    deduped
        .into_iter()
        .enumerate()
        .map(|(idx, raw)| {
            if idx + 1 == total {
                normalize_multiline_preserving_head_tail(&raw, LATEST_AGENT_MSG_MAX_CHARS)
            } else {
                truncate_chars(&collapse_whitespace(&raw), OLDER_AGENT_MSG_MAX_CHARS)
            }
        })
        .collect()
}

/// 判断历史入库的末条助手回复是否命中旧版 360 字硬截断（用于近 7 天活跃会话一次性回填重拉）。
pub fn is_truncated_legacy_agent_msg(msg: &str) -> bool {
    let trimmed = msg.trim();
    if !trimmed.ends_with('…') {
        return false;
    }
    let len = trimmed.chars().count();
    (340..=365).contains(&len)
}

/// 判断摘要字段（如 `blocker_or_risk` / `next_step`）是否包含实质内容（排除空值与「无/暂无/none」占位）。
pub fn is_meaningful_summary_field(raw: &str) -> bool {
    let cleaned = raw
        .trim()
        .trim_matches(|ch: char| {
            matches!(
                ch,
                '。' | '.' | '!' | '！' | ',' | '，' | ';' | '；' | ':' | '：' | '-' | '—'
            )
        })
        .trim();
    if cleaned.is_empty() {
        return false;
    }
    let lower = cleaned.to_ascii_lowercase();
    !matches!(
        lower.as_str(),
        "无" | "暂无" | "无阻塞" | "暂无阻塞" | "无明显阻塞" | "无风险" | "无下一步" | "无需进一步操作"
            | "none" | "n/a" | "na" | "nil" | "null" | "nothing"
    )
}

/// 窄口径确定性状态一致性兜底：仅拦截 `completed` 与未解决缺陷/待推进下一步的自相矛盾。
///
/// 设计边界：
/// - 绝不改动 `waiting_external`、`on_hold`、`awaiting_user`（前两者天然可以携带外部阻塞描述）；
/// - 仅当模型输出 `completed` 却同时填写了实质 `blocker_or_risk` 或待处理 `next_step` 时，
///   强制纠偏为 `awaiting_user`，防止问答式回合漏报「待我处理」。
pub fn reconcile_followup_status_consistency(
    followup_status: Option<String>,
    blocker_or_risk: &str,
    next_step: &str,
) -> (Option<String>, String) {
    let clean_next = next_step.trim().to_string();
    if followup_status.as_deref() != Some("completed") {
        return (followup_status, clean_next);
    }
    let has_blocker = is_meaningful_summary_field(blocker_or_risk);
    let has_next = is_meaningful_summary_field(&clean_next);
    if !has_blocker && !has_next {
        return (followup_status, clean_next);
    }
    let fixed_next = if has_next {
        clean_next
    } else {
        format!("确认并推进处理：{}", truncate_chars(blocker_or_risk.trim(), 56))
    };
    (Some("awaiting_user".to_string()), fixed_next)
}

/// 将 Unix 时间戳格式化为供后台模型理解的中文当前本地时间上下文（含星期）。
pub fn format_local_time_context_zh(now_ts: i64) -> String {
    let Some(dt) = Local.timestamp_opt(now_ts, 0).single() else {
        return format!("unix:{now_ts}");
    };
    let weekday_zh = match dt.weekday() {
        chrono::Weekday::Mon => "周一",
        chrono::Weekday::Tue => "周二",
        chrono::Weekday::Wed => "周三",
        chrono::Weekday::Thu => "周四",
        chrono::Weekday::Fri => "周五",
        chrono::Weekday::Sat => "周六",
        chrono::Weekday::Sun => "周日",
    };
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02} ({}, 本地时间)",
        dt.year(),
        dt.month(),
        dt.day(),
        dt.hour(),
        dt.minute(),
        weekday_zh
    )
}

/// 宽松解析后台模型或用户输入给出的恢复时间字符串（支持 RFC3339、`YYYY-MM-DD HH:MM`、`YYYY-MM-DD`、`MM-DD HH:MM`），返回未来时间戳。
pub fn parse_flexible_resume_datetime(raw: &str, now_ts: i64) -> Option<i64> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(trimmed) {
        let ts = dt.timestamp();
        return (ts > now_ts).then_some(ts);
    }
    let normalized = trimmed.replace('/', "-").replace('T', " ");
    let normalized = normalized.trim_end_matches('Z').trim();
    for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"] {
        if let Ok(naive) = chrono::NaiveDateTime::parse_from_str(normalized, fmt) {
            let ts = Local
                .from_local_datetime(&naive)
                .earliest()
                .map(|dt| dt.timestamp())?;
            return (ts > now_ts).then_some(ts);
        }
    }
    if let Ok(date) = chrono::NaiveDate::parse_from_str(normalized, "%Y-%m-%d") {
        let naive = date.and_hms_opt(9, 0, 0)?;
        let ts = Local
            .from_local_datetime(&naive)
            .earliest()
            .map(|dt| dt.timestamp())?;
        return (ts > now_ts).then_some(ts);
    }
    if let Some(now_local) = Local.timestamp_opt(now_ts, 0).single() {
        let with_year = format!("{}-{}", now_local.year(), normalized);
        if let Ok(naive) = chrono::NaiveDateTime::parse_from_str(&with_year, "%Y-%m-%d %H:%M") {
            if let Some(ts) = Local
                .from_local_datetime(&naive)
                .earliest()
                .map(|dt| dt.timestamp())
            {
                if ts > now_ts {
                    return Some(ts);
                }
            }
        }
    }
    None
}

fn normalize_automation_group_key(title: &str) -> String {
    // 去掉标题里的日期/时间戳数字，保证每日或每周例行任务正确折叠成同一组
    let cleaned: String = title
        .chars()
        .map(|ch| if ch.is_ascii_digit() { ' ' } else { ch })
        .collect();
    collapse_whitespace(&cleaned).to_ascii_lowercase()
}

fn normalize_dedup_key(text: &str) -> String {
    text.chars()
        .filter(|ch| !ch.is_whitespace() && !ch.is_ascii_punctuation())
        .flat_map(|ch| ch.to_lowercase())
        .collect()
}

fn percent_encode_query_component(input: &str) -> String {
    let mut out = String::with_capacity(input.len() + 8);
    for byte in input.bytes() {
        let is_unreserved =
            byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~');
        if is_unreserved {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

fn parse_weekday_num(raw: &str) -> Option<u32> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "mon" | "monday" | "1" => Some(1),
        "tue" | "tuesday" | "2" => Some(2),
        "wed" | "wednesday" | "3" => Some(3),
        "thu" | "thursday" | "4" => Some(4),
        "fri" | "friday" | "5" => Some(5),
        "sat" | "saturday" | "6" => Some(6),
        "sun" | "sunday" | "7" => Some(7),
        _ => None,
    }
}

// ---------------------------------------------------------------------------
// 秘书主动确认防打扰硬门槛 & 长期偏好提示词注入
// ---------------------------------------------------------------------------

/// 全局同时处于 `open` 状态的「秘书确认」上限，避免积压成另一份负担。
pub const MAX_OPEN_SECRETARY_QUESTIONS: usize = 3;
/// 单个项目同时最多保留 1 条未决「秘书确认」。
pub const MAX_OPEN_QUESTIONS_PER_PROJECT: usize = 1;
/// 滚动 24 小时内最多新生成 3 条「秘书确认」，防止冷启动或批量刷新时连发轰炸。
pub const MAX_NEW_QUESTIONS_PER_24H: usize = 3;
/// 同一问题被用户点「跳过/别问这类」后 14 天内绝不再问。
pub const SECRETARY_DISMISS_DEDUP_COOLDOWN_SECS: i64 = 14 * 86_400;
/// 同项目同类型问题被跳过后 7 天内进入静默冷却。
pub const SECRETARY_DISMISS_KIND_PROJECT_COOLDOWN_SECS: i64 = 7 * 86_400;
/// 点击「48h 后再问」的默认暂缓时长。
pub const SECRETARY_SNOOZE_DEFAULT_SECS: i64 = 48 * 3600;

/// 判断是否允许新生成一条「秘书确认」卡片。
///
/// 核心原则：低打扰优先于信息完备——先按默认猜测生效，只有在未超过全局/单项目/24h
/// 配额、且未命中永久已答或忽略冷却期时，才把真正高杠杆的核心疑问放入「秘书确认」区。
pub fn can_create_secretary_question(
    existing: &[SecretaryQuestion],
    kind: SecretaryQuestionKind,
    project_name: Option<&str>,
    dedup_key: &str,
    now_ts: i64,
) -> bool {
    let clean_key = dedup_key.trim();
    if clean_key.is_empty() {
        return false;
    }
    let norm_project = project_name.map(str::trim).filter(|s| !s.is_empty());

    let open_total = existing.iter().filter(|q| q.state == "open").count();
    if open_total >= MAX_OPEN_SECRETARY_QUESTIONS {
        return false;
    }

    if let Some(proj) = norm_project {
        let open_in_proj = existing
            .iter()
            .filter(|q| q.state == "open" && q.project_name.as_deref().map(str::trim) == Some(proj))
            .count();
        if open_in_proj >= MAX_OPEN_QUESTIONS_PER_PROJECT {
            return false;
        }
    }

    let created_last_24h = existing
        .iter()
        .filter(|q| now_ts.saturating_sub(q.created_at) < 86_400)
        .count();
    if created_last_24h >= MAX_NEW_QUESTIONS_PER_24H {
        return false;
    }

    for q in existing {
        if q.dedup_key.trim() == clean_key {
            match q.state.as_str() {
                "open" | "answered" | "snoozed" => return false,
                "dismissed" => {
                    if now_ts.saturating_sub(q.updated_at) < SECRETARY_DISMISS_DEDUP_COOLDOWN_SECS {
                        return false;
                    }
                }
                _ => {}
            }
        }
        if q.state == "dismissed"
            && q.kind == kind
            && q.project_name.as_deref().map(str::trim) == norm_project
            && now_ts.saturating_sub(q.updated_at) < SECRETARY_DISMISS_KIND_PROJECT_COOLDOWN_SECS
        {
            return false;
        }
    }

    true
}

/// 将适用于当前项目（或全局）的「秘书偏好」格式化为紧凑提示词片段。
///
/// 仅筛选全局偏好与匹配 `project_name` 的项目偏好（最多 24 条），项目级规则排在前面以获得更高注意力。
pub fn format_secretary_preferences_for_prompt(
    prefs: &[SecretaryPreference],
    project_name: Option<&str>,
) -> String {
    let norm_project = project_name.map(str::trim).filter(|s| !s.is_empty());
    let mut matched: Vec<&SecretaryPreference> = prefs
        .iter()
        .filter(|p| {
            if p.rule_text.trim().is_empty() {
                return false;
            }
            match (
                p.scope_project.as_deref().map(str::trim).filter(|s| !s.is_empty()),
                norm_project,
            ) {
                (None, _) => true,
                (Some(sp), Some(target)) => sp == target,
                (Some(_), None) => true,
            }
        })
        .collect();

    if matched.is_empty() {
        return String::new();
    }

    let cat_rank = |c: SecretaryPrefCategory| match c {
        SecretaryPrefCategory::Terminology => 0_u8,
        SecretaryPrefCategory::Grouping => 1_u8,
        SecretaryPrefCategory::ProgressStyle => 2_u8,
    };
    matched.sort_by(|a, b| {
        let a_is_global = a
            .scope_project
            .as_deref()
            .map(str::trim)
            .unwrap_or("")
            .is_empty();
        let b_is_global = b
            .scope_project
            .as_deref()
            .map(str::trim)
            .unwrap_or("")
            .is_empty();
        a_is_global
            .cmp(&b_is_global)
            .then_with(|| a.scope_project.cmp(&b.scope_project))
            .then_with(|| cat_rank(a.category).cmp(&cat_rank(b.category)))
            .then_with(|| b.updated_at.cmp(&a.updated_at))
            .then_with(|| a.pref_id.cmp(&b.pref_id))
    });
    matched.truncate(24);

    let mut out = String::from("【用户秘书偏好（必须严格遵守，优先级高于默认启发式）】\n");
    for p in matched {
        let scope = match p
            .scope_project
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            Some(sp) => format!("项目 {sp}"),
            None => "全局".to_string(),
        };
        out.push_str(&format!(
            "- [{scope} / {}] {}\n",
            p.category.label_zh(),
            p.rule_text.trim()
        ));
    }
    out
}

/// 计算适用于指定项目的「秘书偏好」指纹，用于项目级汇总缓存自动失效。
pub fn compute_preferences_fingerprint(
    prefs: &[SecretaryPreference],
    project_name: Option<&str>,
) -> String {
    let block = format_secretary_preferences_for_prompt(prefs, project_name);
    if block.is_empty() {
        return "none".to_string();
    }
    let mut hasher = Sha256::new();
    hasher.update(block.as_bytes());
    let digest = format!("{:x}", hasher.finalize());
    digest[..16].to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::models::{FollowupState, LivingSummary, SessionDeferState, SubagentRecord};

    fn make_session(host: &str, tid: &str, project: &str) -> SessionRecord {
        SessionRecord {
            host_id: host.to_string(),
            host_display_name: if host == LOCAL_HOST_ID {
                "local".to_string()
            } else {
                "devbox".to_string()
            },
            thread_id: tid.to_string(),
            parent_thread_id: None,
            project_name: project.to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: None,
            display_title: format!("任务 {tid}"),
            title_source: "preview".to_string(),
            preview: "排查日志问题".to_string(),
            cwd: Some("/work/demo".to_string()),
            git_branch: Some("main".to_string()),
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
        }
    }

    #[test]
    fn test_quiet_hours_overnight_and_daytime() {
        assert!(is_in_quiet_hours(Some((23, 9)), 23));
        assert!(is_in_quiet_hours(Some((23, 9)), 3));
        assert!(!is_in_quiet_hours(Some((23, 9)), 9));
        assert!(!is_in_quiet_hours(Some((23, 9)), 15));
        assert!(is_in_quiet_hours(Some((12, 14)), 13));
        assert!(!is_in_quiet_hours(None, 2));
    }

    #[test]
    fn test_error_classification_four_tiers() {
        let t1 = classify_turn_error(&serde_json::json!({"message": "stream disconnected EOF"}));
        assert_eq!(t1.tier, ErrorTier::Tier1Transient);
        assert!(t1.recoverable);

        let t3 = classify_turn_error(&serde_json::json!({"code": "context_length_exceeded"}));
        assert_eq!(t3.tier, ErrorTier::Tier3Compact);
        assert!(t3.recoverable);

        let t4 = classify_turn_error(&serde_json::json!({"message": "401 unauthorized"}));
        assert_eq!(t4.tier, ErrorTier::Tier4NonRecoverable);
        assert!(!t4.recoverable);
    }

    #[test]
    fn test_deep_link_encoding() {
        assert_eq!(
            build_codex_deep_link("local", "abc-123"),
            "codex://threads/abc-123"
        );
        assert_eq!(
            build_codex_deep_link("remote-ssh-discovered:devbox", "abc-123"),
            "codex://threads/abc-123?hostId=remote-ssh-discovered%3Adevbox"
        );
    }

    #[test]
    fn test_fold_automation_sessions() {
        let mut a1 = make_session("local", "auto-1", "Zotero");
        a1.is_automation = true;
        a1.display_title = "每日文献库维护 2026-12-27".to_string();
        a1.last_activity_at = 1000;

        let mut a2 = make_session("local", "auto-2", "Zotero");
        a2.is_automation = true;
        a2.display_title = "每日文献库维护 2026-12-28".to_string();
        a2.last_activity_at = 2000;

        let mut a3 = make_session("local", "auto-3", "Zotero");
        a3.is_automation = true;
        a3.display_title = "每日文献库维护 2026-12-26".to_string();
        a3.last_activity_at = 500;
        a3.anomalies.push(AnomalyRecord {
            level: "P0".to_string(),
            kind: "hard_error".to_string(),
            signature: "hard_error:t".to_string(),
            detail: "失败".to_string(),
        });

        let folded = fold_automation_sessions(&[a1, a2, a3]);
        assert_eq!(folded.len(), 2);
        let newest = folded.iter().find(|s| s.thread_id == "auto-2").unwrap();
        assert_eq!(newest.folded_automation_count, 1);
        assert!(folded.iter().any(|s| s.thread_id == "auto-3"));
    }

    #[test]
    fn test_active_subagent_prevents_silent_hang() {
        let cfg = RouterConfig::default();
        let now = 1_700_001_000;
        let mut sess = make_session("local", "parent-1", "FaultScout");
        sess.status = "active".to_string();
        sess.last_activity_at = now - 900;
        sess.subagents.push(SubagentRecord {
            host_id: "local".to_string(),
            thread_id: "sub-1".to_string(),
            parent_thread_id: "parent-1".to_string(),
            nickname: "worker".to_string(),
            role: Some("explorer".to_string()),
            status: "active".to_string(),
            last_activity_at: now - 20,
            preview: "searching".to_string(),
        });
        apply_active_subagent_activity(&mut sess);
        let anomalies = detect_anomalies(&sess, &cfg, now);
        assert!(anomalies.is_empty());
    }

    #[test]
    fn test_project_cards_compress_multiple_sessions() {
        let now = 1_700_000_500;
        let mut s1 = make_session("local", "t1", "FaultScout");
        s1.display_title = "重构意图查询链路".to_string();
        s1.summary.progress_short = "完成意图查询重构并验证 12 个回归 case".to_string();
        s1.summary.next_step = "压测生产影子流量".to_string();
        s1.last_activity_at = now - 60;

        let mut s2 = make_session("local", "t2", "FaultScout");
        s2.display_title = "全链路成本估算".to_string();
        s2.status = "active".to_string();
        s2.summary.next_step = "压测生产影子流量".to_string();
        s2.last_activity_at = now - 30;

        let cards = build_project_cards(&[s1, s2], &[], &[], &[], ActiveWindow::Hours72, now);
        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].total_session_count, 2);
        assert_eq!(cards[0].running_session_count, 1);
        // 无持久化待办且无待介入事件时，卡片允许 0 待办，绝不从 next_step 制造噪音行
        assert!(cards[0].key_todos.is_empty());
        assert!(cards[0].action_items.is_empty());
        assert_eq!(cards[0].workstreams.len(), 2);
    }

    #[test]
    fn test_schedule_interval_skips_outage() {
        let task = ScheduledTask {
            schedule_id: "s1".to_string(),
            name: "巡检".to_string(),
            prompt: "检查状态".to_string(),
            schedule_kind: ScheduleKind::Interval,
            interval_minutes: Some(30),
            align_to_clock: false,
            daily_time: None,
            weekdays: vec![],
            run_at: None,
            only_if_active: false,
            enabled: true,
            state: "active".to_string(),
            next_run_at: None,
            pending_slot_key: None,
            pending_due_at: None,
            retry_count: 0,
            next_retry_at: None,
            last_slot_key: None,
            last_run_at: Some(1_000),
            last_turn_id: None,
            last_status: None,
            last_error: None,
            run_count: 1,
            created_at: 1_000,
            updated_at: 1_000,
        };
        let (next, _) = compute_next_schedule_run(&task, 10_000).unwrap();
        assert!(next > 10_000.0);
        assert!(next <= 11_800.0);
    }

    #[test]
    fn test_infer_project_name_handles_home_symlink_and_worktree_labels() {
        let mut labels = HashMap::new();
        labels.insert(
            "/data00/home/lizeyan.42/agent".to_string(),
            "RuntimeAgent提效和优化".to_string(),
        );
        labels.insert(
            "/home/lizeyan.42/bytebrain_platform".to_string(),
            "ByteBrain Platform".to_string(),
        );
        labels.insert(
            "/data00/home/lizeyan.42/log_parse_v2".to_string(),
            "LogParseV2".to_string(),
        );
        labels.insert(
            "/home/lizeyan.42/log_parse_v2".to_string(),
            "log_parse_v2".to_string(),
        );

        // 精确路径命中
        assert_eq!(
            infer_project_name(Some("/data00/home/lizeyan.42/agent"), &labels, None),
            "RuntimeAgent提效和优化"
        );
        // 远端 /data00/home/<user> 与 /home/<user> 软链路径互通
        assert_eq!(
            infer_project_name(
                Some("/data00/home/lizeyan.42/bytebrain_platform"),
                &labels,
                None
            ),
            "ByteBrain Platform"
        );
        // 精确配置的双路径各自保留，不互相覆盖
        assert_eq!(
            infer_project_name(Some("/data00/home/lizeyan.42/log_parse_v2"), &labels, None),
            "LogParseV2"
        );
        assert_eq!(
            infer_project_name(Some("/home/lizeyan.42/log_parse_v2"), &labels, None),
            "log_parse_v2"
        );
        // worktree 路径在末段仓库名唯一匹配时自动沿用 Desktop 项目展示名
        assert_eq!(
            infer_project_name(
                Some("/data00/home/lizeyan.42/.codex/worktrees/ab12/agent"),
                &labels,
                None
            ),
            "RuntimeAgent提效和优化"
        );
    }

    #[test]
    fn test_build_project_cards_reconciles_live_todos_and_strips_stale_digest_ids() {
        let mut sess = make_session("remote-ssh-discovered:devbox", "t-api", "api_server");
        sess.last_activity_at = 1_700_000_000;

        let live_todo = PriorityTodo {
            todo_id: "todo_live".to_string(),
            focus_id: "f1".to_string(),
            host_id: "remote-ssh-discovered:devbox".to_string(),
            source_thread_id: "t-api".to_string(),
            related_thread_ids: vec![],
            title: "输出两例高压高LIST集群补丁收益报告并回复维护者".to_string(),
            action_prompt: "整理两例高压集群收益报告".to_string(),
            evidence: "实测完成".to_string(),
            fingerprint: "fp1".to_string(),
            state: "proposed".to_string(),
            snoozed_until: None,
            prompted_at: None,
            resolved_at: None,
            source_turn_id: None,
            created_at: 1_700_000_000,
            updated_at: 1_700_000_000,
        };
        let done_todo = PriorityTodo {
            todo_id: "todo_done".to_string(),
            state: "done".to_string(),
            title: "旧的已完成待办".to_string(),
            fingerprint: "fp2".to_string(),
            ..live_todo.clone()
        };

        // 模拟缓存的 ProjectDigest 存在两类脏数据：
        // 1) 把 todo_live 的 ID 错绑到另一项任务标题；
        // 2) 残留已完成的 todo_done；
        // 3) 额外附带一条未持久化的合成建议。
        let digest = ProjectDigest {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            project_name: "api_server".to_string(),
            progress_summary: "完成两例采样验证，等待收益报告合入。".to_string(),
            workstreams: vec![],
            key_todos: vec![
                ProjectTodoItem {
                    todo_id: Some("todo_live".to_string()),
                    title: "排查4174启动并核验19案例回放".to_string(),
                    action_prompt: "排查4174".to_string(),
                    source_host_id: Some("remote-ssh-discovered:devbox".to_string()),
                    source_thread_id: Some("t-api".to_string()),
                    is_urgent: true,
                },
                ProjectTodoItem {
                    todo_id: Some("todo_done".to_string()),
                    title: "旧的已完成待办".to_string(),
                    action_prompt: "旧任务".to_string(),
                    source_host_id: Some("remote-ssh-discovered:devbox".to_string()),
                    source_thread_id: Some("t-api".to_string()),
                    is_urgent: false,
                },
                ProjectTodoItem {
                    todo_id: None,
                    title: "等待参考会话补齐 cases/index.json".to_string(),
                    action_prompt: "检查参考会话".to_string(),
                    source_host_id: Some("remote-ssh-discovered:devbox".to_string()),
                    source_thread_id: Some("t-api".to_string()),
                    is_urgent: false,
                },
            ],
            source_fingerprint: "fp".to_string(),
            updated_at: 1_700_000_000,
            is_refreshing: false,
        };

        let cards = build_project_cards(
            &[sess],
            &[digest],
            &[],
            &[live_todo.clone(), done_todo],
            ActiveWindow::Hours72,
            1_700_000_100,
        );
        assert_eq!(cards.len(), 1);
        let card = &cards[0];
        // 强降噪：只保留真实 proposed 待办，彻底剔除已完成待办和模型合成建议
        assert_eq!(card.key_todos.len(), 1);
        assert_eq!(card.key_todos[0].todo_id.as_deref(), Some("todo_live"));
        assert_eq!(card.key_todos[0].title, live_todo.title);
    }

    #[test]
    fn test_action_items_suppress_running_session_todos_and_prioritize_awaiting_user() {
        let now = 1_700_000_500;
        let mut running_sess = make_session("remote-ssh-discovered:devbox", "t-run", "FaultScout");
        running_sess.status = "active".to_string();
        running_sess.display_title = "评估 ACC CPU 根因定位".to_string();

        let mut awaiting_sess = make_session("remote-ssh-discovered:devbox", "t-wait", "FaultScout");
        awaiting_sess.status = "idle".to_string();
        awaiting_sess.display_title = "配置 namespace MCP".to_string();
        awaiting_sess.followup.status = Some("awaiting_user".to_string());

        let mut idle_sess = make_session("remote-ssh-discovered:devbox", "t-idle", "FaultScout");
        idle_sess.status = "idle".to_string();
        idle_sess.display_title = "全链路成本估算".to_string();
        idle_sess.followup.status = Some("waiting_external".to_string());
        idle_sess.summary.progress_short =
            "已完成主链路成本测算，正在等待端点账单导出。".to_string();

        let attention = vec![
            AttentionItem {
                item_id: "todo:running".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::DeepTodo,
                host_id: "remote-ssh-discovered:devbox".to_string(),
                host_display_name: "devbox".to_string(),
                project_host_id: None,
                project_name: "FaultScout".to_string(),
                thread_id: Some("t-run".to_string()),
                todo_id: Some("todo_running".to_string()),
                focus_id: Some("f1".to_string()),
                title: "正在运行会话的旧待办".to_string(),
                summary: "证据".to_string(),
                detail: "执行指令".to_string(),
                action_prompt: Some("执行指令".to_string()),
                deep_link: None,
                is_high_priority: true,
                created_at: now - 10,
            },
            AttentionItem {
                item_id: "todo:idle".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::DeepTodo,
                host_id: "remote-ssh-discovered:devbox".to_string(),
                host_display_name: "devbox".to_string(),
                project_host_id: None,
                project_name: "FaultScout".to_string(),
                thread_id: Some("t-idle".to_string()),
                todo_id: Some("todo_idle".to_string()),
                focus_id: Some("f1".to_string()),
                title: "核实端点账单并补齐成本估算报告".to_string(),
                summary: "证据".to_string(),
                detail: "查询账单".to_string(),
                action_prompt: Some("查询账单".to_string()),
                deep_link: None,
                is_high_priority: true,
                created_at: now - 20,
            },
            AttentionItem {
                item_id: "followup:wait".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::AwaitingUser,
                host_id: "remote-ssh-discovered:devbox".to_string(),
                host_display_name: "devbox".to_string(),
                project_host_id: None,
                project_name: "FaultScout".to_string(),
                thread_id: Some("t-wait".to_string()),
                todo_id: None,
                focus_id: None,
                title: "配置 namespace MCP".to_string(),
                summary: "设计方案已定稿".to_string(),
                detail: "请确认命名空间隔离与鉴权方案，确认后即可启动实施".to_string(),
                action_prompt: Some("确认方案并开始实施".to_string()),
                deep_link: None,
                is_high_priority: true,
                created_at: now - 30,
            },
        ];

        let cards = build_project_cards(
            &[running_sess, awaiting_sess, idle_sess],
            &[],
            &attention,
            &[],
            ActiveWindow::Hours72,
            now,
        );
        assert_eq!(cards.len(), 1);
        let card = &cards[0];
        // 运行中会话的 DeepTodo 已被抑制；剩下 2 条，且 AwaitingUser 排在 DeepTodo 前面并带清晰 subject
        assert_eq!(card.amber_attention_count, 2);
        assert_eq!(card.action_items.len(), 2);
        assert_eq!(card.action_items[0].kind, AttentionKind::AwaitingUser);
        assert_eq!(card.action_items[0].subject, "配置 namespace MCP");
        assert!(card.action_items[0].summary.contains("命名空间隔离"));
        assert_eq!(card.action_items[1].kind, AttentionKind::DeepTodo);
        assert_eq!(card.action_items[1].todo_id.as_deref(), Some("todo_idle"));
        assert_eq!(card.action_items[1].subject, "全链路成本估算");
        let ctx = card.action_items[1]
            .source_context
            .as_deref()
            .unwrap_or_default();
        assert!(ctx.contains("等外部结果"));
        assert!(ctx.contains("主链路成本测算"));
    }

    #[test]
    fn test_enrich_workstreams_with_sessions_matches_legacy_digests_without_false_binding() {
        let mut s_mcp = make_session("remote-ssh-discovered:devbox", "t-mcp", "FaultScout");
        s_mcp.display_title = "配置 namespace MCP".to_string();
        s_mcp.summary.mission = "为命名空间配置远程 HTTP MCP 并通过审查".to_string();
        s_mcp.followup.status = Some("awaiting_user".to_string());

        let mut s_acc = make_session("remote-ssh-discovered:devbox", "t-acc", "FaultScout");
        s_acc.display_title = "【发布中】评估 ACC CPU 根因定位能力".to_string();
        s_acc.summary.mission = "评估 ACC CPU 根因定位能力并回放验证".to_string();
        s_acc.followup.status = Some("awaiting_user".to_string());

        let mut s_cost = make_session("remote-ssh-discovered:devbox", "t-cost", "FaultScout");
        s_cost.display_title = "估算 FaultScout 全链路成本".to_string();
        s_cost.summary.mission = "交付 FaultScout 全链路成本与降本报告".to_string();
        s_cost.followup.status = Some("completed".to_string());

        let mut workstreams = vec![
            ProjectWorkstreamSummary {
                topic: "配置 namespace 远程 MCP".to_string(),
                status: "awaiting_user".to_string(),
                done_summary: "已在本地修复审查提出的 4 项问题".to_string(),
                active_summary: "等待你确认是否提交并推送这 4 项审查修复。".to_string(),
                source_thread_ids: Vec::new(),
            },
            ProjectWorkstreamSummary {
                topic: "评估 ACC CPU 根因定位能力".to_string(),
                status: "awaiting_user".to_string(),
                done_summary: "已完成 CN 全量发布与两次回放".to_string(),
                active_summary: "等你确认是否先修正原始 CPU 查询路径，再决定是否补 Object Graph。"
                    .to_string(),
                source_thread_ids: Vec::new(),
            },
            ProjectWorkstreamSummary {
                topic: "估算 FaultScout 全链路成本".to_string(),
                status: "done".to_string(),
                done_summary: "已交付成本与优化报告".to_string(),
                active_summary: String::new(),
                source_thread_ids: Vec::new(),
            },
        ];

        enrich_workstreams_with_sessions(&mut workstreams, &[s_mcp, s_acc, s_cost]);
        assert_eq!(workstreams[0].source_thread_ids, vec!["t-mcp"]);
        assert_eq!(workstreams[1].source_thread_ids, vec!["t-acc"]);
        assert_eq!(workstreams[2].source_thread_ids, vec!["t-cost"]);

        // 无关会话不应因状态相同被错绑到另一个事项
        let mut s_p0 = make_session("remote-ssh-discovered:devbox", "t-p0", "volc-tsa");
        s_p0.display_title = "P0 通知接收器接入告警开关控制".to_string();
        s_p0.followup.status = Some("awaiting_user".to_string());
        let mut s_sync = make_session("remote-ssh-discovered:devbox", "t-sync", "volc-tsa");
        s_sync.display_title = "设计内网数据同步方案".to_string();
        s_sync.followup.status = Some("awaiting_user".to_string());

        let mut partial_ws = vec![
            ProjectWorkstreamSummary {
                topic: "P0 通知接收器接入告警开关控制".to_string(),
                status: "awaiting_user".to_string(),
                done_summary: "已核查路由代码".to_string(),
                active_summary: "待确认开关校验策略".to_string(),
                source_thread_ids: vec!["t-p0".to_string()],
            },
            ProjectWorkstreamSummary {
                topic: "海外镜像构建优化".to_string(),
                status: "awaiting_user".to_string(),
                done_summary: "完成基础镜像裁剪".to_string(),
                active_summary: "待确认发布节奏".to_string(),
                source_thread_ids: Vec::new(),
            },
        ];
        enrich_workstreams_with_sessions(&mut partial_ws, &[s_p0, s_sync]);
        assert_eq!(partial_ws[0].source_thread_ids, vec!["t-p0"]);
        assert!(
            partial_ws[1].source_thread_ids.is_empty(),
            "文本无关的会话绝不能因为状态同为 awaiting_user 而错绑"
        );
    }

    #[test]
    fn test_bind_card_actions_to_workstreams_mounts_inline_without_duplication() {
        let workstreams = vec![
            ProjectWorkstreamSummary {
                topic: "配置 namespace 远程 MCP".to_string(),
                status: "awaiting_user".to_string(),
                done_summary: "已在本地修复审查提出的 4 项问题".to_string(),
                active_summary: "等待你确认是否提交并推送这 4 项审查修复。".to_string(),
                source_thread_ids: vec!["t-mcp".to_string()],
            },
            ProjectWorkstreamSummary {
                topic: "评估 ACC CPU 根因定位能力".to_string(),
                status: "awaiting_user".to_string(),
                done_summary: "已完成 CN 全量发布与两次回放".to_string(),
                active_summary: "等你确认是否先修正原始 CPU 查询路径，再决定是否补 Object Graph。"
                    .to_string(),
                source_thread_ids: vec!["t-acc".to_string()],
            },
            ProjectWorkstreamSummary {
                topic: "估算 FaultScout 全链路成本".to_string(),
                status: "done".to_string(),
                done_summary: "已交付成本与优化报告".to_string(),
                active_summary: String::new(),
                source_thread_ids: vec!["t-cost".to_string()],
            },
        ];

        let actions = vec![
            ProjectActionItem {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                item_id: "att:mcp".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::AwaitingUser,
                subject: "配置 namespace MCP".to_string(),
                summary: "请用户确认是否提交并推送这 4 项审查修复到 MR #848。".to_string(),
                source_context: None,
                thread_id: Some("t-mcp".to_string()),
                todo_id: None,
                focus_id: None,
                action_prompt: None,
                deep_link: Some("codex://threads/t-mcp".to_string()),
                created_at: 100,
            },
            ProjectActionItem {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                item_id: "att:acc".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::AwaitingUser,
                subject: "【发布中】评估 ACC CPU 根因定位能力".to_string(),
                summary: "请确认是否先修正 CPU 原始查询路径，再决定是否补 Object Graph。".to_string(),
                source_context: None,
                thread_id: Some("t-acc".to_string()),
                todo_id: None,
                focus_id: None,
                action_prompt: None,
                deep_link: Some("codex://threads/t-acc".to_string()),
                created_at: 99,
            },
            ProjectActionItem {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                item_id: "todo:distinct".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::DeepTodo,
                subject: String::new(),
                summary: "创建海外双区 TCE 服务并推进 Redis 与流水线核对".to_string(),
                source_context: None,
                thread_id: Some("t-acc".to_string()),
                todo_id: Some("todo_1".to_string()),
                focus_id: Some("f1".to_string()),
                action_prompt: Some("创建海外双区 TCE 服务".to_string()),
                deep_link: Some("codex://threads/t-acc".to_string()),
                created_at: 98,
            },
            ProjectActionItem {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                item_id: "todo:dup".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::DeepTodo,
                subject: String::new(),
                summary: "提交并推送配置 namespace 远程 MCP 的 4 项审查修复".to_string(),
                source_context: None,
                thread_id: Some("t-mcp".to_string()),
                todo_id: Some("todo_2".to_string()),
                focus_id: Some("f1".to_string()),
                action_prompt: Some("提交并推送审查修复".to_string()),
                deep_link: Some("codex://threads/t-mcp".to_string()),
                created_at: 97,
            },
            ProjectActionItem {
                host_id: "remote-ssh-discovered:devbox".to_string(),
                item_id: "fadeout:f1".to_string(),
                tier: AttentionTier::Amber,
                kind: AttentionKind::PriorityFadeout,
                subject: "高优淡出".to_string(),
                summary: "连续 5 天无活动".to_string(),
                source_context: None,
                thread_id: None,
                todo_id: None,
                focus_id: Some("f1".to_string()),
                action_prompt: None,
                deep_link: None,
                created_at: 96,
            },
        ];

        let binding = bind_card_actions_to_workstreams(&workstreams, &actions, 4);
        assert_eq!(binding.inline_by_workstream[0], vec![0, 3]);
        assert_eq!(binding.inline_by_workstream[1], vec![1]);
        assert!(binding.inline_by_workstream[2].is_empty());
        // 独立 TODO 与高优淡出保留在底部，已内联的待拍板与重复 TODO 不再重复出现
        assert_eq!(binding.remaining_indices, vec![2, 4]);
    }

    #[test]
    fn test_is_session_deferred_rules_and_resume_override() {
        let now = 1_700_000_000;

        // 1. 显式永不提醒 -> 暂缓
        let mut never = make_session("remote-ssh:devbox", "t-never", "volc-tsa");
        never.defer.never_remind = true;
        assert!(is_session_deferred(&never, now));
        assert_eq!(
            format_defer_badge_zh(&never, now).as_deref(),
            Some("已暂缓 · 永不提醒")
        );

        // 2. 定时恢复未到期 -> 暂缓；到期后自动解除
        let mut timed = make_session("remote-ssh:devbox", "t-timed", "volc-tsa");
        timed.defer.resume_at = Some(now + 3600);
        assert!(is_session_deferred(&timed, now));
        assert!(!is_session_deferred(&timed, now + 3600));

        // 3. 标题带【HOLD】/ [HOLD] 或 followup_status == on_hold -> 自动视为暂缓
        let mut hold = make_session("remote-ssh:devbox", "t-hold", "volc-tsa");
        hold.display_title = "【HOLD】确认 P0 通知接收器生效条件".to_string();
        assert!(is_session_deferred(&hold, now));

        let mut on_hold = make_session("remote-ssh:devbox", "t-onhold", "tsa");
        on_hold.followup.status = Some("on_hold".to_string());
        assert!(is_session_deferred(&on_hold, now));

        // 4. 在当前回合显式恢复（resumed_turn_id 匹配）后，即使标题带【HOLD】也不再隐藏
        hold.defer.resumed_turn_id = Some(session_turn_marker(&hold));
        assert!(!is_session_deferred(&hold, now));

        // 5. 正在运行中或等待人工介入的会话永不视为暂缓
        let mut active_hold = make_session("remote-ssh:devbox", "t-act", "volc-tsa");
        active_hold.status = "active".to_string();
        active_hold.defer.never_remind = true;
        assert!(!is_session_deferred(&active_hold, now));
    }

    #[test]
    fn test_build_project_cards_hides_deferred_sessions_and_stale_digest_workstreams() {
        let now = 1_700_000_000;

        let mut s_active = make_session("remote-ssh:devbox", "t-sync", "volc-tsa");
        s_active.display_title = "设计内网数据同步方案".to_string();
        s_active.last_activity_at = now - 600;

        let mut s_hold = make_session("remote-ssh:devbox", "t-hold", "volc-tsa");
        s_hold.display_title = "【HOLD】确认 P0 通知接收器生效条件".to_string();
        s_hold.last_activity_at = now - 120;

        // 另一个项目只有一条已暂缓会话 -> 整个项目卡片应从一屏总览消失
        let mut s_only_deferred = make_session("remote-ssh:devbox", "t-only", "AutoAlarm");
        s_only_deferred.defer.never_remind = true;
        s_only_deferred.last_activity_at = now - 60;

        let stale_digest = ProjectDigest {
            host_id: "remote-ssh:devbox".to_string(),
            project_name: "volc-tsa".to_string(),
            progress_summary: "旧汇总".to_string(),
            workstreams: vec![
                ProjectWorkstreamSummary {
                    topic: "P0 通知接收器接入告警开关控制".to_string(),
                    status: "awaiting_user".to_string(),
                    done_summary: "已完成改造".to_string(),
                    active_summary: "当前暂缓推进".to_string(),
                    source_thread_ids: vec!["t-hold".to_string()],
                },
                ProjectWorkstreamSummary {
                    topic: "合规内网数据同步".to_string(),
                    status: "in_progress".to_string(),
                    done_summary: "方案已完成审查".to_string(),
                    active_summary: "正在核查海外站点现状".to_string(),
                    source_thread_ids: vec!["t-sync".to_string()],
                },
            ],
            key_todos: vec![],
            source_fingerprint: "fp".to_string(),
            updated_at: now - 30,
            is_refreshing: false,
        };

        let cards = build_project_cards(
            &[s_active, s_hold, s_only_deferred],
            &[stale_digest],
            &[],
            &[],
            ActiveWindow::Hours72,
            now,
        );

        assert_eq!(cards.len(), 1);
        assert_eq!(cards[0].project_name, "volc-tsa");
        assert_eq!(cards[0].total_session_count, 1);
        assert_eq!(cards[0].workstreams.len(), 1);
        assert_eq!(cards[0].workstreams[0].topic, "合规内网数据同步");
    }

    #[test]
    fn test_project_cards_order_stays_stable_across_activity_and_status_churn() {
        let now = 1_798_530_500;
        let mk_hp = |name: &str, tid: &str, status: &str, last_act: i64| {
            let mut s = make_session("remote-ssh-discovered:devbox", tid, name);
            s.host_display_name = "devbox".to_string();
            s.status = status.to_string();
            s.last_activity_at = last_act;
            s.priority_badges = vec![crate::models::SessionPriorityBadge {
                focus_id: "pf_1".to_string(),
                focus_name: "核心主线".to_string(),
                scope: "topic".to_string(),
                reason: "matched".to_string(),
            }];
            s
        };

        // Tick 1：api_server 空闲、FaultScout 运行中、volc-tsa 最新活跃
        let s_api_1 = mk_hp("api_server", "01a2bff3", "idle", now - 300);
        let s_fs_1 = mk_hp("FaultScout", "01a2883c", "active", now - 20);
        let s_vtsa_1 = mk_hp("volc-tsa", "01a24e5b", "active", now - 5);
        let mut s_tsa_1 = make_session("remote-ssh-discovered:devbox", "01a258c3", "tsa");
        s_tsa_1.host_display_name = "devbox".to_string();
        s_tsa_1.status = "active".to_string();
        s_tsa_1.last_activity_at = now - 10;
        let mut s_ts_1 = make_session("remote-ssh-discovered:devbox", "01a278a0", "time_series");
        s_ts_1.host_display_name = "devbox".to_string();
        s_ts_1.last_activity_at = now - 600;
        let mut s_adhoc_1 = make_session("local", "01a2bb6a", "临时会话");
        s_adhoc_1.status = "active".to_string();
        s_adhoc_1.last_activity_at = now - 2;
        let mut s_auto_1 = make_session("local", "01a2bff7", "zotero-auto");
        s_auto_1.is_automation = true;
        s_auto_1.last_activity_at = now - 1;

        let amber_for_vtsa = vec![AttentionItem {
            item_id: "att-vtsa".to_string(),
            tier: AttentionTier::Amber,
            kind: AttentionKind::AwaitingUser,
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            project_host_id: None,
            project_name: "volc-tsa".to_string(),
            thread_id: Some("01a24e5b".to_string()),
            todo_id: None,
            focus_id: Some("pf_1".to_string()),
            title: "等待确认".to_string(),
            summary: "确认协议".to_string(),
            detail: "确认协议".to_string(),
            action_prompt: None,
            deep_link: None,
            is_high_priority: true,
            created_at: now - 30,
        }];

        let cards_1 = build_project_cards(
            &[
                s_api_1.clone(),
                s_fs_1.clone(),
                s_vtsa_1.clone(),
                s_tsa_1.clone(),
                s_ts_1.clone(),
                s_adhoc_1.clone(),
                s_auto_1.clone(),
            ],
            &[],
            &amber_for_vtsa,
            &[],
            ActiveWindow::Hours72,
            now,
        );
        let order_1: Vec<&str> = cards_1.iter().map(|c| c.project_name.as_str()).collect();

        // Tick 2：活跃时间、运行态、琥珀待处理全部反转，卡片位置必须保持完全不变
        let s_api_2 = mk_hp("api_server", "01a2bff3", "active", now - 1);
        let s_fs_2 = mk_hp("FaultScout", "01a2883c", "idle", now - 500);
        let s_vtsa_2 = mk_hp("volc-tsa", "01a24e5b", "idle", now - 400);
        let mut s_tsa_2 = s_tsa_1.clone();
        s_tsa_2.status = "idle".to_string();
        s_tsa_2.last_activity_at = now - 900;
        let mut s_ts_2 = s_ts_1.clone();
        s_ts_2.status = "active".to_string();
        s_ts_2.last_activity_at = now - 3;
        let mut s_adhoc_2 = s_adhoc_1.clone();
        s_adhoc_2.status = "idle".to_string();
        s_adhoc_2.last_activity_at = now - 1200;
        let s_auto_2 = s_auto_1.clone();

        let amber_for_fs = vec![AttentionItem {
            item_id: "att-fs".to_string(),
            tier: AttentionTier::Amber,
            kind: AttentionKind::AwaitingUser,
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            project_host_id: None,
            project_name: "FaultScout".to_string(),
            thread_id: Some("01a2883c".to_string()),
            todo_id: None,
            focus_id: Some("pf_1".to_string()),
            title: "等待确认".to_string(),
            summary: "确认方案".to_string(),
            detail: "确认方案".to_string(),
            action_prompt: None,
            deep_link: None,
            is_high_priority: true,
            created_at: now - 10,
        }];

        let cards_2 = build_project_cards(
            &[s_api_2, s_fs_2, s_vtsa_2, s_tsa_2, s_ts_2, s_adhoc_2, s_auto_2],
            &[],
            &amber_for_fs,
            &[],
            ActiveWindow::Hours72,
            now,
        );
        let order_2: Vec<&str> = cards_2.iter().map(|c| c.project_name.as_str()).collect();

        assert_eq!(
            order_1,
            vec![
                "api_server",
                "FaultScout",
                "volc-tsa",
                "time_series",
                "tsa",
                "临时会话",
                "zotero-auto",
            ]
        );
        assert_eq!(order_1, order_2);
    }

    #[test]
    fn test_workstreams_order_stays_stable_across_digest_shuffle_and_turn_transitions() {
        let now = 1_798_530_500;
        let mut s_acc = make_session("remote-ssh-discovered:devbox", "01a2883c", "FaultScout");
        s_acc.display_title = "评估 ACC CPU 根因定位能力".to_string();
        s_acc.status = "active".to_string();
        s_acc.last_activity_at = now - 30;

        let mut s_mcp = make_session("remote-ssh-discovered:devbox", "01a2bbf2", "FaultScout");
        s_mcp.display_title = "配置 namespace MCP".to_string();
        s_mcp.status = "active".to_string();
        s_mcp.last_activity_at = now - 5;

        let mut s_cost = make_session("remote-ssh-discovered:devbox", "01a2bc0e", "FaultScout");
        s_cost.display_title = "估算 FaultScout 全链路成本".to_string();
        s_cost.status = "idle".to_string();
        s_cost.last_activity_at = now - 3600;

        // LLM 第一次汇总把 MCP 排前面、ACC CPU 排后面且状态为 awaiting_user
        let digest_1 = ProjectDigest {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            project_name: "FaultScout".to_string(),
            progress_summary: String::new(),
            workstreams: vec![
                ProjectWorkstreamSummary {
                    topic: "配置 namespace MCP".to_string(),
                    status: "in_progress".to_string(),
                    done_summary: "完成变基".to_string(),
                    active_summary: "等待检查".to_string(),
                    source_thread_ids: vec!["01a2bbf2".to_string()],
                },
                ProjectWorkstreamSummary {
                    topic: "评估 ACC CPU 根因定位能力".to_string(),
                    status: "awaiting_user".to_string(),
                    done_summary: "完成核实".to_string(),
                    active_summary: "等待确认".to_string(),
                    source_thread_ids: vec!["01a2883c".to_string()],
                },
                ProjectWorkstreamSummary {
                    topic: "估算 FaultScout 全链路成本".to_string(),
                    status: "done".to_string(),
                    done_summary: "已交付报告".to_string(),
                    active_summary: String::new(),
                    source_thread_ids: vec!["01a2bc0e".to_string()],
                },
            ],
            key_todos: vec![],
            source_fingerprint: "fp1".to_string(),
            updated_at: now - 20,
            is_refreshing: false,
        };

        // LLM 第二次汇总换了顺序且后创建的事项临时变为 blocked，仍应保持原有槽位不互换
        let digest_2 = ProjectDigest {
            workstreams: vec![
                ProjectWorkstreamSummary {
                    topic: "估算 FaultScout 全链路成本".to_string(),
                    status: "done".to_string(),
                    done_summary: "已交付报告".to_string(),
                    active_summary: String::new(),
                    source_thread_ids: vec!["01a2bc0e".to_string()],
                },
                ProjectWorkstreamSummary {
                    topic: "评估 ACC CPU 根因定位能力".to_string(),
                    status: "in_progress".to_string(),
                    done_summary: "完成核实".to_string(),
                    active_summary: "继续推进".to_string(),
                    source_thread_ids: vec!["01a2883c".to_string()],
                },
                ProjectWorkstreamSummary {
                    topic: "配置 namespace MCP".to_string(),
                    status: "blocked".to_string(),
                    done_summary: "完成变基".to_string(),
                    active_summary: "等待确认".to_string(),
                    source_thread_ids: vec!["01a2bbf2".to_string()],
                },
            ],
            source_fingerprint: "fp2".to_string(),
            ..digest_1.clone()
        };

        let cards_1 = build_project_cards(
            &[s_acc.clone(), s_mcp.clone(), s_cost.clone()],
            &[digest_1],
            &[],
            &[],
            ActiveWindow::Hours72,
            now,
        );
        let cards_2 = build_project_cards(
            &[s_acc, s_mcp, s_cost],
            &[digest_2],
            &[],
            &[],
            ActiveWindow::Hours72,
            now,
        );

        let ws_1: Vec<&str> = cards_1[0]
            .workstreams
            .iter()
            .map(|w| w.source_thread_ids[0].as_str())
            .collect();
        let ws_2: Vec<&str> = cards_2[0]
            .workstreams
            .iter()
            .map(|w| w.source_thread_ids[0].as_str())
            .collect();

        assert_eq!(ws_1, vec!["01a2883c", "01a2bbf2", "01a2bc0e"]);
        assert_eq!(ws_1, ws_2);
    }

    #[test]
    fn test_sort_sessions_for_drilldown_keeps_running_sessions_stable() {
        let now = 1_798_530_500;
        let mut a = make_session("remote-ssh-discovered:devbox", "01a2883c", "FaultScout");
        a.status = "active".to_string();
        a.last_activity_at = now - 20;

        let mut b = make_session("remote-ssh-discovered:devbox", "01a2bbf2", "FaultScout");
        b.status = "active".to_string();
        b.last_activity_at = now - 5;

        let mut tick1 = vec![b.clone(), a.clone()];
        sort_sessions_for_drilldown(&mut tick1, &[]);
        let ids1: Vec<&str> = tick1.iter().map(|s| s.thread_id.as_str()).collect();

        // 下一秒两个运行中会话互相超过 last_activity_at，列表顺序不应来回交换
        a.last_activity_at = now - 1;
        b.last_activity_at = now - 10;
        let mut tick2 = vec![b, a];
        sort_sessions_for_drilldown(&mut tick2, &[]);
        let ids2: Vec<&str> = tick2.iter().map(|s| s.thread_id.as_str()).collect();

        assert_eq!(ids1, vec!["01a2883c", "01a2bbf2"]);
        assert_eq!(ids1, ids2);
    }

    #[test]
    fn test_router_internal_cwd_and_bare_home_assignment() {
        let codex_home = Path::new("/Users/bytedance/.codex");
        let router_cwd = Path::new("/Users/bytedance/.codex/router");

        assert!(is_router_internal_cwd(
            "/Users/bytedance/.codex/router",
            Some(codex_home),
            Some(router_cwd)
        ));
        assert!(is_router_internal_cwd(
            "/Users/bytedance/.codex/router/",
            Some(codex_home),
            Some(router_cwd)
        ));
        assert!(is_router_internal_cwd(
            "/data00/home/lizeyan.42/.codex/router",
            None,
            None
        ));
        // 隔离 worktree 属于正常业务派发，绝不能被误杀
        assert!(!is_router_internal_cwd(
            "/Users/bytedance/.codex/router/worktrees/wt-1",
            Some(codex_home),
            Some(router_cwd)
        ));
        assert!(!is_router_internal_cwd(
            "/Users/bytedance/codex-router-session",
            Some(codex_home),
            Some(router_cwd)
        ));

        assert!(is_bare_home_dir("/data00/home/lizeyan.42"));
        assert!(is_bare_home_dir("/Users/bytedance/"));
        assert!(is_bare_home_dir("/home/alice"));
        assert!(is_bare_home_dir("/root"));
        assert!(!is_bare_home_dir("/data00/home/lizeyan.42/volc-tsa"));
        assert!(!is_bare_home_dir("/Users/bytedance/codex-router-session"));

        let labels = HashMap::new();
        assert_eq!(
            infer_project_assignment(
                Some("/Users/bytedance/Documents/Codex/2026-12-28/foo"),
                &labels,
                None
            ),
            (
                OTHER_TASKS_PROJECT_NAME.to_string(),
                Some(CROSS_HOST_GROUP_ID.to_string()),
                "unattached"
            )
        );
        assert_eq!(
            infer_project_assignment(Some("/data00/home/lizeyan.42"), &labels, None),
            (
                OTHER_TASKS_PROJECT_NAME.to_string(),
                Some(CROSS_HOST_GROUP_ID.to_string()),
                "unattached"
            )
        );
        assert_eq!(
            infer_project_assignment(None, &labels, None),
            (
                OTHER_TASKS_PROJECT_NAME.to_string(),
                Some(CROSS_HOST_GROUP_ID.to_string()),
                "unattached"
            )
        );
        assert_eq!(
            infer_project_assignment(Some("/data00/home/lizeyan.42/volc-tsa"), &labels, None),
            ("volc-tsa".to_string(), None, "desktop")
        );
    }

    #[test]
    fn test_classify_fingerprint_ignores_progress_churn_after_bootstrap() {
        let mut s = make_session("local", "t-1", OTHER_TASKS_PROJECT_NAME);
        s.project_source = "unattached".to_string();
        s.project_host_id = Some(CROSS_HOST_GROUP_ID.to_string());
        s.bootstrap_done = true;
        s.summary.mission = "构建 Codex Router 原生 macOS 应用".to_string();
        s.summary.progress_short = "第一轮完成".to_string();

        let fp1 = compute_session_classify_fingerprint(&s);
        s.summary.progress_short = "第十轮完成并打包".to_string();
        s.summary.next_step = "重新截图".to_string();
        let fp2 = compute_session_classify_fingerprint(&s);
        assert_eq!(fp1, fp2);

        s.summary.mission = "改为维护 Zotero 文献库".to_string();
        let fp3 = compute_session_classify_fingerprint(&s);
        assert_ne!(fp1, fp3);
    }

    #[test]
    fn test_cross_host_topic_card_badges_todos_and_other_tasks_bottom_pin() {
        let now = 1_798_530_500;
        let mut local_s = make_session(LOCAL_HOST_ID, "01a2bb6a", "Codex Router");
        local_s.project_source = "auto_topic".to_string();
        local_s.project_host_id = Some(CROSS_HOST_GROUP_ID.to_string());
        local_s.last_activity_at = now - 60;

        let mut remote_s = make_session("remote-ssh-discovered:devbox", "01a29265", "Codex Router");
        remote_s.project_source = "auto_topic".to_string();
        remote_s.project_host_id = Some(CROSS_HOST_GROUP_ID.to_string());
        remote_s.last_activity_at = now - 120;

        let mut other_s = make_session(LOCAL_HOST_ID, "01a2bfef", OTHER_TASKS_PROJECT_NAME);
        other_s.project_source = "auto_topic".to_string();
        other_s.project_host_id = Some(CROSS_HOST_GROUP_ID.to_string());
        other_s.last_activity_at = now - 5;

        let mut auto_s = make_session(LOCAL_HOST_ID, "01a2bff7", "zotero-auto");
        auto_s.is_automation = true;
        auto_s.last_activity_at = now - 300;

        let remote_todo = PriorityTodo {
            todo_id: "todo_cross".to_string(),
            focus_id: "f1".to_string(),
            host_id: "remote-ssh-discovered:devbox".to_string(),
            source_thread_id: "01a29265".to_string(),
            related_thread_ids: vec![],
            title: "补齐普通会话漏提醒修复".to_string(),
            action_prompt: "补齐修复".to_string(),
            evidence: "ev".to_string(),
            fingerprint: "fp".to_string(),
            state: "proposed".to_string(),
            snoozed_until: None,
            prompted_at: None,
            resolved_at: None,
            source_turn_id: None,
            created_at: now - 100,
            updated_at: now - 100,
        };

        let attention = vec![AttentionItem {
            item_id: "att:cross".to_string(),
            tier: AttentionTier::Amber,
            kind: AttentionKind::AwaitingUser,
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            project_host_id: Some(CROSS_HOST_GROUP_ID.to_string()),
            project_name: "Codex Router".to_string(),
            thread_id: Some("01a29265".to_string()),
            todo_id: None,
            focus_id: None,
            title: "personal agent".to_string(),
            summary: "等待确认补提醒方案".to_string(),
            detail: "请确认补提醒方案".to_string(),
            action_prompt: None,
            deep_link: None,
            is_high_priority: false,
            created_at: now - 90,
        }];

        let cards = build_project_cards(
            &[local_s, remote_s, other_s, auto_s],
            &[],
            &attention,
            &[remote_todo],
            ActiveWindow::Hours72,
            now,
        );
        let names: Vec<&str> = cards.iter().map(|c| c.project_name.as_str()).collect();
        assert_eq!(
            names,
            vec!["Codex Router", "zotero-auto", OTHER_TASKS_PROJECT_NAME]
        );

        let cr = &cards[0];
        assert_eq!(cr.host_id, CROSS_HOST_GROUP_ID);
        assert_eq!(cr.host_badges, vec!["local", "devbox"]);
        assert_eq!(
            cr.member_host_ids,
            vec!["local", "remote-ssh-discovered:devbox"]
        );
        assert_eq!(cr.total_session_count, 2);
        assert_eq!(cr.action_items.len(), 1);
        assert_eq!(cr.action_items[0].host_id, "remote-ssh-discovered:devbox");
        assert_eq!(cr.key_todos.len(), 1);
        assert_eq!(
            cr.key_todos[0].source_host_id.as_deref(),
            Some("remote-ssh-discovered:devbox")
        );
    }

    #[test]
    fn test_project_cards_order_ignores_transient_red_alert_teleportation() {
        let now = 1_798_530_500;
        let mut s_api = make_session("remote-ssh-discovered:devbox", "01a2bff3", "api_server");
        s_api.host_display_name = "devbox".to_string();
        s_api.last_activity_at = now - 60;
        s_api.priority_badges = vec![crate::models::SessionPriorityBadge {
            focus_id: "pf_1".to_string(),
            focus_name: "核心主线".to_string(),
            scope: "topic".to_string(),
            reason: "matched".to_string(),
        }];

        let mut s_tsa = make_session("remote-ssh-discovered:devbox", "01a258c3", "tsa");
        s_tsa.host_display_name = "devbox".to_string();
        s_tsa.last_activity_at = now - 30;

        let cards_before = build_project_cards(
            &[s_api.clone(), s_tsa.clone()],
            &[],
            &[],
            &[],
            ActiveWindow::Hours72,
            now,
        );
        let order_before: Vec<&str> = cards_before.iter().map(|c| c.project_name.as_str()).collect();

        let red_alert = vec![AttentionItem {
            item_id: "anom:devbox:01a258c3:silent_hang".to_string(),
            tier: AttentionTier::Red,
            kind: AttentionKind::SilentHang,
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            project_host_id: None,
            project_name: "tsa".to_string(),
            thread_id: Some("01a258c3".to_string()),
            todo_id: None,
            focus_id: None,
            title: "静默卡住".to_string(),
            summary: "运行中无输出".to_string(),
            detail: "运行中无输出".to_string(),
            action_prompt: None,
            deep_link: None,
            is_high_priority: false,
            created_at: now - 5,
        }];

        let cards_with_red = build_project_cards(
            &[s_api, s_tsa],
            &[],
            &red_alert,
            &[],
            ActiveWindow::Hours72,
            now,
        );
        let order_with_red: Vec<&str> = cards_with_red
            .iter()
            .map(|c| c.project_name.as_str())
            .collect();

        assert_eq!(order_before, vec!["api_server", "tsa"]);
        assert_eq!(
            order_with_red, order_before,
            "瞬时红级告警不应把卡片瞬间移到网格首位打乱其余卡片位置"
        );
        assert_eq!(cards_with_red[1].red_attention_count, 1);
    }

    #[test]
    fn test_workstreams_order_ignores_done_transition_flip() {
        let mut ws_tick1 = vec![
            ProjectWorkstreamSummary {
                topic: "事项 A".to_string(),
                status: "in_progress".to_string(),
                done_summary: "完成初版".to_string(),
                active_summary: "验证中".to_string(),
                source_thread_ids: vec!["01a24e5b".to_string()],
            },
            ProjectWorkstreamSummary {
                topic: "事项 B".to_string(),
                status: "in_progress".to_string(),
                done_summary: "方案梳理".to_string(),
                active_summary: "开发中".to_string(),
                source_thread_ids: vec!["01a2babb".to_string()],
            },
        ];
        sort_workstreams_stably(&mut ws_tick1);

        let mut ws_tick2 = ws_tick1.clone();
        ws_tick2[0].status = "done".to_string();
        sort_workstreams_stably(&mut ws_tick2);

        let ids_1: Vec<&str> = ws_tick1
            .iter()
            .map(|w| w.source_thread_ids[0].as_str())
            .collect();
        let ids_2: Vec<&str> = ws_tick2
            .iter()
            .map(|w| w.source_thread_ids[0].as_str())
            .collect();
        assert_eq!(ids_1, vec!["01a24e5b", "01a2babb"]);
        assert_eq!(
            ids_2, ids_1,
            "事项状态变为 done 时不应与同卡内其他事项上下跳动互换"
        );
    }

    #[test]
    fn test_action_items_and_drilldown_order_ignore_volatile_activity_timestamps() {
        let now = 1_798_530_500;
        let mut s_a = make_session("remote-ssh-discovered:devbox", "01a21000", "api_server");
        s_a.followup.status = Some("awaiting_user".to_string());
        s_a.last_activity_at = now - 300;
        let mut s_b = make_session("remote-ssh-discovered:devbox", "01a22000", "api_server");
        s_b.followup.status = Some("awaiting_user".to_string());
        s_b.last_activity_at = now - 20;

        let mk_att = |tid: &str, created_at: i64| AttentionItem {
            item_id: format!("await:remote-ssh-discovered:devbox:{tid}"),
            tier: AttentionTier::Amber,
            kind: AttentionKind::AwaitingUser,
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            project_host_id: None,
            project_name: "api_server".to_string(),
            thread_id: Some(tid.to_string()),
            todo_id: None,
            focus_id: None,
            title: format!("待确认 {tid}"),
            summary: "等待用户确认".to_string(),
            detail: "等待用户确认".to_string(),
            action_prompt: None,
            deep_link: None,
            is_high_priority: false,
            created_at,
        };

        let att_1 = vec![
            mk_att("01a21000", now - 300),
            mk_att("01a22000", now - 20),
        ];
        let att_2 = vec![
            mk_att("01a21000", now - 5),
            mk_att("01a22000", now - 400),
        ];

        let pk = ProjectKey::new("remote-ssh-discovered:devbox", "api_server");
        let proj_sessions = vec![s_a.clone(), s_b.clone()];
        let actions_1 = build_project_action_items(&pk, &proj_sessions, &att_1);
        let actions_2 = build_project_action_items(&pk, &proj_sessions, &att_2);
        let ids_1: Vec<&str> = actions_1.iter().map(|i| i.item_id.as_str()).collect();
        let ids_2: Vec<&str> = actions_2.iter().map(|i| i.item_id.as_str()).collect();
        assert_eq!(ids_1, ids_2, "同级别行动项不应随 created_at 波动来回换位");

        let mut drill_1 = vec![s_a.clone(), s_b.clone()];
        sort_sessions_for_drilldown(&mut drill_1, &att_1);
        let mut s_a_new = s_a;
        s_a_new.last_activity_at = now - 5;
        let mut s_b_new = s_b;
        s_b_new.last_activity_at = now - 400;
        let mut drill_2 = vec![s_a_new, s_b_new];
        sort_sessions_for_drilldown(&mut drill_2, &att_2);
        let d_ids_1: Vec<&str> = drill_1.iter().map(|s| s.thread_id.as_str()).collect();
        let d_ids_2: Vec<&str> = drill_2.iter().map(|s| s.thread_id.as_str()).collect();
        assert_eq!(
            d_ids_1, d_ids_2,
            "下钻列表中的待处理/活跃会话不应随 last_activity_at 抖动互换"
        );
    }

    #[test]
    fn test_secretary_question_anti_interruption_caps_and_cooldowns() {
        let now = 1_800_000_000;
        let mk_q = |id: &str,
                    kind: SecretaryQuestionKind,
                    proj: Option<&str>,
                    key: &str,
                    state: &str,
                    created_at: i64,
                    updated_at: i64| SecretaryQuestion {
            question_id: id.to_string(),
            kind,
            host_id: Some("local".to_string()),
            project_name: proj.map(|s| s.to_string()),
            thread_id: None,
            dedup_key: key.to_string(),
            question: "测试问题".to_string(),
            context: String::new(),
            current_guess: String::new(),
            options: vec![],
            state: state.to_string(),
            answer_text: None,
            snoozed_until: None,
            created_at,
            updated_at,
        };

        assert!(can_create_secretary_question(
            &[],
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "phrasing:FaultScout:abc",
            now
        ));

        let one_open = vec![mk_q(
            "q1",
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "k1",
            "open",
            now - 100_000,
            now - 100_000,
        )];
        assert!(!can_create_secretary_question(
            &one_open,
            SecretaryQuestionKind::Classification,
            Some("FaultScout"),
            "k2",
            now
        ));
        assert!(can_create_secretary_question(
            &one_open,
            SecretaryQuestionKind::Classification,
            Some("api_server"),
            "k2",
            now
        ));

        let three_open = vec![
            mk_q("q1", SecretaryQuestionKind::Phrasing, Some("p1"), "k1", "open", now - 200_000, now - 200_000),
            mk_q("q2", SecretaryQuestionKind::Phrasing, Some("p2"), "k2", "open", now - 200_000, now - 200_000),
            mk_q("q3", SecretaryQuestionKind::Phrasing, Some("p3"), "k3", "open", now - 200_000, now - 200_000),
        ];
        assert!(!can_create_secretary_question(
            &three_open,
            SecretaryQuestionKind::Priority,
            Some("p4"),
            "k4",
            now
        ));

        let three_today = vec![
            mk_q("q1", SecretaryQuestionKind::Phrasing, Some("p1"), "k1", "answered", now - 3600, now - 3000),
            mk_q("q2", SecretaryQuestionKind::Phrasing, Some("p2"), "k2", "answered", now - 2400, now - 2000),
            mk_q("q3", SecretaryQuestionKind::Phrasing, Some("p3"), "k3", "answered", now - 1200, now - 1000),
        ];
        assert!(!can_create_secretary_question(
            &three_today,
            SecretaryQuestionKind::Priority,
            Some("p4"),
            "k4",
            now
        ));

        let answered_old = vec![mk_q(
            "q1",
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "same-key",
            "answered",
            now - 30 * 86_400,
            now - 30 * 86_400,
        )];
        assert!(!can_create_secretary_question(
            &answered_old,
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "same-key",
            now
        ));

        let dismissed_5d = vec![mk_q(
            "q2",
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "dismiss-key",
            "dismissed",
            now - 5 * 86_400,
            now - 5 * 86_400,
        )];
        assert!(!can_create_secretary_question(
            &dismissed_5d,
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "another-key",
            now
        ));

        let dismissed_8d = vec![mk_q(
            "q2",
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "dismiss-key",
            "dismissed",
            now - 8 * 86_400,
            now - 8 * 86_400,
        )];
        assert!(!can_create_secretary_question(
            &dismissed_8d,
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "dismiss-key",
            now
        ));
        assert!(can_create_secretary_question(
            &dismissed_8d,
            SecretaryQuestionKind::Phrasing,
            Some("FaultScout"),
            "fresh-key",
            now
        ));
    }

    #[test]
    fn test_format_secretary_preferences_filters_by_project_scope() {
        let prefs = vec![
            SecretaryPreference {
                pref_id: "p1".to_string(),
                scope_project: None,
                category: SecretaryPrefCategory::Terminology,
                rule_text: "ACC 统一写为异常根因定位".to_string(),
                source: "manual".to_string(),
                created_at: 100,
                updated_at: 100,
            },
            SecretaryPreference {
                pref_id: "p2".to_string(),
                scope_project: Some("FaultScout".to_string()),
                category: SecretaryPrefCategory::Grouping,
                rule_text: "远程 MCP 与 ACC 评测分开列为独立事项".to_string(),
                source: "clarification".to_string(),
                created_at: 200,
                updated_at: 200,
            },
            SecretaryPreference {
                pref_id: "p3".to_string(),
                scope_project: Some("volc-tsa".to_string()),
                category: SecretaryPrefCategory::ProgressStyle,
                rule_text: "进展优先写明线上集群范围".to_string(),
                source: "manual".to_string(),
                created_at: 300,
                updated_at: 300,
            },
        ];

        let fs_block = format_secretary_preferences_for_prompt(&prefs, Some("FaultScout"));
        assert!(fs_block.contains("项目 FaultScout / 归类与拆分"));
        assert!(fs_block.contains("全局 / 用词与命名"));
        assert!(!fs_block.contains("volc-tsa"));

        let fp_fs = compute_preferences_fingerprint(&prefs, Some("FaultScout"));
        let fp_tsa = compute_preferences_fingerprint(&prefs, Some("volc-tsa"));
        assert_ne!(fp_fs, fp_tsa);
        assert_eq!(
            compute_preferences_fingerprint(&[], Some("FaultScout")),
            "none"
        );
    }

    /// 验证项目汇总指纹覆盖 `progress_detail` 变化，且暂缓判定在原线程名带 `【HOLD】` 时依然生效。
    #[test]
    fn test_digest_fingerprint_tracks_progress_detail_and_hold_name_fallback() {
        let mut s = make_session("remote-ssh-discovered:devbox", "tid-hold", "FaultScout");
        s.display_title = "修复关闭内置 Memory 后的上下文残留".to_string();
        s.name = Some("【HOLD】旧标题".to_string());
        s.summary.mission = "修复上下文残留".to_string();
        s.summary.progress_short = "CI 全绿".to_string();
        s.summary.progress_detail = "初版仅提到记忆隔离".to_string();

        assert!(is_session_deferred(&s, 1100));
        assert_eq!(
            format_defer_badge_zh(&s, 1100).as_deref(),
            Some("已暂缓 · HOLD")
        );

        let fp1 = compute_project_digest_fingerprint(&[&s], &[]);
        s.summary.progress_detail = "已修复 Namespace 关闭内置 Memory 后上下文与投影残留".to_string();
        let fp2 = compute_project_digest_fingerprint(&[&s], &[]);
        assert_ne!(fp1, fp2);
    }

    /// 验证末条助手回复保留全文与 Markdown 换行，超限时按头尾保留避免丢失末尾结论与反问。
    #[test]
    fn test_format_recent_agent_messages_keeps_latest_full_and_head_tail_on_overflow() {
        let older = format!("旧回复：{}", "甲".repeat(500));
        let latest = format!(
            "## 评测分析\n\n| 指标 | 值 |\n| --- | --- |\n| ΔNLL | +0.18 |\n\n{}\n\n结论：σ 估计存在不对称，请确认是否先修基准协议？",
            "正文细节".repeat(200)
        );
        let formatted = format_recent_agent_messages(
            &[older, latest.clone(), latest.clone()],
            6,
        );
        assert_eq!(formatted.len(), 2, "相邻重复消息必须去重");
        assert!(formatted[0].chars().count() <= OLDER_AGENT_MSG_MAX_CHARS + 1);
        assert!(formatted[1].contains("## 评测分析\n\n| 指标 | 值 |"));
        assert!(formatted[1].contains("请确认是否先修基准协议？"));
        assert!(!formatted[1].ends_with('…'));

        let huge = format!("开头关键背景\n{}\n末尾核心结论：请拍板方案 B", "x".repeat(25_000));
        let capped = normalize_multiline_preserving_head_tail(&huge, LATEST_AGENT_MSG_MAX_CHARS);
        assert!(capped.contains("开头关键背景"));
        assert!(capped.contains("中间省略"));
        assert!(capped.contains("末尾核心结论：请拍板方案 B"));
    }

    /// 验证旧版 360 字硬截断检测逻辑，确保仅命中历史截断而不误伤短句。
    #[test]
    fn test_is_truncated_legacy_agent_msg() {
        let legacy = format!("{}…", "a".repeat(360));
        assert!(is_truncated_legacy_agent_msg(&legacy));
        assert!(!is_truncated_legacy_agent_msg("简短省略…"));
        let full = format!("{}…", "a".repeat(500));
        assert!(!is_truncated_legacy_agent_msg(&full));
    }

    /// 验证窄口径状态一致性兜底：仅纠偏 completed+未解决缺陷，绝不改动 waiting_external 或 on_hold。
    #[test]
    fn test_reconcile_followup_status_consistency() {
        let (st, next) = reconcile_followup_status_consistency(
            Some("completed".to_string()),
            "ΔNLL 评测协议 σ 估计存在不对称漏洞，尚未修复",
            "无",
        );
        assert_eq!(st.as_deref(), Some("awaiting_user"));
        assert!(next.contains("ΔNLL 评测协议"));

        let (st_clean, next_clean) = reconcile_followup_status_consistency(
            Some("completed".to_string()),
            "无",
            "无",
        );
        assert_eq!(st_clean.as_deref(), Some("completed"));
        assert_eq!(next_clean, "无");

        let (st_ext, _) = reconcile_followup_status_consistency(
            Some("waiting_external".to_string()),
            "等待 Bits Run #130 封禁解除",
            "无",
        );
        assert_eq!(st_ext.as_deref(), Some("waiting_external"));

        let (st_hold, _) = reconcile_followup_status_consistency(
            Some("on_hold".to_string()),
            "已暂缓至 2027-01-04",
            "无",
        );
        assert_eq!(st_hold.as_deref(), Some("on_hold"));
    }

    /// 验证恢复时间解析支持 RFC3339 与常见本地日期格式。
    #[test]
    fn test_parse_flexible_resume_datetime() {
        let now_ts = 1_798_600_000; // 2026-12-30 左右
        let parsed_date = parse_flexible_resume_datetime("2027-01-04", now_ts);
        assert!(parsed_date.is_some_and(|ts| ts > now_ts));
        let parsed_dt = parse_flexible_resume_datetime("2027-01-04 09:30", now_ts);
        assert!(parsed_dt.is_some_and(|ts| ts > now_ts));
        assert!(parse_flexible_resume_datetime("2020-01-01 09:00", now_ts).is_none());
    }
}
