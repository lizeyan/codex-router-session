//! GPUI 原生「全宽项目看板 + 置顶 Codex Desktop SuperAgent 联动」主应用根视图与状态管理。

pub mod attention;
pub mod drilldown;
pub mod modals;
pub mod overview;
pub mod top_bar;

use crate::macos::{NotificationAuthStatus, NotificationTarget, open_codex_deep_link};
use crate::text_input::{TextInput, TextInputEvent};
use crate::theme::ThemePalette;
use gpui::{
    App, ClipboardItem, Context, Entity, FocusHandle, Focusable, KeyBinding, Window,
    WindowAppearance, actions, div, prelude::*,
};
use router_core::config::{CROSS_HOST_GROUP_ID, LOCAL_HOST_ID, OTHER_TASKS_PROJECT_NAME};
use router_core::models::{
    ActiveWindow, AppActivationRequest, AttentionItem, AttentionTier, DashboardSnapshot,
    ProgressSuggestion, ProgressSuggestionKind, ProjectCardView, ProjectKey,
    SecretaryPrefCategory, SecretaryQuestion, SessionKey,
};
use router_core::rules::{
    WorkstreamActionBinding, build_codex_deep_link, format_session_brief_state,
    parse_flexible_resume_datetime,
};
use router_core::store::now_unix_ts;
use router_daemon::{DaemonCommand, RouterDaemonHandle};
use std::collections::{HashMap, HashSet};
use std::sync::Arc;

actions!(
    router_app,
    [
        OpenSuperAgentThread,
        RefreshDashboard,
        SwitchOverview,
        SwitchAttention,
        SwitchAllSessions,
        CloseOverlay,
        HideMainWindow,
        QuitRouterApp,
    ]
);

/// 注册主窗口全局快捷键（`⌘J` 打开置顶 SuperAgent 会话、`⌘R` 刷新、`⌘1/2/3` 切视图、`Esc` 关弹窗、`⌘W` 隐藏到菜单栏）。
pub fn bind_app_keys(cx: &mut App) {
    cx.bind_keys([
        KeyBinding::new("cmd-j", OpenSuperAgentThread, None),
        KeyBinding::new("cmd-r", RefreshDashboard, None),
        KeyBinding::new("cmd-1", SwitchOverview, None),
        KeyBinding::new("cmd-2", SwitchAttention, None),
        KeyBinding::new("cmd-3", SwitchAllSessions, None),
        KeyBinding::new("escape", CloseOverlay, None),
        KeyBinding::new("cmd-w", HideMainWindow, None),
        KeyBinding::new("cmd-q", QuitRouterApp, None),
    ]);
}

/// 顶部主内容区当前所处视图模式。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MainViewMode {
    /// 一屏总览：紧急/高优置顶条 + 项目级压缩卡片网格。
    Overview,
    /// 待我处理：红/琥珀两档后台主动事件与待办卡片操作中心。
    Attention,
    /// 全部会话：跨宿主扁平会话检索视图。
    AllSessions,
    /// 项目下钻：单个 `(host_id, project_name)` 下的会话明细视图。
    ProjectDrilldown(ProjectKey),
}

/// 「待我处理」中心的视觉分级过滤器。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AttentionFilter {
    All,
    RedOnly,
    AmberOnly,
    /// 低打扰「进度建议」确认卡视图（跨会话批量暂缓/收尾建议，不计入红/琥珀计数）。
    SuggestionsOnly,
    /// 低打扰「秘书确认」可选问题视图（不计入红/琥珀紧急计数）。
    SecretaryOnly,
}

/// 设置弹窗标签页。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SettingsTab {
    HostsAndNotify,
    Models,
    PriorityFocuses,
    Schedules,
    /// 秘书长期偏好管理（用词/归类/进展表述）与防打扰冷却清理。
    Secretary,
}

/// 标记会话「暂缓推进」时的恢复提醒预设选项。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeferPreset {
    Hours3,
    TomorrowMorning,
    Days3,
    Days7,
    CustomTime,
    NeverRemind,
}

impl DeferPreset {
    /// 返回预设选项的简洁中文标签。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::Hours3 => "3 小时后",
            Self::TomorrowMorning => "明天 09:00",
            Self::Days3 => "3 天后",
            Self::Days7 => "7 天后",
            Self::CustomTime => "指定时间",
            Self::NeverRemind => "永不提醒",
        }
    }
}

/// 「暂缓推进」原生弹窗状态（支持设定某个时间后恢复提醒或永不提醒，以及继续推进条件备注）。
pub struct DeferModalState {
    pub host_id: String,
    pub host_display_name: String,
    pub project_name: String,
    pub thread_id: String,
    pub session_title: String,
    pub brief_state: String,
    pub preset: DeferPreset,
    pub custom_time_input: Entity<TextInput>,
    pub condition_note_input: Entity<TextInput>,
    pub validation_error: Option<String>,
}

/// 「修改归属」原生弹窗状态（允许将会话归入已有项目/专题、新建专题或「其他事项」并锁定，或恢复自动识别）。
pub struct ReassignProjectModalState {
    pub host_id: String,
    pub host_display_name: String,
    pub thread_id: String,
    pub session_title: String,
    pub current_project_name: String,
    pub current_project_source: String,
    /// 快捷点选的归属目标 `(project_name, project_host_id)`；当自定义输入框非空时以输入框为准。
    pub selected_target: Option<(String, Option<String>)>,
    pub custom_name_input: Entity<TextInput>,
    pub validation_error: Option<String>,
}

/// 「纠偏」原生弹窗状态（项目卡片/下钻页一键纠正用词、归类或进展表述并沉淀为「秘书偏好」）。
pub struct CorrectionModalState {
    pub host_id: String,
    pub project_name: String,
    pub scope_global: bool,
    pub category: SecretaryPrefCategory,
    pub refresh_now: bool,
    pub rule_input: Entity<TextInput>,
    pub validation_error: Option<String>,
}

/// 单条跨会话「进度建议」卡片的交互编辑状态（支持勾选/取消会话、微调恢复时间与条件备注）。
pub struct ProgressSuggestionEditorState {
    pub selected: HashSet<(String, String)>,
    pub never_remind: bool,
    pub resume_time_input: Entity<TextInput>,
    pub condition_note_input: Entity<TextInput>,
    pub validation_error: Option<String>,
}

