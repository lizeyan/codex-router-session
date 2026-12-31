//! 远端 SSH 宿主适配层：零侵入只读对账、远端/本地 Git Worktree 创建、以及旧版 `devbox` SQLite 迁移。

use crate::rpc::RpcClient;
use anyhow::{Context, Result, anyhow, bail};
use router_core::models::{
    FollowupState, LivingSummary, SessionDeferState, SessionRecord, SubagentRecord,
};
use router_core::rules::{
    LATEST_USER_PROMPT_MAX_CHARS, collapse_whitespace, derive_fallback_title,
    format_recent_agent_messages, infer_project_assignment, is_router_internal_cwd,
    is_truncated_legacy_agent_msg, truncate_chars,
};
use router_core::store::{LegacyImportReport, RouterStore};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::Duration;
use tokio::process::Command;
use tracing::{debug, warn};

/// 记录本进程内已经为旧版 360 字截断执行过一次远端深拉回填的 `(host_id, thread_id)`，
/// 避免极少数天然以 `…` 结尾且恰为 340~365 字的回复被反复重拉。
static LEGACY_BACKFILL_ATTEMPTED: OnceLock<Mutex<HashSet<(String, String)>>> = OnceLock::new();

fn has_legacy_backfill_attempted(host_id: &str, thread_id: &str) -> bool {
    let set = LEGACY_BACKFILL_ATTEMPTED.get_or_init(|| Mutex::new(HashSet::new()));
    let Ok(guard) = set.lock() else {
        return true;
    };
    guard.contains(&(host_id.to_string(), thread_id.to_string()))
}

fn mark_legacy_backfill_attempted(host_id: &str, thread_id: &str) {
    let set = LEGACY_BACKFILL_ATTEMPTED.get_or_init(|| Mutex::new(HashSet::new()));
    if let Ok(mut guard) = set.lock() {
        guard.insert((host_id.to_string(), thread_id.to_string()));
    }
}

