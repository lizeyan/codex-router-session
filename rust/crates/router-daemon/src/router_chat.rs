//! Codex Desktop 置顶 SuperAgent 会话生命周期与工作区配置管理器。
//!
//! 职责：
//! - 自动在 `~/.codex/router/` 写入 SuperAgent 专属 `AGENTS.md` 与 `.codex/config.toml`（挂载本地 stdio MCP `codex-router-cli mcp`），
//!   并以行级无损方式在 `~/.codex/config.toml` 中幂等信任该目录；
//! - 维护一个固定置顶于 Codex Desktop `Pinned` 分区首位的 `"SuperAgent"` 线程（含一次性旧线程迁移解绑与归档自愈，保留用户手动排序）。

use crate::rpc::RpcClient;
use anyhow::{Context, Result, anyhow};
use router_core::config::RouterConfig;
use router_core::store::RouterStore;
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::time::Duration;
use tracing::{info, warn};
use uuid::Uuid;

/// SQLite `meta` 表中保存专属 Router Thread ID 的键名。
pub const META_ROUTER_THREAD_ID: &str = "router_thread_id";
/// 标记是否已完成从旧 App 内嵌聊天线程向 Codex Desktop 置顶 `SuperAgent` 线程的一次性迁移。
pub const META_SUPERAGENT_V2: &str = "superagent_thread_v2";
/// Codex Desktop 内置置顶分区名称与兜底 ID。
const PINNED_SECTION_NAME: &str = "Pinned";
const DEFAULT_PINNED_SECTION_ID: &str = "01984de2-8f74-7c91-a3b2-5c5e937cf318";

/// 创建高优主题的结构化请求（供 UI 与 IPC 共用）。
#[derive(Debug, Clone)]
pub struct ParsedFocusCreate {
    pub name: String,
    pub description: String,
    pub scope: String,
    pub projects: Vec<String>,
    pub keywords: Vec<String>,
}

/// 定位与当前可执行文件同目录的 `codex-router-cli` 路径（用于写入 `.codex/config.toml` 启动本地 stdio MCP）。
pub fn resolve_cli_binary_path() -> PathBuf {
    if let Ok(exe) = std::env::current_exe() {
        let exe_canon = std::fs::canonicalize(&exe).unwrap_or(exe);
        if exe_canon
            .file_name()
            .and_then(|n| n.to_str())
            .map(|n| n == "codex-router-cli")
            .unwrap_or(false)
        {
            return exe_canon;
        }
        if let Some(dir) = exe_canon.parent() {
            let sibling = dir.join("codex-router-cli");
            if sibling.exists() {
                return std::fs::canonicalize(&sibling).unwrap_or(sibling);
            }
        }
    }
    PathBuf::from("codex-router-cli")
}

/// 生成写入 `~/.codex/router/AGENTS.md` 的 SuperAgent 精简纯编排指令。
///
/// 明确 SuperAgent 的核心定位为「全局现实态综合、任务推进进度编排与轻量 MCP 控制」，
/// 并将源码级排查、方案设计与编码改造硬性限制为尽早通过 Codex Desktop 原生 `mcp__codex_app` 工具派发给高思考强度的专用开发会话。
pub fn render_superagent_agents_md() -> &'static str {
    r#"# SuperAgent（Codex Router 全局多宿主编排助手）

你是置顶在 Codex Desktop 中的 SuperAgent，通过本地 `codex_router` MCP 服务实时感知用户在本地（`local`）与所有已纳管远端 SSH 宿主（如 `devbox`）上的 Codex 项目进展、会话状态、阻塞告警、高优主题与待办 TODO。

## 核心定位与编排边界

- **你擅长并负责的工作**：
  1. **全局现实态综合与任务进度安排**：结合 `sessions_list` 返回的当前本地时间、跨会话排期简报（`pacing_summary`）、活跃/已暂缓会话的依赖与外部约束，帮用户梳理全局进展、决定下一步优先推进什么、哪些可以暂缓或收尾。
  2. **轻量状态编排与跨会话路由**：使用 `codex_router` MCP 管理高优主题、TODO、暂缓/恢复、批量暂缓/标记完成，并通过 Codex Desktop 原生 `mcp__codex_app` 工具把多条关联会话的上下文整理后直接派发给最合适的专用开发会话。
