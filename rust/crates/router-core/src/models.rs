//! Codex Router 核心领域模型定义（严格对齐 GLOSSARY.md 三层规范词汇）。
//!
//! 所有数据结构均可序列化并在 `router-daemon` 与 `router-app` 之间通过进程内只读快照零拷贝共享。

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt;

/// 宿主类型：本机或 SSH 远端宿主。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HostKind {
    Local,
    RemoteSsh,
}

/// 宿主实时连接状态（用于在顶部栏展示连接灯，并在 Kerberos/SSH 过期时提供一键重连）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "state", content = "detail", rename_all = "snake_case")]
pub enum HostConnectionState {
    Connected,
    Connecting,
    AuthExpired(String),
    Disconnected(String),
    Disabled,
}

impl HostConnectionState {
    /// 返回状态简短中文标签，供顶部连接灯和设置页复用。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::Connected => "已连接",
            Self::Connecting => "连接中",
            Self::AuthExpired(_) => "认证过期",
            Self::Disconnected(_) => "已断开",
            Self::Disabled => "已停用",
        }
    }
}

/// 宿主元信息与连接态。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HostInfo {
    /// 规范宿主 ID（本机为 `"local"`，远端为 `"remote-ssh-discovered:devbox"` 等）。
    pub host_id: String,
    /// UI 展示短名（如 `"local"`、`"devbox"`）。
    pub display_name: String,
    /// SSH 连接别名（仅 RemoteSsh 使用）。
    pub ssh_alias: Option<String>,
    /// 宿主类型。
    pub kind: HostKind,
    /// 是否启用该宿主的纳管与实时观测（支持 App 设置页逐宿主开关）。
    pub enabled: bool,
    /// 当前连接状态。
    pub connection_state: HostConnectionState,
    /// 最近一次成功同步时间戳（Unix 秒）。
    pub last_sync_at: Option<i64>,
    /// 当前纳管的顶层未归档会话数。
    pub session_count: usize,
    /// 当前正在运行的会话数。
    pub running_count: usize,
}

/// 多宿主全局唯一会话键：`(host_id, thread_id)`。
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct SessionKey {
    pub host_id: String,
    pub thread_id: String,
}

impl SessionKey {
    /// 构造全局唯一会话键。
    pub fn new(host_id: impl Into<String>, thread_id: impl Into<String>) -> Self {
        Self {
            host_id: host_id.into(),
            thread_id: thread_id.into(),
        }
    }

    /// 返回 8 位短会话 ID，供界面展示与快速检索。
    pub fn short_id(&self) -> String {
        self.thread_id.chars().take(8).collect()
    }
}

impl fmt::Display for SessionKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}:{}", self.host_id, self.thread_id)
    }
}

/// 项目唯一键：MVP 按 `(host_id, project_name)` 独立标识，避免派发串宿主。
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
pub struct ProjectKey {
    pub host_id: String,
    pub project_name: String,
}

impl ProjectKey {
    /// 构造项目键。
    pub fn new(host_id: impl Into<String>, project_name: impl Into<String>) -> Self {
        Self {
            host_id: host_id.into(),
            project_name: project_name.into(),
        }
    }
}

/// 单个会话的 Living Summary（全会话双尺度自包含滚动摘要）。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct LivingSummary {
    pub mission: String,
    pub progress_short: String,
    pub progress_detail: String,
    pub blocker_or_risk: String,
    pub next_step: String,
    /// 空闲跟进判定：`awaiting_user` / `completed` / `waiting_external` / `on_hold`。
    pub followup_status: Option<String>,
    /// 跨回合累积的内部术语/黑话白话释义表。
    pub glossary: BTreeMap<String, String>,
    pub updated_at: Option<i64>,
}

/// 会话空闲后的跟进滞留状态（记录已读未续计时与屏蔽边界）。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct FollowupState {
    pub status: Option<String>,
    pub completed_turn_id: Option<String>,
    pub completed_at: Option<i64>,
    pub read_at: Option<i64>,
    pub suppressed_turn_id: Option<String>,
    pub suppressed_forever: bool,
    pub read_idle_reminder_count: u32,
    pub read_idle_last_reminded_at: Option<i64>,
}

/// 会话的「暂缓推进」状态与恢复条件（支持定时恢复提醒或永不提醒）。
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SessionDeferState {
    /// 计划自动恢复并提醒的时间戳（Unix 秒）；`None` 表示未设定定时恢复。
    pub resume_at: Option<i64>,
    /// 是否标记为「永不提醒」（除非用户手动恢复或该会话开启新回合，否则持续保持暂缓隐藏）。
    pub never_remind: bool,
    /// 用户备注的继续推进条件（选填，例如「等 CI 通过」「等对方确认方案」）。
    pub condition_note: Option<String>,
    /// 标记暂缓时对应的回合标识，用于检测会话出现新回合时自动解除暂缓。
    pub deferred_turn_id: Option<String>,
    /// 标记暂缓时的时间戳（Unix 秒）。
    pub deferred_at: Option<i64>,
    /// 用户主动点「恢复」或定时暂缓到期唤醒时记录的回合标识，用于覆盖标题 `【HOLD】` / `on_hold` 的自动暂缓判定。
    pub resumed_turn_id: Option<String>,
}