/// 对指定远端 SSH 宿主执行一次全量未归档会话对账（仅使用只读 RPC，绝不对业务线程调用 `thread/resume`）。
pub async fn reconcile_remote_host(
    client: &RpcClient,
    host_id: &str,
    host_display_name: &str,
    workspace_labels: &HashMap<String, String>,
    thread_project_labels: &HashMap<String, String>,
    manually_named_threads: &HashSet<(String, String)>,
    existing_sessions: &HashMap<String, SessionRecord>,
    now_ts: i64,
) -> Result<Vec<SessionRecord>> {
    let list_resp = client
        .request(
            "thread/list",
            json!({
                "limit": 80,
                "archived": false,
                "sortKey": "updated_at",
                "useStateDbOnly": true
            }),
            Duration::from_secs(15),
        )
        .await?;

    let raw_threads = list_resp
        .get("data")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let mut top_threads: Vec<Value> = Vec::new();
    let mut subagents_by_parent: HashMap<String, Vec<SubagentRecord>> = HashMap::new();

    for obj in raw_threads {
        if is_archived_thread(&obj) {
            continue;
        }
        let tid = obj
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if tid.is_empty() {
            continue;
        }
        let source_kind = extract_source_kind(&obj);
        if source_kind.to_ascii_lowercase().contains("chatgpt") {
            continue;
        }
        let thread_source = obj
            .get("threadSource")
            .or_else(|| obj.get("thread_source"))
            .and_then(Value::as_str)
            .unwrap_or("");
        if thread_source == "guardian_review" {
            continue;
        }

        if let Some(parent_id) = extract_subagent_parent_id(&obj) {
            let sub = parse_subagent_record(host_id, &parent_id, &obj);
            subagents_by_parent.entry(parent_id).or_default().push(sub);
            continue;
        }
        if source_kind == "subagent" || thread_source == "subagent" {
            continue;
        }

        // 跳过旧版 devbox 的 [Codex Router] 自身线程，避免自指循环
        let raw_name = obj.get("name").and_then(Value::as_str).unwrap_or("");
        if raw_name.trim() == "[Codex Router]" || raw_name.trim() == "Codex Router" {
            continue;
        }
        // 排除远端 ~/.codex/router 目录下的历代 Router 内部线程，防止泄漏成独立 `router` 卡片
        let raw_cwd = obj.get("cwd").and_then(Value::as_str).unwrap_or("");
        if is_router_internal_cwd(raw_cwd, None, None) {
            continue;
        }

        top_threads.push(obj);
    }

    let mut sessions = Vec::with_capacity(top_threads.len());
    // 仅对活跃、刚更新或无缓存的顶层会话执行深度 `thread/turns/list` 探查，控制远端 RTT
    let mut deep_inspect_budget: usize = 16;

    for obj in top_threads {
        let tid = obj
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let cwd = obj
            .get("cwd")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from);
        let git_branch = obj
            .get("gitInfo")
            .and_then(|g| g.get("branch"))
            .and_then(Value::as_str)
            .or_else(|| obj.get("gitBranch").and_then(Value::as_str))
            .map(String::from);
        let rollout_path = obj
            .get("rolloutPath")
            .or_else(|| obj.get("path"))
            .and_then(Value::as_str)
            .map(String::from);

        let explicit_project = thread_project_labels.get(&tid).map(String::as_str);
        let (project_name, project_host_id, project_source) =
            infer_project_assignment(cwd.as_deref(), workspace_labels, explicit_project);
        let preview = obj
            .get("preview")
            .or_else(|| obj.get("title"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let raw_name = obj
            .get("name")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .or_else(|| {
                if manually_named_threads.contains(&(host_id.to_string(), tid.clone())) {
                    obj.get("title")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .map(String::from)
                } else {
                    None
                }
            });

        let (display_title, title_source) =
            derive_fallback_title(raw_name.as_deref(), &preview, &tid);

        let status_obj = obj.get("status").unwrap_or(&Value::Null);
        let mut status = status_obj
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("idle")
            .to_string();
        let active_flags: Vec<String> = status_obj
            .get("activeFlags")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .map(String::from)
                    .collect()
            })
            .unwrap_or_default();
        let has_unread = obj
            .get("_read_state")
            .and_then(|r| r.get("firstUnread"))
            .map(|v| !v.is_null() && v.as_str().map(|s| !s.is_empty()).unwrap_or(true))
            .unwrap_or(false);
        let mut last_activity_at = obj
            .get("updatedAt")
            .or_else(|| obj.get("updated_at"))
            .and_then(Value::as_i64)
            .unwrap_or(now_ts);
        let is_automation = obj
            .get("threadSource")
            .or_else(|| obj.get("thread_source"))
            .and_then(Value::as_str)
            == Some("automation");

        let prev = existing_sessions.get(&tid);
        // 存量回填（Q3）：对近 7 天内末条回复命中旧版 360 字截断的远端会话补做一次深拉以取回全文
        let needs_legacy_full_backfill = now_ts - last_activity_at <= 7 * 86_400
            && prev
                .and_then(|p| p.recent_agent_msgs.last())
                .is_some_and(|m| is_truncated_legacy_agent_msg(m))
            && !has_legacy_backfill_attempted(host_id, &tid);
        let needs_deep_inspect = status == "active"
            || status == "systemError"
            || prev.is_none()
            || needs_legacy_full_backfill
            || prev
                .map(|p| last_activity_at > p.last_activity_at || p.status == "active")
                .unwrap_or(true);

        let mut active_turn_id = prev.and_then(|p| p.active_turn_id.clone());
        let mut latest_turn_id = prev.and_then(|p| p.latest_turn_id.clone());
        let mut latest_turn_status = prev.and_then(|p| p.latest_turn_status.clone());
        let mut latest_turn_error = prev.and_then(|p| p.latest_turn_error.clone());
        let mut consecutive_fails = prev.map(|p| p.consecutive_fails).unwrap_or(0);
        let mut last_seen_item_id = prev.and_then(|p| p.last_seen_item_id.clone());
        let mut in_progress_detail = prev.and_then(|p| p.in_progress_detail.clone());
        let mut opening_user_prompt = prev
            .map(|p| p.opening_user_prompt.clone())
            .unwrap_or_default();
        let mut recent_agent_msgs = prev
            .map(|p| p.recent_agent_msgs.clone())
            .unwrap_or_default();
        let mut recent_commands = prev.map(|p| p.recent_commands.clone()).unwrap_or_default();

        if needs_deep_inspect && deep_inspect_budget > 0 {
            deep_inspect_budget -= 1;
            if needs_legacy_full_backfill {
                mark_legacy_backfill_attempted(host_id, &tid);
            }
            if let Ok(turn_facts) = inspect_remote_turns(client, &tid).await {
                if let Some(ts) = turn_facts.last_activity_ts {
                    last_activity_at = last_activity_at.max(ts);
                }
                latest_turn_id = turn_facts.latest_turn_id.or(latest_turn_id);
                latest_turn_status = turn_facts.latest_turn_status.or(latest_turn_status);
                latest_turn_error = turn_facts.latest_turn_error;
                active_turn_id = turn_facts.active_turn_id;
                consecutive_fails = turn_facts.consecutive_fails;
                last_seen_item_id = turn_facts.last_seen_item_id.or(last_seen_item_id);
                in_progress_detail = turn_facts.in_progress_detail;
                if !turn_facts.opening_user_prompt.is_empty() {
                    opening_user_prompt = turn_facts.opening_user_prompt;
                }
                if !turn_facts.recent_agent_msgs.is_empty() {
                    recent_agent_msgs = turn_facts.recent_agent_msgs;
                }
                if !turn_facts.recent_commands.is_empty() {
                    recent_commands = turn_facts.recent_commands;
                }
                // 纠正快照残留的 systemError（若最新回合已经恢复运行中）
                if status == "systemError" && latest_turn_status.as_deref() == Some("inProgress") {
                    status = "active".to_string();
                }
            }

            // 对活跃会话主动拉取其子代理，确保折叠态与防误报 silent_hang 准确
            if status == "active" {
                if let Ok(desc_resp) = client
                    .request(
                        "thread/list",
                        json!({
                            "ancestorThreadId": tid,
                            "limit": 40,
                            "useStateDbOnly": true
                        }),
                        Duration::from_secs(8),
                    )
                    .await
                {
                    if let Some(arr) = desc_resp.get("data").and_then(Value::as_array) {
                        let entry = subagents_by_parent.entry(tid.clone()).or_default();
                        for sub_obj in arr {
                            let sub_id = sub_obj.get("id").and_then(Value::as_str).unwrap_or("");
                            if sub_id.is_empty() || sub_id == tid {
                                continue;
                            }
                            if !entry.iter().any(|existing| existing.thread_id == sub_id) {
                                entry.push(parse_subagent_record(host_id, &tid, sub_obj));
                            }
                        }
                    }
                }
            }
        }

        let mut subagents = subagents_by_parent.remove(&tid).unwrap_or_default();
        subagents.sort_by(|a, b| b.last_activity_at.cmp(&a.last_activity_at));

        let waiting_since_at = if !active_flags.is_empty() {
            prev.and_then(|p| p.waiting_since_at).or(Some(now_ts))
        } else {
            None
        };

        sessions.push(SessionRecord {
            host_id: host_id.to_string(),
            host_display_name: host_display_name.to_string(),
            thread_id: tid,
            parent_thread_id: None,
            project_name,
            project_source: project_source.to_string(),
            project_host_id,
            project_classify_fp: String::new(),
            name: raw_name,
            display_title,
            title_source,
            preview: truncate_chars(&collapse_whitespace(&preview), 240),
            cwd,
            git_branch,
            rollout_path,
            source_kind: extract_source_kind(&obj),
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
            last_seen_item_id,
            in_progress_detail,
            opening_user_prompt,
            recent_agent_msgs,
            recent_commands,
            recent_files: Vec::new(),
            anomalies: Vec::new(),
            bootstrap_done: false,
            summary: LivingSummary::default(),
            followup: FollowupState::default(),
            defer: SessionDeferState::default(),
            muted_until: None,
            updated_at: now_ts,
            subagents,
            priority_badges: Vec::new(),
            folded_automation_count: 0,
        });
    }

    debug!(
        target: "router_remote",
        "远端宿主 {} 对账完成: 顶层未归档会话 {} 条",
        host_display_name,
        sessions.len()
    );
    Ok(sessions)
}