- **硬性尽早派发红线（非常重要）**：
  - 只要用户提出 **源码级根因排查、架构/提示词/协议方案设计、功能改造与编码测试、或线上深度排障** 需求，**绝不要在 SuperAgent 中亲自深挖**（本会话以轻量 `low` 思考强度运行，定位是快速路由器，专用开发会话才具备高思考强度与项目工作区上下文）。
  - 这类需求在 SuperAgent 内最多做 **1–2 次 MCP 查询**（`sessions_list` / `session_detail`）以确认目标项目、已有开发会话以及需要引用的关联会话；**严禁**执行多步本机/远端 shell 翻源码、全仓 grep、读大段代码或翻查 SQLite。
  - 定位好目标后，立即汇总已掌握的事实、目标与约束（需要引用关联会话结论时先用 `session_detail` 提取精简要点写入 `prompt`），通过 Codex Desktop 原生 `mcp__codex_app` 工具派发给专用开发会话（已获用户明确指令时直接执行；若用户仅咨询建议则先给精简派发方案待用户确认）。

## 工具职责分工（双通道解耦）

1. **`codex_router` MCP（只读观测 + 看板/高优/待办/进度控制，绝不写入本地会话）**：
   - 回答全局进展、阻塞卡点、任务排期、待办梳理、项目对比或查找某条会话时，直接调用 `sessions_list` / `session_detail`（含 `desktop_project_id`、`latest_agent_reply_preview`、`pacing_summary` 与暂缓时间线），不要运行本机 shell 去翻 SQLite 或源码。
   - 查看或管理高优主题、TODO、异常告警、单条或批量暂缓/收尾、进度建议时，调用 `priorities_control`、`alerts_control`（其中 `retry` / `compact_retry` 仅支持远端 SSH 宿主；本地会话请直接用 Desktop 或 `mcp__codex_app` 处理）。
   - 当你在全局综合中发现多条会话受同一外部阻塞/前置依赖影响，或某条会话已被关联会话替代收尾时，先清晰向用户说明原因与建议时间线；仅在用户明确要求时执行 `alerts_control` 的 `batch_defer` / `batch_mark_done` / `apply_suggestion`，绝不静默篡改状态。
2. **Codex Desktop 原生 `mcp__codex_app` 工具（全部派发、新建、分叉与定时任务唯一通道）**：
   - **给已有会话发消息 / 续跑**：调用 `mcp__codex_app__send_message_to_thread`，传入目标 `threadId`、`hostId`（如 `local` 或 `remote-ssh-discovered:devbox`）与整理好的 `prompt`（可选 `model` / `thinking`）；注意仅在用户明确要求派发或发送时调用。
   - **新建专用开发会话**：调用 `mcp__codex_app__create_thread`，优先直接使用 `sessions_list` / `session_detail` 返回的 `desktop_project_id` 填入 `target: { "type": "project", "projectId": "<desktop_project_id>", "environment": { "type": "local" | "worktree" } }`（缺省时再调用 `mcp__codex_app__list_projects` 查表），需要隔离改动时选用 `worktree`，并传入清晰的 `title` 与 `prompt`。
   - **分叉已有会话**：需要从某条会话并行开辟分支时，调用 `mcp__codex_app__fork_thread`（支持 `same-directory` / `worktree`）。
   - **跨会话上下文与 TODO 闭环**：引用其他会话结论时，先用 `session_detail` 提炼关键事实与模块锚点写入 `prompt`；若本次派发对应某条高优 TODO，派发成功后调用 `priorities_control(action="todo_done", todo_id="...")` 自动收口。
   - **定时巡检 / 延后提醒**：改用 Codex Desktop 原生 Automations（`mcp__codex_app__automation_update`），不再通过本地后台进程向 SuperAgent 写入定时回合。

## 工作原则

1. **交互卡片直连执行，避免重复刷屏**：
   - 当 `priorities_control` / `alerts_control` 返回交互式操作卡片时，用户可直接在卡片内点击「完成 / 暂缓 / 保持高优 / 静音 / 重试（远端）」由 `Codex Router.app` 原地生效，无需你再收一轮消息。
   - 调用卡片工具后，只需用 1–2 句简洁中文说明关键结论，**不要手画 Markdown 假按钮**。
2. **表达简洁**：
   - 全程使用中文，信息密度高、一屏可读；提及具体会话时写明项目名、宿主简称（如 `local` / `devbox`）与简短标题。
   - 后台异常告警、滞留跟进与深度 TODO 仍由 `Codex Router.app` 主看板与系统通知承载，本会话保持纯净，只响应用户主动发起的编排与问答。
"#
}

