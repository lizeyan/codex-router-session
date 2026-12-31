//! Router Daemon 与 macOS App 共享配置定义。
//!
//! 集中维护路径、阈值、防抖窗口、静默时段及轻量/主模型配置，确保前后端语义口径一致。

use serde::{Deserialize, Serialize};
use std::env;
use std::path::PathBuf;

/// 默认本地宿主标识。
pub const LOCAL_HOST_ID: &str = "local";
/// 历史无项目会话旧称（仅保留用于数据库迁移与旧测试兼容）。
pub const TEMP_PROJECT_NAME: &str = "临时会话";
/// 跨宿主聚合专题或兜底卡片使用的虚拟分组宿主标识（绝不作为真实派发/跳转宿主）。
pub const CROSS_HOST_GROUP_ID: &str = "multi";
/// 一次性独立杂项会话统一归入的底部兜底分组名（对齐 GLOSSARY.md）。
pub const OTHER_TASKS_PROJECT_NAME: &str = "其他事项";
/// 历史轻量摘要模型常量（保留导出供旧测试与设置兼容；现默认均跟随本机 Codex 主模型）。
pub const DEFAULT_SUMMARY_MODEL: &str = "auto/deepseek-v4.1-flash";

/// Router 全局运行配置。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RouterConfig {
    /// 本地 SQLite WAL 状态库路径（默认 `~/.codex/router/state.sqlite`）。
    pub db_path: PathBuf,
    /// Router 专属工作目录（用于隔离 Router Thread 的上下文与 worktree 根目录）。
    pub router_cwd: PathBuf,
    /// 本地 Unix Domain Socket IPC 路径（供 `codex-router-cli mcp` 直连运行中 Daemon 执行卡片回调）。
    pub ipc_socket_path: PathBuf,
    /// 本机 `~/.codex` 根目录路径（用于读取 Desktop 状态库与会话 rollout 日志）。
    pub codex_home: PathBuf,
    /// 远端与本地只读兜底对账周期（秒）。
    pub reconcile_interval_secs: u64,
    /// 长任务周期性 Living Summary 心跳间隔（秒）。
    pub summary_heartbeat_secs: u64,
    /// 高优会话摘要心跳间隔（秒）。
    pub high_priority_summary_heartbeat_secs: u64,
    /// 项目级压缩汇总（Project Digest）事件驱动防抖合并窗口（秒，默认 60s）。
    pub project_digest_debounce_secs: u64,
    /// 项目级压缩汇总聚焦的活跃时间窗口（秒，默认 72 小时，与首页「最近活跃」口径一致）。
    pub project_digest_window_secs: u64,
    /// 普通会话实时阻塞（审批/用户输入）超时阈值（秒，默认 5 分钟）。
    pub approval_timeout_secs: u64,
    /// 高优会话实时阻塞超时阈值（秒，默认 2 分钟）。
    pub high_priority_approval_timeout_secs: u64,
    /// 普通会话无输出静默卡滞阈值（秒，默认 10 分钟）。
    pub silent_hang_secs: u64,
    /// 高优会话无输出静默卡滞阈值（秒，默认 5 分钟）。
    pub high_priority_silent_hang_secs: u64,
    /// 连续工具/命令失败判定为重试死循环的阈值（默认 6 次）。
    pub retry_loop_threshold: u32,
    /// 同类异常通知冷却去重窗口（秒，默认 15 分钟）。
    pub alert_cooldown_secs: u64,
    /// 专属 Router 对话使用的模型名；`None` 表示继承本机 `~/.codex/config.toml` 默认主模型与 Provider。
    pub router_chat_model: Option<String>,
    /// 专属 Router 对话推理档位（默认 `low`，避免继承 `config.toml` 的 `max` 档导致慢响应和超时）。
    pub router_chat_effort: String,
    /// 项目级压缩汇总（Project Digest）使用的模型名；`None` 表示继承本机 `~/.codex/config.toml` 默认模型与 Provider。
    pub project_digest_model: Option<String>,
    /// 项目级压缩汇总推理档位（默认 `low`）。
    pub project_digest_effort: String,
    /// 单会话 Living Summary 使用的模型名；`None` 表示继承本机 `~/.codex/config.toml` 默认模型与 Provider。
    pub summary_model: Option<String>,
    /// 单会话 Living Summary 推理档位（默认 `low`）。
    pub summary_effort: String,
    /// 是否启用后台 LLM 摘要与项目汇总（离线单测可关闭）。
    pub enable_llm: bool,
    /// 是否启用四级自动恢复（默认开启）。
    pub enable_auto_recovery: bool,
    /// 同类可恢复错误最大连续自动尝试次数（默认 2 次，第 3 次失败升级为待处理红标）。
    pub auto_recovery_max_attempts: u32,
    /// 自动恢复退避等待秒数（默认 8 秒）。
    pub auto_recovery_backoff_secs: u64,
    /// 是否启用「已读未续」滞留跟进提醒。
    pub enable_followup_reminders: bool,
    /// 普通会话已读未续首次提醒阈值（秒，默认 30 分钟）。
    pub read_idle_secs: u64,
    /// 普通会话已读未续最大提醒次数（默认 5 次）。
    pub read_idle_max_reminders: u32,
    /// 普通会话已读未续第 2~5 次阶梯退避间隔（秒）：+2h / +6h / +24h / +48h。
    pub read_idle_repeat_backoffs: Vec<u64>,
    /// 高优会话已读未续首次提醒阈值（秒，默认 10 分钟）。
    pub high_priority_read_idle_secs: u64,
    /// 高优会话已读未续最大提醒次数（默认 5 次）。
    pub high_priority_read_idle_max_reminders: u32,
    /// 高优会话已读未续阶梯退避间隔（秒）：+20m / +40m / +1h / +2h。
    pub high_priority_read_idle_repeat_backoffs: Vec<u64>,
    /// 本地时区夜间静默窗口 `[start_hour, end_hour)`（默认 23:00–09:00）；
    /// 按产品拍板，本应用只发常规通知，所有系统通知与定时 TODO 扫描均遵守静默窗口。
    pub quiet_hours: Option<(u8, u8)>,
    /// 高优二阶段语义精判模型（`None` 表示继承本机 Codex 默认主模型）。
    pub priority_match_model: Option<String>,
    /// 高优二阶段语义精判推理档位（默认 `low`）。
    pub priority_match_effort: String,
    /// 高优宽召回近期兜底窗口（秒，默认 72 小时）。
    pub priority_match_recent_fallback_secs: u64,
    /// 高优单次召回上限（默认 35 条）。
    pub priority_match_max_candidates: usize,
    /// 高优低频深度 TODO 扫描模型（`None` 表示继承本机 Codex 默认主模型）。
    pub priority_todo_scan_model: Option<String>,
    /// 高优低频深度 TODO 扫描推理档位（默认 `low`）。
    pub priority_todo_scan_effort: String,
    /// 高优低频深度 TODO 扫描周期（秒，默认 6 小时）。
    pub priority_todo_scan_interval_secs: u64,
    /// 刚完成未满该保护窗的热会话仅用于 TODO 自动销项，绝不提炼新 TODO（默认 30 分钟）。
    pub priority_todo_session_settle_secs: u64,
    /// 高优精力转移淡出闲置阈值（秒，默认 3 天）。
    pub priority_fadeout_shift_idle_secs: u64,
    /// 高优无活动默认基线淡出阈值（秒，默认 7 天）。
    pub priority_fadeout_default_idle_secs: u64,
    /// 高优淡出连续消抖观察窗（秒，默认 12 小时）。
    pub priority_fadeout_debounce_secs: u64,
    /// 用户点击「保持高优」后的淡出冷却期（秒，默认 7 天）。
    pub priority_fadeout_cooldown_secs: u64,
    /// 判定精力转向其他项目所需的最少其他活跃会话数（默认 2 个）。
    pub priority_fadeout_other_active_min_sessions: usize,
    /// 定时任务单槽位失败重试退避序列（秒）：+30s / +120s / +300s。
    pub schedule_retry_backoffs: Vec<u64>,
    /// 专属 Router Thread 的默认显示名。
    pub router_session_name: String,
}