/// Layer 1 检测出的会话异常项。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AnomalyRecord {
    /// 严重级别：`P0` / `P1`。
    pub level: String,
    /// 异常类型：`hard_error` / `retry_loop` / `human_block_timeout` / `silent_hang`。
    pub kind: String,
    /// 归一化去重签名。
    pub signature: String,
    /// 可读异常说明。
    pub detail: String,
}

/// 折叠在父会话下的子代理精简记录。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SubagentRecord {
    pub host_id: String,
    pub thread_id: String,
    pub parent_thread_id: String,
    pub nickname: String,
    pub role: Option<String>,
    pub status: String,
    pub last_activity_at: i64,
    pub preview: String,
}

/// 会话命中的高优主题徽章。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SessionPriorityBadge {
    pub focus_id: String,
    pub focus_name: String,
    pub scope: String,
    pub reason: String,
}

fn default_project_source() -> String {
    "desktop".to_string()
}

/// 单个受管顶层会话的完整状态记录。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SessionRecord {
    pub host_id: String,
    pub host_display_name: String,
    pub thread_id: String,
    pub parent_thread_id: Option<String>,
    /// 归属项目名（对齐 Desktop 项目，或语义归并后的专题 / 「其他事项」）。
    pub project_name: String,
    /// 项目归属来源：`desktop`（显式项目/仓库）/ `unattached`（未归属待分类）/ `auto_topic`（LLM 语义自动归类）/ `user_manual`（用户手动锁定）。
    #[serde(default = "default_project_source")]
    pub project_source: String,
    /// 可选的归属分组宿主 ID（`None` 表示归属自身 `host_id`；`"multi"` 表示跨宿主专题/「其他事项」；也可指向另一宿主的正式项目）。
    #[serde(default)]
    pub project_host_id: Option<String>,
    /// 最近一次自动语义归类使用的输入指纹，避免无实质变化时重复调用模型或来回抖动。
    #[serde(default)]
    pub project_classify_fp: String,
    /// 原始线程名（来自 Desktop / app-server）。
    pub name: Option<String>,
    /// 最终展示标题（由最新内容摘要驱动演进；保留人工 `【HOLD】` 暂缓前缀；若用户在 Desktop 显式改名则立即采纳新名）。
    pub display_title: String,
    /// 标题来源：`router_auto`（内容驱动自动标题） / `user_manual`（Desktop 原始或刚改名标题） / `preview` / `unknown`。
    pub title_source: String,
    pub preview: String,
    pub cwd: Option<String>,
    pub git_branch: Option<String>,
    pub rollout_path: Option<String>,
    pub source_kind: String,
    /// 是否属于定时自动化会话（`thread_source == "automation"`），用于在首页折叠历史重复条。
    pub is_automation: bool,
    /// 会话实时状态：`active` / `idle` / `notLoaded` / `systemError`。
    pub status: String,
    /// 活跃阻塞标记：`waitingOnApproval` / `waitingOnUserInput`。
    pub active_flags: Vec<String>,
    pub active_turn_id: Option<String>,
    pub latest_turn_id: Option<String>,
    pub latest_turn_status: Option<String>,
    pub latest_turn_error: Option<serde_json::Value>,
    pub has_unread: bool,
    pub last_activity_at: i64,
    pub waiting_since_at: Option<i64>,
    pub consecutive_fails: u32,
    pub last_seen_item_id: Option<String>,
    pub in_progress_detail: Option<String>,
    pub opening_user_prompt: String,
    pub recent_agent_msgs: Vec<String>,
    pub recent_commands: Vec<serde_json::Value>,
    pub recent_files: Vec<String>,
    pub anomalies: Vec<AnomalyRecord>,
    pub bootstrap_done: bool,
    pub summary: LivingSummary,
    pub followup: FollowupState,
    pub muted_until: Option<i64>,
    #[serde(default)]
    pub defer: SessionDeferState,
    pub updated_at: i64,
    /// 运行期关联的子代理列表（折叠在父会话下）。
    #[serde(default)]
    pub subagents: Vec<SubagentRecord>,
    /// 运行期命中的高优主题徽章列表。
    #[serde(default)]
    pub priority_badges: Vec<SessionPriorityBadge>,
    /// 当该自动化会话折叠了同项目历史重复条时记录被折叠条数。
    #[serde(default)]
    pub folded_automation_count: usize,
}

impl SessionRecord {
    /// 返回全局唯一会话键。
    pub fn key(&self) -> SessionKey {
        SessionKey::new(&self.host_id, &self.thread_id)
    }

    /// 返回当前会话在看板聚合与项目汇总中使用的分组宿主标识。
    ///
    /// 注意：派发、`codex://` 跳转以及所有会话级写操作仍必须始终使用真实的 `self.host_id`。
    pub fn effective_project_host_id(&self) -> &str {
        self.project_host_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(&self.host_id)
    }

    /// 返回当前会话所属项目卡片的唯一键（支持跨宿主归并到正式项目、专题或「其他事项」）。
    pub fn project_key(&self) -> ProjectKey {
        ProjectKey::new(self.effective_project_host_id(), &self.project_name)
    }

    /// 判断该会话是否允许参与后台自动语义归类（仅限未归属或此前自动归类的会话，绝不覆写 Desktop 项目与手动锁定）。
    pub fn is_auto_classifiable(&self) -> bool {
        matches!(self.project_source.as_str(), "unattached" | "auto_topic")
    }