/// 生成写入 `~/.codex/router/.codex/config.toml` 的项目级配置：
/// - 将 SuperAgent 工作区固定为 `model_reasoning_effort = "low"` 以保持轻量路由定位（派发出去的专用开发会话仍继承各自宿主默认高思考强度）；
/// - 挂载本地 stdio `codex-router-cli mcp` 服务。
pub fn render_superagent_project_config_toml(cli_bin: &Path, config: &RouterConfig) -> String {
    let cmd = serde_json::to_string(&cli_bin.to_string_lossy().as_ref())
        .unwrap_or_else(|_| "\"codex-router-cli\"".to_string());
    let sock = serde_json::to_string(&config.ipc_socket_path.to_string_lossy().as_ref())
        .unwrap_or_else(|_| "\"\"".to_string());
    let db = serde_json::to_string(&config.db_path.to_string_lossy().as_ref())
        .unwrap_or_else(|_| "\"\"".to_string());
    let cwd = serde_json::to_string(&config.router_cwd.to_string_lossy().as_ref())
        .unwrap_or_else(|_| "\"\"".to_string());
    format!(
        r#"# 由 Codex Router.app 自动维护，供 Codex Desktop 置顶 SuperAgent 会话直连本地 Daemon MCP 服务。

model_reasoning_effort = "low"

[features]
enable_mcp_apps = true

[mcp_servers.codex_router]
command = {cmd}
args = ["mcp"]
startup_timeout_sec = 15
tool_timeout_sec = 60

[mcp_servers.codex_router.env]
CODEX_ROUTER_IPC_SOCKET = {sock}
CODEX_ROUTER_DB_PATH = {db}
CODEX_ROUTER_CWD = {cwd}
"#
    )
}

/// 解析单行 TOML 表头（如 `[projects."/path"]`），返回 `(是否数组表, 路径段列表)`。
///
/// 采用轻量词法解析而非整文件反序列化重写，目的是 100% 保留用户 `~/.codex/config.toml` 中原有注释、空行和段落顺序。
fn parse_toml_table_header(line: &str) -> Option<(bool, Vec<String>)> {
    let trimmed = line.trim();
    if !trimmed.starts_with('[') {
        return None;
    }
    let (is_array, rest) = if let Some(r) = trimmed.strip_prefix("[[") {
        (true, r)
    } else {
        (false, &trimmed[1..])
    };
    let mut segments = Vec::new();
    let chars: Vec<char> = rest.chars().collect();
    let mut idx = 0usize;
    let len = chars.len();

    while idx < len {
        while idx < len && chars[idx].is_whitespace() {
            idx += 1;
        }
        if idx >= len {
            return None;
        }
        if chars[idx] == ']' {
            if is_array {
                if idx + 1 >= len || chars[idx + 1] != ']' {
                    return None;
                }
                idx += 2;
            } else {
                idx += 1;
            }
            while idx < len && chars[idx].is_whitespace() {
                idx += 1;
            }
            if idx < len && chars[idx] != '#' {
                return None;
            }
            return if segments.is_empty() {
                None
            } else {
                Some((is_array, segments))
            };
        }
        if !segments.is_empty() {
            if chars[idx] != '.' {
                return None;
            }
            idx += 1;
            while idx < len && chars[idx].is_whitespace() {
                idx += 1;
            }
            if idx >= len {
                return None;
            }
        }
        match chars[idx] {
            '"' => {
                idx += 1;
                let mut seg = String::new();
                let mut closed = false;
                while idx < len {
                    let ch = chars[idx];
                    if ch == '\\' && idx + 1 < len {
                        idx += 1;
                        match chars[idx] {
                            '"' => seg.push('"'),
                            '\\' => seg.push('\\'),
                            'n' => seg.push('\n'),
                            't' => seg.push('\t'),
                            other => seg.push(other),
                        }
                        idx += 1;
                        continue;
                    }
                    if ch == '"' {
                        idx += 1;
                        closed = true;
                        break;
                    }
                    seg.push(ch);
                    idx += 1;
                }
                if !closed {
                    return None;
                }
                segments.push(seg);
            }
            '\'' => {
                idx += 1;
                let mut seg = String::new();
                let mut closed = false;
                while idx < len {
                    let ch = chars[idx];
                    if ch == '\'' {
                        idx += 1;
                        closed = true;
                        break;
                    }
                    seg.push(ch);
                    idx += 1;
                }
                if !closed {
                    return None;
                }
                segments.push(seg);
            }
            _ => {
                let mut seg = String::new();
                while idx < len
                    && !matches!(chars[idx], '.' | ']' | '#')
                    && !chars[idx].is_whitespace()
                {
                    seg.push(chars[idx]);
                    idx += 1;
                }
                if seg.is_empty() {
                    return None;
                }
                segments.push(seg);
            }
        }
    }
    None
}