#[derive(Debug, Default)]
struct RemoteTurnFacts {
    active_turn_id: Option<String>,
    latest_turn_id: Option<String>,
    latest_turn_status: Option<String>,
    latest_turn_error: Option<Value>,
    consecutive_fails: u32,
    last_seen_item_id: Option<String>,
    in_progress_detail: Option<String>,
    opening_user_prompt: String,
    recent_agent_msgs: Vec<String>,
    recent_commands: Vec<Value>,
    last_activity_ts: Option<i64>,
}

async fn inspect_remote_turns(client: &RpcClient, thread_id: &str) -> Result<RemoteTurnFacts> {
    let mut facts = RemoteTurnFacts::default();
    let turns_resp = client
        .request(
            "thread/turns/list",
            json!({
                "threadId": thread_id,
                "limit": 3,
                "sortDirection": "desc"
            }),
            Duration::from_secs(10),
        )
        .await?;
    let turns = turns_resp
        .get("data")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let Some(latest_turn) = turns.first() else {
        return Ok(facts);
    };
    let latest_turn_id = latest_turn
        .get("id")
        .and_then(Value::as_str)
        .map(String::from);
    let latest_turn_status = latest_turn
        .get("status")
        .and_then(Value::as_str)
        .map(String::from);
    facts.latest_turn_error = latest_turn
        .get("error")
        .filter(|v| !v.is_null())
        .cloned();
    if latest_turn_status.as_deref() == Some("inProgress") {
        facts.active_turn_id = latest_turn_id.clone();
    }
    if let Some(started) = latest_turn.get("startedAt").and_then(Value::as_i64) {
        facts.last_activity_ts = Some(started);
    }
    facts.latest_turn_id = latest_turn_id.clone();
    facts.latest_turn_status = latest_turn_status;

    let Some(tid) = latest_turn_id else {
        return Ok(facts);
    };

    // 倒序取最新 18 条 item，同时正序取前 2 条拿首轮 userMessage
    let recent_entries = client
        .request(
            "thread/items/list",
            json!({
                "threadId": thread_id,
                "turnId": tid,
                "limit": 18,
                "sortDirection": "desc"
            }),
            Duration::from_secs(10),
        )
        .await
        .ok()
        .and_then(|v| v.get("data").and_then(Value::as_array).cloned())
        .unwrap_or_default();

    let opening_entries = client
        .request(
            "thread/items/list",
            json!({
                "threadId": thread_id,
                "turnId": tid,
                "limit": 2,
                "sortDirection": "asc"
            }),
            Duration::from_secs(8),
        )
        .await
        .ok()
        .and_then(|v| v.get("data").and_then(Value::as_array).cloned())
        .unwrap_or_default();

    for entry in &opening_entries {
        let item = entry.get("item").unwrap_or(&Value::Null);
        if item.get("type").and_then(Value::as_str) == Some("userMessage") {
            let text = extract_user_text_from_item(item);
            if !text.is_empty() {
                facts.opening_user_prompt =
                    truncate_chars(&collapse_whitespace(&text), LATEST_USER_PROMPT_MAX_CHARS);
                break;
            }
        }
    }

    let mut counting_fails = true;
    let mut agent_msgs_desc: Vec<String> = Vec::new();
    let mut commands_desc: Vec<Value> = Vec::new();

    for entry in &recent_entries {
        let item = entry.get("item").unwrap_or(&Value::Null);
        if facts.last_seen_item_id.is_none() {
            facts.last_seen_item_id = item.get("id").and_then(Value::as_str).map(String::from);
        }
        if let Some(ts) = entry
            .get("updatedAt")
            .or_else(|| entry.get("createdAt"))
            .and_then(Value::as_i64)
        {
            facts.last_activity_ts = Some(facts.last_activity_ts.unwrap_or(0).max(ts));
        }
        let item_type = item.get("type").and_then(Value::as_str).unwrap_or("");
        let item_status = item.get("status").and_then(Value::as_str).unwrap_or("");
        if facts.in_progress_detail.is_none() && item_status == "inProgress" {
            facts.in_progress_detail = Some(format!("{item_type} 运行中"));
        }

        match item_type {
            "agentMessage" => {
                if let Some(text) = item.get("text").and_then(Value::as_str) {
                    if !text.trim().is_empty() && agent_msgs_desc.len() < 6 {
                        agent_msgs_desc.push(text.to_string());
                    }
                }
            }
            "commandExecution" => {
                let exit_code = item.get("exitCode").and_then(Value::as_i64);
                let failed = item_status == "failed" || exit_code.map(|c| c != 0).unwrap_or(false);
                if counting_fails {
                    if failed {
                        facts.consecutive_fails = facts.consecutive_fails.saturating_add(1);
                    } else if item_status != "inProgress" {
                        counting_fails = false;
                    }
                }
                if commands_desc.len() < 8 {
                    let cmd = item
                        .get("command")
                        .and_then(Value::as_str)
                        .unwrap_or("command");
                    commands_desc.push(json!({
                        "command": truncate_chars(cmd, 120),
                        "status": item_status,
                        "exit_code": exit_code,
                    }));
                }
            }
            "mcpToolCall" | "fileChange" => {
                let failed = item_status == "failed" || item.get("error").map(|e| !e.is_null()).unwrap_or(false);
                if counting_fails {
                    if failed {
                        facts.consecutive_fails = facts.consecutive_fails.saturating_add(1);
                    } else if item_status != "inProgress" {
                        counting_fails = false;
                    }
                }
            }
            _ => {}
        }
    }

    agent_msgs_desc.reverse();
    commands_desc.reverse();
    facts.recent_agent_msgs = format_recent_agent_messages(&agent_msgs_desc, 6);
    facts.recent_commands = commands_desc;
    Ok(facts)
}