    /// 返回 8 位短会话 ID。
    pub fn short_id(&self) -> String {
        self.thread_id.chars().take(8).collect()
    }

    /// 判断会话是否正处于活跃执行态。
    pub fn is_running(&self) -> bool {
        self.status == "active"
    }

    /// 判断会话是否正等待人工审批或用户输入。
    pub fn is_waiting_human(&self) -> bool {
        self.active_flags
            .iter()
            .any(|flag| flag == "waitingOnApproval" || flag == "waitingOnUserInput")
    }

    /// 判断会话当前是否处于静音期内。
    pub fn is_muted(&self, now_ts: i64) -> bool {
        self.muted_until.map(|until| until > now_ts).unwrap_or(false)
    }

    /// 判断会话是否命中任意活跃高优主题。
    pub fn is_high_priority(&self) -> bool {
        !self.priority_badges.is_empty()
    }
}

/// 项目汇总卡片上的单条去重关键 TODO。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectTodoItem {
    /// 若来自 `priority_todos` 则带原始 `todo_id`，否则为合成项 ID。
    pub todo_id: Option<String>,
    pub title: String,
    pub action_prompt: String,
    /// 该 TODO 源会话所在的真实宿主 ID（跨宿主卡片点「去做」时按真实宿主派发）。
    #[serde(default)]
    pub source_host_id: Option<String>,
    pub source_thread_id: Option<String>,
    pub is_urgent: bool,
}

/// 项目卡片内的单条独立事项进展（同一事项的多个会话合并，彼此无关的事项独立成条）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectWorkstreamSummary {
    /// 事项名称：先讲清楚这是哪件事（6~22 字自然中文，禁止模糊词或裸仓库名）。
    pub topic: String,
    /// 当前阶段：`in_progress` / `done` / `awaiting_user` / `blocked`。
    pub status: String,
    /// 本阶段已落地的具体成果（自然白话，无明确成果时为空）。
    #[serde(default)]
    pub done_summary: String,
    /// 当前进行中的动作、卡点或具体等待用户拍板的内容（自然白话，已收尾时为空）。
    #[serde(default)]
    pub active_summary: String,
    /// 该事项对应的会话线程 ID 列表（按重要性/活跃度排序），用于直接跳转 Desktop 与原地挂载动作按钮。
    #[serde(default)]
    pub source_thread_ids: Vec<String>,
}

/// 一屏项目卡片内「真正需要用户介入」的精简行动项（彻底剔除模型合成建议与运行中会话的 TODO 噪音）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectActionItem {
    /// 该行动项对应会话所在的真实宿主 ID（用于跨宿主卡片内跳转、暂缓、静音、重试与派发）。
    #[serde(default)]
    pub host_id: String,
    pub item_id: String,
    pub tier: AttentionTier,
    pub kind: AttentionKind,
    /// 明确对应的事项或会话标题，让用户一眼知道哪件事在等自己。
    pub subject: String,
    /// 一句话白话说明「现在具体需要你决定/处理什么」。
    pub summary: String,
    /// 源会话当前状态与最近进展的一句话前情（用于待办/待拍板卡交代上下文，避免脱离前情盲点「去做」）。
    #[serde(default)]
    pub source_context: Option<String>,
    pub thread_id: Option<String>,
    pub todo_id: Option<String>,
    pub focus_id: Option<String>,
    pub action_prompt: Option<String>,
    pub deep_link: Option<String>,
    pub created_at: i64,
}

/// 从本机 Codex 配置目录读取到的可切换模型条目。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ModelOption {
    pub slug: String,
    pub display_name: String,
}

/// 设置页与快照暴露的当前模型配置状态（默认模型与 Provider 完全继承 `~/.codex/config.toml`）。
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ModelSettingsView {
    /// 从 `~/.codex/config.toml` 读出的默认模型（仅供展示，实际调用时 `None` 由 `app-server` 原生继承）。
    pub codex_default_model: Option<String>,
    /// 从 `~/.codex/config.toml` 读出的 Provider 说明（如 `default` / `azure`）。
    pub codex_provider_label: String,
    /// 项目级压缩汇总（Project Digest）当前指定的模型；`None` 表示跟随本机 Codex 默认模型。
    pub project_digest_model: Option<String>,
    /// 项目级压缩汇总推理档位（`low` / `medium` / `high`）。
    pub project_digest_effort: String,
    /// 单会话 Living Summary 当前指定的模型；`None` 表示跟随本机 Codex 默认模型。
    pub summary_model: Option<String>,
    /// 单会话 Living Summary 推理档位（`low` / `medium` / `high`）。
    pub summary_effort: String,
    /// 后台归类、高优精判与深度 TODO 扫描当前指定的模型；`None` 表示跟随本机 Codex 默认模型。
    #[serde(default)]
    pub background_model: Option<String>,
    /// 后台归类、高优精判与深度 TODO 扫描推理档位（`low` / `medium` / `high`）。
    #[serde(default)]
    pub background_effort: String,
    /// 从 Codex `model_catalog_json` 发现的可选模型列表。
    pub available_models: Vec<ModelOption>,
}