/// 「一屏总览」卡片与行动绑定派生缓存键。
///
/// 设计权衡：滚动、悬浮或切换右侧输入光标时 snapshots 与筛选条件均未变化，
/// 按 `(snapshot_seq, 筛选条件, 分钟桶)` 记忆化 `build_project_cards` 和 `bind_card_actions_to_workstreams`，
/// 避免每帧重复聚合、排序与模糊匹配所有项目卡片。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct OverviewCacheKey {
    pub snapshot_seq: u64,
    pub active_window: ActiveWindow,
    pub host_filter: Option<String>,
    pub active_focus_filter: Option<String>,
    pub search_query: String,
    pub minute_bucket: i64,
}

/// 「一屏总览」派生结果缓存（使用 `Arc` 共享，渲染遍历零拷贝）。
pub(crate) struct OverviewRenderCache {
    pub key: OverviewCacheKey,
    pub cards: Vec<ProjectCardView>,
    pub action_bindings: Vec<WorkstreamActionBinding>,
    pub hidden_deferred_count: usize,
}

/// Codex Router 主窗口根视图实体。
pub struct RouterAppView {
    pub focus_handle: FocusHandle,
    pub daemon: RouterDaemonHandle,
    pub snapshot: Arc<DashboardSnapshot>,
    /// 单调递增快照序号，供前端渲染缓存快速判定快照是否发生变化。
    pub snapshot_seq: u64,
    /// 上一次向子输入框同步主题时的系统外观，外观未变时跳过全量 `Entity::update`。
    pub last_synced_appearance: Option<WindowAppearance>,
    /// 「一屏总览」派生卡片及内联行动绑定缓存。
    pub(crate) overview_cache: Option<Arc<OverviewRenderCache>>,
    pub view_mode: MainViewMode,
    pub active_window: ActiveWindow,
    pub attention_filter: AttentionFilter,
    pub active_focus_filter: Option<String>,
    pub host_filter: Option<String>,
    /// 「全部会话」视图中是否仅筛选展示已暂缓会话。
    pub deferred_only_filter: bool,
    pub fold_automations: bool,
    pub search_input: Entity<TextInput>,
    pub search_query: String,
    pub expanded_subagents: HashSet<SessionKey>,
    pub defer_modal: Option<DeferModalState>,
    pub reassign_modal: Option<ReassignProjectModalState>,
    pub correction_modal: Option<CorrectionModalState>,
    pub settings_open: bool,
    pub settings_tab: SettingsTab,
    /// macOS 系统通知中心实时授权状态与最近测试/投递诊断反馈。
    pub notification_auth_status: NotificationAuthStatus,
    pub notification_feedback: Option<String>,
    /// 「秘书确认」卡片当前展开自定义回答输入框的问题 ID（共享单个输入框，避免状态冗余）。
    pub active_secretary_question_id: Option<String>,
    pub secretary_answer_input: Entity<TextInput>,
    /// 跨会话「进度建议」卡片的勾选与恢复时间编辑状态（按 `suggestion_id` 懒初始化并在关闭后自动回收）。
    pub progress_suggestion_editors: HashMap<String, ProgressSuggestionEditorState>,
    // 设置页：新增「秘书偏好」表单
    pub pref_scope_input: Entity<TextInput>,
    pub pref_rule_input: Entity<TextInput>,
    pub pref_category: SecretaryPrefCategory,
    // 设置页：新建高优主题表单
    pub focus_name_input: Entity<TextInput>,
    pub focus_desc_input: Entity<TextInput>,
    pub focus_projects_input: Entity<TextInput>,
    pub focus_keywords_input: Entity<TextInput>,
    pub focus_scope_is_project: bool,
    /// 标记需要高亮滚动关注的特定会话（如点击系统通知跳转时）。
    pub highlighted_thread: Option<SessionKey>,
    /// 应用前端本地瞬态提示条（例如交接 SuperAgent 复制成功提示），按时间戳自动过期（12 秒）。
    pub local_status_banner: Option<(String, i64)>,
}

impl Focusable for RouterAppView {
    fn focus_handle(&self, _cx: &App) -> FocusHandle {
        self.focus_handle.clone()
    }
}

impl RouterAppView {
    /// 创建根视图并启动对 Daemon `watch::Receiver<Arc<DashboardSnapshot>>` 的异步实时订阅。
    pub fn new(daemon: RouterDaemonHandle, cx: &mut Context<Self>) -> Self {
        // 先订阅再读取首帧快照并标记已消费，彻底消除 subscribe 与首帧读取之间的竞态漏帧
        let mut snap_rx = daemon.subscribe_snapshots();
        let initial_snapshot = snap_rx.borrow_and_update().clone();
        let search_input = cx.new(|cx| TextInput::new("搜索项目 / 会话 / TODO...", cx));
        let focus_name_input = cx.new(|cx| TextInput::new("主题名（如：FaultScout 超时优化）", cx));
        let focus_desc_input =
            cx.new(|cx| TextInput::new_multiline("关注目标与范围说明", 2, 4, false, cx));
        let focus_projects_input = cx.new(|cx| TextInput::new("关联项目（逗号分隔，可留空）", cx));
        let focus_keywords_input = cx.new(|cx| TextInput::new("关键词（逗号分隔）", cx));
        let secretary_answer_input = cx.new(|cx| {
            TextInput::new(
                "输入你的口径或偏好（回车或点「记住并应用」立即生效）",
                cx,
            )
        });
        let pref_scope_input =
            cx.new(|cx| TextInput::new("留空 = 全局生效，或填项目名（如 FaultScout）", cx));
        let pref_rule_input = cx.new(|cx| {
            TextInput::new_multiline(
                "一句话规则，如：把 procedure memory 叫「流程记忆」；不要合并无关子任务",
                2,
                4,
                false,
                cx,
            )
        });

        cx.subscribe(&secretary_answer_input, |this, _, evt: &TextInputEvent, cx| {
            if let TextInputEvent::Submitted = evt {
                if let Some(qid) = this.active_secretary_question_id.clone() {
                    if let Some(q) = this
                        .snapshot
                        .secretary_questions
                        .iter()
                        .find(|q| q.question_id == qid)
                        .cloned()
                    {
                        this.submit_secretary_custom_answer(&q, cx);
                    }
                }
            }
        })
        .detach();

        cx.subscribe(&search_input, |this, _, evt: &TextInputEvent, cx| {
            if let TextInputEvent::Changed(q) = evt {
                this.search_query = q.trim().to_string();
                cx.notify();
            }
        })
        .detach();

        // 后台订阅 Daemon 快照流，每次状态变化零拷贝刷新界面
        cx.spawn(async move |this, cx| {
            while snap_rx.changed().await.is_ok() {
                let next_snap = snap_rx.borrow_and_update().clone();
                let updated = this.update(cx, |view, cx| {
                    view.snapshot = next_snap;
                    view.snapshot_seq = view.snapshot_seq.wrapping_add(1);
                    cx.notify();
                });
                if updated.is_err() {
                    break;
                }
            }
        })
        .detach();

        Self {
            focus_handle: cx.focus_handle(),
            daemon,
            snapshot: initial_snapshot,
            snapshot_seq: 0,
            last_synced_appearance: None,
            overview_cache: None,
            view_mode: MainViewMode::Overview,
            active_window: ActiveWindow::Hours72,
            attention_filter: AttentionFilter::All,
            active_focus_filter: None,
            host_filter: None,
            deferred_only_filter: false,
            fold_automations: true,
            search_input,
            search_query: String::new(),
            expanded_subagents: HashSet::new(),
            defer_modal: None,
            reassign_modal: None,
            correction_modal: None,
            settings_open: false,
            settings_tab: SettingsTab::HostsAndNotify,
            notification_auth_status: NotificationAuthStatus::Unknown,
            notification_feedback: None,
            active_secretary_question_id: None,
            secretary_answer_input,
            progress_suggestion_editors: HashMap::new(),
            pref_scope_input,
            pref_rule_input,
            pref_category: SecretaryPrefCategory::Terminology,
            focus_name_input,
            focus_desc_input,
            focus_projects_input,
            focus_keywords_input,
            focus_scope_is_project: false,
            highlighted_thread: None,
            local_status_banner: None,
        }
    }