/// 在本机指定 Git 仓库创建隔离 Git Worktree（返回新 worktree 绝对路径）。
pub async fn create_git_worktree_local(
    repo_cwd: &str,
    worktree_root: &Path,
    slug: &str,
) -> Result<String> {
    let top_out = Command::new("git")
        .args(["-C", repo_cwd, "rev-parse", "--show-toplevel"])
        .output()
        .await
        .context("执行本地 git rev-parse 失败")?;
    if !top_out.status.success() {
        bail!(
            "目录 {repo_cwd} 不是有效的本地 Git 仓库: {}",
            String::from_utf8_lossy(&top_out.stderr)
        );
    }
    let repo_top = String::from_utf8_lossy(&top_out.stdout).trim().to_string();
    let repo_name = Path::new(&repo_top)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("repo");
    let suffix = uuid::Uuid::new_v4().to_string()[..6].to_string();
    let safe_slug = sanitize_branch_slug(slug);
    let branch_name = format!("codex/router-{safe_slug}-{suffix}");
    let target_dir = worktree_root.join(format!("{repo_name}-{safe_slug}-{suffix}"));
    if let Some(parent) = target_dir.parent() {
        tokio::fs::create_dir_all(parent).await?;
    }
    let target_str = target_dir.to_string_lossy().to_string();
    let add_out = Command::new("git")
        .args([
            "-C",
            &repo_top,
            "worktree",
            "add",
            "-b",
            &branch_name,
            &target_str,
            "HEAD",
        ])
        .output()
        .await
        .context("执行本地 git worktree add 失败")?;
    if !add_out.status.success() {
        bail!(
            "创建本地 Git worktree 失败: {}",
            String::from_utf8_lossy(&add_out.stderr)
        );
    }
    Ok(target_str)
}