/// 来自本地 IPC（例如 Codex Desktop 内联交互卡片点击「在 Codex Router 打开 ↗」）的唤醒导航请求。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AppActivationRequest {
    /// 目标视图：`"overview"` / `"attention"` / `"project"` / `"session"` / `"all_sessions"` / `"settings"`。
    pub target_kind: String,
    #[serde(default)]
    pub host_id: Option<String>,
    #[serde(default)]
    pub project_name: Option<String>,
    #[serde(default)]
    pub thread_id: Option<String>,
}

/// 项目级压缩汇总（Project Digest），每个 `(host_id, project_name)` 对应按独立事项归并的结构化白话进展。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectDigest {
    pub host_id: String,
    pub project_name: String,
    /// 纯文本版整体进展（由 `workstreams` 自动拼接，用于检索、Router 对话上下文与旧数据兼容）。
    pub progress_summary: String,
    /// 按事项归并的结构化进展列表（最多 4 条；同一事项的多会话合并，彼此无关的事项拆条展示）。
    #[serde(default)]
    pub workstreams: Vec<ProjectWorkstreamSummary>,
    /// 历史兼容字段（不再由模型合成灰色建议，一屏介入项改由权威 `ProjectActionItem` 驱动）。
    pub key_todos: Vec<ProjectTodoItem>,
    /// 输入源指纹（用于避免无实质变更时重复调用轻量模型）。
    pub source_fingerprint: String,
    pub updated_at: i64,
    /// 是否正在后台刷新中（用于卡片右上角展示刷新状态）。
    #[serde(default)]
    pub is_refreshing: bool,
}

/// 「待我处理」视觉分级（两档：红=强提醒阻塞/异常；琥珀=待验收/决策/TODO/高优淡出）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttentionTier {
    /// 红色强提醒：实时阻塞（审批/用户输入）与异常告警。
    Red = 0,
    /// 琥珀色醒目提示：待验收/决策、读后停滞、深度 TODO、高优淡出建议。
    Amber = 1,
}

/// 「待我处理」具体触发类型。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttentionKind {
    WaitingApproval,
    WaitingUserInput,
    HardError,
    RetryLoop,
    SilentHang,
    AwaitingUser,
    ReadIdle,
    DeepTodo,
    PriorityFadeout,
}

impl AttentionKind {
    /// 返回该类型对应的默认视觉分级。
    pub fn tier(&self) -> AttentionTier {
        match self {
            Self::WaitingApproval
            | Self::WaitingUserInput
            | Self::HardError
            | Self::RetryLoop
            | Self::SilentHang => AttentionTier::Red,
            Self::AwaitingUser
            | Self::ReadIdle
            | Self::DeepTodo
            | Self::PriorityFadeout => AttentionTier::Amber,
        }
    }

    /// 返回中文标签文本。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::WaitingApproval => "等待审批",
            Self::WaitingUserInput => "等待输入",
            Self::HardError => "执行异常",
            Self::RetryLoop => "重试死循环",
            Self::SilentHang => "静默卡滞",
            Self::AwaitingUser => "待验收 / 决策",
            Self::ReadIdle => "读后停滞",
            Self::DeepTodo => "深度 TODO",
            Self::PriorityFadeout => "高优淡出建议",
        }
    }
}

/// 统一的「待我处理」交互卡片项（后台主动事件只进入此处与系统通知，绝不刷屏 Router 对话）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AttentionItem {
    pub item_id: String,
    pub tier: AttentionTier,
    pub kind: AttentionKind,
    pub host_id: String,
    pub host_display_name: String,
    /// 归属项目卡片的分组宿主 ID（`None` 时等同于真实 `host_id`）。
    #[serde(default)]
    pub project_host_id: Option<String>,
    pub project_name: String,
    pub thread_id: Option<String>,
    pub todo_id: Option<String>,
    pub focus_id: Option<String>,
    pub title: String,
    pub summary: String,
    pub detail: String,
    pub action_prompt: Option<String>,
    pub deep_link: Option<String>,
    pub is_high_priority: bool,
    pub created_at: i64,
}

impl AttentionItem {
    /// 返回该待处理项在看板归属与下钻跳转中使用的项目唯一键。
    pub fn project_key(&self) -> ProjectKey {
        let grp_host = self
            .project_host_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(&self.host_id);
        ProjectKey::new(grp_host, &self.project_name)
    }
}

/// 高优主题（对应 `priority_focuses` 表）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PriorityFocus {
    pub focus_id: String,
    pub name: String,
    pub description: String,
    /// `topic`（默认两阶段语义精判）或 `project`（显式整仓直通）。
    pub scope: String,
    pub projects: Vec<String>,
    pub keywords: Vec<String>,
    pub pinned_thread_ids: Vec<String>,
    pub excluded_thread_ids: Vec<String>,
    /// `active` / `downgraded`。
    pub state: String,
    pub last_user_engagement_at: i64,
    pub initial_scan_done: bool,
    pub last_todo_scan_at: Option<i64>,
    pub scan_cursors: BTreeMap<String, serde_json::Value>,
    pub fadeout_candidate_since: Option<i64>,
    pub fadeout_prompted_at: Option<i64>,
    pub fadeout_cooldown_until: Option<i64>,
    pub created_at: i64,
    pub updated_at: i64,
    /// 运行期统计：当前命中的活跃会话数。
    #[serde(default)]
    pub matched_session_count: usize,
    /// 运行期统计：当前待处理候选 TODO 数。
    #[serde(default)]
    pub open_todo_count: usize,
}