    /// 响应点击 macOS 系统通知或菜单栏动作后的导航定位。
    pub fn navigate_to_notification_target(
        &mut self,
        target: NotificationTarget,
        cx: &mut Context<Self>,
    ) {
        self.settings_open = false;
        match target.target_kind.as_str() {
            "session" | "project" => {
                if let (Some(hid), Some(proj)) = (target.host_id, target.project_name) {
                    // 跨宿主归并的会话需按最新 `project_key()` 定位到真实卡片下钻页，避免落到旧的 `(host_id, project)` 空页
                    let resolved_pk = target
                        .thread_id
                        .as_deref()
                        .and_then(|tid| {
                            self.snapshot
                                .sessions
                                .iter()
                                .find(|s| s.host_id == hid && s.thread_id == tid)
                                .map(|s| s.project_key())
                        })
                        .unwrap_or_else(|| ProjectKey::new(&hid, &proj));
                    self.view_mode = MainViewMode::ProjectDrilldown(resolved_pk);
                    self.highlighted_thread = target
                        .thread_id
                        .map(|tid| SessionKey::new(hid, tid));
                } else {
                    self.view_mode = MainViewMode::Attention;
                }
            }
            _ => {
                self.view_mode = MainViewMode::Attention;
                self.attention_filter = AttentionFilter::All;
            }
        }
        cx.notify();
    }

    /// 响应来自 SuperAgent 卡片（`card_open_app` MCP IPC）的窗口激活与目标视图跳转。
    pub fn apply_app_activation_request(
        &mut self,
        req: AppActivationRequest,
        cx: &mut Context<Self>,
    ) {
        self.settings_open = false;
        self.defer_modal = None;
        self.reassign_modal = None;
        self.correction_modal = None;
        match req.target_kind.as_str() {
            "overview" => {
                self.view_mode = MainViewMode::Overview;
                self.highlighted_thread = None;
            }
            "attention" => {
                self.view_mode = MainViewMode::Attention;
                self.attention_filter = AttentionFilter::All;
                self.highlighted_thread = None;
            }
            "all_sessions" => {
                self.view_mode = MainViewMode::AllSessions;
                self.deferred_only_filter = false;
                self.highlighted_thread = None;
            }
            "settings" => {
                self.settings_open = true;
                crate::macos::refresh_notification_auth_status();
            }
            "project" | "session" => {
                let matched_session = req
                    .thread_id
                    .as_deref()
                    .filter(|s| !s.trim().is_empty())
                    .and_then(|tid| {
                        self.snapshot.sessions.iter().find(|s| {
                            s.thread_id == tid
                                && req
                                    .host_id
                                    .as_deref()
                                    .filter(|h| !h.trim().is_empty())
                                    .is_none_or(|h| s.host_id == h)
                        })
                    });
                if let Some(sess) = matched_session {
                    self.view_mode = MainViewMode::ProjectDrilldown(sess.project_key());
                    self.highlighted_thread =
                        Some(SessionKey::new(&sess.host_id, &sess.thread_id));
                } else if let Some(proj) = req
                    .project_name
                    .as_deref()
                    .filter(|s| !s.trim().is_empty())
                {
                    let pk = self
                        .snapshot
                        .sessions
                        .iter()
                        .find(|s| {
                            s.project_name == proj
                                && req
                                    .host_id
                                    .as_deref()
                                    .filter(|h| !h.trim().is_empty())
                                    .is_none_or(|h| {
                                        s.host_id == h || s.effective_project_host_id() == h
                                    })
                        })
                        .map(|s| s.project_key())
                        .unwrap_or_else(|| {
                            let hid = req.host_id.as_deref().unwrap_or(LOCAL_HOST_ID);
                            ProjectKey::new(hid, proj)
                        });
                    self.view_mode = MainViewMode::ProjectDrilldown(pk);
                    self.highlighted_thread = None;
                } else {
                    self.view_mode = MainViewMode::Overview;
                    self.highlighted_thread = None;
                }
            }
            _ => {
                self.view_mode = MainViewMode::Overview;
                self.highlighted_thread = None;
            }
        }
        cx.notify();
    }

    /// 在 Codex Desktop 中打开置顶的 `SuperAgent` 会话；若尚未完成初始化则委托 Daemon 建卡置顶后自动拉起。
    pub fn open_superagent_thread(&mut self, cx: &mut Context<Self>) {
        if let Some(tid) = self
            .snapshot
            .router_thread_id
            .as_deref()
            .filter(|s| !s.trim().is_empty())
        {
            let link = build_codex_deep_link(LOCAL_HOST_ID, tid);
            open_codex_deep_link(&link);
        } else {
            self.daemon
                .send(DaemonCommand::EnsureSuperAgentThread { open_after: true });
        }
        cx.notify();
    }