impl Default for RouterConfig {
    /// 构造默认生产配置，同时兼容环境变量覆写路径与模型名。
    fn default() -> Self {
        let codex_home = default_codex_home();
        let db_path = default_db_path(&codex_home);
        let router_cwd = env::var("CODEX_ROUTER_CWD")
            .ok()
            .map(|raw| raw.trim().to_string())
            .filter(|val| !val.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| {
                db_path
                    .parent()
                    .map(PathBuf::from)
                    .unwrap_or_else(|| codex_home.join("router"))
            });
        let ipc_socket_path = env::var("CODEX_ROUTER_IPC_SOCKET")
            .ok()
            .map(|raw| raw.trim().to_string())
            .filter(|val| !val.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| router_cwd.join("daemon.sock"));

        let router_chat_model = parse_optional_model_env("CODEX_ROUTER_CHAT_MODEL");
        let router_chat_effort = parse_effort_env("CODEX_ROUTER_CHAT_EFFORT", "low");
        let project_digest_model = parse_optional_model_env("CODEX_ROUTER_DIGEST_MODEL");
        let project_digest_effort = parse_effort_env("CODEX_ROUTER_DIGEST_EFFORT", "low");
        let summary_model = parse_optional_model_env("CODEX_ROUTER_SUMMARY_MODEL");
        let summary_effort = parse_effort_env("CODEX_ROUTER_SUMMARY_EFFORT", "low");
        let priority_match_model = parse_optional_model_env("CODEX_ROUTER_PRIORITY_MATCH_MODEL");
        let priority_match_effort = parse_effort_env("CODEX_ROUTER_PRIORITY_MATCH_EFFORT", "low");
        let priority_todo_scan_model = parse_optional_model_env("CODEX_ROUTER_TODO_SCAN_MODEL");
        let priority_todo_scan_effort = parse_effort_env("CODEX_ROUTER_TODO_SCAN_EFFORT", "low");

        let priority_todo_scan_interval_secs = env::var("CODEX_ROUTER_TODO_SCAN_INTERVAL_HOURS")
            .ok()
            .and_then(|v| v.trim().parse::<f64>().ok())
            .filter(|hours| *hours >= 0.5)
            .map(|hours| (hours * 3600.0).round() as u64)
            .unwrap_or(6 * 3600);

        Self {
            db_path,
            router_cwd,
            ipc_socket_path,
            codex_home,
            reconcile_interval_secs: 15,
            summary_heartbeat_secs: 180,
            high_priority_summary_heartbeat_secs: 90,
            project_digest_debounce_secs: 60,
            project_digest_window_secs: 72 * 3600,
            approval_timeout_secs: 5 * 60,
            high_priority_approval_timeout_secs: 2 * 60,
            silent_hang_secs: 10 * 60,
            high_priority_silent_hang_secs: 5 * 60,
            retry_loop_threshold: 6,
            alert_cooldown_secs: 15 * 60,
            router_chat_model,
            router_chat_effort,
            project_digest_model,
            project_digest_effort,
            summary_model,
            summary_effort,
            enable_llm: true,
            enable_auto_recovery: true,
            auto_recovery_max_attempts: 2,
            auto_recovery_backoff_secs: 8,
            enable_followup_reminders: true,
            read_idle_secs: 30 * 60,
            read_idle_max_reminders: 5,
            read_idle_repeat_backoffs: vec![7200, 21600, 86400, 172800],
            high_priority_read_idle_secs: 10 * 60,
            high_priority_read_idle_max_reminders: 5,
            high_priority_read_idle_repeat_backoffs: vec![1200, 2400, 3600, 7200],
            quiet_hours: Some((23, 9)),
            priority_match_model,
            priority_match_effort,
            priority_match_recent_fallback_secs: 72 * 3600,
            priority_match_max_candidates: 35,
            priority_todo_scan_model,
            priority_todo_scan_effort,
            priority_todo_scan_interval_secs,
            priority_todo_session_settle_secs: 30 * 60,
            priority_fadeout_shift_idle_secs: 3 * 24 * 3600,
            priority_fadeout_default_idle_secs: 7 * 24 * 3600,
            priority_fadeout_debounce_secs: 12 * 3600,
            priority_fadeout_cooldown_secs: 7 * 24 * 3600,
            priority_fadeout_other_active_min_sessions: 2,
            schedule_retry_backoffs: vec![30, 120, 300],
            router_session_name: "SuperAgent".to_string(),
        }
    }
}