/// 高优二阶段语义精判缓存条目。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PriorityMatchEntry {
    pub focus_id: String,
    pub host_id: String,
    pub thread_id: String,
    pub verdict: bool,
    pub confidence: String,
    pub reason: String,
    pub input_fingerprint: String,
    pub judged_at: i64,
}

/// 深度扫描产出的高优候选 TODO（对应 `priority_todos` 表）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PriorityTodo {
    pub todo_id: String,
    pub focus_id: String,
    pub host_id: String,
    pub source_thread_id: String,
    pub related_thread_ids: Vec<String>,
    pub title: String,
    pub action_prompt: String,
    pub evidence: String,
    pub fingerprint: String,
    /// `proposed` / `accepted` / `snoozed` / `dismissed` / `done`。
    pub state: String,
    pub snoozed_until: Option<i64>,
    pub prompted_at: Option<i64>,
    pub resolved_at: Option<i64>,
    pub source_turn_id: Option<String>,
    pub created_at: i64,
    pub updated_at: i64,
}

/// 四级自动恢复的错误分类等级。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorTier {
    Tier1Transient,
    Tier2Sensitive,
    Tier3Compact,
    Tier4NonRecoverable,
}

/// 错误分类结果。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ErrorClassification {
    pub tier: ErrorTier,
    pub recoverable: bool,
    pub error_class: String,
    pub summary: String,
}

/// 单会话自动恢复状态机持久化记录。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RecoveryState {
    pub host_id: String,
    pub thread_id: String,
    pub error_class: String,
    pub attempts: u32,
    pub chain_attempts: u32,
    /// `idle` / `waiting_backoff` / `compacting` / `continuing` / `exhausted`。
    pub phase: String,
    pub last_failed_turn_id: Option<String>,
    pub last_recovery_turn_id: Option<String>,
    pub last_action: Option<String>,
    pub phase_started_at: i64,
    pub next_retry_at: Option<f64>,
    pub last_error_summary: Option<String>,
    pub history: Vec<serde_json::Value>,
    pub updated_at: i64,
}

/// 通用定时/延迟调度任务类型。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScheduleKind {
    Once,
    Interval,
    Daily,
}

impl ScheduleKind {
    /// 转为数据库存储字符串。
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Once => "once",
            Self::Interval => "interval",
            Self::Daily => "daily",
        }
    }

    /// 从数据库字符串解析。
    pub fn from_str_lossy(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "interval" => Self::Interval,
            "daily" => Self::Daily,
            _ => Self::Once,
        }
    }
}

/// 定时/延迟任务记录（对应 `scheduled_tasks` 表）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScheduledTask {
    pub schedule_id: String,
    pub name: String,
    pub prompt: String,
    pub schedule_kind: ScheduleKind,
    pub interval_minutes: Option<u32>,
    pub align_to_clock: bool,
    pub daily_time: Option<String>,
    pub weekdays: Vec<String>,
    pub run_at: Option<i64>,
    pub only_if_active: bool,
    pub enabled: bool,
    pub state: String,
    pub next_run_at: Option<f64>,
    pub pending_slot_key: Option<String>,
    pub pending_due_at: Option<f64>,
    pub retry_count: u32,
    pub next_retry_at: Option<f64>,
    pub last_slot_key: Option<String>,
    pub last_run_at: Option<i64>,
    pub last_turn_id: Option<String>,
    pub last_status: Option<String>,
    pub last_error: Option<String>,
    pub run_count: u32,
    pub created_at: i64,
    pub updated_at: i64,
}

/// 派发执行策略。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DispatchStrategy {
    DirectTurnStart,
    Steer,
    Queue,
    ForkWorktree,
    ForkShared,
    CreateNew,
}

impl DispatchStrategy {
    /// 返回面向用户的简洁中文策略名。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::DirectTurnStart => "直接派发",
            Self::Steer => "中途引导 (steer)",
            Self::Queue => "排队追加 (queue)",
            Self::ForkWorktree => "独立 Worktree 分叉",
            Self::ForkShared => "共享目录分叉",
            Self::CreateNew => "新建会话",
        }
    }

    /// 返回策略数据库标识。
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::DirectTurnStart => "direct_turn_start",
            Self::Steer => "steer",
            Self::Queue => "queue",
            Self::ForkWorktree => "fork_worktree",
            Self::ForkShared => "fork_shared",
            Self::CreateNew => "create_new",
        }
    }
}

/// 跨会话引用的可选候选条目。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReferenceCandidate {
    pub host_id: String,
    pub thread_id: String,
    pub title: String,
    pub project_name: String,
    pub selected: bool,
}

/// 原生 GPUI 派发确认卡片数据（同时复用于右侧 Router 聊天流内嵌卡与 TODO「去做」弹窗）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DispatchProposal {
    pub proposal_id: String,
    pub host_id: String,
    pub project_name: String,
    pub target_thread_id: Option<String>,
    pub target_title: Option<String>,
    pub target_cwd: Option<String>,
    pub target_is_busy: bool,
    pub prompt: String,
    pub recommended_strategy: DispatchStrategy,
    pub recommended_title: String,
    pub reason: String,
    pub use_worktree_for_new: bool,
    pub reference_candidates: Vec<ReferenceCandidate>,
    pub source_todo_id: Option<String>,
    /// `pending` / `executed` / `cancelled` / `failed`。
    pub state: String,
    pub receipt_text: Option<String>,
}