    /// 同步 macOS 通知中心实时授权状态到主窗口视图。
    ///
    /// 当用户在系统设置中开启允许通知并切回应用时，自动把旧的「关闭/拦截/拒绝」类提示替换为就绪文案。
    pub fn sync_notification_auth_status(
        &mut self,
        status: NotificationAuthStatus,
        cx: &mut Context<Self>,
    ) {
        self.notification_auth_status = status;
        if status == NotificationAuthStatus::Authorized
            && self
                .notification_feedback
                .as_deref()
                .is_some_and(crate::macos::is_stale_denied_notification_feedback)
        {
            self.notification_feedback = Some(
                "macOS 系统通知已授权，点击「发送测试通知」即可验证右上角横幅。".to_string(),
            );
        }
        cx.notify();
    }

    /// 更新系统通知测试/投递诊断反馈文案。
    pub fn set_notification_feedback(
        &mut self,
        feedback: Option<String>,
        cx: &mut Context<Self>,
    ) {
        self.notification_feedback = feedback;
        cx.notify();
    }

    /// 打开项目级「纠偏」轻量弹窗，直接沉淀一条用词/归类/进展表述偏好并可选立即重算该项目汇总。
    pub fn open_correction_modal(
        &mut self,
        host_id: &str,
        project_name: &str,
        cx: &mut Context<Self>,
    ) {
        let rule_input = cx.new(|cx| {
            TextInput::new_multiline(
                "一句话告诉秘书怎么改，例如：把「xxx」叫「yyy」；A 和 B 两个会话分开列进展；进展重点写业务结果",
                2,
                4,
                false,
                cx,
            )
        });
        self.defer_modal = None;
        self.reassign_modal = None;
        self.last_synced_appearance = None;
        self.correction_modal = Some(CorrectionModalState {
            host_id: host_id.to_string(),
            project_name: project_name.to_string(),
            scope_global: false,
            category: SecretaryPrefCategory::Terminology,
            refresh_now: true,
            rule_input,
            validation_error: None,
        });
        cx.notify();
    }

    /// 校验并提交「纠偏」弹窗，写入「秘书偏好」并按勾选项立即刷新当前项目汇总。
    pub fn submit_correction_modal(&mut self, cx: &mut Context<Self>) {
        let Some(modal) = self.correction_modal.as_mut() else {
            return;
        };
        let rule_text = modal.rule_input.read(cx).text().trim().to_string();
        if rule_text.is_empty() {
            modal.validation_error = Some("请先输入一条具体的偏好或纠正说明".to_string());
            cx.notify();
            return;
        }
        let scope_project = if modal.scope_global {
            None
        } else {
            Some(modal.project_name.clone())
        };
        let category = modal.category;
        let refresh_project = if modal.refresh_now {
            Some(ProjectKey::new(&modal.host_id, &modal.project_name))
        } else {
            None
        };
        self.correction_modal = None;
        self.daemon.send(DaemonCommand::SaveSecretaryPreference {
            scope_project,
            category,
            rule_text,
            source: "inline_correction".to_string(),
            refresh_project,
        });
        cx.notify();
    }

    /// 展开或收起某条「秘书确认」卡片的自定义回答输入框。
    pub fn toggle_secretary_custom_answer(
        &mut self,
        question_id: &str,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.active_secretary_question_id.as_deref() == Some(question_id) {
            self.active_secretary_question_id = None;
            cx.notify();
            return;
        }
        self.active_secretary_question_id = Some(question_id.to_string());
        let inp = self.secretary_answer_input.clone();
        inp.update(cx, |i, cx| i.clear(cx));
        inp.read(cx).focus_handle(cx).focus(window);
        cx.notify();
    }

    /// 提交某条「秘书确认」的自定义文字回答并沉淀为长期「秘书偏好」。
    pub fn submit_secretary_custom_answer(
        &mut self,
        question: &SecretaryQuestion,
        cx: &mut Context<Self>,
    ) {
        let raw = self.secretary_answer_input.read(cx).text();
        let answer_text = raw.trim().to_string();
        if answer_text.is_empty() {
            return;
        }
        self.active_secretary_question_id = None;
        let inp = self.secretary_answer_input.clone();
        inp.update(cx, |i, cx| i.clear(cx));
        self.daemon.send(DaemonCommand::AnswerSecretaryQuestion {
            question_id: question.question_id.clone(),
            answer_text,
            save_as_preference: true,
            pref_category: None,
            scope_project: question.project_name.clone(),
            action_kind: None,
            action_payload: None,
        });
        cx.notify();
    }

    /// 按当前打开的跨会话「进度建议」同步编辑状态映射：为新卡片预填全部候选会话与建议时间，并回收已关闭卡片的输入框。
    fn sync_progress_suggestion_editors(
        &mut self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) {
        let open_ids: HashSet<String> = self
            .snapshot
            .progress_suggestions
            .iter()
            .filter(|s| s.state == "open")
            .map(|s| s.suggestion_id.clone())
            .collect();
        self.progress_suggestion_editors
            .retain(|id, _| open_ids.contains(id));

        let now = now_unix_ts();
        let suggestions: Vec<ProgressSuggestion> = self
            .snapshot
            .progress_suggestions
            .iter()
            .filter(|s| s.state == "open")
            .cloned()
            .collect();
        for sug in suggestions {
            if self
                .progress_suggestion_editors
                .contains_key(&sug.suggestion_id)
            {
                continue;
            }
            let default_resume_ts = sug
                .suggested_resume_at
                .filter(|ts| *ts > now)
                .or_else(|| modals::compute_defer_preset_resume_at(DeferPreset::TomorrowMorning, now))
                .unwrap_or(now + 24 * 3600);
            let initial_time_text = modals::format_local_datetime_zh(default_resume_ts);
            let initial_note = sug.suggested_condition_note.clone();
            let resume_time_input = cx.new(|cx| {
                let mut inp = TextInput::new("YYYY-MM-DD HH:MM（如 2027-01-04 09:00）", cx);
                inp.set_text(initial_time_text, cx);
                inp.apply_colors(
                    palette.bg_surface,
                    palette.border,
                    palette.accent,
                    palette.text_primary,
                    palette.text_muted,
                    palette.accent,
                );
                inp
            });
            let condition_note_input = cx.new(|cx| {
                let mut inp = TextInput::new("备注之后恢复推进的条件（选填）", cx);
                if !initial_note.trim().is_empty() {
                    inp.set_text(initial_note, cx);
                }
                inp.apply_colors(
                    palette.bg_surface,
                    palette.border,
                    palette.accent,
                    palette.text_primary,
                    palette.text_muted,
                    palette.accent,
                );
                inp
            });
            let selected: HashSet<(String, String)> = sug
                .items
                .iter()
                .map(|it| (it.host_id.clone(), it.thread_id.clone()))
                .collect();
            self.progress_suggestion_editors.insert(
                sug.suggestion_id,
                ProgressSuggestionEditorState {
                    selected,
                    never_remind: sug.suggested_never_remind,
                    resume_time_input,
                    condition_note_input,
                    validation_error: None,
                },
            );
        }
    }