impl RouterConfig {
    /// 返回隔离 Git Worktree 的本地默认根目录。
    pub fn worktree_root(&self) -> PathBuf {
        self.router_cwd.join("worktrees")
    }
}

/// 解析本机 Codex 主目录（优先遵循 `CODEX_HOME` 环境变量）。
pub fn default_codex_home() -> PathBuf {
    if let Ok(raw) = env::var("CODEX_HOME") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    dirs::home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".codex")
}

/// 解析 Router SQLite 状态库默认路径（支持 `CODEX_ROUTER_DB_PATH` 覆写）。
pub fn default_db_path(codex_home: &PathBuf) -> PathBuf {
    if let Ok(raw) = env::var("CODEX_ROUTER_DB_PATH") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    codex_home.join("router").join("state.sqlite")
}

/// 解析可选模型环境变量：空值或 `"default"` 均归一化为 `None`（表示跟随本机 Codex 主模型）。
fn parse_optional_model_env(key: &str) -> Option<String> {
    env::var(key)
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty() && !v.eq_ignore_ascii_case("default"))
}

/// 解析推理强度环境变量，仅允许 `low` / `medium` / `high`，其余值回退默认档位。
fn parse_effort_env(key: &str, default: &str) -> String {
    env::var(key)
        .ok()
        .map(|v| v.trim().to_ascii_lowercase())
        .filter(|v| matches!(v.as_str(), "low" | "medium" | "high"))
        .unwrap_or_else(|| default.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 验证在无环境变量覆写时，所有对话与后台任务均默认跟随 Codex 主模型并使用 `low` 思考强度。
    #[test]
    fn test_default_models_and_efforts_follow_codex_main_with_low_effort() {
        let cfg = RouterConfig::default();
        assert_eq!(cfg.router_chat_model, None);
        assert_eq!(cfg.router_chat_effort, "low");
        assert_eq!(cfg.project_digest_model, None);
        assert_eq!(cfg.project_digest_effort, "low");
        assert_eq!(cfg.summary_model, None);
        assert_eq!(cfg.summary_effort, "low");
        assert_eq!(cfg.priority_match_model, None);
        assert_eq!(cfg.priority_match_effort, "low");
        assert_eq!(cfg.priority_todo_scan_model, None);
        assert_eq!(cfg.priority_todo_scan_effort, "low");
    }
}