/// 通过 SSH 在远端宿主指定 Git 仓库创建隔离 Git Worktree（返回远端 worktree 绝对路径）。
pub async fn create_git_worktree_remote(
    ssh_alias: &str,
    repo_cwd: &str,
    slug: &str,
) -> Result<String> {
    let suffix = uuid::Uuid::new_v4().to_string()[..6].to_string();
    let safe_slug = sanitize_branch_slug(slug);
    let branch_name = format!("codex/router-{safe_slug}-{suffix}");
    // 使用单引号与 env 传参避免路径空格或特殊字符注入
    let script = format!(
        r#"set -euo pipefail
REPO_TOP=$(git -C {} rev-parse --show-toplevel)
REPO_NAME=$(basename "$REPO_TOP")
WT_ROOT="$HOME/.codex/router/worktrees"
mkdir -p "$WT_ROOT"
TARGET="$WT_ROOT/${{REPO_NAME}}-{safe_slug}-{suffix}"
git -C "$REPO_TOP" worktree add -b {branch_name} "$TARGET" HEAD >/dev/null
printf '%s\n' "$TARGET"
"#,
        shell_single_quote(repo_cwd)
    );
    let out = Command::new("ssh")
        .args([
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            ssh_alias,
            &script,
        ])
        .output()
        .await
        .with_context(|| format!("SSH 执行远端 worktree 创建失败 ({ssh_alias})"))?;
    if !out.status.success() {
        bail!(
            "远端创建 Git worktree 失败 ({ssh_alias}): {}",
            String::from_utf8_lossy(&out.stderr)
        );
    }
    let target = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if target.is_empty() {
        bail!("远端创建 Git worktree 未返回目标路径");
    }
    Ok(target)
}