    /// 切换跨会话「进度建议」卡片中某条候选会话的勾选状态。
    pub fn toggle_progress_suggestion_target(
        &mut self,
        suggestion_id: &str,
        target: (String, String),
        cx: &mut Context<Self>,
    ) {
        if let Some(editor) = self.progress_suggestion_editors.get_mut(suggestion_id) {
            if !editor.selected.remove(&target) {
                editor.selected.insert(target);
            }
            editor.validation_error = None;
            cx.notify();
        }
    }

    /// 为批量暂缓「进度建议」卡片应用快捷恢复时间预设（如明天 09:00 / 3 天后 / 7 天后 / 永不提醒）。
    pub fn apply_progress_suggestion_preset(
        &mut self,
        suggestion_id: &str,
        preset: DeferPreset,
        cx: &mut Context<Self>,
    ) {
        let Some(editor) = self.progress_suggestion_editors.get_mut(suggestion_id) else {
            return;
        };
        editor.validation_error = None;
        if preset == DeferPreset::NeverRemind {
            editor.never_remind = true;
            cx.notify();
            return;
        }
        editor.never_remind = false;
        let now = now_unix_ts();
        if let Some(ts) = modals::compute_defer_preset_resume_at(preset, now) {
            let text = modals::format_local_datetime_zh(ts);
            let inp = editor.resume_time_input.clone();
            inp.update(cx, |i, cx| i.set_text(text, cx));
        }
        cx.notify();
    }

    /// 校验并提交用户确认后的跨会话「进度建议」（仅对勾选会话批量执行暂缓或标记完成）。
    pub fn submit_progress_suggestion(
        &mut self,
        sug: &ProgressSuggestion,
        cx: &mut Context<Self>,
    ) {
        let Some(editor) = self.progress_suggestion_editors.get(&sug.suggestion_id) else {
            return;
        };
        let selected_targets: Vec<(String, String)> = sug
            .items
            .iter()
            .filter(|it| {
                editor
                    .selected
                    .contains(&(it.host_id.clone(), it.thread_id.clone()))
            })
            .map(|it| (it.host_id.clone(), it.thread_id.clone()))
            .collect();
        if selected_targets.is_empty() {
            if let Some(ed) = self.progress_suggestion_editors.get_mut(&sug.suggestion_id) {
                ed.validation_error = Some("请至少勾选 1 条会话后再执行".to_string());
            }
            cx.notify();
            return;
        }

        let never_remind = editor.never_remind;
        let resume_text = editor.resume_time_input.read(cx).text();
        let note_text = editor.condition_note_input.read(cx).text();
        let condition_note = {
            let trimmed = note_text.trim();
            (!trimmed.is_empty()).then(|| trimmed.to_string())
        };

        let resume_at = if sug.kind == ProgressSuggestionKind::BatchDefer && !never_remind {
            let now = now_unix_ts();
            match parse_flexible_resume_datetime(&resume_text, now) {
                Some(ts) if ts > now => Some(ts),
                Some(_) => {
                    if let Some(ed) = self.progress_suggestion_editors.get_mut(&sug.suggestion_id) {
                        ed.validation_error = Some("恢复时间需要晚于当前时刻".to_string());
                    }
                    cx.notify();
                    return;
                }
                None => {
                    if let Some(ed) = self.progress_suggestion_editors.get_mut(&sug.suggestion_id) {
                        ed.validation_error =
                            Some("时间格式无效，示例：2027-01-04 09:00 或 2027-01-04".to_string());
                    }
                    cx.notify();
                    return;
                }
            }
        } else {
            None
        };

        if let Some(ed) = self.progress_suggestion_editors.get_mut(&sug.suggestion_id) {
            ed.validation_error = None;
        }
        self.daemon.send(DaemonCommand::ApplyProgressSuggestion {
            suggestion_id: sug.suggestion_id.clone(),
            selected_targets,
            resume_at,
            never_remind,
            condition_note,
        });
        cx.notify();
    }

    /// 点击「去 SuperAgent 细聊 ↗」：将秘书确认的精简上下文复制到剪贴板，并在 Codex Desktop 中打开置顶 SuperAgent 会话。
    pub fn discuss_secretary_question_in_superagent(
        &mut self,
        question: &SecretaryQuestion,
        cx: &mut Context<Self>,
    ) {
        let prefix = match question.project_name.as_deref().filter(|s| !s.trim().is_empty()) {
            Some(proj) => format!("关于项目「{proj}」的秘书确认「{}」", question.question),
            None => format!("关于秘书确认「{}」", question.question),
        };
        let prefill = if question.current_guess.trim().is_empty() {
            format!("{prefix}，我想补充一下口径：")
        } else {
            format!(
                "{prefix}（当前默认：{}），我想调整为：",
                question.current_guess.trim()
            )
        };
        cx.write_to_clipboard(ClipboardItem::new_string(prefill));
        self.open_superagent_thread(cx);
    }