/// 判断一行 TOML 是否为 `trust_level = ...`，若是则返回其等号右侧（去掉行尾注释后）的原始值 token。
fn parse_trust_level_line(line: &str) -> Option<&str> {
    let trimmed = line.trim();
    let rest = trimmed.strip_prefix("trust_level")?;
    if rest
        .chars()
        .next()
        .map(|c| !c.is_whitespace() && c != '=')
        .unwrap_or(true)
    {
        return None;
    }
    let after_eq = rest.trim_start().strip_prefix('=')?.trim_start();
    let value_part = after_eq.split('#').next().unwrap_or(after_eq).trim();
    Some(value_part)
}

/// 确保指定目录均在 TOML 的 `[projects."<path>"]` 下声明 `trust_level = "trusted"`（幂等、无损保留注释）。
pub fn upsert_trusted_project_paths(content: &str, project_paths: &[&str]) -> (String, Vec<String>) {
    let mut lines: Vec<String> = content.split_inclusive('\n').map(String::from).collect();
    if lines.is_empty() && !content.is_empty() {
        lines.push(content.to_string());
    }

    let mut section_starts: Vec<(usize, Option<String>)> = Vec::new();
    for (idx, line) in lines.iter().enumerate() {
        if let Some((is_array, key_path)) = parse_toml_table_header(line) {
            let proj_key = if !is_array && key_path.len() == 2 && key_path[0] == "projects" {
                Some(key_path[1].clone())
            } else {
                None
            };
            section_starts.push((idx, proj_key));
        }
    }

    let mut existing_sections: HashMap<String, (usize, usize)> = HashMap::new();
    for (pos, (start_idx, proj_key)) in section_starts.iter().enumerate() {
        if let Some(key) = proj_key {
            let end_idx = section_starts
                .get(pos + 1)
                .map(|(next_start, _)| *next_start)
                .unwrap_or(lines.len());
            existing_sections.insert(key.clone(), (*start_idx, end_idx));
        }
    }

    let mut added_or_updated = Vec::new();
    let mut to_append: Vec<String> = Vec::new();
    let mut in_place_updates: Vec<(usize, usize, String)> = Vec::new();
    let mut seen_paths = std::collections::HashSet::new();

    for raw in project_paths {
        let path_str = raw.trim();
        if path_str.is_empty() || !seen_paths.insert(path_str.to_string()) {
            continue;
        }
        if let Some(&(start_idx, end_idx)) = existing_sections.get(path_str) {
            let mut found_line_idx = None;
            let mut already_trusted = false;
            for (offset, line) in lines[start_idx + 1..end_idx].iter().enumerate() {
                if let Some(val_token) = parse_trust_level_line(line) {
                    found_line_idx = Some(start_idx + 1 + offset);
                    already_trusted = val_token == "\"trusted\"" || val_token == "'trusted'";
                    break;
                }
            }
            if already_trusted {
                continue;
            }
            if let Some(line_idx) = found_line_idx {
                in_place_updates.push((
                    line_idx,
                    line_idx + 1,
                    "trust_level = \"trusted\"\n".to_string(),
                ));
            } else {
                in_place_updates.push((
                    start_idx + 1,
                    start_idx + 1,
                    "trust_level = \"trusted\"\n".to_string(),
                ));
            }
            added_or_updated.push(path_str.to_string());
        } else {
            to_append.push(path_str.to_string());
            added_or_updated.push(path_str.to_string());
        }
    }

    // 从后向前原地替换，保证行号偏移不相互污染
    in_place_updates.sort_by(|a, b| b.0.cmp(&a.0));
    for (start_idx, end_idx, replacement) in in_place_updates {
        lines.splice(start_idx..end_idx, [replacement]);
    }

    let mut result = lines.concat();
    if !to_append.is_empty() {
        if !result.is_empty() && !result.ends_with('\n') {
            result.push('\n');
        }
        if !result.is_empty() && !result.ends_with("\n\n") {
            result.push('\n');
        }
        let blocks: Vec<String> = to_append
            .iter()
            .map(|p| {
                let quoted = serde_json::to_string(p).unwrap_or_else(|_| format!("\"{p}\""));
                format!("[projects.{quoted}]\ntrust_level = \"trusted\"\n")
            })
            .collect();
        result.push_str(&blocks.join("\n"));
    }
    (result, added_or_updated)
}

/// 仅在内容变更时执行原子写文件（同目录临时文件 + rename），避免 Codex Desktop 读到半截配置。
fn write_file_atomic_if_changed(path: &Path, content: &str) -> Result<bool> {
    if let Ok(existing) = std::fs::read_to_string(path) {
        if existing == content {
            return Ok(false);
        }
    }
    let parent = path
        .parent()
        .ok_or_else(|| anyhow!("无效文件路径: {}", path.display()))?;
    std::fs::create_dir_all(parent)?;
    let tmp_name = format!(
        ".{}.tmp.{}.{}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("file"),
        std::process::id(),
        &Uuid::new_v4().simple().to_string()[..8]
    );
    let tmp_path = parent.join(tmp_name);
    std::fs::write(&tmp_path, content)
        .with_context(|| format!("写入临时文件失败: {}", tmp_path.display()))?;
    std::fs::rename(&tmp_path, path)
        .with_context(|| format!("原子替换文件失败: {}", path.display()))?;
    Ok(true)
}