/// 从远端 `devbox` 安全拉取一份 WAL 一致性的 `~/.codex/router/state.sqlite` 副本并幂等导入本机库。
///
/// 因为 `devbox` 未必安装 `sqlite3` CLI 但稳定具备 `python3`，所以用 `sqlite3.backup()` 生成干净快照后经 stdout 传回。
pub async fn import_legacy_sqlite_from_ssh(
    ssh_alias: &str,
    target_host_id: &str,
    store: &RouterStore,
) -> Result<LegacyImportReport> {
    let py_snippet = r#"python3 -c '
import os, sqlite3, sys, tempfile
src_path = os.path.expanduser("~/.codex/router/state.sqlite")
if not os.path.exists(src_path):
    sys.stderr.write("missing: " + src_path + "\n")
    sys.exit(2)
fd, tmp_path = tempfile.mkstemp(suffix=".sqlite")
os.close(fd)
try:
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(tmp_path)
    src.backup(dst)
    dst.close()
    src.close()
    with open(tmp_path, "rb") as f:
        sys.stdout.buffer.write(f.read())
finally:
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
'"#;
    let output = Command::new("ssh")
        .args([
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            ssh_alias,
            py_snippet,
        ])
        .output()
        .await
        .with_context(|| format!("通过 SSH 拉取 {ssh_alias} 旧库失败"))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        bail!("拉取远端旧版 state.sqlite 失败 ({ssh_alias}): {stderr}");
    }
    if output.stdout.len() < 100 {
        bail!("远端返回的 SQLite 快照字节数异常偏小 ({} bytes)", output.stdout.len());
    }

    let tmp_local: PathBuf = std::env::temp_dir().join(format!(
        "codex-router-legacy-import-{}.sqlite",
        uuid::Uuid::new_v4()
    ));
    tokio::fs::write(&tmp_local, &output.stdout).await?;
    let import_res = store.import_from_legacy_sqlite(&tmp_local, target_host_id);
    let _ = tokio::fs::remove_file(&tmp_local).await;
    if let Err(err) = &import_res {
        warn!(target: "router_import", "导入旧库失败: {err}");
    }
    import_res.map_err(|e| anyhow!("{e}"))
}