    /// 将派发或新建会话请求交接给 Codex Desktop 置顶 SuperAgent：
    /// 把包含宿主、项目、目标会话、关联 TODO 与建议指令的结构化上下文写入剪贴板，
    /// 展示顶部轻提示后通过 `codex://` 拉起置顶 SuperAgent 会话，由 Desktop 原生 `mcp__codex_app` 执行实际写入。
    #[allow(clippy::too_many_arguments)]
    pub fn handoff_dispatch_to_superagent(
        &mut self,
        host_id: &str,
        project_name: &str,
        thread_id: Option<&str>,
        session_title: Option<&str>,
        todo_id: Option<&str>,
        suggested_prompt: &str,
        create_new: bool,
        cx: &mut Context<Self>,
    ) {
        let host_display = modals::resolve_host_display_name(host_id, &self.snapshot.hosts);
        let handoff_text = build_superagent_dispatch_handoff_prompt(
            host_id,
            &host_display,
            project_name,
            thread_id,
            session_title,
            todo_id,
            suggested_prompt,
            create_new,
        );
        cx.write_to_clipboard(ClipboardItem::new_string(handoff_text));
        let banner = if create_new {
            format!(
                "已复制「{project_name}」新建会话上下文并打开 SuperAgent，请在 Codex Desktop 粘贴发送（⌘V）。"
            )
        } else {
            format!(
                "已复制「{project_name}」派发上下文并打开 SuperAgent，请在 Codex Desktop 粘贴发送（⌘V）。"
            )
        };
        self.local_status_banner = Some((banner, now_unix_ts()));
        self.open_superagent_thread(cx);
    }

    /// 打开指定会话的「暂缓推进」确认弹窗（已暂缓的会话会自动回填既有提醒设置与推进条件）。
    pub fn open_defer_modal(
        &mut self,
        host_id: &str,
        thread_id: &str,
        cx: &mut Context<Self>,
    ) {
        let Some(sess) = self
            .snapshot
            .sessions
            .iter()
            .find(|s| s.host_id == host_id && s.thread_id == thread_id)
            .cloned()
        else {
            return;
        };

        let now = now_unix_ts();
        let (preset, init_custom_time) = if sess.defer.never_remind {
            (DeferPreset::NeverRemind, String::new())
        } else if let Some(ts) = sess.defer.resume_at.filter(|ts| *ts > now) {
            (
                DeferPreset::CustomTime,
                modals::format_local_datetime_zh(ts),
            )
        } else {
            (DeferPreset::TomorrowMorning, String::new())
        };
        let init_note = sess.defer.condition_note.clone().unwrap_or_default();

        let custom_time_input = cx.new(|cx| {
            let mut inp = TextInput::new("如 2026-05-01 09:00、05-01 14:30 或 18:00", cx);
            if !init_custom_time.is_empty() {
                inp.set_text(init_custom_time, cx);
            }
            inp
        });
        let condition_note_input = cx.new(|cx| {
            let mut inp =
                TextInput::new("选填，如：等线上开关口径确认或上游 MR 合入后再继续", cx);
            if !init_note.is_empty() {
                inp.set_text(init_note, cx);
            }
            inp
        });

        let host_display_name =
            modals::resolve_host_display_name(&sess.host_id, &self.snapshot.hosts);
        let brief_state = format_session_brief_state(&sess);

        self.reassign_modal = None;
        self.correction_modal = None;
        // 弹窗新建了 TextInput 实体，强制下一帧同步一次当前主题配色
        self.last_synced_appearance = None;
        self.defer_modal = Some(DeferModalState {
            host_id: sess.host_id,
            host_display_name,
            project_name: sess.project_name,
            thread_id: sess.thread_id,
            session_title: sess.display_title,
            brief_state,
            preset,
            custom_time_input,
            condition_note_input,
            validation_error: None,
        });
        cx.notify();
    }

    /// 校验并提交「暂缓推进」弹窗，发送 `DaemonCommand::DeferSession` 到后台引擎。
    pub fn submit_defer_modal(&mut self, cx: &mut Context<Self>) {
        let Some(modal) = self.defer_modal.as_mut() else {
            return;
        };
        let now = now_unix_ts();
        let (resume_at, never_remind) = match modal.preset {
            DeferPreset::NeverRemind => (None, true),
            DeferPreset::CustomTime => {
                let raw = modal.custom_time_input.read(cx).text();
                match modals::parse_custom_defer_datetime(&raw, now) {
                    Ok(ts) => (Some(ts), false),
                    Err(err_msg) => {
                        modal.validation_error = Some(err_msg);
                        cx.notify();
                        return;
                    }
                }
            }
            other => (modals::compute_defer_preset_resume_at(other, now), false),
        };

        let note_raw = modal.condition_note_input.read(cx).text();
        let condition_note = {
            let trimmed = note_raw.trim();
            (!trimmed.is_empty()).then(|| trimmed.to_string())
        };
        let host_id = modal.host_id.clone();
        let thread_id = modal.thread_id.clone();

        self.defer_modal = None;
        self.daemon.send(DaemonCommand::DeferSession {
            host_id,
            thread_id,
            resume_at,
            never_remind,
            condition_note,
        });
        cx.notify();
    }

    /// 打开指定会话的「修改归属」原生弹窗，支持改分到已有项目/专题、新建专题或恢复自动识别。
    pub fn open_reassign_modal(
        &mut self,
        host_id: &str,
        thread_id: &str,
        cx: &mut Context<Self>,
    ) {
        let Some(sess) = self
            .snapshot
            .sessions
            .iter()
            .find(|s| s.host_id == host_id && s.thread_id == thread_id)
            .cloned()
        else {
            return;
        };
        let custom_name_input =
            cx.new(|cx| TextInput::new("或输入新专题名，例如：Codex Router", cx));
        cx.subscribe(&custom_name_input, |this, _, evt: &TextInputEvent, cx| {
            match evt {
                TextInputEvent::Changed(raw) => {
                    if let Some(m) = &mut this.reassign_modal {
                        if !raw.trim().is_empty() {
                            m.selected_target = None;
                        }
                        m.validation_error = None;
                        cx.notify();
                    }
                }
                TextInputEvent::Submitted => {
                    this.submit_reassign_modal(cx);
                }
            }
        })
        .detach();

        let host_display_name =
            modals::resolve_host_display_name(&sess.host_id, &self.snapshot.hosts);
        let selected_target = Some((sess.project_name.clone(), sess.project_host_id.clone()));

        self.defer_modal = None;
        self.correction_modal = None;
        // 弹窗新建了 TextInput 实体，强制下一帧同步一次当前主题配色
        self.last_synced_appearance = None;
        self.reassign_modal = Some(ReassignProjectModalState {
            host_id: sess.host_id,
            host_display_name,
            thread_id: sess.thread_id,
            session_title: sess.display_title,
            current_project_name: sess.project_name,
            current_project_source: sess.project_source,
            selected_target,
            custom_name_input,
            validation_error: None,
        });
        cx.notify();
    }