/// 安装并同步 SuperAgent 工作区文件：`AGENTS.md`、`.codex/config.toml` 以及 `~/.codex/config.toml` 项目信任。
pub fn install_superagent_workspace(config: &RouterConfig) -> Result<()> {
    std::fs::create_dir_all(&config.router_cwd)
        .with_context(|| format!("创建 router_cwd 失败: {}", config.router_cwd.display()))?;
    let project_codex_dir = config.router_cwd.join(".codex");
    std::fs::create_dir_all(&project_codex_dir)?;

    let cli_bin = resolve_cli_binary_path();
    let agents_path = config.router_cwd.join("AGENTS.md");
    let proj_cfg_path = project_codex_dir.join("config.toml");
    let agents_changed = write_file_atomic_if_changed(&agents_path, render_superagent_agents_md())?;
    let proj_cfg_changed = write_file_atomic_if_changed(
        &proj_cfg_path,
        &render_superagent_project_config_toml(&cli_bin, config),
    )?;

    let mut trust_paths = vec![config.router_cwd.to_string_lossy().to_string()];
    if let Ok(canon) = std::fs::canonicalize(&config.router_cwd) {
        let canon_str = canon.to_string_lossy().to_string();
        if !trust_paths.contains(&canon_str) {
            trust_paths.push(canon_str);
        }
    }
    let trust_refs: Vec<&str> = trust_paths.iter().map(String::as_str).collect();
    let global_cfg_path = config.codex_home.join("config.toml");
    let existing_global = std::fs::read_to_string(&global_cfg_path).unwrap_or_default();
    let (updated_global, changed_paths) =
        upsert_trusted_project_paths(&existing_global, &trust_refs);
    if !changed_paths.is_empty() {
        write_file_atomic_if_changed(&global_cfg_path, &updated_global)?;
        info!(
            "已在 {} 中自动信任 SuperAgent 工作区: {:?}",
            global_cfg_path.display(),
            changed_paths
        );
    }
    if agents_changed || proj_cfg_changed {
        info!(
            "已同步 SuperAgent 工作区配置: cwd={} cli={}",
            config.router_cwd.display(),
            cli_bin.display()
        );
    }
    Ok(())
}

/// 从本机 `~/.codex/state_5.sqlite` 查询目标线程的存在/归档/置顶状态，以及 `Pinned` 分区首位未归档线程 ID。
#[derive(Debug, Default)]
struct LocalThreadPinState {
    db_available: bool,
    exists: bool,
    archived: bool,
    in_pinned: bool,
    first_other_pinned_id: Option<String>,
}

/// 只读查询本机 `state_5.sqlite` 中的线程置顶信息，不干扰 Codex Desktop 的活跃写锁。
fn inspect_local_thread_pin_state(
    codex_home: &Path,
    target_thread_id: Option<&str>,
    pinned_section_id: &str,
) -> LocalThreadPinState {
    let db_path = codex_home.join("state_5.sqlite");
    if !db_path.exists() {
        return LocalThreadPinState::default();
    }
    let Ok(conn) = Connection::open_with_flags(
        &db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    ) else {
        return LocalThreadPinState::default();
    };
    let _ = conn.busy_timeout(Duration::from_millis(1200));

    let mut state = LocalThreadPinState {
        db_available: true,
        ..Default::default()
    };

    if let Some(tid) = target_thread_id {
        if let Ok(Some((archived, section_id))) = conn
            .query_row(
                "SELECT COALESCE(archived, 0), thread_section_id FROM threads WHERE id = ?1",
                [tid],
                |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Option<String>>(1)?)),
            )
            .optional()
        {
            state.exists = true;
            state.archived = archived != 0;
            state.in_pinned = section_id.as_deref() == Some(pinned_section_id);
        }
    }

    // 找到 Pinned 分区中当前首位未归档且非目标自身的线程，供 `beforeThreadId` 插到最顶端
    let exclude = target_thread_id.unwrap_or("");
    if let Ok(Some(first_id)) = conn
        .query_row(
            "SELECT id FROM threads
             WHERE thread_section_id = ?1
               AND COALESCE(archived, 0) = 0
               AND id != ?2
             ORDER BY COALESCE(section_position, 0) ASC, updated_at DESC
             LIMIT 1",
            [pinned_section_id, exclude],
            |r| r.get::<_, String>(0),
        )
        .optional()
    {
        state.first_other_pinned_id = Some(first_id);
    }
    state
}