/// 用户确认后的派发执行请求。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DispatchRequest {
    pub proposal_id: Option<String>,
    pub host_id: String,
    pub target_thread_id: Option<String>,
    pub strategy: DispatchStrategy,
    pub prompt: String,
    pub cwd: Option<String>,
    pub title: Option<String>,
    pub use_worktree: bool,
    pub reference_thread_ids: Vec<String>,
    pub source_todo_id: Option<String>,
}

/// 派发执行回执。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DispatchReceipt {
    pub dispatch_id: String,
    pub host_id: String,
    pub strategy: DispatchStrategy,
    pub result_thread_id: String,
    pub result_turn_id: Option<String>,
    pub deep_link: String,
    pub worktree_path: Option<String>,
    pub message: String,
}

/// 派发审计记录（供高优血缘召回与行为淡出分析使用）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DispatchAuditRecord {
    pub dispatch_id: String,
    pub host_id: String,
    pub target_thread_id: String,
    pub strategy: String,
    pub result_thread_id: Option<String>,
    pub result_turn_id: Option<String>,
    pub worktree_path: Option<String>,
    pub status: String,
    pub detail: serde_json::Value,
    pub created_at: i64,
}

/// 右侧 Router 对话流中的单条消息角色。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RouterChatRole {
    User,
    Assistant,
    System,
}

/// 右侧 Router 对话流消息（支持流式增量与内嵌原生派发确认卡片）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RouterChatMessage {
    pub message_id: String,
    pub role: RouterChatRole,
    pub content: String,
    pub is_streaming: bool,
    pub dispatch_proposal: Option<DispatchProposal>,
    pub created_at: i64,
}

/// 顶部时间范围窗口枚举（默认 72h）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ActiveWindow {
    Hours24,
    Hours72,
    Days7,
    All,
}

impl ActiveWindow {
    /// 返回对应的窗口秒数；`All` 返回 `None` 表示不过滤时间。
    pub fn duration_secs(&self) -> Option<i64> {
        match self {
            Self::Hours24 => Some(24 * 3600),
            Self::Hours72 => Some(72 * 3600),
            Self::Days7 => Some(7 * 24 * 3600),
            Self::All => None,
        }
    }

    /// 返回顶部切换栏显示文本。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::Hours24 => "24h",
            Self::Hours72 => "72h",
            Self::Days7 => "7d",
            Self::All => "全部",
        }
    }
}

/// 一屏总览中单张项目速览卡片的聚合视图。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectCardView {
    pub host_id: String,
    pub host_display_name: String,
    /// 卡片内成员会话涉及的所有宿主显示名徽章（去重，`local` 优先，其余按字母序）。
    #[serde(default)]
    pub host_badges: Vec<String>,
    /// 卡片内成员会话涉及的所有真实 `host_id` 列表（供顶部宿主筛选器命中跨宿主卡片）。
    #[serde(default)]
    pub member_host_ids: Vec<String>,
    pub project_name: String,
    /// 项目最近活跃的工作目录（用于在该项目直接新建会话）。
    pub primary_cwd: Option<String>,
    /// 纯文本版整体进展（供搜索过滤与向后兼容）。
    pub progress_summary: String,
    /// 按独立事项归并的结构化白话进展（每条先说清事项名，再说明已落地与进行中/卡点）。
    #[serde(default)]
    pub workstreams: Vec<ProjectWorkstreamSummary>,
    /// 真正需要用户现在介入的精简行动项（红级阻塞/异常 > 待拍板 > 非运行中会话的高优持久化待办；无事介入时为空）。
    #[serde(default)]
    pub action_items: Vec<ProjectActionItem>,
    /// 持久化高优 TODO（供项目下钻页完整查看，不再混入模型合成建议）。
    pub key_todos: Vec<ProjectTodoItem>,
    pub digest_updated_at: Option<i64>,
    pub is_digest_refreshing: bool,
    /// 红色强提醒计数（阻塞 / 异常）。
    pub red_attention_count: usize,
    /// 琥珀色提示计数（待验收 / TODO / 淡出）。
    pub amber_attention_count: usize,
    /// 本项目下处于 `proposed` 状态的持久化待办数量（`AttentionKind::DeepTodo`）。
    #[serde(default)]
    pub pending_todo_count: usize,
    /// 本项目下非持久化待办类的琥珀待处理数量（如 `awaiting_user` 待验收/决策、读后停滞、高优淡出）。
    #[serde(default)]
    pub awaiting_user_count: usize,
    pub running_session_count: usize,
    pub total_session_count: usize,
    pub folded_automation_count: usize,
    pub subagent_count: usize,
    pub last_activity_at: i64,
    /// 该项目下命中的高优主题名称列表。
    pub priority_focus_names: Vec<String>,
    pub priority_focus_ids: Vec<String>,
}

/// macOS 常规系统通知事件（全部遵守 `23:00–09:00` 夜间静默，不做强通知）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NotificationEvent {
    pub notification_id: String,
    pub title: String,
    pub subtitle: String,
    pub body: String,
    pub tier: AttentionTier,
    /// 点击通知后导航目标：`attention` / `project` / `session`。
    pub target_kind: String,
    pub target_host_id: Option<String>,
    pub target_project_name: Option<String>,
    pub target_thread_id: Option<String>,
}

fn default_true() -> bool {
    true
}

