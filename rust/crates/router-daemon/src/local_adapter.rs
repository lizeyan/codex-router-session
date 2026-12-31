//! 本地 macOS 宿主只读观测与环境发现适配器。
//!
//! 核心职责：
//! 1. 读取 `~/.codex/.codex-global-state.sqlite` 自动发现 Desktop 管理的 SSH 远端宿主、
//!    各宿主默认 `auto-connect` 开关，以及工作区自定义标签；
//! 2. 读取 `~/.codex/state_5.sqlite` 拉取本机全部未归档（`archived = 0`）的 Codex 顶层会话与子代理，
//!    自动排除 ChatGPT 对话、子代理和 guardian review 内部线程；
//! 3. 读取 rollout JSONL 尾部（最多 96KB）与 `thread-writer-locks` 推断本机实时活跃状态与最新事实态，
//!    （已提升至 256KB 尾部读取并保留末条助手回复全文至多 20,000 字），
//!    严格遵守 Q3 边界：绝不强抢 Desktop 进行中本地 turn 的写入权。

use anyhow::{Context, Result};
use router_core::config::LOCAL_HOST_ID;
use router_core::models::{
    FollowupState, LivingSummary, ModelOption, SessionDeferState, SessionRecord, SubagentRecord,
};
use router_core::rules::{
    LATEST_USER_PROMPT_MAX_CHARS, collapse_whitespace, derive_fallback_title,
    format_recent_agent_messages, infer_project_assignment, is_router_internal_cwd, truncate_chars,
};
use rusqlite::{Connection, OpenFlags};
use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use tracing::debug;

/// 从本机 `~/.codex/config.toml` 与 `model_catalog_json` 发现的 Codex 模型及 Provider 信息。
#[derive(Debug, Clone, Default)]
pub struct CodexModelDiscovery {
    pub default_model: Option<String>,
    pub provider_label: String,
    pub available_models: Vec<ModelOption>,
}

/// 从 Codex Desktop 全局配置库中发现的远端 SSH 宿主配置。
#[derive(Debug, Clone)]
pub struct DiscoveredRemoteHost {
    pub host_id: String,
    pub display_name: String,
    pub ssh_alias: String,
    pub default_auto_connect: bool,
}

/// 本地全局配置快照（远端宿主清单 + workspace 自定义标签 + 人工命名标记）。
#[derive(Debug, Clone, Default)]
pub struct DesktopGlobalDiscovery {
    pub remote_hosts: Vec<DiscoveredRemoteHost>,
    pub workspace_labels: HashMap<String, String>,
    /// 按宿主隔离的工作区路径 -> Desktop 项目展示名映射（来自 `local-projects` 与 `remote-projects`）。
    pub host_workspace_labels: HashMap<String, HashMap<String, String>>,
    /// Desktop 显式线程归属表：`(host_id, thread_id) -> 项目展示名`（来自 `thread-project-assignments`）。
    pub thread_project_names: HashMap<(String, String), String>,
    /// Desktop 显式线程项目 ID 表：`(host_id, thread_id) -> desktop_project_id`（与 `codex_app.create_thread` 的 `projectId` 一致）。
    pub thread_project_ids: HashMap<(String, String), String>,
    /// 按宿主隔离的工作区根路径 -> `desktop_project_id` 映射（供按 `cwd` 最长前缀匹配项目 ID）。
    pub host_project_ids_by_root: HashMap<String, HashMap<String, String>>,
    /// 按宿主隔离的项目展示名 -> `desktop_project_id` 映射（供项目级与名称兜底查询）。
    pub host_project_ids_by_name: HashMap<String, HashMap<String, String>>,
    pub manually_named_threads: HashSet<(String, String)>,
}

impl DesktopGlobalDiscovery {
    /// 返回指定宿主的完整工作区路径标签表（宿主专属 Desktop 项目优先，全局 workspace 标签兜底）。
    pub fn workspace_labels_for_host(&self, host_id: &str) -> HashMap<String, String> {
        let mut merged = self.workspace_labels.clone();
        if let Some(host_map) = self.host_workspace_labels.get(host_id) {
            for (path, label) in host_map {
                merged.insert(path.clone(), label.clone());
            }
        }
        merged
    }

    /// 提取指定宿主的显式线程项目归属表（`thread_id -> Desktop 项目名`）。
    pub fn thread_project_names_for_host(&self, host_id: &str) -> HashMap<String, String> {
        self.thread_project_names
            .iter()
            .filter_map(|((hid, tid), name)| {
                (hid == host_id).then(|| (tid.clone(), name.clone()))
            })
            .collect()
    }

    /// 查询指定 `(host_id, thread_id)` 在 Codex Desktop 中显式绑定的项目展示名。
    pub fn explicit_project_for_thread(&self, host_id: &str, thread_id: &str) -> Option<&str> {
        self.thread_project_names
            .get(&(host_id.to_string(), thread_id.to_string()))
            .map(String::as_str)
    }

    /// 查询指定 `(host_id, project_name)` 对应的 Codex Desktop 原生 `projectId`。
    pub fn desktop_project_id_for_project(&self, host_id: &str, project_name: &str) -> Option<&str> {
        let trimmed = project_name.trim();
        if trimmed.is_empty() {
            return None;
        }
        self.host_project_ids_by_name
            .get(host_id)
            .and_then(|map| map.get(trimmed))
            .map(String::as_str)
    }

    /// 查询单条会话对应的 Codex Desktop 原生 `projectId`。
    ///
    /// 优先级：显式线程绑定 > 按 `cwd` 最长根路径匹配（含 `/data00/home` 与 `/home` 软链互换）> 项目展示名兜底。
    pub fn desktop_project_id_for_session(
        &self,
        host_id: &str,
        thread_id: &str,
        project_name: &str,
        cwd: Option<&str>,
    ) -> Option<&str> {
        if let Some(pid) = self
            .thread_project_ids
            .get(&(host_id.to_string(), thread_id.to_string()))
        {
            return Some(pid.as_str());
        }
        if let (Some(raw_cwd), Some(roots)) = (
            cwd.map(str::trim).filter(|s| !s.is_empty()),
            self.host_project_ids_by_root.get(host_id),
        ) {
            let normalized = raw_cwd.trim_end_matches('/');
            if let Some(pid) = match_longest_root_project_id(normalized, roots) {
                return Some(pid);
            }
            // 兼容 devbox 上 `/data00/home/...` 与 `/home/...` 软链路径差异
            let swapped = if let Some(rest) = normalized.strip_prefix("/data00/home/") {
                Some(format!("/home/{rest}"))
            } else {
                normalized
                    .strip_prefix("/home/")
                    .map(|rest| format!("/data00/home/{rest}"))
            };
            if let Some(alt_path) = swapped {
                if let Some(pid) = match_longest_root_project_id(&alt_path, roots) {
                    return Some(pid);
                }
            }
        }
        self.desktop_project_id_for_project(host_id, project_name)
    }
}

/// 在给定根路径 -> `desktop_project_id` 映射中查找命中最长前缀的项目 ID。
fn match_longest_root_project_id<'a>(
    normalized_path: &str,
    roots: &'a HashMap<String, String>,
) -> Option<&'a str> {
    let mut best: Option<(usize, &'a str)> = None;
    for (root, pid) in roots {
        let clean_root = root.trim_end_matches('/');
        if clean_root.is_empty() || pid.trim().is_empty() {
            continue;
        }
        let exact_or_child = normalized_path == clean_root
            || normalized_path.starts_with(&format!("{clean_root}/"));
        if exact_or_child {
            let score = clean_root.len();
            if best.map(|(b, _)| score > b).unwrap_or(true) {
                best = Some((score, pid.as_str()));
            }
        }
    }
    best.map(|(_, pid)| pid)
}