fn parse_subagent_record(host_id: &str, parent_id: &str, obj: &Value) -> SubagentRecord {
    let tid = obj
        .get("id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let spawn = obj
        .get("source")
        .and_then(|s| s.get("subagent"))
        .and_then(|s| s.get("thread_spawn"))
        .unwrap_or(&Value::Null);
    let nickname = spawn
        .get("agent_nickname")
        .and_then(Value::as_str)
        .or_else(|| obj.get("agentNickname").and_then(Value::as_str))
        .filter(|s| !s.trim().is_empty())
        .map(String::from)
        .unwrap_or_else(|| tid.chars().take(8).collect());
    let role = spawn
        .get("agent_role")
        .and_then(Value::as_str)
        .or_else(|| obj.get("agentRole").and_then(Value::as_str))
        .map(String::from);
    let status = obj
        .get("status")
        .and_then(|s| s.get("type"))
        .and_then(Value::as_str)
        .unwrap_or("idle")
        .to_string();
    let last_activity_at = obj
        .get("updatedAt")
        .or_else(|| obj.get("updated_at"))
        .and_then(Value::as_i64)
        .unwrap_or(0);
    let preview = obj
        .get("preview")
        .or_else(|| obj.get("title"))
        .and_then(Value::as_str)
        .unwrap_or("");

    SubagentRecord {
        host_id: host_id.to_string(),
        thread_id: tid,
        parent_thread_id: parent_id.to_string(),
        nickname,
        role,
        status,
        last_activity_at,
        preview: truncate_chars(&collapse_whitespace(preview), 90),
    }
}

fn is_archived_thread(obj: &Value) -> bool {
    if obj.get("archived").and_then(Value::as_bool) == Some(true) {
        return true;
    }
    if obj.get("archivedAt").map(|v| !v.is_null()).unwrap_or(false) {
        return true;
    }
    false
}

fn extract_source_kind(obj: &Value) -> String {
    match obj.get("source") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Object(map)) => {
            if map.contains_key("subagent") {
                "subagent".to_string()
            } else {
                map.keys().next().cloned().unwrap_or_else(|| "unknown".to_string())
            }
        }
        _ => "unknown".to_string(),
    }
}

fn extract_subagent_parent_id(obj: &Value) -> Option<String> {
    if let Some(pid) = obj
        .get("attachedThreadParentId")
        .or_else(|| obj.get("attached_thread_parent_id"))
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
    {
        return Some(pid.to_string());
    }
    obj.get("source")?
        .get("subagent")?
        .get("thread_spawn")?
        .get("parent_thread_id")
        .or_else(|| {
            obj.get("source")?
                .get("subagent")?
                .get("thread_spawn")?
                .get("parentThreadId")
        })?
        .as_str()
        .map(String::from)
}

fn extract_user_text_from_item(item: &Value) -> String {
    if let Some(text) = item.get("text").and_then(Value::as_str) {
        return text.to_string();
    }
    if let Some(arr) = item.get("content").and_then(Value::as_array) {
        let mut parts = Vec::new();
        for elem in arr {
            if let Some(t) = elem.get("text").and_then(Value::as_str) {
                parts.push(t);
            }
        }
        return parts.join("\n");
    }
    String::new()
}

fn sanitize_branch_slug(raw: &str) -> String {
    let mut out: String = raw
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() {
                c.to_ascii_lowercase()
            } else {
                '-'
            }
        })
        .collect();
    while out.contains("--") {
        out = out.replace("--", "-");
    }
    let trimmed = out.trim_matches('-');
    if trimmed.is_empty() {
        "task".to_string()
    } else {
        trimmed.chars().take(24).collect()
    }
}

fn shell_single_quote(input: &str) -> String {
    format!("'{}'", input.replace('\'', "'\"'\"'"))
}