/// macOS 常规系统通知按事件类别的细粒度开关（默认全开；秘书确认绝不发系统通知）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NotificationPreferences {
    /// 实时阻塞超时与异常告警（等待审批/输入超时、执行异常、重试死循环、静默卡滞、自动恢复耗尽）。
    #[serde(default = "default_true")]
    pub block_and_anomalies: bool,
    /// 高优会话完成回合或任意会话新进入「待我拍板 / 验收」。
    #[serde(default = "default_true")]
    pub high_priority_turn_done: bool,
    /// 已读未续跟进提醒与暂缓到期恢复。
    #[serde(default = "default_true")]
    pub followup_and_defer: bool,
    /// 高优深度 TODO 发现与高优淡出建议。
    #[serde(default = "default_true")]
    pub todo_and_fadeout: bool,
    /// 定时任务执行完成提醒。
    #[serde(default = "default_true")]
    pub scheduled_tasks: bool,
}

impl Default for NotificationPreferences {
    fn default() -> Self {
        Self {
            block_and_anomalies: true,
            high_priority_turn_done: true,
            followup_and_defer: true,
            todo_and_fadeout: true,
            scheduled_tasks: true,
        }
    }
}

/// 秘书长期偏好分类（与用户对齐的三类核心偏好，持久化后注入全部摘要/汇总/归类/Router 提示词）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SecretaryPrefCategory {
    /// 用词、简称白话化与项目/事项命名口径。
    Terminology,
    /// 会话项目归属与并行事项的拆分/合并规则。
    Grouping,
    /// 进展表达重点、长度偏好与状态判定习惯。
    ProgressStyle,
}

impl SecretaryPrefCategory {
    /// 返回面向用户的简洁中文分类名。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::Terminology => "用词与命名",
            Self::Grouping => "归类与拆分",
            Self::ProgressStyle => "进展表述",
        }
    }

    /// 转为数据库存储标识。
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Terminology => "terminology",
            Self::Grouping => "grouping",
            Self::ProgressStyle => "progress_style",
        }
    }

    /// 从数据库或模型输出宽松解析。
    pub fn from_str_lossy(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "grouping" | "classification" | "group" => Self::Grouping,
            "progress_style" | "progress" | "style" | "followup" => Self::ProgressStyle,
            _ => Self::Terminology,
        }
    }
}

/// 持久化的「秘书偏好」条目（全局或按项目作用域生效）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SecretaryPreference {
    pub pref_id: String,
    /// `None` 表示全局生效；`Some(project_name)` 表示仅针对对应项目/专题生效。
    pub scope_project: Option<String>,
    pub category: SecretaryPrefCategory,
    /// 一句话明确规则，直接拼入后台提示词与 Router 对话上下文。
    pub rule_text: String,
    /// 来源：`clarification` / `inline_correction` / `manual` / `router_chat`。
    pub source: String,
    pub created_at: i64,
    pub updated_at: i64,
}

/// 秘书主动确认的核心疑问类型（严格聚焦高杠杆、跨多轮复用的长期口径）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SecretaryQuestionKind {
    /// 项目/专题归属，或同一项目下并行事项拆合边界。
    Classification,
    /// 高频内部代号用词、事项标题命名或进展描述重点。
    Phrasing,
    /// 持续高频推进项目是否升级为高优主题。
    Priority,
    /// 会话停留在灰色地带时的「待我拍板 / 已收尾」判定习惯。
    Followup,
}

impl SecretaryQuestionKind {
    /// 返回面向用户的中文标签。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::Classification => "归类与拆分",
            Self::Phrasing => "用词与进展",
            Self::Priority => "高优项目",
            Self::Followup => "状态口径",
        }
    }

    /// 转为数据库存储字符串。
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Classification => "classification",
            Self::Phrasing => "phrasing",
            Self::Priority => "priority",
            Self::Followup => "followup",
        }
    }

    /// 从字符串宽松解析。
    pub fn from_str_lossy(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "classification" | "grouping" => Self::Classification,
            "priority" | "focus" => Self::Priority,
            "followup" | "status" => Self::Followup,
            _ => Self::Phrasing,
        }
    }
}

/// 秘书确认卡片上的一键快捷选项（选中即答完，可选写入长期偏好并触发即时联动动作）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SecretaryQuestionOption {
    /// 按钮简短文案（<=16 字）。
    pub label: String,
    /// 选中后自动沉淀为「秘书偏好」的规则文案；为空则不写入偏好。
    #[serde(default)]
    pub pref_rule: Option<String>,
    /// 选中后写入的偏好分类（缺省时按问题类型推断）。
    #[serde(default)]
    pub pref_category: Option<SecretaryPrefCategory>,
    /// 可选联动动作：`set_session_project` / `create_priority_focus` / `mark_session_done` / `refresh_project_digest`。
    #[serde(default)]
    pub action_kind: Option<String>,
    /// 联动动作参数载荷。
    #[serde(default)]
    pub action_payload: Option<serde_json::Value>,
}