/// 从本机 `~/.codex/config.toml` 顶层字段和 `model_catalog_json` 读取默认模型、Provider 与可切换模型目录。
///
/// 仅扫描首个 `[section]` 之前的顶层键值，避免误读 `[model_providers.*]` 子表中的 `base_url` 或 `name`。
pub fn read_codex_model_discovery(codex_home: &Path) -> CodexModelDiscovery {
    let config_path = codex_home.join("config.toml");
    let raw = match std::fs::read_to_string(&config_path) {
        Ok(text) => text,
        Err(_) => {
            return CodexModelDiscovery {
                default_model: None,
                provider_label: "Codex 默认配置".to_string(),
                available_models: Vec::new(),
            };
        }
    };

    let mut default_model: Option<String> = None;
    let mut model_provider: Option<String> = None;
    let mut openai_base_url: Option<String> = None;
    let mut model_catalog_json: Option<String> = None;

    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        // 仅解析顶层配置，遇到第一个 TOML table 节头即停止
        if trimmed.starts_with('[') {
            break;
        }
        let Some((key_raw, val_raw)) = trimmed.split_once('=') else {
            continue;
        };
        let key = key_raw.trim();
        let Some(val) = parse_toml_string_literal(val_raw.trim()) else {
            continue;
        };
        if val.is_empty() {
            continue;
        }
        match key {
            "model" => default_model = Some(val),
            "model_provider" => model_provider = Some(val),
            "openai_base_url" => openai_base_url = Some(val),
            "model_catalog_json" => model_catalog_json = Some(val),
            _ => {}
        }
    }

    let provider_label = if let Some(provider) = model_provider.as_deref() {
        format!("Codex provider: {provider}")
    } else if let Some(url) = openai_base_url.as_deref() {
        let host = url
            .strip_prefix("https://")
            .or_else(|| url.strip_prefix("http://"))
            .unwrap_or(url)
            .split('/')
            .next()
            .unwrap_or(url)
            .trim();
        if host.is_empty() {
            "Codex 默认配置".to_string()
        } else {
            format!("Codex 默认配置 ({host})")
        }
    } else {
        "Codex 默认配置 (OpenAI)".to_string()
    };

    let mut available_models = Vec::new();
    if let Some(raw_catalog_path) = model_catalog_json {
        let catalog_path = expand_catalog_path(&raw_catalog_path, codex_home);
        if let Ok(catalog_text) = std::fs::read_to_string(&catalog_path) {
            if let Ok(val) = serde_json::from_str::<Value>(&catalog_text) {
                if let Some(arr) = val.get("models").and_then(Value::as_array) {
                    let mut entries: Vec<(i64, String, String)> = Vec::new();
                    let mut seen: HashSet<String> = HashSet::new();
                    for item in arr {
                        if item.get("visibility").and_then(Value::as_str) == Some("hide") {
                            continue;
                        }
                        let Some(slug) = item
                            .get("slug")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        else {
                            continue;
                        };
                        if !seen.insert(slug.to_string()) {
                            continue;
                        }
                        let display_name = item
                            .get("display_name")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                            .unwrap_or(slug)
                            .to_string();
                        let priority = item
                            .get("priority")
                            .and_then(Value::as_i64)
                            .unwrap_or(i64::MAX);
                        entries.push((priority, slug.to_string(), display_name));
                    }
                    entries.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
                    available_models = entries
                        .into_iter()
                        .map(|(_, slug, display_name)| ModelOption { slug, display_name })
                        .collect();
                }
            }
        }
    }

    CodexModelDiscovery {
        default_model,
        provider_label,
        available_models,
    }
}

/// 解析单行 TOML 基础/字面量字符串（自动忽略闭合引号后的行尾 `#` 注释）。
fn parse_toml_string_literal(raw: &str) -> Option<String> {
    let quote = raw.chars().next()?;
    if quote != '"' && quote != '\'' {
        return None;
    }
    let rest = &raw[quote.len_utf8()..];
    let end = rest.find(quote)?;
    Some(rest[..end].trim().to_string())
}

/// 展开 `model_catalog_json` 中的 `~/` 或相对路径。
fn expand_catalog_path(raw: &str, codex_home: &Path) -> PathBuf {
    if let Some(rest) = raw.strip_prefix("~/") {
        if let Some(home) = dirs::home_dir() {
            return home.join(rest);
        }
    }
    let path = PathBuf::from(raw);
    if path.is_relative() {
        codex_home.join(path)
    } else {
        path
    }
}

/// 解析本机可用的 `codex` 可执行文件路径（按环境变量 > `~/.local/bin` > `PATH` > ChatGPT Desktop 内置顺序）。
pub fn resolve_codex_binary() -> PathBuf {
    if let Ok(raw) = std::env::var("CODEX_BIN") {
        let candidate = PathBuf::from(raw.trim());
        if candidate.is_file() {
            return candidate;
        }
    }
    if let Some(home) = dirs::home_dir() {
        let local_bin = home.join(".local/bin/codex");
        if local_bin.is_file() {
            return local_bin;
        }
    }
    let desktop_bundled = PathBuf::from(
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    );
    if desktop_bundled.is_file() {
        return desktop_bundled;
    }
    PathBuf::from("codex")
}

/// 读取 `~/.codex/.codex-global-state.sqlite` 提取 SSH 远端宿主、自动连接偏好和工作区标签。
pub fn read_desktop_global_discovery(codex_home: &Path) -> Result<DesktopGlobalDiscovery> {
    let db_path = codex_home.join(".codex-global-state.sqlite");
    if !db_path.exists() {
        return Ok(DesktopGlobalDiscovery::default());
    }
    let conn = Connection::open_with_flags(
        &db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .with_context(|| format!("只读打开全局状态库失败: {}", db_path.display()))?;
    let _ = conn.busy_timeout(std::time::Duration::from_millis(1500));

    let mut stmt = conn.prepare("SELECT key, value FROM settings")?;
    let rows = stmt.query_map([], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    })?;

    let mut raw_connections: Vec<Value> = Vec::new();
    let mut auto_connect_map: HashMap<String, bool> = HashMap::new();
    let mut raw_local_projects: Option<Value> = None;
    let mut raw_remote_projects: Option<Value> = None;
    let mut raw_thread_assignments: Option<Value> = None;
    let mut discovery = DesktopGlobalDiscovery::default();

    for row in rows {
        let (key, value) = row?;
        if key == "codex-managed-remote-connections" {
            if let Ok(Value::Array(arr)) = serde_json::from_str::<Value>(&value) {
                raw_connections = arr;
            }
        } else if key.starts_with(
            "electron-account-remote-preference:remote-connection-auto-connect-by-host-id:",
        ) {
            if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&value) {
                for (host_id, flag) in map {
                    if let Some(enabled) = flag.as_bool() {
                        auto_connect_map.insert(host_id, enabled);
                    }
                }
            }
        } else if key.contains("electron-workspace-root-labels:") {
            if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&value) {
                for (root, label) in map {
                    if let Some(lbl) = label.as_str() {
                        if !lbl.trim().is_empty() {
                            discovery.workspace_labels.insert(root, lbl.trim().to_string());
                        }
                    }
                }
            }
        } else if key == "local-projects" {
            raw_local_projects = serde_json::from_str::<Value>(&value).ok();
        } else if key == "remote-projects" {
            raw_remote_projects = serde_json::from_str::<Value>(&value).ok();
        } else if key == "thread-project-assignments" {
            raw_thread_assignments = serde_json::from_str::<Value>(&value).ok();
        } else if let Some(rest) = key.strip_prefix("manually-named-thread:") {
            if value.trim() == "true" {
                if let Ok(Value::Array(arr)) = serde_json::from_str::<Value>(rest) {
                    if arr.len() >= 3 {
                        if let (Some(host), Some(tid)) = (arr[0].as_str(), arr[2].as_str()) {
                            discovery
                                .manually_named_threads
                                .insert((host.to_string(), tid.to_string()));
                        }
                    }
                }
            }
        }
    }

    for item in raw_connections {
        let Some(host_id) = item.get("hostId").and_then(Value::as_str) else {
            continue;
        };
        let alias = item
            .get("alias")
            .and_then(Value::as_str)
            .or_else(|| item.get("hostname").and_then(Value::as_str))
            .unwrap_or("")
            .trim()
            .to_string();
        if alias.is_empty() {
            continue;
        }
        let display_name = item
            .get("displayName")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(&alias)
            .to_string();
        let default_auto_connect = auto_connect_map.get(host_id).copied().unwrap_or(false);
        discovery.remote_hosts.push(DiscoveredRemoteHost {
            host_id: host_id.to_string(),
            display_name,
            ssh_alias: alias,
            default_auto_connect,
        });
    }

    // 解析 Codex Desktop 权威项目表（local-projects / remote-projects / thread-project-assignments），
    // 避免远端项目退化为目录末段名（例如将「RuntimeAgent提效和优化」误显示为「agent」）。
    let mut local_project_name_by_id: HashMap<String, String> = HashMap::new();
    if let Some(Value::Object(map)) = raw_local_projects {
        let host_entry = discovery
            .host_workspace_labels
            .entry(LOCAL_HOST_ID.to_string())
            .or_default();
        let root_id_entry = discovery
            .host_project_ids_by_root
            .entry(LOCAL_HOST_ID.to_string())
            .or_default();
        let name_id_entry = discovery
            .host_project_ids_by_name
            .entry(LOCAL_HOST_ID.to_string())
            .or_default();
        for (fallback_id, item) in map {
            let id = item
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or(fallback_id.as_str())
                .trim();
            let name = item
                .get("name")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            if id.is_empty() || name.is_empty() {
                continue;
            }
            local_project_name_by_id.insert(id.to_string(), name.to_string());
            name_id_entry.insert(name.to_string(), id.to_string());
            if let Some(roots) = item.get("rootPaths").and_then(Value::as_array) {
                for root in roots {
                    if let Some(path) = root.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                        host_entry.insert(path.to_string(), name.to_string());
                        root_id_entry.insert(path.to_string(), id.to_string());
                    }
                }
            }
        }
    }

    let mut remote_project_name_by_key: HashMap<(String, String), String> = HashMap::new();
    let mut remote_project_by_id: HashMap<String, (String, String)> = HashMap::new();
    if let Some(Value::Array(arr)) = raw_remote_projects {
        for item in arr {
            let Some(host_id) = item
                .get("hostId")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            let Some(label) = item
                .get("label")
                .or_else(|| item.get("name"))
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            let project_id = item
                .get("id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            if let Some(id) = project_id {
                remote_project_name_by_key
                    .insert((host_id.to_string(), id.to_string()), label.to_string());
                remote_project_by_id
                    .insert(id.to_string(), (host_id.to_string(), label.to_string()));
                discovery
                    .host_project_ids_by_name
                    .entry(host_id.to_string())
                    .or_default()
                    .insert(label.to_string(), id.to_string());
            }
            if let Some(remote_path) = item
                .get("remotePath")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                discovery
                    .host_workspace_labels
                    .entry(host_id.to_string())
                    .or_default()
                    .insert(remote_path.to_string(), label.to_string());
                if let Some(id) = project_id {
                    discovery
                        .host_project_ids_by_root
                        .entry(host_id.to_string())
                        .or_default()
                        .insert(remote_path.to_string(), id.to_string());
                }
            }
        }
    }

    if let Some(Value::Object(map)) = raw_thread_assignments {
        for (thread_id, assignment) in map {
            let kind = assignment
                .get("projectKind")
                .and_then(Value::as_str)
                .unwrap_or("");
            let Some(project_id) = assignment
                .get("projectId")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            if kind == "local" {
                discovery
                    .thread_project_ids
                    .insert((LOCAL_HOST_ID.to_string(), thread_id.clone()), project_id.to_string());
                if let Some(name) = local_project_name_by_id.get(project_id) {
                    discovery
                        .thread_project_names
                        .insert((LOCAL_HOST_ID.to_string(), thread_id), name.clone());
                }
            } else if kind == "remote" {
                if let Some(host_id) = assignment
                    .get("hostId")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    discovery
                        .thread_project_ids
                        .insert((host_id.to_string(), thread_id.clone()), project_id.to_string());
                    if let Some(name) =
                        remote_project_name_by_key.get(&(host_id.to_string(), project_id.to_string()))
                    {
                        discovery
                            .thread_project_names
                            .insert((host_id.to_string(), thread_id), name.clone());
                    }
                } else if let Some((host_id, name)) = remote_project_by_id.get(project_id) {
                    discovery
                        .thread_project_ids
                        .insert((host_id.clone(), thread_id.clone()), project_id.to_string());
                    discovery
                        .thread_project_names
                        .insert((host_id.clone(), thread_id), name.clone());
                }
            }
        }
    }

    Ok(discovery)
}