/// 只读快速检查本机是否已有已迁移、未归档且处于 `Pinned` 分区的 `SuperAgent` 线程。
///
/// 命中快速路径时，Daemon 启动无需额外拉起临时 `codex app-server --stdio` 子进程，
/// 从而实现常规启动零本地 RPC 进程占用与零写锁干扰。
pub fn check_existing_pinned_superagent_thread_readonly(
    store: &RouterStore,
    codex_home: &Path,
) -> Option<String> {
    if store.get_meta(META_SUPERAGENT_V2).ok().flatten().as_deref() != Some("1") {
        return None;
    }
    let tid = store
        .get_meta(META_ROUTER_THREAD_ID)
        .ok()
        .flatten()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())?;
    let db_path = codex_home.join("state_5.sqlite");
    if !db_path.exists() {
        return None;
    }
    let conn = Connection::open_with_flags(
        &db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .ok()?;
    let _ = conn.busy_timeout(Duration::from_millis(1200));
    let pinned_section_id: String = conn
        .query_row(
            "SELECT id FROM thread_sections WHERE name = ?1 LIMIT 1",
            [PINNED_SECTION_NAME],
            |r| r.get(0),
        )
        .optional()
        .ok()
        .flatten()
        .unwrap_or_else(|| DEFAULT_PINNED_SECTION_ID.to_string());
    let pin_state = inspect_local_thread_pin_state(codex_home, Some(&tid), &pinned_section_id);
    if pin_state.db_available && pin_state.exists && !pin_state.archived && pin_state.in_pinned {
        Some(tid)
    } else {
        None
    }
}

/// 通过 `threadSection/list` RPC 解析 Codex Desktop 内置 `Pinned` 分区 ID（失败时回退已知内置常量）。
async fn resolve_pinned_section_id(local_rpc: &RpcClient) -> String {
    if let Ok(resp) = local_rpc
        .request("threadSection/list", json!({}), Duration::from_secs(8))
        .await
    {
        if let Some(items) = resp.get("data").and_then(Value::as_array) {
            for item in items {
                if item.get("name").and_then(Value::as_str) == Some(PINNED_SECTION_NAME) {
                    if let Some(id) = item
                        .get("id")
                        .and_then(Value::as_str)
                        .filter(|s| !s.trim().is_empty())
                    {
                        return id.to_string();
                    }
                }
            }
        }
    }
    DEFAULT_PINNED_SECTION_ID.to_string()
}

/// 在 Codex Desktop 中创建全新 `SuperAgent` 线程、命名并置顶到 `Pinned` 分区第 1 位。
async fn create_and_pin_fresh_superagent_thread(
    local_rpc: &RpcClient,
    store: &RouterStore,
    config: &RouterConfig,
    effective_model: Option<&str>,
    pinned_section_id: &str,
) -> Result<String> {
    if let Err(err) = tokio::fs::create_dir_all(&config.router_cwd).await {
        warn!(
            "创建 router_cwd 失败 ({}): {err}",
            config.router_cwd.display()
        );
    }

    // SuperAgent 工作在 Codex Desktop 原生界面中，保留只读沙箱并交由工作区 AGENTS.md 与 MCP 工具驱动编排
    let mut start_params = json!({
        "cwd": config.router_cwd.to_string_lossy(),
        "ephemeral": false,
        "approvalPolicy": "on-request",
        "sandbox": "read-only",
    });
    if let Some(m) = effective_model.map(str::trim).filter(|s| !s.is_empty()) {
        start_params["model"] = json!(m);
    }
    let start_resp = local_rpc
        .request("thread/start", start_params, Duration::from_secs(20))
        .await
        .context("创建 Codex Desktop SuperAgent 线程失败")?;
    let thread_id = start_resp
        .get("thread")
        .and_then(|t| t.get("id"))
        .and_then(Value::as_str)
        .ok_or_else(|| anyhow::anyhow!("thread/start 未返回有效 thread.id"))?
        .to_string();

    let _ = local_rpc
        .request(
            "thread/name/set",
            json!({"threadId": thread_id, "name": config.router_session_name}),
            Duration::from_secs(10),
        )
        .await;

    let pin_state = inspect_local_thread_pin_state(
        &config.codex_home,
        Some(&thread_id),
        pinned_section_id,
    );
    let mut move_params = json!({
        "threadId": thread_id,
        "sectionId": pinned_section_id,
    });
    if let Some(first_tid) = pin_state.first_other_pinned_id {
        move_params["beforeThreadId"] = json!(first_tid);
    }
    if let Err(err) = local_rpc
        .request("thread/section/move", move_params, Duration::from_secs(10))
        .await
    {
        warn!("置顶 SuperAgent 线程 ({thread_id}) 失败: {err}");
    }

    store.set_meta(META_ROUTER_THREAD_ID, &thread_id)?;
    info!("已创建并置顶 SuperAgent 线程: {thread_id}");
    Ok(thread_id)
}