/// 秘书主动提出的低打扰确认卡片（默认先猜不阻塞，仅在「待我处理 → 秘书确认」展示，绝不弹系统通知）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SecretaryQuestion {
    pub question_id: String,
    pub kind: SecretaryQuestionKind,
    pub host_id: Option<String>,
    pub project_name: Option<String>,
    pub thread_id: Option<String>,
    /// 稳定去重键：已答过的问题永不复问，已忽略的问题进入 14 天冷却。
    pub dedup_key: String,
    /// 一句话直击核心的问题标题。
    pub question: String,
    /// 说明秘书当前已先怎么处理以及困惑点。
    pub context: String,
    /// 当前已生效的默认猜测，供用户快速评估是否保持默认。
    pub current_guess: String,
    /// 2~3 个一键选项。
    #[serde(default)]
    pub options: Vec<SecretaryQuestionOption>,
    /// `open` / `answered` / `dismissed` / `snoozed`。
    pub state: String,
    pub answer_text: Option<String>,
    pub snoozed_until: Option<i64>,
    pub created_at: i64,
    pub updated_at: i64,
}

/// 跨会话进度统筹生成的确认式建议类型。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProgressSuggestionKind {
    /// 多条未暂缓会话受同一现实阻塞、外部窗口或前置依赖影响，建议一键批量暂缓。
    BatchDefer,
    /// 某条待拍板会话的目标已被其他会话实际解决，建议一键标为已完成跟进。
    CrossSessionComplete,
}

impl ProgressSuggestionKind {
    /// 返回稳定的数据库与协议字符串标识。
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::BatchDefer => "batch_defer",
            Self::CrossSessionComplete => "cross_session_complete",
        }
    }

    /// 宽松解析数据库中的建议类型字符串。
    pub fn from_str_lossy(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "cross_session_complete" => Self::CrossSessionComplete,
            _ => Self::BatchDefer,
        }
    }
}

/// 跨会话「进度建议」卡片中的单条候选会话条目。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProgressSuggestionItem {
    pub host_id: String,
    pub host_name: String,
    pub thread_id: String,
    pub project_name: String,
    pub session_title: String,
    /// 该会话被纳入此建议的具体理由或对照证据。
    #[serde(default)]
    pub reason_snippet: String,
    /// 跨会话收尾场景下，已解决该问题的对照会话 `thread_id`（可选）。
    #[serde(default)]
    pub evidence_thread_id: Option<String>,
}

/// 后台跨会话进度统筹产出的低打扰确认式「进度建议」卡片（绝不静默改写用户会话状态）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProgressSuggestion {
    pub suggestion_id: String,
    pub kind: ProgressSuggestionKind,
    pub dedup_key: String,
    pub title: String,
    pub rationale: String,
    pub suggested_resume_at: Option<i64>,
    #[serde(default)]
    pub suggested_never_remind: bool,
    #[serde(default)]
    pub suggested_condition_note: String,
    #[serde(default)]
    pub items: Vec<ProgressSuggestionItem>,
    /// `open` / `applied` / `dismissed`。
    pub state: String,
    pub created_at: i64,
    pub updated_at: i64,
}

/// Daemon 推送给 GPUI 前端渲染的完整只读状态快照。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DashboardSnapshot {
    pub generated_at: i64,
    pub hosts: Vec<HostInfo>,
    pub sessions: Vec<SessionRecord>,
    pub project_digests: Vec<ProjectDigest>,
    pub priority_focuses: Vec<PriorityFocus>,
    pub priority_todos: Vec<PriorityTodo>,
    pub attention_items: Vec<AttentionItem>,
    pub scheduled_tasks: Vec<ScheduledTask>,
    pub router_messages: Vec<RouterChatMessage>,
    pub router_is_busy: bool,
    pub router_thread_id: Option<String>,
    pub is_quiet_hours: bool,
    pub status_banner: Option<String>,
    #[serde(default)]
    pub model_settings: ModelSettingsView,
    #[serde(default)]
    pub notification_prefs: NotificationPreferences,
    /// 当前处于 `open` 状态的低打扰秘书确认列表（最多 3 条，不计入红/琥珀紧急计数）。
    #[serde(default)]
    pub secretary_questions: Vec<SecretaryQuestion>,
    /// 已记住的秘书长期偏好列表（供设置页管理与编辑）。
    #[serde(default)]
    pub secretary_preferences: Vec<SecretaryPreference>,
    /// 当前处于 `open` 状态的跨会话确认式「进度建议」卡片（低打扰，不弹系统通知，不抬高红/琥珀计数）。
    #[serde(default)]
    pub progress_suggestions: Vec<ProgressSuggestion>,
}

impl DashboardSnapshot {
    /// 统计红色与琥珀色「待我处理」总数，供菜单栏徽标与顶部标签复用。
    pub fn attention_counts(&self) -> (usize, usize) {
        let mut red = 0;
        let mut amber = 0;
        for item in &self.attention_items {
            match item.tier {
                AttentionTier::Red => red += 1,
                AttentionTier::Amber => amber += 1,
            }
        }
        (red, amber)
    }

    /// 返回当前未处理的「秘书确认」数量（仅用于轻提示，不抬高紧急红/琥珀角标或菜单栏红点）。
    pub fn open_secretary_question_count(&self) -> usize {
        self.secretary_questions
            .iter()
            .filter(|q| q.state == "open")
            .count()
    }

    /// 返回当前未处理的跨会话「进度建议」卡片数量（仅在「待我处理」中温和呈现，不抬高紧急角标）。
    pub fn open_progress_suggestion_count(&self) -> usize {
        self.progress_suggestions
            .iter()
            .filter(|s| s.state == "open")
            .count()
    }
}