/// 检测指定本地线程当前是否被 Codex Desktop 持有排他写入锁（用于 Q3 安全边界防护）。
pub fn is_local_thread_locked_by_desktop(codex_home: &Path, thread_id: &str) -> bool {
    let lock_path = codex_home
        .join("thread-writer-locks")
        .join(format!("{thread_id}.lock"));
    if !lock_path.exists() {
        return false;
    }
    // 通过检查是否有其他进程持有写入锁：在 Unix 上以非阻塞方式尝试 flock 共享锁不会干扰持锁者。
    // 若返回 WouldBlock 说明 Desktop 正在独占该线程的写入权。
    #[cfg(unix)]
    {
        use std::os::unix::io::AsRawFd;
        if let Ok(file) = File::open(&lock_path) {
            let fd = file.as_raw_fd();
            // SAFETY: fd 来自当前打开的有效 File，LOCK_SH | LOCK_NB 不会阻塞也不会写文件。
            let rc = unsafe { libc_flock(fd, LOCK_SH | LOCK_NB) };
            if rc != 0 {
                let err = std::io::Error::last_os_error();
                return err.kind() == std::io::ErrorKind::WouldBlock;
            }
            // 立即释放我们刚探测到的共享锁
            unsafe {
                let _ = libc_flock(fd, LOCK_UN);
            }
        }
    }
    false
}

#[cfg(unix)]
const LOCK_SH: i32 = 1;
#[cfg(unix)]
const LOCK_NB: i32 = 4;
#[cfg(unix)]
const LOCK_UN: i32 = 8;

#[cfg(unix)]
unsafe extern "C" {
    #[link_name = "flock"]
    fn libc_flock(fd: i32, operation: i32) -> i32;
}