    /// 校验并提交「修改归属」弹窗，发送 `DaemonCommand::SetSessionProject` 永久锁定归属。
    pub fn submit_reassign_modal(&mut self, cx: &mut Context<Self>) {
        let Some(modal) = self.reassign_modal.as_mut() else {
            return;
        };
        let custom_raw = modal.custom_name_input.read(cx).text();
        let custom_trimmed = custom_raw.trim();
        let session_host_id = modal.host_id.clone();
        let thread_id = modal.thread_id.clone();

        let (target_name, target_project_host_id) = if !custom_trimmed.is_empty() {
            if custom_trimmed == OTHER_TASKS_PROJECT_NAME {
                (
                    OTHER_TASKS_PROJECT_NAME.to_string(),
                    Some(CROSS_HOST_GROUP_ID.to_string()),
                )
            } else {
                // 若手动输入的名字恰好命中已有正式项目或专题，复用其规范名与分组宿主，避免建出重复卡片
                let q_lower = custom_trimmed.to_ascii_lowercase();
                let same_host_desktop = self.snapshot.sessions.iter().find(|s| {
                    s.project_source == "desktop"
                        && s.host_id == session_host_id
                        && s.project_name.to_ascii_lowercase() == q_lower
                });
                let any_desktop = self.snapshot.sessions.iter().find(|s| {
                    s.project_source == "desktop"
                        && s.project_name.to_ascii_lowercase() == q_lower
                });
                let existing_topic = self.snapshot.sessions.iter().find(|s| {
                    s.project_source != "desktop"
                        && s.project_name != OTHER_TASKS_PROJECT_NAME
                        && s.project_name.to_ascii_lowercase() == q_lower
                });
                if let Some(m) = same_host_desktop {
                    (m.project_name.clone(), None)
                } else if let Some(m) = any_desktop {
                    (
                        m.project_name.clone(),
                        Some(m.effective_project_host_id().to_string()),
                    )
                } else if let Some(m) = existing_topic {
                    (
                        m.project_name.clone(),
                        Some(m.effective_project_host_id().to_string()),
                    )
                } else {
                    (
                        custom_trimmed.to_string(),
                        Some(CROSS_HOST_GROUP_ID.to_string()),
                    )
                }
            }
        } else if let Some((name, phid)) = modal.selected_target.clone() {
            (name, phid)
        } else {
            modal.validation_error = Some("请选择已有项目/专题，或输入新的专题名称".to_string());
            cx.notify();
            return;
        };

        let normalized_phid = target_project_host_id
            .filter(|h| !h.trim().is_empty() && h.as_str() != session_host_id.as_str());

        self.reassign_modal = None;
        self.daemon.send(DaemonCommand::SetSessionProject {
            host_id: session_host_id,
            thread_id,
            project_name: target_name,
            project_host_id: normalized_phid,
        });
        cx.notify();
    }

    /// 返回某会话关联的最高级别「待我处理」项（用于会话列表左侧红/琥珀高亮条）。
    pub fn session_attention_tier(&self, host_id: &str, thread_id: &str) -> Option<AttentionTier> {
        let mut best: Option<AttentionTier> = None;
        for item in &self.snapshot.attention_items {
            if item.host_id == host_id && item.thread_id.as_deref() == Some(thread_id) {
                best = Some(match best {
                    Some(prev) => prev.min(item.tier),
                    None => item.tier,
                });
            }
        }
        best
    }

    /// 收集指定会话关联的全部待处理卡片（用于判断展示重试/压缩/标记完成等快捷按钮）。
    pub fn session_attention_items(&self, host_id: &str, thread_id: &str) -> Vec<&AttentionItem> {
        self.snapshot
            .attention_items
            .iter()
            .filter(|i| i.host_id == host_id && i.thread_id.as_deref() == Some(thread_id))
            .collect()
    }

    /// 将主题配色同步到所有子文本输入框，确保亮/暗色切换无割裂感。
    fn sync_input_themes(&self, palette: &ThemePalette, cx: &mut Context<Self>) {
        let apply = |inp: &Entity<TextInput>, cx: &mut Context<Self>| {
            inp.update(cx, |i, _| {
                i.apply_colors(
                    palette.bg_surface,
                    palette.border,
                    palette.accent,
                    palette.text_primary,
                    palette.text_muted,
                    palette.accent,
                );
            });
        };
        apply(&self.search_input, cx);
        apply(&self.focus_name_input, cx);
        apply(&self.focus_desc_input, cx);
        apply(&self.focus_projects_input, cx);
        apply(&self.focus_keywords_input, cx);
        apply(&self.secretary_answer_input, cx);
        apply(&self.pref_scope_input, cx);
        apply(&self.pref_rule_input, cx);
        if let Some(modal) = &self.defer_modal {
            apply(&modal.custom_time_input, cx);
            apply(&modal.condition_note_input, cx);
        }
        if let Some(modal) = &self.reassign_modal {
            apply(&modal.custom_name_input, cx);
        }
        if let Some(modal) = &self.correction_modal {
            apply(&modal.rule_input, cx);
        }
        for editor in self.progress_suggestion_editors.values() {
            apply(&editor.resume_time_input, cx);
            apply(&editor.condition_note_input, cx);
        }
    }
}

impl Render for RouterAppView {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let appearance = window.appearance();
        let palette = ThemePalette::for_appearance(appearance);
        if self.last_synced_appearance != Some(appearance) {
            self.sync_input_themes(&palette, cx);
            self.last_synced_appearance = Some(appearance);
        }
        if self.view_mode == MainViewMode::Attention {
            self.sync_progress_suggestion_editors(&palette, cx);
        }

        let main_body = match &self.view_mode {
            MainViewMode::Overview => self.render_overview(window, &palette, cx).into_any_element(),
            MainViewMode::Attention => self.render_attention(&palette, cx).into_any_element(),
            MainViewMode::AllSessions => self.render_all_sessions(&palette, cx).into_any_element(),
            MainViewMode::ProjectDrilldown(pk) => {
                let pk = pk.clone();
                self.render_project_drilldown(&pk, &palette, cx)
                    .into_any_element()
            }
        };