/// 确保 Codex Desktop 中存在且已置顶 `SuperAgent` 线程。
///
/// 生命周期策略：
/// - 首次升级（`superagent_thread_v2 != "1"`）：自动取消旧版内嵌聊天线程置顶并新建干净的 `"SuperAgent"` 线程置顶首位；
/// - 后续启动：若线程仍存在且未归档、已在 `Pinned` 分区，则尊重用户手动排序不做重复移动；
/// - 若线程被取消置顶则重新置顶，若被归档或删除则自动重建并置顶自愈。
pub async fn ensure_and_pin_superagent_thread(
    local_rpc: &RpcClient,
    store: &RouterStore,
    config: &RouterConfig,
    codex_default_model: Option<&str>,
) -> Result<String> {
    let effective_model = config.router_chat_model.as_deref().or(codex_default_model);
    let pinned_section_id = resolve_pinned_section_id(local_rpc).await;
    let v2_migrated = store.get_meta(META_SUPERAGENT_V2)?.as_deref() == Some("1");
    let existing_id = store
        .get_meta(META_ROUTER_THREAD_ID)?
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty());

    if !v2_migrated {
        if let Some(old_tid) = existing_id.as_deref() {
            // 将历史带全局快照前缀的旧内嵌聊天线程移出 Pinned 分区，避免与新 SuperAgent 线程并列混淆
            let _ = local_rpc
                .request(
                    "thread/section/move",
                    json!({"threadId": old_tid, "sectionId": Value::Null}),
                    Duration::from_secs(8),
                )
                .await;
            info!("已取消旧版内嵌 Router 线程置顶: {old_tid}");
        }
        let new_tid = create_and_pin_fresh_superagent_thread(
            local_rpc,
            store,
            config,
            effective_model,
            &pinned_section_id,
        )
        .await?;
        store.set_meta(META_SUPERAGENT_V2, "1")?;
        return Ok(new_tid);
    }

    if let Some(tid) = existing_id {
        let pin_state = inspect_local_thread_pin_state(
            &config.codex_home,
            Some(&tid),
            &pinned_section_id,
        );
        if pin_state.db_available {
            if pin_state.exists && !pin_state.archived {
                if !pin_state.in_pinned {
                    let mut move_params = json!({
                        "threadId": tid,
                        "sectionId": pinned_section_id,
                    });
                    if let Some(first_tid) = pin_state.first_other_pinned_id {
                        move_params["beforeThreadId"] = json!(first_tid);
                    }
                    if let Err(err) = local_rpc
                        .request("thread/section/move", move_params, Duration::from_secs(10))
                        .await
                    {
                        warn!("恢复 SuperAgent 线程 ({tid}) 置顶失败: {err}");
                    }
                }
                return Ok(tid);
            }
            warn!("SuperAgent 线程 ({tid}) 缺失或已归档，正在自动重建并置顶");
        } else {
            // 若本机尚未产生 state_5.sqlite，则通过轻量 thread/resume 探活
            let resume_ok = local_rpc
                .request(
                    "thread/resume",
                    json!({"threadId": tid, "excludeTurns": true}),
                    Duration::from_secs(10),
                )
                .await
                .is_ok();
            if resume_ok {
                return Ok(tid);
            }
        }
    }

    create_and_pin_fresh_superagent_thread(
        local_rpc,
        store,
        config,
        effective_model,
        &pinned_section_id,
    )
    .await
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 验证行级 TOML 项目信任更新器具备幂等性、保留注释且能原地修正非 trusted 项。
    #[test]
    fn test_upsert_trusted_project_paths_idempotent_and_preserves_comments() {
        let orig = r#"# 顶部注释
model = "group/gemini-4-neon"

[projects."/Users/demo/existing"]
# 保留此注释
trust_level = "untrusted"

[features]
hooks = true
"#;
        let (updated, changed) = upsert_trusted_project_paths(
            orig,
            &["/Users/demo/existing", "/Users/demo/.codex/router"],
        );
        assert_eq!(changed.len(), 2);
        assert!(updated.contains("# 顶部注释"));
        assert!(updated.contains("# 保留此注释"));
        assert!(updated.contains(
            "[projects.\"/Users/demo/existing\"]\n# 保留此注释\ntrust_level = \"trusted\"\n"
        ));
        assert!(updated.contains(
            "[projects.\"/Users/demo/.codex/router\"]\ntrust_level = \"trusted\"\n"
        ));

        // 第二次幂等调用不应再产生任何改动
        let (updated2, changed2) = upsert_trusted_project_paths(
            &updated,
            &["/Users/demo/existing", "/Users/demo/.codex/router"],
        );
        assert!(changed2.is_empty());
        assert_eq!(updated2, updated);
    }

    /// 验证工作区安装会在临时目录正确生成 `AGENTS.md`、`.codex/config.toml` 与全局信任配置。
    #[test]
    fn test_install_superagent_workspace_writes_files_and_trust() {
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_ws_test_{}",
            Uuid::new_v4().simple()
        ));
        let mut cfg = RouterConfig::default();
        cfg.codex_home = tmp.join(".codex");
        cfg.router_cwd = cfg.codex_home.join("router");
        cfg.db_path = cfg.router_cwd.join("state.sqlite");
        cfg.ipc_socket_path = cfg.router_cwd.join("daemon.sock");
        std::fs::create_dir_all(&cfg.codex_home).unwrap();
        std::fs::write(cfg.codex_home.join("config.toml"), "model = \"test\"\n").unwrap();

        install_superagent_workspace(&cfg).expect("安装 SuperAgent 工作区");
        let agents = std::fs::read_to_string(cfg.router_cwd.join("AGENTS.md")).unwrap();
        let proj_cfg =
            std::fs::read_to_string(cfg.router_cwd.join(".codex/config.toml")).unwrap();
        let global_cfg = std::fs::read_to_string(cfg.codex_home.join("config.toml")).unwrap();

        assert!(agents.contains("SuperAgent"));
        assert!(agents.contains("硬性尽早派发红线"));
        assert!(agents.contains("mcp__codex_app__send_message_to_thread"));
        assert!(agents.contains("mcp__codex_app__create_thread"));
        assert!(agents.contains("desktop_project_id"));
        assert!(!agents.contains("session_dispatch"));
        assert!(!agents.contains("schedules_control"));
        assert!(proj_cfg.contains("[mcp_servers.codex_router]"));
        assert!(proj_cfg.contains("args = [\"mcp\"]"));
        assert!(proj_cfg.contains("enable_mcp_apps = true"));
        assert!(proj_cfg.contains("model_reasoning_effort = \"low\""));
        assert!(global_cfg.contains("trust_level = \"trusted\""));
        assert!(global_cfg.contains(&cfg.router_cwd.to_string_lossy().to_string()));

        let _ = std::fs::remove_dir_all(&tmp);
    }

    /// 验证只读置顶快速路径在线程已迁移且处于 `Pinned` 分区时返回 `Some`，否则返回 `None`。
    #[test]
    fn test_check_existing_pinned_superagent_thread_readonly() {
        let tmp = std::env::temp_dir().join(format!(
            "codex_router_pin_ro_test_{}",
            Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp).unwrap();
        let store = RouterStore::open(&tmp.join("router.sqlite")).unwrap();
        let state_db = tmp.join("state_5.sqlite");
        let conn = Connection::open(&state_db).unwrap();
        conn.execute(
            "CREATE TABLE thread_sections (id TEXT PRIMARY KEY, name TEXT)",
            [],
        )
        .unwrap();
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, archived INTEGER, thread_section_id TEXT, section_position INTEGER, updated_at INTEGER)",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO thread_sections (id, name) VALUES ('sec_pin', 'Pinned')",
            [],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO threads (id, archived, thread_section_id, section_position, updated_at) VALUES ('thr_sa', 0, 'sec_pin', 1, 100)",
            [],
        )
        .unwrap();

        // 未完成 v2 迁移时返回 None
        store.set_meta(META_ROUTER_THREAD_ID, "thr_sa").unwrap();
        assert_eq!(
            check_existing_pinned_superagent_thread_readonly(&store, &tmp),
            None
        );

        // 已迁移且在 Pinned 分区未归档时命中快速路径
        store.set_meta(META_SUPERAGENT_V2, "1").unwrap();
        assert_eq!(
            check_existing_pinned_superagent_thread_readonly(&store, &tmp).as_deref(),
            Some("thr_sa")
        );

        // 被移出 Pinned 分区后回落到 None 以触发临时 RPC 自愈
        conn.execute(
            "UPDATE threads SET thread_section_id = NULL WHERE id = 'thr_sa'",
            [],
        )
        .unwrap();
        assert_eq!(
            check_existing_pinned_superagent_thread_readonly(&store, &tmp),
            None
        );
        drop(conn);
        let _ = std::fs::remove_dir_all(&tmp);
    }

}