/// 从 `~/.codex/state_5.sqlite` 读取本机全部未归档顶层 Codex 会话（含折叠子代理与 rollout 尾部实时态）。
pub fn read_local_sessions(
    codex_home: &Path,
    discovery: &DesktopGlobalDiscovery,
    router_thread_id: Option<&str>,
    router_cwd: Option<&Path>,
    now_ts: i64,
) -> Result<Vec<SessionRecord>> {
    let db_path = codex_home.join("state_5.sqlite");
    if !db_path.exists() {
        return Ok(Vec::new());
    }
    let conn = Connection::open_with_flags(
        &db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .with_context(|| format!("只读打开本地 state_5.sqlite 失败: {}", db_path.display()))?;
    let _ = conn.busy_timeout(std::time::Duration::from_millis(1500));

    // 1. 加载 Desktop 项目名与项目根路径映射
    let mut project_names_by_id: HashMap<String, String> = HashMap::new();
    let mut merged_workspace_labels = discovery.workspace_labels_for_host(LOCAL_HOST_ID);
    if table_exists(&conn, "projects") {
        if let Ok(mut stmt) = conn.prepare("SELECT id, name FROM projects") {
            if let Ok(rows) = stmt.query_map([], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            }) {
                for row in rows.flatten() {
                    project_names_by_id.insert(row.0, row.1);
                }
            }
        }
    }
    if table_exists(&conn, "project_roots") {
        if let Ok(mut stmt) = conn.prepare(
            "SELECT pr.path, p.name FROM project_roots pr JOIN projects p ON pr.project_id = p.id",
        ) {
            if let Ok(rows) = stmt.query_map([], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            }) {
                for (path, name) in rows.flatten() {
                    merged_workspace_labels.entry(path).or_insert(name);
                }
            }
        }
    }

    // 2. 加载未读回执表
    let mut unread_threads: HashSet<String> = HashSet::new();
    if table_exists(&conn, "thread_read_receipts") {
        if let Ok(mut stmt) = conn.prepare(
            "SELECT thread_id FROM thread_read_receipts WHERE first_unread_turn IS NOT NULL AND first_unread_turn != ''",
        ) {
            if let Ok(rows) = stmt.query_map([], |r| r.get::<_, String>(0)) {
                for tid in rows.flatten() {
                    unread_threads.insert(tid);
                }
            }
        }
    }

    // 3. 加载 thread_spawn_edges 辅助解析父子代理关系
    let mut spawn_parent_by_child: HashMap<String, String> = HashMap::new();
    if table_exists(&conn, "thread_spawn_edges") {
        if let Ok(mut stmt) =
            conn.prepare("SELECT child_thread_id, parent_thread_id FROM thread_spawn_edges")
        {
            if let Ok(rows) = stmt.query_map([], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            }) {
                for (child, parent) in rows.flatten() {
                    spawn_parent_by_child.insert(child, parent);
                }
            }
        }
    }

    // 4. 查询所有未归档线程（最多取最近 250 条，足以覆盖活跃工作集并保持毫秒级响应）
    let mut stmt = conn.prepare(
        r#"
        SELECT id, rollout_path, updated_at, source, cwd, title, git_branch,
               first_user_message, agent_nickname, agent_role, thread_source,
               preview, name, project_id, attached_thread_parent_id
        FROM threads
        WHERE archived = 0
        ORDER BY updated_at DESC
        LIMIT 250
        "#,
    )?;

    struct RawThread {
        id: String,
        rollout_path: String,
        updated_at: i64,
        source: String,
        cwd: String,
        title: String,
        git_branch: Option<String>,
        first_user_message: Option<String>,
        agent_nickname: Option<String>,
        agent_role: Option<String>,
        thread_source: Option<String>,
        preview: Option<String>,
        name: Option<String>,
        project_id: Option<String>,
        attached_parent_id: Option<String>,
    }

    let rows = stmt.query_map([], |row| {
        Ok(RawThread {
            id: row.get(0)?,
            rollout_path: row.get::<_, Option<String>>(1)?.unwrap_or_default(),
            updated_at: row.get(2)?,
            source: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
            cwd: row.get::<_, Option<String>>(4)?.unwrap_or_default(),
            title: row.get::<_, Option<String>>(5)?.unwrap_or_default(),
            git_branch: row.get(6)?,
            first_user_message: row.get(7)?,
            agent_nickname: row.get(8)?,
            agent_role: row.get(9)?,
            thread_source: row.get(10)?,
            preview: row.get(11)?,
            name: row.get(12)?,
            project_id: row.get(13)?,
            attached_parent_id: row.get(14)?,
        })
    })?;

    let mut top_rows = Vec::new();
    let mut subagents_by_parent: HashMap<String, Vec<SubagentRecord>> = HashMap::new();

    for row in rows {
        let raw = row?;
        // 排除 Router 专属自身线程与内部审核线程
        if router_thread_id == Some(raw.id.as_str()) {
            continue;
        }
        // 排除工作目录精确等于 ~/.codex/router（或 router_cwd）的历代 Router 内部线程，避免泄漏出 `router` 卡片
        if is_router_internal_cwd(&raw.cwd, Some(codex_home), router_cwd) {
            continue;
        }
        let src_lower = raw.source.to_ascii_lowercase();
        let ts_lower = raw
            .thread_source
            .as_deref()
            .unwrap_or("")
            .to_ascii_lowercase();
        if src_lower.contains("chatgpt") || ts_lower == "guardian_review" {
            continue;
        }

        let parent_from_source = extract_subagent_parent_id(&raw.source);
        let parent_id = raw
            .attached_parent_id
            .clone()
            .or(parent_from_source)
            .or_else(|| spawn_parent_by_child.get(&raw.id).cloned());

        let is_subagent = parent_id.is_some()
            || raw.source.trim_start().starts_with("{\"subagent\"")
            || ts_lower == "subagent";

        if is_subagent {
            if let Some(pid) = parent_id {
                let locked = is_local_thread_locked_by_desktop(codex_home, &raw.id);
                // Desktop 停留在已完成的子代理线程上时也会持续持有 flock，不能仅凭 locked 判为运行中
                let sub_open = if !raw.rollout_path.is_empty()
                    && (locked || (now_ts - raw.updated_at).abs() <= 1800)
                {
                    inspect_rollout_tail(Path::new(&raw.rollout_path), now_ts).is_turn_open
                } else {
                    raw.rollout_path.is_empty() && (now_ts - raw.updated_at).abs() <= 45
                };
                let status = if sub_open {
                    "active".to_string()
                } else {
                    "idle".to_string()
                };
                let nickname = raw
                    .agent_nickname
                    .clone()
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or_else(|| raw.id.chars().take(8).collect());
                let preview_text = raw
                    .preview
                    .as_deref()
                    .or(raw.first_user_message.as_deref())
                    .unwrap_or(&raw.title);
                subagents_by_parent.entry(pid.clone()).or_default().push(SubagentRecord {
                    host_id: LOCAL_HOST_ID.to_string(),
                    thread_id: raw.id,
                    parent_thread_id: pid,
                    nickname,
                    role: raw.agent_role,
                    status,
                    last_activity_at: raw.updated_at,
                    preview: truncate_chars(&collapse_whitespace(preview_text), 90),
                });
            }
            continue;
        }

        top_rows.push(raw);
    }

    let mut sessions = Vec::with_capacity(top_rows.len());
    for raw in top_rows {
        let explicit_project = discovery
            .explicit_project_for_thread(LOCAL_HOST_ID, &raw.id)
            .or_else(|| {
                raw.project_id
                    .as_deref()
                    .and_then(|pid| project_names_by_id.get(pid))
                    .map(String::as_str)
            });
        let (project_name, project_host_id, project_source) = infer_project_assignment(
            Some(&raw.cwd),
            &merged_workspace_labels,
            explicit_project,
        );
        let preview = raw
            .preview
            .clone()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| raw.first_user_message.clone())
            .unwrap_or_else(|| raw.title.clone());

        let manual_name = raw
            .name
            .clone()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| {
                if discovery
                    .manually_named_threads
                    .contains(&(LOCAL_HOST_ID.to_string(), raw.id.clone()))
                {
                    Some(raw.title.clone()).filter(|s| !s.trim().is_empty())
                } else {
                    None
                }
            });

        let (display_title, title_source) =
            derive_fallback_title(manual_name.as_deref(), &preview, &raw.id);

        let is_automation = raw.thread_source.as_deref() == Some("automation");
        let has_unread = unread_threads.contains(&raw.id);

        // 仅对近 72 小时内更新或被锁定的线程读取 rollout JSONL 尾部，兼顾实时性与低磁盘开销
        let locked = is_local_thread_locked_by_desktop(codex_home, &raw.id);
        let rollout_facts = if !raw.rollout_path.is_empty()
            && (locked || now_ts.saturating_sub(raw.updated_at) <= 72 * 3600)
        {
            inspect_rollout_tail(Path::new(&raw.rollout_path), now_ts)
        } else {
            RolloutTailFacts::default()
        };

        let last_activity_at = raw.updated_at.max(rollout_facts.last_event_ts.unwrap_or(0));
        // Codex Desktop 打开任意本地线程期间都会持续持有排他 flock（即便回合已 task_complete）。
        // 因此运行态必须以 rollout 生命周期为准；locked 仅用于 Q3 写入保护与排查异常退出残留。
        let status = if rollout_facts.has_hard_error {
            "systemError".to_string()
        } else if rollout_facts.is_turn_open
            && !(raw.source == "vscode" && !locked && now_ts.saturating_sub(last_activity_at) > 120)
        {
            "active".to_string()
        } else {
            "idle".to_string()
        };

        let mut subagents = subagents_by_parent.remove(&raw.id).unwrap_or_default();
        subagents.sort_by(|a, b| b.last_activity_at.cmp(&a.last_activity_at));

        let waiting_since_at = if !rollout_facts.active_flags.is_empty() {
            rollout_facts.waiting_since_at.or(Some(last_activity_at))
        } else {
            None
        };

        sessions.push(SessionRecord {
            host_id: LOCAL_HOST_ID.to_string(),
            host_display_name: "local".to_string(),
            thread_id: raw.id,
            parent_thread_id: None,
            project_name,
            project_source: project_source.to_string(),
            project_host_id,
            project_classify_fp: String::new(),
            name: manual_name,
            display_title,
            title_source,
            preview: truncate_chars(&collapse_whitespace(&preview), 240),
            cwd: if raw.cwd.trim().is_empty() {
                None
            } else {
                Some(raw.cwd)
            },
            git_branch: raw.git_branch,
            rollout_path: if raw.rollout_path.trim().is_empty() {
                None
            } else {
                Some(raw.rollout_path)
            },
            source_kind: raw.source,
            is_automation,
            status,
            active_flags: rollout_facts.active_flags,
            active_turn_id: rollout_facts.active_turn_id,
            latest_turn_id: rollout_facts.latest_turn_id,
            latest_turn_status: rollout_facts.latest_turn_status,
            latest_turn_error: rollout_facts.latest_turn_error,
            has_unread,
            last_activity_at,
            waiting_since_at,
            consecutive_fails: rollout_facts.consecutive_fails,
            last_seen_item_id: None,
            in_progress_detail: rollout_facts.in_progress_detail,
            opening_user_prompt: rollout_facts.opening_user_prompt,
            recent_agent_msgs: rollout_facts.recent_agent_msgs,
            recent_commands: rollout_facts.recent_commands,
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

    debug!(target: "router_local", "本地只读扫描完成: 顶层未归档会话 {} 条", sessions.len());
    Ok(sessions)
}

#[derive(Debug, Clone, Default)]
struct RolloutTailFacts {
    is_turn_open: bool,
    has_hard_error: bool,
    active_flags: Vec<String>,
    waiting_since_at: Option<i64>,
    active_turn_id: Option<String>,
    latest_turn_id: Option<String>,
    latest_turn_status: Option<String>,
    latest_turn_error: Option<Value>,
    consecutive_fails: u32,
    in_progress_detail: Option<String>,
    opening_user_prompt: String,
    recent_agent_msgs: Vec<String>,
    recent_commands: Vec<Value>,
    last_event_ts: Option<i64>,
}

/// Rollout 中识别到的最近一条回合生命周期边界事件。
#[derive(Debug, Clone)]
enum TurnBoundary {
    Open {
        turn_id: Option<String>,
    },
    Closed {
        turn_id: Option<String>,
        status: String,
        error: Option<Value>,
        has_hard_error: bool,
    },
}

/// 从 `event_msg` 的 payload 中提取回合 ID（兼容 `turn_id` 与 `turn_attribution.turn_id`）。
fn extract_event_turn_id(payload: &Value) -> Option<String> {
    payload
        .get("turn_id")
        .and_then(Value::as_str)
        .or_else(|| {
            payload
                .get("turn_attribution")
                .and_then(|v| v.get("turn_id"))
                .and_then(Value::as_str)
        })
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(String::from)
}

/// 解析 `event_msg` 是否构成回合开启或结束边界。
fn parse_turn_boundary_from_event(payload: &Value) -> Option<TurnBoundary> {
    let etype = payload.get("type").and_then(Value::as_str).unwrap_or("");
    let turn_id = extract_event_turn_id(payload);
    match etype {
        "task_started" | "turn_started" => Some(TurnBoundary::Open { turn_id }),
        "task_complete" | "turn_complete" | "turn_completed" => Some(TurnBoundary::Closed {
            turn_id,
            status: "completed".to_string(),
            error: None,
            has_hard_error: false,
        }),
        "turn_aborted" | "error" => {
            let reason = payload
                .get("reason")
                .or_else(|| payload.get("message"))
                .cloned()
                .unwrap_or_else(|| payload.clone());
            let reason_str = reason.to_string().to_ascii_lowercase();
            if !reason_str.contains("interrupt") && !reason_str.contains("cancel") {
                Some(TurnBoundary::Closed {
                    turn_id,
                    status: "failed".to_string(),
                    error: Some(reason),
                    has_hard_error: true,
                })
            } else {
                Some(TurnBoundary::Closed {
                    turn_id,
                    status: "interrupted".to_string(),
                    error: None,
                    has_hard_error: false,
                })
            }
        }
        _ => None,
    }
}

/// 字节切片子串查找（避免引入额外依赖，供大文件回溯快速过滤使用）。
fn bytes_contains(haystack: &[u8], needle: &[u8]) -> bool {
    if needle.is_empty() {
        return true;
    }
    haystack.windows(needle.len()).any(|w| w == needle)
}

/// 判断原始字节行是否可能包含回合生命周期边界事件，跳过无关日志与超大 base64 附件行。
fn line_maybe_turn_boundary(line: &[u8]) -> bool {
    if !bytes_contains(line, b"\"event_msg\"") {
        return false;
    }
    bytes_contains(line, b"task_started")
        || bytes_contains(line, b"turn_started")
        || bytes_contains(line, b"task_complete")
        || bytes_contains(line, b"turn_complete")
        || bytes_contains(line, b"turn_aborted")
        || bytes_contains(line, b"\"error\"")
}

/// 尝试从单行 JSONL 字节切片中解析回合生命周期边界。
fn try_parse_turn_boundary_line(line: &[u8]) -> Option<TurnBoundary> {
    if !line_maybe_turn_boundary(line) {
        return None;
    }
    let val: Value = serde_json::from_slice(line).ok()?;
    if val.get("type").and_then(Value::as_str) != Some("event_msg") {
        return None;
    }
    let payload = val.get("payload")?;
    parse_turn_boundary_from_event(payload)
}

/// 当 96KB 尾部被超大截图或压缩行顶出回合起止事件时，按 512KB 分块向前回溯定位最近一次回合边界。
///
/// 仅在文件近 30 分钟内有写入且尾部缺少边界事件时调用；不含 `event_msg` 的大块会直接跳过，耗时通常在毫秒级。
fn scan_backward_for_turn_boundary(
    file: &mut File,
    mut end_offset: u64,
    initial_carry: &[u8],
) -> Option<TurnBoundary> {
    const CHUNK_BYTES: u64 = 512 * 1024;
    const MAX_SCAN_BYTES: u64 = 64 * 1024 * 1024;
    const MAX_EVENT_LINE_BYTES: usize = 64 * 1024;

    let scan_floor = end_offset.saturating_sub(MAX_SCAN_BYTES);
    let mut carry: Vec<u8> = if initial_carry.len() <= MAX_EVENT_LINE_BYTES {
        initial_carry.to_vec()
    } else {
        Vec::new()
    };
    let mut chunk_buf = Vec::new();

    while end_offset > scan_floor {
        let chunk_start = end_offset.saturating_sub(CHUNK_BYTES).max(scan_floor);
        let to_read = (end_offset - chunk_start) as usize;
        if file.seek(SeekFrom::Start(chunk_start)).is_err() {
            break;
        }
        chunk_buf.resize(to_read, 0);
        if file.read_exact(&mut chunk_buf).is_err() {
            break;
        }

        let first_nl = chunk_buf.iter().position(|&b| b == b'\n');
        if first_nl.is_none() && chunk_start > 0 {
            // 整块处于超大单行（例如 12MB 截图/压缩记录）内部，无需拼接解析
            if chunk_buf.len().saturating_add(carry.len()) <= MAX_EVENT_LINE_BYTES {
                let mut next_carry = Vec::with_capacity(chunk_buf.len() + carry.len());
                next_carry.extend_from_slice(&chunk_buf);
                next_carry.extend_from_slice(&carry);
                carry = next_carry;
            } else {
                carry.clear();
            }
            end_offset = chunk_start;
            continue;
        }

        let (next_carry_slice, complete_region) = if chunk_start > 0 {
            let idx = first_nl.unwrap();
            (&chunk_buf[..idx], &chunk_buf[idx + 1..])
        } else {
            (&[][..], &chunk_buf[..])
        };

        // 先检查本块末尾与上块残段拼合出的完整行
        let last_nl_in_complete = complete_region.iter().rposition(|&b| b == b'\n');
        let (prefix_lines, tail_line) = match last_nl_in_complete {
            Some(idx) => (&complete_region[..idx], &complete_region[idx + 1..]),
            None => (&[][..], complete_region),
        };
        if !tail_line.is_empty() || !carry.is_empty() {
            if tail_line.len().saturating_add(carry.len()) <= MAX_EVENT_LINE_BYTES {
                if carry.is_empty() {
                    if let Some(boundary) = try_parse_turn_boundary_line(tail_line) {
                        return Some(boundary);
                    }
                } else {
                    let mut merged = Vec::with_capacity(tail_line.len() + carry.len());
                    merged.extend_from_slice(tail_line);
                    merged.extend_from_slice(&carry);
                    if let Some(boundary) = try_parse_turn_boundary_line(&merged) {
                        return Some(boundary);
                    }
                }
            }
        }

        // 若完整行区域包含 event_msg，从后向前逐行查找最近的生命周期边界
        if !prefix_lines.is_empty() && bytes_contains(prefix_lines, b"\"event_msg\"") {
            for line in prefix_lines.rsplit(|&b| b == b'\n') {
                if line.len() <= MAX_EVENT_LINE_BYTES {
                    if let Some(boundary) = try_parse_turn_boundary_line(line) {
                        return Some(boundary);
                    }
                }
            }
        }

        if next_carry_slice.len() <= MAX_EVENT_LINE_BYTES {
            carry.clear();
            carry.extend_from_slice(next_carry_slice);
        } else {
            carry.clear();
        }
        end_offset = chunk_start;
    }

    None
}

/// Rollout 尾部解析结果的内存缓存项，以 `(mtime, mtime_nsec, file_len)` 为精确失效键。
#[derive(Debug, Clone)]
struct CachedRolloutTail {
    mtime: i64,
    mtime_nsec: i64,
    file_len: u64,
    /// 仅当 `facts.is_turn_open` 为真时设置过期时刻（45s 或 1800s），避免陈旧未闭合回合在文件无改动时永不过期。
    expires_at: Option<i64>,
    facts: RolloutTailFacts,
}

fn rollout_tail_cache() -> &'static Mutex<HashMap<PathBuf, CachedRolloutTail>> {
    static CACHE: OnceLock<Mutex<HashMap<PathBuf, CachedRolloutTail>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

/// 仅读取 rollout JSONL 尾部最多 96KB，以极低 I/O 提取本地会话最近回合的活动事实态。
///
/// 性能优化：
/// - 先用 `std::fs::metadata` 核对 `(mtime, mtime_nsec, file_len)` 与活跃超时边界，命中缓存时跳过文件打开与 JSON 解析；
/// - 未命中时仅读取尾部 96KB 原始字节，避免 seek 落在中文 UTF-8 字符中间导致解析失败；
/// - 当 96KB 尾部缺少回合起止边界时，对近 30 分钟内有写入的文件执行快速分块回溯。
fn inspect_rollout_tail(path: &Path, now_ts: i64) -> RolloutTailFacts {
    inspect_rollout_tail_with_cache_hit(path, now_ts).0
}

/// 带缓存命中标记的 rollout 尾部解析实现，便于单测直接验证命中与失效行为。
fn inspect_rollout_tail_with_cache_hit(path: &Path, now_ts: i64) -> (RolloutTailFacts, bool) {
    let Ok(meta) = std::fs::metadata(path) else {
        return (RolloutTailFacts::default(), false);
    };
    let mtime = meta.mtime();
    let mtime_nsec = meta.mtime_nsec();
    let file_len = meta.len();

    if let Ok(cache) = rollout_tail_cache().lock() {
        if let Some(entry) = cache.get(path) {
            let not_expired = entry.expires_at.is_none_or(|exp| now_ts <= exp);
            if entry.mtime == mtime
                && entry.mtime_nsec == mtime_nsec
                && entry.file_len == file_len
                && not_expired
            {
                return (entry.facts.clone(), true);
            }
        }
    }

    let mut facts = RolloutTailFacts::default();
    if mtime > 0 {
        facts.last_event_ts = Some(mtime);
    }
    let Ok(mut file) = File::open(path) else {
        return (facts, false);
    };
    // 提升至 256KB，确保包含 15,000~20,000 字中文分析报告的末条回复及其上下文事件完整落入尾部窗口
    const TAIL_BYTES: u64 = 256 * 1024;
    let tail_start = file_len.saturating_sub(TAIL_BYTES);
    if tail_start > 0 {
        let _ = file.seek(SeekFrom::Start(tail_start));
    }
    let mut raw_buf = Vec::new();
    if file.read_to_end(&mut raw_buf).is_err() {
        return (facts, false);
    }

    // 若 seek 落在半行中，把首段残行留给向前回溯拼接，后续完整行再按 UTF-8 解析
    let (skipped_prefix, complete_tail) = if tail_start > 0 {
        match raw_buf.iter().position(|&b| b == b'\n') {
            Some(idx) => (&raw_buf[..idx], &raw_buf[idx + 1..]),
            None => (&raw_buf[..], &[][..]),
        }
    } else {
        (&[][..], &raw_buf[..])
    };

    let mut turn_boundary: Option<TurnBoundary> = None;
    let mut waiting_approval = false;
    let mut waiting_input = false;
    // 先原样收集正序助手回复，遍历结束后再统一相邻去重、旧条轻量截断、末条保留全文
    let mut raw_agent_msgs: Vec<String> = Vec::new();

    for line_bytes in complete_tail.split(|&b| b == b'\n') {
        if line_bytes.is_empty() {
            continue;
        }
        let Ok(val) = serde_json::from_slice::<Value>(line_bytes) else {
            continue;
        };
        let rec_type = val.get("type").and_then(Value::as_str).unwrap_or("");
        let payload = val.get("payload").unwrap_or(&Value::Null);

        if rec_type == "turn_context" || rec_type == "token_usage_record" {
            if let Some(tid) = extract_event_turn_id(payload) {
                facts.latest_turn_id = Some(tid);
            }
        } else if rec_type == "event_msg" {
            if let Some(tid) = extract_event_turn_id(payload) {
                facts.latest_turn_id = Some(tid);
            }
            if let Some(boundary) = parse_turn_boundary_from_event(payload) {
                waiting_approval = false;
                waiting_input = false;
                turn_boundary = Some(boundary);
                continue;
            }
            let etype = payload.get("type").and_then(Value::as_str).unwrap_or("");
            match etype {
                "exec_approval_request" | "apply_patch_approval_request" => {
                    waiting_approval = true;
                    facts.waiting_since_at = Some(mtime.max(0));
                }
                "request_user_input" => {
                    waiting_input = true;
                    facts.waiting_since_at = Some(mtime.max(0));
                }
                "user_message" => {
                    waiting_input = false;
                    if let Some(msg) = payload.get("message").and_then(Value::as_str) {
                        let clean = collapse_whitespace(msg);
                        if !clean.is_empty() {
                            facts.opening_user_prompt =
                                truncate_chars(&clean, LATEST_USER_PROMPT_MAX_CHARS);
                        }
                    }
                }
                "agent_message" => {
                    waiting_approval = false;
                    waiting_input = false;
                    if let Some(msg) = payload.get("message").and_then(Value::as_str) {
                        if !msg.trim().is_empty() {
                            raw_agent_msgs.push(msg.to_string());
                        }
                    }
                }
                "item_completed" => {
                    waiting_approval = false;
                    waiting_input = false;
                }
                "exec_command_end" => {
                    waiting_approval = false;
                    waiting_input = false;
                    let exit_code = payload.get("exit_code").and_then(Value::as_i64).unwrap_or(0);
                    if exit_code != 0 {
                        facts.consecutive_fails = facts.consecutive_fails.saturating_add(1);
                    } else {
                        facts.consecutive_fails = 0;
                    }
                    let cmd = payload
                        .get("command")
                        .and_then(Value::as_str)
                        .unwrap_or("command");
                    facts.recent_commands.push(serde_json::json!({
                        "command": truncate_chars(cmd, 120),
                        "exit_code": exit_code,
                    }));
                    if facts.recent_commands.len() > 8 {
                        facts.recent_commands.remove(0);
                    }
                }
                _ => {}
            }
        } else if rec_type == "response_item" {
            let item_type = payload.get("type").and_then(Value::as_str).unwrap_or("");
            let role = payload.get("role").and_then(Value::as_str).unwrap_or("");
            if item_type == "function_call_output" {
                waiting_approval = false;
                waiting_input = false;
            }
            if item_type == "message" && role == "assistant" {
                waiting_approval = false;
                waiting_input = false;
                if let Some(text) = extract_response_item_text(payload) {
                    if !text.trim().is_empty() {
                        raw_agent_msgs.push(text);
                    }
                }
            } else if item_type == "message" && role == "user" {
                if let Some(text) = extract_response_item_text(payload) {
                    let clean = collapse_whitespace(&text);
                    if !clean.is_empty() && !clean.starts_with("<environment_context>") {
                        facts.opening_user_prompt =
                            truncate_chars(&clean, LATEST_USER_PROMPT_MAX_CHARS);
                    }
                }
            }
        }
    }
    facts.recent_agent_msgs = format_recent_agent_messages(&raw_agent_msgs, 6);

    // 当 256KB 尾部未见回合起止边界且文件近 30 分钟内有写入时，向前回溯定位最近边界
    if turn_boundary.is_none() && tail_start > 0 && now_ts.saturating_sub(mtime) <= 1800 {
        turn_boundary = scan_backward_for_turn_boundary(&mut file, tail_start, skipped_prefix);
    }

    // 如果 rollout 尾部显示回合未闭合，但文件超过 30 分钟无修改，大概率是历史进程异常退出残留，不误判运行中
    let mut cache_expires_at: Option<i64> = None;
    match turn_boundary {
        Some(TurnBoundary::Open { turn_id }) => {
            if facts.latest_turn_id.is_none() {
                facts.latest_turn_id = turn_id.clone();
            }
            let fresh = now_ts.saturating_sub(mtime) <= 1800;
            facts.is_turn_open = fresh;
            facts.has_hard_error = false;
            facts.latest_turn_error = None;
            if fresh {
                facts.active_turn_id = turn_id.or_else(|| facts.latest_turn_id.clone());
                facts.latest_turn_status = Some("inProgress".to_string());
                cache_expires_at = Some(mtime.saturating_add(1800));
            }
        }
        Some(TurnBoundary::Closed {
            turn_id,
            status,
            error,
            has_hard_error,
        }) => {
            if facts.latest_turn_id.is_none() {
                facts.latest_turn_id = turn_id;
            }
            facts.is_turn_open = false;
            facts.active_turn_id = None;
            facts.latest_turn_status = Some(status);
            facts.latest_turn_error = error;
            facts.has_hard_error = has_hard_error;
            facts.in_progress_detail = None;
        }
        None => {
            // 未找到明确回合边界时，仅在 45 秒内刚写入且已观测到 turn_id 时保守视作活跃，避免陈旧文件误报 silent_hang
            facts.is_turn_open =
                facts.latest_turn_id.is_some() && now_ts.saturating_sub(mtime) <= 45;
            if facts.is_turn_open {
                facts.active_turn_id = facts.latest_turn_id.clone();
                facts.latest_turn_status = Some("inProgress".to_string());
                cache_expires_at = Some(mtime.saturating_add(45));
            }
        }
    }
    if facts.is_turn_open {
        if waiting_approval {
            facts.active_flags.push("waitingOnApproval".to_string());
        }
        if waiting_input {
            facts.active_flags.push("waitingOnUserInput".to_string());
        }
    }
    if let Ok(mut cache) = rollout_tail_cache().lock() {
        if cache.len() >= 512 {
            cache.clear();
        }
        cache.insert(
            path.to_path_buf(),
            CachedRolloutTail {
                mtime,
                mtime_nsec,
                file_len,
                expires_at: cache_expires_at,
                facts: facts.clone(),
            },
        );
    }

    (facts, false)
}

fn extract_response_item_text(payload: &Value) -> Option<String> {
    let content = payload.get("content")?.as_array()?;
    let mut parts = Vec::new();
    for item in content {
        if let Some(text) = item.get("text").and_then(Value::as_str) {
            if !text.trim().is_empty() {
                parts.push(text.trim());
            }
        }
    }
    if parts.is_empty() {
        None
    } else {
        Some(parts.join("\n"))
    }
}

fn extract_subagent_parent_id(source_raw: &str) -> Option<String> {
    if !source_raw.trim_start().starts_with('{') {
        return None;
    }
    let val: Value = serde_json::from_str(source_raw).ok()?;
    val.get("subagent")?
        .get("thread_spawn")?
        .get("parent_thread_id")?
        .as_str()
        .map(String::from)
}

fn table_exists(conn: &Connection, table: &str) -> bool {
    conn.query_row(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1",
        [table],
        |_| Ok(()),
    )
    .is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_extract_subagent_parent_id() {
        let raw = r#"{"subagent":{"thread_spawn":{"parent_thread_id":"parent-xyz","depth":1}}}"#;
        assert_eq!(
            extract_subagent_parent_id(raw).as_deref(),
            Some("parent-xyz")
        );
        assert_eq!(extract_subagent_parent_id("vscode"), None);
    }

    #[test]
    fn test_read_local_sessions_uses_global_project_assignments() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "codex-router-local-adapter-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();

        let global_db = tmp_dir.join(".codex-global-state.sqlite");
        let conn = Connection::open(&global_db).unwrap();
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)", [])
            .unwrap();
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?1, ?2)",
            [
                "local-projects",
                r#"{"proj-1":{"id":"proj-1","name":"核心提效项目","rootPaths":["/tmp/workspace/agent"]}}"#,
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?1, ?2)",
            [
                "thread-project-assignments",
                r#"{"tid-local-1":{"projectKind":"local","projectId":"proj-1"}}"#,
            ],
        )
        .unwrap();
        drop(conn);

        let state_db = tmp_dir.join("state_5.sqlite");
        let sconn = Connection::open(&state_db).unwrap();
        sconn
            .execute(
                "CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    rollout_path TEXT,
                    updated_at INTEGER,
                    source TEXT,
                    cwd TEXT,
                    title TEXT,
                    git_branch TEXT,
                    first_user_message TEXT,
                    agent_nickname TEXT,
                    agent_role TEXT,
                    thread_source TEXT,
                    preview TEXT,
                    name TEXT,
                    project_id TEXT,
                    attached_thread_parent_id TEXT,
                    archived INTEGER DEFAULT 0
                )",
                [],
            )
            .unwrap();
        sconn
            .execute(
                "INSERT INTO threads (id, updated_at, source, cwd, title, preview, archived)
                 VALUES ('tid-local-1', 1700000000, 'vscode', '/tmp/other/agent', '测试', '测试预览', 0)",
                [],
            )
            .unwrap();
        drop(sconn);

        let discovery = read_desktop_global_discovery(&tmp_dir).unwrap();
        let sessions = read_local_sessions(&tmp_dir, &discovery, None, None, 1_700_000_010).unwrap();
        let _ = std::fs::remove_dir_all(&tmp_dir);
        assert_eq!(sessions.len(), 1);
        assert_eq!(sessions[0].project_name, "核心提效项目");
    }

    #[test]
    fn test_read_desktop_global_discovery_parses_remote_projects_and_assignments() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "codex-router-remote-discovery-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();

        let global_db = tmp_dir.join(".codex-global-state.sqlite");
        let conn = Connection::open(&global_db).unwrap();
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)", [])
            .unwrap();
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?1, ?2)",
            [
                "local-projects",
                r#"{"local-011f":{"id":"local-011f","name":"记账","rootPaths":["/Users/demo/ledger"]}}"#,
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?1, ?2)",
            [
                "remote-projects",
                r#"[
                    {"hostId":"remote-ssh-discovered:devbox","id":"proj-agent","label":"RuntimeAgent提效和优化","remotePath":"/data00/home/lizeyan.42/agent"},
                    {"hostId":"remote-ssh-discovered:devbox","id":"proj-bb","label":"ByteBrain Platform","remotePath":"/home/lizeyan.42/bytebrain_platform"}
                ]"#,
            ],
        )
        .unwrap();
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?1, ?2)",
            [
                "thread-project-assignments",
                r#"{
                    "tid-local-1":{"projectKind":"local","projectId":"local-011f"},
                    "tid-remote-1":{"projectKind":"remote","projectId":"proj-agent","hostId":"remote-ssh-discovered:devbox"}
                }"#,
            ],
        )
        .unwrap();
        drop(conn);

        let discovery = read_desktop_global_discovery(&tmp_dir).unwrap();
        let _ = std::fs::remove_dir_all(&tmp_dir);

        let devbox_id = "remote-ssh-discovered:devbox";
        assert_eq!(
            discovery.explicit_project_for_thread(devbox_id, "tid-remote-1"),
            Some("RuntimeAgent提效和优化")
        );
        let labels = discovery.workspace_labels_for_host(devbox_id);
        assert_eq!(
            router_core::rules::infer_project_name(Some("/data00/home/lizeyan.42/agent"), &labels, None),
            "RuntimeAgent提效和优化"
        );
        assert_eq!(
            router_core::rules::infer_project_name(
                Some("/data00/home/lizeyan.42/bytebrain_platform"),
                &labels,
                None
            ),
            "ByteBrain Platform"
        );
        // 验证 desktop_project_id 透出：支持显式绑定、根路径匹配（含 /data00/home 软链互换）与项目名兜底
        assert_eq!(
            discovery.desktop_project_id_for_project(LOCAL_HOST_ID, "记账"),
            Some("local-011f")
        );
        assert_eq!(
            discovery.desktop_project_id_for_session(
                LOCAL_HOST_ID,
                "tid-local-1",
                "其他名字",
                None
            ),
            Some("local-011f")
        );
        assert_eq!(
            discovery.desktop_project_id_for_session(
                devbox_id,
                "tid-remote-1",
                "RuntimeAgent提效和优化",
                None
            ),
            Some("proj-agent")
        );
        assert_eq!(
            discovery.desktop_project_id_for_session(
                devbox_id,
                "tid-unknown",
                "未知",
                Some("/data00/home/lizeyan.42/bytebrain_platform/subdir")
            ),
            Some("proj-bb")
        );
        assert_eq!(
            discovery.desktop_project_id_for_project(devbox_id, "ByteBrain Platform"),
            Some("proj-bb")
        );
    }

    #[test]
    fn test_read_codex_model_discovery_parses_config_and_catalog() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "codex-router-model-discovery-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();

        let catalog_path = tmp_dir.join("models.json");
        std::fs::write(
            &catalog_path,
            r#"{
                "models": [
                    {"slug": "hidden-model", "display_name": "Hidden", "visibility": "hide", "priority": 1},
                    {"slug": "auto/deepseek-v4.1-flash", "display_name": "DeepSeek Flash", "visibility": "list", "priority": 4},
                    {"slug": "group/gemini-4-neon", "display_name": "Gemini 4 Neon", "visibility": "list", "priority": 2}
                ]
            }"#,
        )
        .unwrap();

        let config_path = tmp_dir.join("config.toml");
        std::fs::write(
            &config_path,
            format!(
                "openai_base_url = \"http://127.0.0.1:3425/backend-api/codex\" # gateway\nmodel = \"group/gemini-4-neon\"\nmodel_catalog_json = \"{}\"\n\n[model_providers.azure]\nmodel = \"should-be-ignored\"\n",
                catalog_path.display()
            ),
        )
        .unwrap();

        let discovery = read_codex_model_discovery(&tmp_dir);
        let _ = std::fs::remove_dir_all(&tmp_dir);

        assert_eq!(discovery.default_model.as_deref(), Some("group/gemini-4-neon"));
        assert_eq!(discovery.provider_label, "Codex 默认配置 (127.0.0.1:3425)");
        assert_eq!(discovery.available_models.len(), 2);
        assert_eq!(discovery.available_models[0].slug, "group/gemini-4-neon");
        assert_eq!(discovery.available_models[0].display_name, "Gemini 4 Neon");
        assert_eq!(discovery.available_models[1].slug, "auto/deepseek-v4.1-flash");
    }

    #[cfg(unix)]
    #[test]
    fn test_locked_idle_local_thread_does_not_false_positive_active_or_silent_hang() {
        use std::os::unix::io::AsRawFd;

        let tmp_dir = std::env::temp_dir().join(format!(
            "codex-router-locked-idle-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let lock_dir = tmp_dir.join("thread-writer-locks");
        std::fs::create_dir_all(&lock_dir).unwrap();

        // 写入已正常闭合（task_complete）的 rollout 文件，模拟 Desktop 仍停留在已完成线程的场景
        let rollout_path = tmp_dir.join("rollout-locked-idle.jsonl");
        std::fs::write(
            &rollout_path,
            concat!(
                r#"{"type":"event_msg","payload":{"type":"task_started","turn_id":"turn-1"}}"#,
                "\n",
                r#"{"type":"event_msg","payload":{"type":"agent_message","message":"已完成全部修改。"}}"#,
                "\n",
                r#"{"type":"event_msg","payload":{"type":"task_complete","turn_id":"turn-1"}}"#,
                "\n"
            ),
        )
        .unwrap();

        // 模拟 Codex Desktop 在线程打开期间持续持有排他 flock
        let lock_file_path = lock_dir.join("tid-locked-idle.lock");
        let lock_file = File::create(&lock_file_path).unwrap();
        const LOCK_EX: i32 = 2;
        let rc = unsafe { libc_flock(lock_file.as_raw_fd(), LOCK_EX | LOCK_NB) };
        assert_eq!(rc, 0, "测试应成功持有排他 flock");
        assert!(
            is_local_thread_locked_by_desktop(&tmp_dir, "tid-locked-idle"),
            "前提条件：Desktop 锁定探测必须返回 true"
        );

        let state_db = tmp_dir.join("state_5.sqlite");
        let sconn = Connection::open(&state_db).unwrap();
        sconn
            .execute(
                "CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    rollout_path TEXT,
                    updated_at INTEGER,
                    source TEXT,
                    cwd TEXT,
                    title TEXT,
                    git_branch TEXT,
                    first_user_message TEXT,
                    agent_nickname TEXT,
                    agent_role TEXT,
                    thread_source TEXT,
                    preview TEXT,
                    name TEXT,
                    project_id TEXT,
                    attached_thread_parent_id TEXT,
                    archived INTEGER DEFAULT 0
                )",
                [],
            )
            .unwrap();
        let now_ts = rollout_path.metadata().unwrap().mtime() + 17 * 60;
        sconn
            .execute(
                "INSERT INTO threads (id, rollout_path, updated_at, source, cwd, title, preview, archived)
                 VALUES (?1, ?2, ?3, 'vscode', '/tmp/workspace', 'superagent', 'superagent', 0)",
                rusqlite::params![
                    "tid-locked-idle",
                    rollout_path.to_string_lossy().to_string(),
                    now_ts - 17 * 60
                ],
            )
            .unwrap();
        drop(sconn);

        let discovery = DesktopGlobalDiscovery::default();
        let sessions = read_local_sessions(&tmp_dir, &discovery, None, None, now_ts).unwrap();
        drop(lock_file);
        let _ = std::fs::remove_dir_all(&tmp_dir);

        assert_eq!(sessions.len(), 1);
        assert_eq!(
            sessions[0].status, "idle",
            "已 task_complete 的本地线程即使仍被 Desktop 持有锁也不应被判为 active"
        );
        assert!(sessions[0].active_turn_id.is_none());
    }

    #[test]
    fn test_read_local_sessions_skips_router_cwd_and_marks_unattached() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "codex-router-filter-cwd-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();
        let router_dir = tmp_dir.join("router");
        let worktree_dir = router_dir.join("worktrees/wt-1/volc-tsa");
        let state_db = tmp_dir.join("state_5.sqlite");
        let sconn = Connection::open(&state_db).unwrap();
        sconn
            .execute_batch(
                "CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    source TEXT,
                    cwd TEXT,
                    rollout_path TEXT,
                    updated_at INTEGER,
                    archived INTEGER DEFAULT 0,
                    git_branch TEXT,
                    first_user_message TEXT,
                    agent_nickname TEXT,
                    agent_role TEXT,
                    thread_source TEXT,
                    preview TEXT,
                    name TEXT,
                    project_id TEXT,
                    attached_thread_parent_id TEXT
                );",
            )
            .unwrap();
        sconn
            .execute(
                "INSERT INTO threads (id, title, source, cwd, rollout_path, updated_at, archived)
                 VALUES (?1, '旧版 router 线程', 'vscode', ?2, '', 1700000001, 0),
                        (?3, 'router 派发 worktree 任务', 'vscode', ?4, '', 1700000002, 0),
                        (?5, '随手调研任务', 'vscode', '/Users/tester/Documents/Codex/2026-12-28/ad-hoc', '', 1700000003, 0)",
                rusqlite::params![
                    "t-router-internal",
                    router_dir.to_string_lossy().to_string(),
                    "t-worktree",
                    worktree_dir.to_string_lossy().to_string(),
                    "t-unattached",
                ],
            )
            .unwrap();
        drop(sconn);

        let discovery = DesktopGlobalDiscovery::default();
        let sessions = read_local_sessions(
            &tmp_dir,
            &discovery,
            None,
            Some(&router_dir),
            1_700_000_010,
        )
        .unwrap();
        let _ = std::fs::remove_dir_all(&tmp_dir);

        assert_eq!(sessions.len(), 2);
        assert!(sessions.iter().all(|s| s.thread_id != "t-router-internal"));
        let wt = sessions.iter().find(|s| s.thread_id == "t-worktree").unwrap();
        assert_eq!(wt.project_name, "volc-tsa");
        assert_eq!(wt.project_source, "desktop");
        let unattached = sessions.iter().find(|s| s.thread_id == "t-unattached").unwrap();
        assert_eq!(
            unattached.project_name,
            router_core::config::OTHER_TASKS_PROJECT_NAME
        );
        assert_eq!(unattached.project_source, "unattached");
        assert_eq!(
            unattached.project_host_id.as_deref(),
            Some(router_core::config::CROSS_HOST_GROUP_ID)
        );
    }

    #[test]
    fn test_rollout_tail_finds_open_turn_across_large_image_attachment_line() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "codex-router-large-rollout-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();

        let rollout_path = tmp_dir.join("rollout-large-image.jsonl");
        // 构造单行 > 1.2MB 的图片消息，把 task_started 顶出 96KB 尾部窗口
        let big_payload = "A".repeat(1_200_000);
        let content = format!(
            "{}\n{}\n{}\n",
            r#"{"type":"event_msg","payload":{"type":"task_started","turn_id":"turn-big-1"}}"#,
            format!(
                r#"{{"type":"response_item","payload":{{"type":"message","role":"user","content":[{{"type":"input_image","image_url":"data:image/png;base64,{big_payload}"}}]}}}}"#
            ),
            r#"{"type":"event_msg","payload":{"type":"item_completed","turn_id":"turn-big-1"}}"#
        );
        std::fs::write(&rollout_path, content).unwrap();

        let mtime = rollout_path.metadata().unwrap().mtime();
        let facts = inspect_rollout_tail(&rollout_path, mtime + 10);
        let _ = std::fs::remove_dir_all(&tmp_dir);

        assert!(
            facts.is_turn_open,
            "task_started 被超大图片行顶出 96KB 尾部时，回溯扫描仍应识别当前回合进行中"
        );
        assert_eq!(facts.active_turn_id.as_deref(), Some("turn-big-1"));
        assert_eq!(facts.latest_turn_id.as_deref(), Some("turn-big-1"));
        assert_eq!(facts.latest_turn_status.as_deref(), Some("inProgress"));
    }

    #[test]
    fn test_inspect_rollout_tail_cache_hit_and_invalidation() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "codex-router-rollout-cache-test-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();
        let rollout_path = tmp_dir.join("rollout-cache.jsonl");
        std::fs::write(
            &rollout_path,
            "{\"type\":\"event_msg\",\"payload\":{\"type\":\"task_started\",\"turn_id\":\"t-1\"}}\n",
        )
        .unwrap();

        let mtime = rollout_path.metadata().unwrap().mtime();
        let (f1, hit1) = inspect_rollout_tail_with_cache_hit(&rollout_path, mtime + 5);
        assert!(!hit1);
        assert!(f1.is_turn_open);

        // 文件未变更且未超期：应命中缓存
        let (f2, hit2) = inspect_rollout_tail_with_cache_hit(&rollout_path, mtime + 10);
        assert!(hit2);
        assert!(f2.is_turn_open);

        // 超过 1800s 活跃窗口后缓存自动失效并重新判定为非活跃
        let (f_expired, hit_expired) =
            inspect_rollout_tail_with_cache_hit(&rollout_path, mtime + 1900);
        assert!(!hit_expired);
        assert!(!f_expired.is_turn_open);

        // 追加 task_complete 后 file_len 变化：立即失效并解析最新闭合态
        use std::io::Write;
        let mut f = std::fs::OpenOptions::new()
            .append(true)
            .open(&rollout_path)
            .unwrap();
        writeln!(
            f,
            "{{\"type\":\"event_msg\",\"payload\":{{\"type\":\"task_complete\",\"turn_id\":\"t-1\"}}}}"
        )
        .unwrap();
        drop(f);

        let mtime2 = rollout_path.metadata().unwrap().mtime();
        let (f3, hit3) = inspect_rollout_tail_with_cache_hit(&rollout_path, mtime2 + 5);
        assert!(!hit3);
        assert!(!f3.is_turn_open);
        assert_eq!(f3.latest_turn_status.as_deref(), Some("completed"));

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    /// 复现末条长助手回复被 360 字硬截断的问题：验证末条保留全文与 Markdown 结构且相邻重复去重，历史回复轻量截断。
    #[test]
    fn test_rollout_tail_preserves_full_latest_agent_reply_and_dedups() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "codex_router_full_latest_{}",
            uuid::Uuid::new_v4()
        ));
        std::fs::create_dir_all(&tmp_dir).unwrap();
        let rollout_path = tmp_dir.join("rollout-long.jsonl");

        let old_reply = format!("历史步骤说明：{}", "旧信息".repeat(200));
        let long_latest_reply = format!(
            "## ΔNLL 评测分析\n\n| 指标 | 基线 | 新版 |\n| --- | --- | --- |\n| NLL | 1.21 | 1.08 |\n\n{}\n\n结论：σ 估计存在明显不对称缺陷，请确认是否先修复评测协议再重跑？",
            "详细对比证据段落。".repeat(80)
        );
        let long_user_prompt = format!("请分析 ΔNLL 评测协议：{}", "背景约束".repeat(160));
        let lines = vec![
            serde_json::json!({
                "type": "event_msg",
                "payload": { "type": "user_message", "message": long_user_prompt }
            }),
            serde_json::json!({
                "type": "event_msg",
                "payload": { "type": "agent_message", "message": old_reply }
            }),
            serde_json::json!({
                "type": "event_msg",
                "payload": { "type": "agent_message", "message": long_latest_reply }
            }),
            serde_json::json!({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{ "type": "output_text", "text": long_latest_reply }]
                }
            }),
            serde_json::json!({
                "type": "event_msg",
                "payload": { "type": "task_complete", "turn_id": "t-long" }
            }),
        ];
        let content = lines
            .into_iter()
            .map(|v| serde_json::to_string(&v).unwrap())
            .collect::<Vec<_>>()
            .join("\n")
            + "\n";
        std::fs::write(&rollout_path, content).unwrap();
        let mtime = rollout_path.metadata().unwrap().mtime();

        let (facts, _) = inspect_rollout_tail_with_cache_hit(&rollout_path, mtime + 5);
        assert_eq!(facts.recent_agent_msgs.len(), 2, "重复的末条回复应去重");
        assert!(
            facts.recent_agent_msgs[0].chars().count() <= 405,
            "较早的历史回复应保持轻量截断"
        );
        let latest = facts.recent_agent_msgs.last().unwrap();
        assert!(
            latest.contains("## ΔNLL 评测分析\n\n| 指标 | 基线 | 新版 |"),
            "末条回复应保留 Markdown 换行结构"
        );
        assert!(
            latest.contains("请确认是否先修复评测协议再重跑？"),
            "末条回复末尾结论与追问不得被截断"
        );
        assert!(
            facts.opening_user_prompt.chars().count() > 500,
            "最新用户提示词应放宽到 2000 字"
        );

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}