        let mut root = div()
            .track_focus(&self.focus_handle)
            .on_action(cx.listener(|this, _: &OpenSuperAgentThread, _, cx| {
                this.open_superagent_thread(cx);
            }))
            .on_action(cx.listener(|this, _: &RefreshDashboard, _, cx| {
                this.daemon.send(DaemonCommand::RefreshNow);
                cx.notify();
            }))
            .on_action(cx.listener(|this, _: &SwitchOverview, _, cx| {
                this.view_mode = MainViewMode::Overview;
                cx.notify();
            }))
            .on_action(cx.listener(|this, _: &SwitchAttention, _, cx| {
                this.view_mode = MainViewMode::Attention;
                cx.notify();
            }))
            .on_action(cx.listener(|this, _: &SwitchAllSessions, _, cx| {
                this.view_mode = MainViewMode::AllSessions;
                this.deferred_only_filter = false;
                cx.notify();
            }))
            .on_action(cx.listener(|this, _: &CloseOverlay, _, cx| {
                if this.correction_modal.is_some() {
                    this.correction_modal = None;
                } else if this.reassign_modal.is_some() {
                    this.reassign_modal = None;
                } else if this.defer_modal.is_some() {
                    this.defer_modal = None;
                } else if this.settings_open {
                    this.settings_open = false;
                }
                cx.notify();
            }))
            .on_action(cx.listener(|_, _: &HideMainWindow, window, _| {
                // ⌘W 只关闭/隐藏主窗口，后台 Daemon 与菜单栏图标继续常驻运行
                window.remove_window();
            }))
            .on_action(cx.listener(|this, _: &QuitRouterApp, _, cx| {
                this.daemon.send(DaemonCommand::Shutdown);
                cx.quit();
            }))
            .relative()
            .size_full()
            .flex()
            .flex_col()
            .bg(palette.bg_canvas)
            .text_color(palette.text_primary)
            .child(self.render_top_bar(&palette, cx));

        let active_banner: Option<String> = self
            .local_status_banner
            .as_ref()
            .filter(|(_, ts)| now_unix_ts().saturating_sub(*ts) <= 12)
            .map(|(msg, _)| msg.clone())
            .or_else(|| self.snapshot.status_banner.clone());

        if let Some(banner) = active_banner {
            root = root.child(
                div()
                    .w_full()
                    .px_4()
                    .py_1p5()
                    .bg(palette.accent_soft)
                    .border_b_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .text_xs()
                    .text_color(palette.accent)
                    .child(banner),
            );
        }

        // 主体全宽单区看板（SuperAgent 对话已收敛至 Codex Desktop 置顶会话）
        let workspace = div()
            .flex_1()
            .min_h_0()
            .w_full()
            .flex()
            .flex_row()
            .overflow_hidden()
            .child(
                div()
                    .id("main-scroll-area")
                    .flex_1()
                    .min_w_0()
                    .h_full()
                    .overflow_y_scroll()
                    .p_4()
                    .child(main_body),
            );

        root = root.child(workspace);

        // 模态弹窗浮层（暂缓推进弹窗 / 修改归属弹窗 / 纠偏弹窗 / 设置管理页）
        if self.defer_modal.is_some() {
            root = root.child(self.render_defer_modal(&palette, cx));
        } else if self.reassign_modal.is_some() {
            root = root.child(self.render_reassign_modal(&palette, cx));
        } else if self.correction_modal.is_some() {
            root = root.child(self.render_correction_modal(&palette, cx));
        } else if self.settings_open {
            root = root.child(self.render_settings_modal(&palette, cx));
        }

        root
    }
}

/// 构造交给 Codex Desktop 置顶 SuperAgent 的结构化派发/新建会话提示词，
/// 确保包含宿主 ID、项目名、可选目标 `threadId`、关联 `todo_id` 与任务正文，便于一键粘贴即由 `mcp__codex_app` 执行。
#[allow(clippy::too_many_arguments)]
pub(crate) fn build_superagent_dispatch_handoff_prompt(
    host_id: &str,
    host_display_name: &str,
    project_name: &str,
    thread_id: Option<&str>,
    session_title: Option<&str>,
    todo_id: Option<&str>,
    suggested_prompt: &str,
    create_new: bool,
) -> String {
    let clean_prompt = suggested_prompt.trim();
    let mut lines: Vec<String> = Vec::new();

    if create_new || thread_id.map(str::trim).filter(|s| !s.is_empty()).is_none() {
        lines.push(format!(
            "请通过 Codex Desktop 原生工具在项目「{project_name}」下新建一个专用开发会话并派发任务："
        ));
        lines.push(format!(
            "- 目标项目：{project_name}（宿主：{host_display_name}，hostId={host_id}）"
        ));
    } else if let Some(tid) = thread_id.map(str::trim).filter(|s| !s.is_empty()) {
        lines.push("请通过 Codex Desktop 原生工具向以下会话派发消息：".to_string());
        let title_label = session_title
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(tid);
        lines.push(format!(
            "- 目标会话：{title_label}（threadId={tid}，hostId={host_id}，项目：{project_name}）"
        ));
    }

    if let Some(td_id) = todo_id.map(str::trim).filter(|s| !s.is_empty()) {
        lines.push(format!(
            "- 关联 TODO：{td_id}（派发成功后请顺手标记 todo_done）"
        ));
    }

    if clean_prompt.is_empty() {
        lines.push("- 任务指令：（请在此补充要发送的具体要求）".to_string());
    } else {
        lines.push(format!("- 任务指令：{clean_prompt}"));
    }

    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_build_superagent_dispatch_handoff_prompt_existing_thread_with_todo() {
        let text = build_superagent_dispatch_handoff_prompt(
            "remote-ssh-discovered:devbox",
            "devbox",
            "FaultScout",
            Some("thr-123"),
            Some("超时分析"),
            Some("todo-42"),
            "补齐线上回放测试",
            false,
        );
        assert!(text.contains("向以下会话派发消息"));
        assert!(text.contains("超时分析"));
        assert!(text.contains("threadId=thr-123"));
        assert!(text.contains("hostId=remote-ssh-discovered:devbox"));
        assert!(text.contains("todo-42"));
        assert!(text.contains("补齐线上回放测试"));
    }

    #[test]
    fn test_build_superagent_dispatch_handoff_prompt_create_new_session() {
        let text = build_superagent_dispatch_handoff_prompt(
            "local",
            "local",
            "codex-router-session",
            None,
            None,
            None,
            "",
            true,
        );
        assert!(text.contains("新建一个专用开发会话"));
        assert!(text.contains("hostId=local"));
        assert!(text.contains("请在此补充要发送的具体要求"));
    }
}
