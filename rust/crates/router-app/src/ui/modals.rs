//! 共享原生模态浮层：
//! 1. 原生「暂缓推进」确认弹窗（支持某个时间后自动提醒或永不提醒，以及继续推进条件备注）；
//! 2. 原生「修改归属」弹窗（将会话重归属到已有项目/专题或新建专题）；
//! 3. 原生「纠偏」弹窗（项目卡片/下钻页一键沉淀长期「秘书偏好」并按需即时刷新汇总）；
//! 4. 设置与后台引擎管理弹窗（多宿主与常规通知诊断/开关、模型配置、高优主题、历史定时任务清理、秘书偏好）。

use crate::macos::{
    NotificationAuthStatus, open_codex_deep_link, open_macos_notification_settings,
    refresh_notification_auth_status, request_notification_authorization, send_test_notification,
};
use crate::theme::{ThemePalette, format_relative_time_zh};
use crate::ui::{DeferPreset, RouterAppView, SettingsTab};
use chrono::{Datelike, Duration, Local, NaiveDate, NaiveDateTime, NaiveTime, TimeZone};
use gpui::{Context, CursorStyle, SharedString, div, prelude::*, px};
use router_core::config::{CROSS_HOST_GROUP_ID, OTHER_TASKS_PROJECT_NAME};
use router_core::models::{
    HostConnectionState, HostInfo, HostKind, ModelSettingsView,
    NotificationPreferences, ScheduleKind, SecretaryPrefCategory, SessionRecord,
};
use router_core::rules::{
    build_codex_deep_link, collapse_whitespace, truncate_chars,
};
use router_core::store::now_unix_ts;
use router_daemon::DaemonCommand;
use std::collections::{HashMap, HashSet};

/// 设置页「模型配置」中每个可单独切换模型与推理强度的任务分组。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ModelPickerTarget {
    ProjectDigest,
    LivingSummary,
    BackgroundTasks,
}

/// 基于当前快照中的模型配置，仅修改指定任务分组的模型或推理档位，构造 `UpdateModelSettings` 指令。
fn build_update_model_settings_cmd(
    cur: &ModelSettingsView,
    target: ModelPickerTarget,
    new_model: Option<Option<String>>,
    new_effort: Option<String>,
) -> DaemonCommand {
    let mut project_digest_model = cur.project_digest_model.clone();
    let mut project_digest_effort = cur.project_digest_effort.clone();
    let mut summary_model = cur.summary_model.clone();
    let mut summary_effort = cur.summary_effort.clone();
    let mut background_model = cur.background_model.clone();
    let mut background_effort = cur.background_effort.clone();

    match target {
        ModelPickerTarget::ProjectDigest => {
            if let Some(m) = new_model {
                project_digest_model = m;
            }
            if let Some(e) = new_effort {
                project_digest_effort = e;
            }
        }
        ModelPickerTarget::LivingSummary => {
            if let Some(m) = new_model {
                summary_model = m;
            }
            if let Some(e) = new_effort {
                summary_effort = e;
            }
        }
        ModelPickerTarget::BackgroundTasks => {
            if let Some(m) = new_model {
                background_model = m;
            }
            if let Some(e) = new_effort {
                background_effort = e;
            }
        }
    }

    DaemonCommand::UpdateModelSettings {
        project_digest_model,
        project_digest_effort,
        summary_model,
        summary_effort,
        background_model,
        background_effort,
    }
}

/// 「修改归属」弹窗中的单个快捷目标胶囊（正式项目 / 既有专题 / 其他事项）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ReassignTargetOption {
    pub label: String,
    pub project_name: String,
    pub project_host_id: Option<String>,
    pub is_desktop: bool,
}

/// 从当前受管会话快照中整理「修改归属」弹窗的可选目标（去重排序，正式项目优先，末尾固定附加「其他事项」）。
pub(crate) fn collect_reassign_target_options(
    sessions: &[SessionRecord],
    target_host_id: &str,
    hosts: &[HostInfo],
) -> Vec<ReassignTargetOption> {
    // 统计各正式项目名出现在多少个宿主上，以便同名跨宿主项目显示宿主后缀消除歧义
    let mut desktop_pairs: Vec<(String, String)> = Vec::new();
    let mut desktop_seen: HashSet<(String, String)> = HashSet::new();
    let mut desktop_name_hosts: HashMap<String, HashSet<String>> = HashMap::new();
    for s in sessions {
        if s.project_source == "desktop"
            && !s.project_name.trim().is_empty()
            && s.project_name != OTHER_TASKS_PROJECT_NAME
        {
            let eff_host = s.effective_project_host_id().to_string();
            let key = (s.project_name.clone(), eff_host.clone());
            if desktop_seen.insert(key.clone()) {
                desktop_pairs.push(key);
            }
            desktop_name_hosts
                .entry(s.project_name.clone())
                .or_default()
                .insert(eff_host);
        }
    }
    desktop_pairs.sort_by(|a, b| {
        (a.1 != target_host_id)
            .cmp(&(b.1 != target_host_id))
            .then_with(|| a.0.to_ascii_lowercase().cmp(&b.0.to_ascii_lowercase()))
            .then_with(|| a.1.cmp(&b.1))
    });

    let mut out = Vec::new();
    let mut emitted_keys: HashSet<(String, String)> = HashSet::new();
    for (name, eff_host) in desktop_pairs {
        let multi_host_same_name = desktop_name_hosts
            .get(&name)
            .map(|set| set.len() > 1)
            .unwrap_or(false);
        let label = if multi_host_same_name || eff_host != target_host_id {
            format!("{name} ({})", resolve_host_display_name(&eff_host, hosts))
        } else {
            name.clone()
        };
        let project_host_id = if eff_host == target_host_id {
            None
        } else {
            Some(eff_host.clone())
        };
        emitted_keys.insert((name.clone(), eff_host));
        out.push(ReassignTargetOption {
            label,
            project_name: name,
            project_host_id,
            is_desktop: true,
        });
    }

    // 收集既有自动/手动专题（排除已作为正式项目输出的项与「其他事项」）
    let mut topic_pairs: Vec<(String, String)> = Vec::new();
    for s in sessions {
        if s.project_source != "desktop"
            && !s.project_name.trim().is_empty()
            && s.project_name != OTHER_TASKS_PROJECT_NAME
        {
            let eff_host = s.effective_project_host_id().to_string();
            let key = (s.project_name.clone(), eff_host);
            if emitted_keys.insert(key.clone()) {
                topic_pairs.push(key);
            }
        }
    }
    topic_pairs.sort_by(|a, b| a.0.to_ascii_lowercase().cmp(&b.0.to_ascii_lowercase()));
    for (name, eff_host) in topic_pairs {
        let project_host_id = if eff_host == target_host_id {
            None
        } else {
            Some(eff_host)
        };
        out.push(ReassignTargetOption {
            label: name.clone(),
            project_name: name,
            project_host_id,
            is_desktop: false,
        });
    }

    out.push(ReassignTargetOption {
        label: OTHER_TASKS_PROJECT_NAME.to_string(),
        project_name: OTHER_TASKS_PROJECT_NAME.to_string(),
        project_host_id: Some(CROSS_HOST_GROUP_ID.to_string()),
        is_desktop: false,
    });
    out
}

/// 按本地时区计算「暂缓推进」各时间预设对应的恢复 Unix 时间戳（秒）。
pub(crate) fn compute_defer_preset_resume_at(preset: DeferPreset, now_ts: i64) -> Option<i64> {
    let local_morning_after_days = |days: i64| -> i64 {
        let fallback = now_ts + days * 86_400;
        let Some(now_dt) = Local.timestamp_opt(now_ts, 0).single() else {
            return fallback;
        };
        let target_date = now_dt.date_naive() + Duration::days(days);
        let Some(morning) = NaiveTime::from_hms_opt(9, 0, 0) else {
            return fallback;
        };
        let ndt = target_date.and_time(morning);
        Local
            .from_local_datetime(&ndt)
            .earliest()
            .map(|dt| dt.timestamp())
            .unwrap_or(fallback)
    };

    match preset {
        DeferPreset::Hours3 => Some(now_ts + 3 * 3600),
        DeferPreset::TomorrowMorning => Some(local_morning_after_days(1)),
        DeferPreset::Days3 => Some(local_morning_after_days(3)),
        DeferPreset::Days7 => Some(local_morning_after_days(7)),
        DeferPreset::CustomTime | DeferPreset::NeverRemind => None,
    }
}

/// 解析用户输入的本地恢复提醒时间，支持 `YYYY-MM-DD HH:MM`、`YYYY-MM-DD`（默认 09:00）、`MM-DD HH:MM` 与 `HH:MM`。
pub(crate) fn parse_custom_defer_datetime(raw: &str, now_ts: i64) -> Result<i64, String> {
    let normalized = collapse_whitespace(
        &raw.trim()
            .replace('：', ":")
            .replace('/', "-")
            .replace('T', " "),
    );
    if normalized.is_empty() {
        return Err(
            "请输入恢复提醒时间（如 2026-05-01 09:00、05-01 14:30 或 18:00）".to_string(),
        );
    }

    let now_dt = Local
        .timestamp_opt(now_ts, 0)
        .single()
        .ok_or_else(|| "当前本地时间异常，请重试".to_string())?;
    let local_ts = |ndt: NaiveDateTime| -> Option<i64> {
        Local
            .from_local_datetime(&ndt)
            .earliest()
            .map(|dt| dt.timestamp())
    };

    let parsed_ts = if let Ok(ndt) = NaiveDateTime::parse_from_str(&normalized, "%Y-%m-%d %H:%M") {
        local_ts(ndt)
    } else if let Ok(date) = NaiveDate::parse_from_str(&normalized, "%Y-%m-%d") {
        NaiveTime::from_hms_opt(9, 0, 0).and_then(|t| local_ts(date.and_time(t)))
    } else if let Ok(time) = NaiveTime::parse_from_str(&normalized, "%H:%M") {
        // 仅填时分：若今天该时间已过，自动顺延到明天同一时间
        let today_ts = local_ts(now_dt.date_naive().and_time(time));
        match today_ts {
            Some(ts) if ts > now_ts + 60 => Some(ts),
            _ => local_ts((now_dt.date_naive() + Duration::days(1)).and_time(time)),
        }
    } else {
        // 尝试 MM-DD HH:MM（自动补当前年；若跨年填写更早月份则顺延至下一年）
        let with_cur_year = format!("{}-{}", now_dt.year(), normalized);
        if let Ok(ndt) = NaiveDateTime::parse_from_str(&with_cur_year, "%Y-%m-%d %H:%M") {
            match local_ts(ndt) {
                Some(ts) if ts > now_ts + 60 => Some(ts),
                Some(ts) if ndt.month() < now_dt.month() => {
                    let with_next_year = format!("{}-{}", now_dt.year() + 1, normalized);
                    NaiveDateTime::parse_from_str(&with_next_year, "%Y-%m-%d %H:%M")
                        .ok()
                        .and_then(local_ts)
                        .or(Some(ts))
                }
                other => other,
            }
        } else {
            None
        }
    };

    let Some(ts) = parsed_ts else {
        return Err(
            "时间格式无法识别，支持 YYYY-MM-DD HH:MM、YYYY-MM-DD、MM-DD HH:MM 或 HH:MM"
                .to_string(),
        );
    };
    if ts <= now_ts + 60 {
        return Err("恢复提醒时间需晚于当前时间".to_string());
    }
    Ok(ts)
}

/// 将 Unix 时间戳格式化为本地 `YYYY-MM-DD HH:MM`，供暂缓弹窗预览与回填。
pub(crate) fn format_local_datetime_zh(ts: i64) -> String {
    Local
        .timestamp_opt(ts, 0)
        .single()
        .map(|dt| dt.format("%Y-%m-%d %H:%M").to_string())
        .unwrap_or_else(|| ts.to_string())
}

/// 将宿主内部 ID（如 `remote-ssh-discovered:devbox`）解析为简洁展示名（如 `devbox`）。
pub(crate) fn resolve_host_display_name(host_id: &str, hosts: &[HostInfo]) -> String {
    if let Some(host) = hosts.iter().find(|h| h.host_id == host_id) {
        if !host.display_name.trim().is_empty() {
            return host.display_name.clone();
        }
    }
    host_id
        .strip_prefix("remote-ssh-discovered:")
        .or_else(|| host_id.strip_prefix("remote-ssh:"))
        .unwrap_or(host_id)
        .to_string()
}

impl RouterAppView {
    /// 渲染原生「暂缓推进」确认弹窗（支持设定恢复时间或永不提醒，以及继续推进条件备注）。
    pub fn render_defer_modal(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> gpui::AnyElement {
        let Some(modal) = &self.defer_modal else {
            return div().into_any_element();
        };
        let now = now_unix_ts();
        let jump_url = build_codex_deep_link(&modal.host_id, &modal.thread_id);

        let target_box = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_1p5()
            .child(
                div()
                    .w_full()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2()
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .flex()
                            .items_center()
                            .gap_1p5()
                            .child(
                                div()
                                    .flex_shrink_0()
                                    .px_1p5()
                                    .py(px(1.0))
                                    .rounded_sm()
                                    .bg(palette.bg_subtle)
                                    .text_xs()
                                    .text_color(palette.text_secondary)
                                    .child(modal.host_display_name.clone()),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .text_xs()
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .text_color(palette.text_primary)
                                    .child(format!(
                                        "{} / {}",
                                        modal.project_name, modal.session_title
                                    )),
                            ),
                    )
                    .child(self.action_button(
                        "defer-modal-open-thread".into(),
                        "打开原会话 ↗",
                        palette.bg_surface,
                        palette.accent,
                        move |_, _, _| open_codex_deep_link(&jump_url),
                    )),
            )
            .child(
                div()
                    .w_full()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(modal.brief_state.clone()),
            );

        // 恢复提醒方式预设胶囊（一键选时间点 / 指定时间 / 永不提醒）
        let presets = [
            DeferPreset::Hours3,
            DeferPreset::TomorrowMorning,
            DeferPreset::Days3,
            DeferPreset::Days7,
            DeferPreset::CustomTime,
            DeferPreset::NeverRemind,
        ];
        let mut preset_pills = div().flex().flex_wrap().items_center().gap_1p5();
        for preset in presets {
            let active = modal.preset == preset;
            let is_never = preset == DeferPreset::NeverRemind;
            let active_bg = if is_never {
                palette.amber
            } else {
                palette.accent
            };
            preset_pills = preset_pills.child(
                div()
                    .id(SharedString::from(format!("defer-preset-{preset:?}")))
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if active { active_bg } else { palette.bg_subtle })
                    .border_1()
                    .border_color(if active { active_bg } else { palette.border })
                    .text_xs()
                    .font_weight(if active {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::MEDIUM
                    })
                    .text_color(if active {
                        gpui::rgb(0xffffff).into()
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        if let Some(m) = &mut this.defer_modal {
                            m.preset = preset;
                            m.validation_error = None;
                            cx.notify();
                        }
                    }))
                    .child(preset.label_zh()),
            );
        }

        let mut body = div()
            .id("defer-modal-body")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .p_4()
            .flex()
            .flex_col()
            .gap_3()
            .child(target_box)
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_secondary)
                            .child("何时重新提醒继续推进"),
                    )
                    .child(preset_pills),
            );

        // 仅在选择「指定时间」时展开自定义时间输入框，降低日常认知成本
        if modal.preset == DeferPreset::CustomTime {
            let mut custom_box = div()
                .flex()
                .flex_col()
                .gap_1()
                .child(
                    div()
                        .text_xs()
                        .font_weight(gpui::FontWeight::MEDIUM)
                        .text_color(palette.text_secondary)
                        .child("指定恢复时间（本地时间）"),
                )
                .child(modal.custom_time_input.clone());
            if let Some(err) = &modal.validation_error {
                custom_box = custom_box.child(
                    div()
                        .text_xs()
                        .text_color(palette.red)
                        .child(err.clone()),
                );
            }
            body = body.child(custom_box);
        }

        body = body.child(
            div()
                .flex()
                .flex_col()
                .gap_1()
                .child(
                    div()
                        .text_xs()
                        .font_weight(gpui::FontWeight::MEDIUM)
                        .text_color(palette.text_secondary)
                        .child("继续推进条件（选填）"),
                )
                .child(modal.condition_note_input.clone()),
        );

        let preview_text = match modal.preset {
            DeferPreset::NeverRemind => {
                "保存后将立即从「一屏总览」隐藏且永不自动提醒；可在「全部会话 / 项目下钻」随时手动恢复，会话收到新进展也会自动恢复。".to_string()
            }
            DeferPreset::CustomTime => {
                let raw = modal.custom_time_input.read(cx).text();
                match parse_custom_defer_datetime(&raw, now) {
                    Ok(ts) => format!(
                        "保存后将立即从「一屏总览」隐藏，并于 {} 自动恢复并发送常规通知（会话若有新活动会提前自动恢复）。",
                        format_local_datetime_zh(ts)
                    ),
                    Err(_) => {
                        "输入晚于当前时间的本地时间后，将在该时间点自动恢复到「一屏总览」并发送常规通知。".to_string()
                    }
                }
            }
            other => {
                let label = compute_defer_preset_resume_at(other, now)
                    .map(format_local_datetime_zh)
                    .unwrap_or_else(|| other.label_zh().to_string());
                format!(
                    "保存后将立即从「一屏总览」隐藏，并于 {label} 自动恢复并发送常规通知（会话若有新活动会提前自动恢复）。"
                )
            }
        };
        body = body.child(
            div()
                .w_full()
                .px_3()
                .py_2()
                .rounded_md()
                .bg(palette.bg_subtle)
                .text_xs()
                .text_color(palette.text_secondary)
                .child(preview_text),
        );

        let card = div()
            .id("defer-modal-card")
            .relative()
            .w(px(520.0))
            .max_h(px(620.0))
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(palette.border_strong)
            .shadow_lg()
            .overflow_hidden()
            .flex()
            .flex_col()
            .on_click(|_, _, cx| cx.stop_propagation())
            .child(
                div()
                    .w_full()
                    .px_4()
                    .py_3()
                    .border_b_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_sm()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child("暂缓推进"),
                    )
                    .child(self.action_button(
                        "defer-modal-close".into(),
                        "✕",
                        palette.bg_subtle,
                        palette.text_muted,
                        cx.listener(|this, _, _, cx| {
                            this.defer_modal = None;
                            cx.notify();
                        }),
                    )),
            )
            .child(body)
            .child(
                div()
                    .w_full()
                    .px_4()
                    .py_3()
                    .border_t_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_end()
                    .gap_2()
                    .child(self.action_button(
                        "defer-modal-cancel".into(),
                        "取消",
                        palette.bg_subtle,
                        palette.text_secondary,
                        cx.listener(|this, _, _, cx| {
                            this.defer_modal = None;
                            cx.notify();
                        }),
                    ))
                    .child(self.action_button(
                        "defer-modal-submit".into(),
                        "确认暂缓",
                        palette.accent,
                        gpui::rgb(0xffffff).into(),
                        cx.listener(|this, _, _, cx| {
                            this.submit_defer_modal(cx);
                        }),
                    )),
            );

        div()
            .absolute()
            .inset_0()
            .flex()
            .items_center()
            .justify_center()
            .p_6()
            .child(
                div()
                    .id("defer-modal-backdrop")
                    .absolute()
                    .inset_0()
                    .bg(palette.modal_backdrop)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.defer_modal = None;
                        cx.notify();
                    })),
            )
            .child(card)
            .into_any_element()
    }

    /// 渲染原生「修改归属」确认弹窗（支持归入已有项目/专题、新建专题并锁定，或恢复自动识别）。
    pub fn render_reassign_modal(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> gpui::AnyElement {
        let Some(modal) = &self.reassign_modal else {
            return div().into_any_element();
        };
        let jump_url = build_codex_deep_link(&modal.host_id, &modal.thread_id);
        let is_manual_locked = modal.current_project_source == "user_manual";
        let custom_text = modal.custom_name_input.read(cx).text();
        let custom_non_empty = !custom_text.trim().is_empty();

        let options = collect_reassign_target_options(
            &self.snapshot.sessions,
            &modal.host_id,
            &self.snapshot.hosts,
        );
        let desktop_opts: Vec<_> = options.iter().filter(|o| o.is_desktop).cloned().collect();
        let topic_opts: Vec<_> = options.iter().filter(|o| !o.is_desktop).cloned().collect();

        let mut current_meta = div()
            .w_full()
            .flex()
            .items_center()
            .flex_wrap()
            .gap_1p5()
            .text_xs()
            .text_color(palette.text_muted)
            .child(format!("当前归属：{}", modal.current_project_name));
        if is_manual_locked {
            current_meta = current_meta.child(
                div()
                    .px_1p5()
                    .py(px(0.5))
                    .rounded_sm()
                    .bg(palette.accent_soft)
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.accent)
                    .child("已手动锁定"),
            );
        }

        let target_box = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_1p5()
            .child(
                div()
                    .w_full()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2()
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .flex()
                            .items_center()
                            .gap_1p5()
                            .child(
                                div()
                                    .flex_shrink_0()
                                    .px_1p5()
                                    .py(px(1.0))
                                    .rounded_sm()
                                    .bg(palette.bg_subtle)
                                    .text_xs()
                                    .text_color(palette.text_secondary)
                                    .child(modal.host_display_name.clone()),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .text_xs()
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .text_color(palette.text_primary)
                                    .child(modal.session_title.clone()),
                            ),
                    )
                    .child(self.action_button(
                        "reassign-modal-open-thread".into(),
                        "打开原会话 ↗",
                        palette.bg_surface,
                        palette.accent,
                        move |_, _, _| open_codex_deep_link(&jump_url),
                    )),
            )
            .child(current_meta);

        let is_opt_selected = |opt: &ReassignTargetOption| -> bool {
            if custom_non_empty {
                return false;
            }
            match &modal.selected_target {
                Some((sel_name, sel_host)) => {
                    let sel_eff = sel_host.as_deref().unwrap_or(&modal.host_id);
                    let opt_eff = opt.project_host_id.as_deref().unwrap_or(&modal.host_id);
                    sel_name == &opt.project_name && sel_eff == opt_eff
                }
                None => false,
            }
        };

        let mut body = div()
            .id("reassign-modal-body")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .p_4()
            .flex()
            .flex_col()
            .gap_3()
            .child(target_box);

        if !desktop_opts.is_empty() {
            let mut pills = div().flex().flex_wrap().items_center().gap_1p5();
            for (idx, opt) in desktop_opts.iter().enumerate() {
                let active = is_opt_selected(opt);
                let target_name = opt.project_name.clone();
                let target_phid = opt.project_host_id.clone();
                pills = pills.child(
                    div()
                        .id(SharedString::from(format!("reassign-desktop-opt-{idx}")))
                        .cursor(CursorStyle::PointingHand)
                        .px_2p5()
                        .py_1()
                        .rounded_md()
                        .bg(if active {
                            palette.accent
                        } else {
                            palette.bg_subtle
                        })
                        .border_1()
                        .border_color(if active {
                            palette.accent
                        } else {
                            palette.border
                        })
                        .text_xs()
                        .font_weight(if active {
                            gpui::FontWeight::SEMIBOLD
                        } else {
                            gpui::FontWeight::MEDIUM
                        })
                        .text_color(if active {
                            gpui::rgb(0xffffff).into()
                        } else {
                            palette.text_secondary
                        })
                        .on_click(cx.listener(move |this, _, _, cx| {
                            if let Some(m) = &mut this.reassign_modal {
                                m.selected_target = Some((target_name.clone(), target_phid.clone()));
                                m.validation_error = None;
                                let inp = m.custom_name_input.clone();
                                inp.update(cx, |i, cx| i.clear(cx));
                                cx.notify();
                            }
                        }))
                        .child(opt.label.clone()),
                );
            }
            body = body.child(
                div()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_secondary)
                            .child("归入已有项目"),
                    )
                    .child(pills),
            );
        }

        if !topic_opts.is_empty() {
            let mut pills = div().flex().flex_wrap().items_center().gap_1p5();
            for (idx, opt) in topic_opts.iter().enumerate() {
                let active = is_opt_selected(opt);
                let target_name = opt.project_name.clone();
                let target_phid = opt.project_host_id.clone();
                pills = pills.child(
                    div()
                        .id(SharedString::from(format!("reassign-topic-opt-{idx}")))
                        .cursor(CursorStyle::PointingHand)
                        .px_2p5()
                        .py_1()
                        .rounded_md()
                        .bg(if active {
                            palette.accent
                        } else {
                            palette.bg_subtle
                        })
                        .border_1()
                        .border_color(if active {
                            palette.accent
                        } else {
                            palette.border
                        })
                        .text_xs()
                        .font_weight(if active {
                            gpui::FontWeight::SEMIBOLD
                        } else {
                            gpui::FontWeight::MEDIUM
                        })
                        .text_color(if active {
                            gpui::rgb(0xffffff).into()
                        } else {
                            palette.text_secondary
                        })
                        .on_click(cx.listener(move |this, _, _, cx| {
                            if let Some(m) = &mut this.reassign_modal {
                                m.selected_target = Some((target_name.clone(), target_phid.clone()));
                                m.validation_error = None;
                                let inp = m.custom_name_input.clone();
                                inp.update(cx, |i, cx| i.clear(cx));
                                cx.notify();
                            }
                        }))
                        .child(opt.label.clone()),
                );
            }
            body = body.child(
                div()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_secondary)
                            .child("归入专题 / 其他"),
                    )
                    .child(pills),
            );
        }

        let mut custom_box = div()
            .flex()
            .flex_col()
            .gap_1()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.text_secondary)
                    .child("或新建跨宿主专题"),
            )
            .child(modal.custom_name_input.clone());
        if let Some(err) = &modal.validation_error {
            custom_box = custom_box.child(
                div()
                    .text_xs()
                    .text_color(palette.red)
                    .child(err.clone()),
            );
        }
        body = body.child(custom_box).child(
            div()
                .w_full()
                .px_3()
                .py_2()
                .rounded_md()
                .bg(palette.bg_subtle)
                .text_xs()
                .text_color(palette.text_secondary)
                .child(
                    "保存后将永久锁定该会话的项目/专题归属，不再被后台自动改分；仅影响看板卡片分组，会话真实运行宿主与工作目录保持不变。",
                ),
        );

        let mut footer_left = div().flex().items_center().gap_2();
        if is_manual_locked {
            let hid_reset = modal.host_id.clone();
            let tid_reset = modal.thread_id.clone();
            footer_left = footer_left.child(self.action_button(
                "reassign-modal-reset".into(),
                "恢复自动识别",
                palette.bg_subtle,
                palette.amber,
                cx.listener(move |this, _, _, cx| {
                    this.reassign_modal = None;
                    this.daemon.send(DaemonCommand::ResetSessionProject {
                        host_id: hid_reset.clone(),
                        thread_id: tid_reset.clone(),
                    });
                    cx.notify();
                }),
            ));
        }

        let footer_right = div()
            .flex()
            .items_center()
            .gap_2()
            .child(self.action_button(
                "reassign-modal-cancel".into(),
                "取消",
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(|this, _, _, cx| {
                    this.reassign_modal = None;
                    cx.notify();
                }),
            ))
            .child(self.action_button(
                "reassign-modal-submit".into(),
                "保存并锁定",
                palette.accent,
                gpui::rgb(0xffffff).into(),
                cx.listener(|this, _, _, cx| {
                    this.submit_reassign_modal(cx);
                }),
            ));

        let card = div()
            .id("reassign-modal-card")
            .relative()
            .w(px(560.0))
            .max_h(px(640.0))
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(palette.border_strong)
            .shadow_lg()
            .overflow_hidden()
            .flex()
            .flex_col()
            .on_click(|_, _, cx| cx.stop_propagation())
            .child(
                div()
                    .w_full()
                    .px_4()
                    .py_3()
                    .border_b_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_sm()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child("修改会话项目归属"),
                    )
                    .child(self.action_button(
                        "reassign-modal-close".into(),
                        "✕",
                        palette.bg_subtle,
                        palette.text_muted,
                        cx.listener(|this, _, _, cx| {
                            this.reassign_modal = None;
                            cx.notify();
                        }),
                    )),
            )
            .child(body)
            .child(
                div()
                    .w_full()
                    .px_4()
                    .py_3()
                    .border_t_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2()
                    .child(footer_left)
                    .child(footer_right),
            );

        div()
            .absolute()
            .inset_0()
            .flex()
            .items_center()
            .justify_center()
            .p_6()
            .child(
                div()
                    .id("reassign-modal-backdrop")
                    .absolute()
                    .inset_0()
                    .bg(palette.modal_backdrop)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.reassign_modal = None;
                        cx.notify();
                    })),
            )
            .child(card)
            .into_any_element()
    }

    /// 渲染项目级「纠偏」原生弹窗（纠正标题用词、归类拆分或进展表述，并沉淀为长期「秘书偏好」）。
    pub fn render_correction_modal(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> gpui::AnyElement {
        let Some(modal) = &self.correction_modal else {
            return div().into_any_element();
        };

        let scope_pills = div()
            .flex()
            .flex_wrap()
            .items_center()
            .gap_1p5()
            .child(
                div()
                    .id("correction-scope-project")
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if !modal.scope_global {
                        palette.accent
                    } else {
                        palette.bg_subtle
                    })
                    .border_1()
                    .border_color(if !modal.scope_global {
                        palette.accent
                    } else {
                        palette.border
                    })
                    .text_xs()
                    .font_weight(if !modal.scope_global {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::MEDIUM
                    })
                    .text_color(if !modal.scope_global {
                        gpui::rgb(0xffffff).into()
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(|this, _, _, cx| {
                        if let Some(m) = &mut this.correction_modal {
                            m.scope_global = false;
                            cx.notify();
                        }
                    }))
                    .child(format!("仅针对「{}」", modal.project_name)),
            )
            .child(
                div()
                    .id("correction-scope-global")
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if modal.scope_global {
                        palette.purple
                    } else {
                        palette.bg_subtle
                    })
                    .border_1()
                    .border_color(if modal.scope_global {
                        palette.purple
                    } else {
                        palette.border
                    })
                    .text_xs()
                    .font_weight(if modal.scope_global {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::MEDIUM
                    })
                    .text_color(if modal.scope_global {
                        gpui::rgb(0xffffff).into()
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(|this, _, _, cx| {
                        if let Some(m) = &mut this.correction_modal {
                            m.scope_global = true;
                            cx.notify();
                        }
                    }))
                    .child("全局通用"),
            );

        let categories = [
            SecretaryPrefCategory::Terminology,
            SecretaryPrefCategory::Grouping,
            SecretaryPrefCategory::ProgressStyle,
        ];
        let mut cat_pills = div().flex().flex_wrap().items_center().gap_1p5();
        for cat in categories {
            let active = modal.category == cat;
            cat_pills = cat_pills.child(
                div()
                    .id(SharedString::from(format!("correction-cat-{}", cat.as_str())))
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if active {
                        palette.accent
                    } else {
                        palette.bg_subtle
                    })
                    .border_1()
                    .border_color(if active {
                        palette.accent
                    } else {
                        palette.border
                    })
                    .text_xs()
                    .font_weight(if active {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::MEDIUM
                    })
                    .text_color(if active {
                        gpui::rgb(0xffffff).into()
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        if let Some(m) = &mut this.correction_modal {
                            m.category = cat;
                            cx.notify();
                        }
                    }))
                    .child(cat.label_zh()),
            );
        }

        let mut rule_box = div()
            .flex()
            .flex_col()
            .gap_1()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.text_secondary)
                    .child("纠正规则 / 口径偏好"),
            )
            .child(modal.rule_input.clone());
        if let Some(err) = &modal.validation_error {
            rule_box = rule_box.child(div().text_xs().text_color(palette.red).child(err.clone()));
        }

        let body = div()
            .id("correction-modal-body")
            .flex_1()
            .min_h_0()
            .overflow_y_scroll()
            .p_4()
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .w_full()
                    .p_3()
                    .rounded_lg()
                    .bg(palette.bg_elevated)
                    .border_1()
                    .border_color(palette.border)
                    .flex()
                    .flex_col()
                    .gap_1()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_1p5()
                            .child(
                                div()
                                    .px_1p5()
                                    .py(px(1.0))
                                    .rounded_sm()
                                    .bg(palette.purple_soft)
                                    .text_xs()
                                    .font_weight(gpui::FontWeight::MEDIUM)
                                    .text_color(palette.purple)
                                    .child(modal.project_name.clone()),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .font_weight(gpui::FontWeight::SEMIBOLD)
                                    .text_color(palette.text_primary)
                                    .child("沉淀为长期「秘书偏好」"),
                            ),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_secondary)
                            .child("保存后会自动注入项目汇总、会话摘要与自动归类；后续可在「设置 → 秘书偏好」随时修改或删除。"),
                    ),
            )
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_secondary)
                            .child("生效范围"),
                    )
                    .child(scope_pills),
            )
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_secondary)
                            .child("偏好类型"),
                    )
                    .child(cat_pills),
            )
            .child(rule_box)
            .child(
                div()
                    .id("correction-refresh-toggle")
                    .cursor(CursorStyle::PointingHand)
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .on_click(cx.listener(|this, _, _, cx| {
                        if let Some(m) = &mut this.correction_modal {
                            m.refresh_now = !m.refresh_now;
                            cx.notify();
                        }
                    }))
                    .child(format!(
                        "{} 保存后立即刷新本项目汇总",
                        if modal.refresh_now { "☑" } else { "☐" }
                    )),
            );

        let card = div()
            .id("correction-modal-card")
            .relative()
            .w(px(520.0))
            .max_h(px(620.0))
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(palette.border_strong)
            .shadow_lg()
            .overflow_hidden()
            .flex()
            .flex_col()
            .on_click(|_, _, cx| cx.stop_propagation())
            .child(
                div()
                    .w_full()
                    .px_4()
                    .py_3()
                    .border_b_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_sm()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child("项目纠偏 · 记住我的表述与归类口径"),
                    )
                    .child(self.action_button(
                        "correction-modal-close".into(),
                        "✕",
                        palette.bg_subtle,
                        palette.text_muted,
                        cx.listener(|this, _, _, cx| {
                            this.correction_modal = None;
                            cx.notify();
                        }),
                    )),
            )
            .child(body)
            .child(
                div()
                    .w_full()
                    .px_4()
                    .py_3()
                    .border_t_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_end()
                    .gap_2()
                    .child(self.action_button(
                        "correction-modal-cancel".into(),
                        "取消",
                        palette.bg_subtle,
                        palette.text_secondary,
                        cx.listener(|this, _, _, cx| {
                            this.correction_modal = None;
                            cx.notify();
                        }),
                    ))
                    .child(self.action_button(
                        "correction-modal-submit".into(),
                        "记住并生效",
                        palette.accent,
                        gpui::rgb(0xffffff).into(),
                        cx.listener(|this, _, _, cx| {
                            this.submit_correction_modal(cx);
                        }),
                    )),
            );

        div()
            .absolute()
            .inset_0()
            .flex()
            .items_center()
            .justify_center()
            .p_6()
            .child(
                div()
                    .id("correction-modal-backdrop")
                    .absolute()
                    .inset_0()
                    .bg(palette.modal_backdrop)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.correction_modal = None;
                        cx.notify();
                    })),
            )
            .child(card)
            .into_any_element()
    }

    /// 渲染设置与后台引擎管理弹窗（多宿主/常规通知/devbox 导入 + 模型配置 + 高优主题 + 定时任务 + 秘书偏好）。
    pub fn render_settings_modal(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let tabs = [
            (SettingsTab::HostsAndNotify, "宿主与通知"),
            (SettingsTab::Models, "模型配置"),
            (SettingsTab::PriorityFocuses, "高优主题"),
            (SettingsTab::Schedules, "定时任务"),
            (SettingsTab::Secretary, "秘书偏好"),
        ];

        let mut tab_bar = div()
            .w_full()
            .px_4()
            .py_2()
            .border_b_1()
            .border_color(palette.border)
            .flex()
            .items_center()
            .gap_1p5();
        for (tab, label) in tabs {
            let active = self.settings_tab == tab;
            tab_bar = tab_bar.child(
                div()
                    .id(SharedString::from(format!("settings-tab-{label}")))
                    .cursor(CursorStyle::PointingHand)
                    .px_3()
                    .py_1()
                    .rounded_md()
                    .bg(if active {
                        palette.accent_soft
                    } else {
                        palette.bg_subtle
                    })
                    .text_xs()
                    .font_weight(if active {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::NORMAL
                    })
                    .text_color(if active {
                        palette.accent
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.settings_tab = tab;
                        cx.notify();
                    }))
                    .child(label),
            );
        }

        let tab_body = match self.settings_tab {
            SettingsTab::HostsAndNotify => {
                self.render_settings_hosts_tab(palette, cx).into_any_element()
            }
            SettingsTab::Models => self
                .render_settings_models_tab(palette, cx)
                .into_any_element(),
            SettingsTab::PriorityFocuses => self
                .render_settings_focuses_tab(palette, cx)
                .into_any_element(),
            SettingsTab::Schedules => self
                .render_settings_schedules_tab(palette, cx)
                .into_any_element(),
            SettingsTab::Secretary => self
                .render_settings_secretary_tab(palette, cx)
                .into_any_element(),
        };

        let card = div()
            .id("settings-modal-card")
            .relative()
            .w(px(740.0))
            .max_h(px(760.0))
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(palette.border_strong)
            .shadow_lg()
            .overflow_hidden()
            .flex()
            .flex_col()
            .on_click(|_, _, cx| cx.stop_propagation())
            .child(
                div()
                    .w_full()
                    .px_4()
                    .py_3()
                    .border_b_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .text_sm()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child("设置与后台引擎管理"),
                    )
                    .child(self.action_button(
                        "settings-modal-close".into(),
                        "✕",
                        palette.bg_subtle,
                        palette.text_muted,
                        cx.listener(|this, _, _, cx| {
                            this.settings_open = false;
                            cx.notify();
                        }),
                    )),
            )
            .child(tab_bar)
            .child(
                div()
                    .id("settings-modal-scroll")
                    .flex_1()
                    .min_h_0()
                    .overflow_y_scroll()
                    .p_4()
                    .child(tab_body),
            );

        div()
            .absolute()
            .inset_0()
            .flex()
            .items_center()
            .justify_center()
            .p_6()
            .child(
                // 独立底层遮罩：点击空白处关闭弹窗，不拦截前景卡片内输入框与按钮事件
                div()
                    .id("settings-modal-backdrop")
                    .absolute()
                    .inset_0()
                    .bg(palette.modal_backdrop)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.settings_open = false;
                        cx.notify();
                    })),
            )
            .child(card)
    }

    /// 设置页签 1：多宿主纳管开关、常规系统通知夜间静默与 `devbox` 旧库迁移。
    fn render_settings_hosts_tab(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let mut host_list = div().flex().flex_col().gap_2();
        for host in &self.snapshot.hosts {
            let hid_toggle = host.host_id.clone();
            let next_enabled = !host.enabled;
            let hid_reconn = host.host_id.clone();
            let state_color = match &host.connection_state {
                HostConnectionState::Connected => palette.green,
                HostConnectionState::Connecting => palette.accent,
                HostConnectionState::AuthExpired(_) => palette.red,
                HostConnectionState::Disconnected(_) => palette.amber,
                HostConnectionState::Disabled => palette.text_muted,
            };
            let state_detail = match &host.connection_state {
                HostConnectionState::AuthExpired(msg) | HostConnectionState::Disconnected(msg) => {
                    format!("{} · {}", host.connection_state.label_zh(), truncate_chars(msg, 48))
                }
                _ => host.connection_state.label_zh().to_string(),
            };

            let mut row_actions = div().flex().items_center().gap_1p5();
            if host.kind == HostKind::RemoteSsh && host.enabled {
                row_actions = row_actions.child(self.action_button(
                    SharedString::from(format!("settings-reconn-{}", host.host_id)),
                    "重连 SSH",
                    palette.accent_soft,
                    palette.accent,
                    cx.listener(move |this, _, _, cx| {
                        this.daemon.send(DaemonCommand::ReconnectHost {
                            host_id: hid_reconn.clone(),
                        });
                        cx.notify();
                    }),
                ));
            }
            row_actions = row_actions.child(self.action_button(
                SharedString::from(format!("settings-toggle-{}", host.host_id)),
                if host.enabled { "已启用" } else { "已停用" },
                if host.enabled {
                    palette.green_soft
                } else {
                    palette.bg_subtle
                },
                if host.enabled {
                    palette.green
                } else {
                    palette.text_muted
                },
                cx.listener(move |this, _, _, cx| {
                    this.daemon.send(DaemonCommand::SetHostEnabled {
                        host_id: hid_toggle.clone(),
                        enabled: next_enabled,
                    });
                    cx.notify();
                }),
            ));

            host_list = host_list.child(
                div()
                    .w_full()
                    .p_3()
                    .rounded_lg()
                    .bg(palette.bg_elevated)
                    .border_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_0p5()
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(
                                        div()
                                            .text_sm()
                                            .font_weight(gpui::FontWeight::SEMIBOLD)
                                            .text_color(palette.text_primary)
                                            .child(host.display_name.clone()),
                                    )
                                    .child(
                                        div()
                                            .text_xs()
                                            .text_color(state_color)
                                            .child(state_detail),
                                    ),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(palette.text_muted)
                                    .child(format!(
                                        "{} · {} 个会话 · {} 运行中",
                                        host.host_id, host.session_count, host.running_count
                                    )),
                            ),
                    )
                    .child(row_actions),
            );
        }

        let (auth_bg, auth_fg) = match self.notification_auth_status {
            NotificationAuthStatus::Authorized => (palette.green_soft, palette.green),
            NotificationAuthStatus::Denied | NotificationAuthStatus::Unbundled => {
                (palette.red_soft, palette.red)
            }
            NotificationAuthStatus::NotDetermined | NotificationAuthStatus::Provisional => {
                (palette.amber_soft, palette.amber)
            }
            NotificationAuthStatus::Unknown => (palette.bg_subtle, palette.text_muted),
        };

        let np = &self.snapshot.notification_prefs;
        let pref_items: [(&str, &str, bool, fn(&mut NotificationPreferences)); 5] = [
            ("block", "阻塞与异常", np.block_and_anomalies, |p| {
                p.block_and_anomalies = !p.block_and_anomalies;
            }),
            ("hi-turn", "高优完成 / 待拍板", np.high_priority_turn_done, |p| {
                p.high_priority_turn_done = !p.high_priority_turn_done;
            }),
            ("followup", "已读停滞与暂缓到期", np.followup_and_defer, |p| {
                p.followup_and_defer = !p.followup_and_defer;
            }),
            ("todo", "深度 TODO 与淡出", np.todo_and_fadeout, |p| {
                p.todo_and_fadeout = !p.todo_and_fadeout;
            }),
            ("sched", "定时任务完成", np.scheduled_tasks, |p| {
                p.scheduled_tasks = !p.scheduled_tasks;
            }),
        ];
        let mut pref_pills = div().flex().flex_wrap().items_center().gap_1p5();
        for (key, label, enabled, toggle_fn) in pref_items {
            pref_pills = pref_pills.child(
                div()
                    .id(SharedString::from(format!("settings-notif-pref-{key}")))
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if enabled {
                        palette.accent_soft
                    } else {
                        palette.bg_subtle
                    })
                    .border_1()
                    .border_color(if enabled {
                        palette.accent
                    } else {
                        palette.border
                    })
                    .text_xs()
                    .font_weight(if enabled {
                        gpui::FontWeight::MEDIUM
                    } else {
                        gpui::FontWeight::NORMAL
                    })
                    .text_color(if enabled {
                        palette.accent
                    } else {
                        palette.text_muted
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        let mut next = this.snapshot.notification_prefs.clone();
                        toggle_fn(&mut next);
                        this.daemon
                            .send(DaemonCommand::UpdateNotificationPrefs { prefs: next });
                        cx.notify();
                    }))
                    .child(format!("{} {label}", if enabled { "☑" } else { "☐" })),
            );
        }

        let mut notif_actions = div().flex().flex_wrap().items_center().gap_1p5();
        if self.notification_auth_status != NotificationAuthStatus::Authorized {
            notif_actions = notif_actions.child(self.action_button(
                "settings-notif-request-auth".into(),
                "申请通知权限",
                palette.accent,
                gpui::rgb(0xffffff).into(),
                cx.listener(|this, _, _, cx| {
                    this.notification_feedback =
                        Some("正在检查并申请 macOS 通知权限...".to_string());
                    request_notification_authorization();
                    cx.notify();
                }),
            ));
        }
        notif_actions = notif_actions
            .child(self.action_button(
                "settings-notif-refresh-auth".into(),
                "刷新权限状态",
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(|_, _, _, cx| {
                    refresh_notification_auth_status();
                    cx.notify();
                }),
            ))
            .child(self.action_button(
                "settings-notif-open-sys".into(),
                "打开系统通知设置",
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(|_, _, _, _| {
                    open_macos_notification_settings();
                }),
            ))
            .child(self.action_button(
                "settings-notif-send-test".into(),
                "发送测试通知",
                palette.accent_soft,
                palette.accent,
                cx.listener(|this, _, _, cx| {
                    this.notification_feedback =
                        Some("正在向 macOS 通知中心投递测试通知...".to_string());
                    send_test_notification();
                    cx.notify();
                }),
            ));

        let mut quiet_section = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_2()
            .child(
                div()
                    .w_full()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child("macOS 常规通知诊断与分类开关"),
                    )
                    .child(
                        div()
                            .px_2()
                            .py(px(1.5))
                            .rounded_full()
                            .bg(auth_bg)
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(auth_fg)
                            .whitespace_nowrap()
                            .child(format!("权限：{}", self.notification_auth_status.label_zh())),
                    ),
            )
            .child(notif_actions);

        if let Some(feedback) = &self.notification_feedback {
            let is_err = feedback.contains("失败")
                || feedback.contains("关闭")
                || feedback.contains("拒绝")
                || feedback.contains("禁止")
                || feedback.contains("未获得")
                || feedback.contains("拦截")
                || feedback.contains("未打包");
            let is_ok = !is_err
                && (feedback.contains("已授权")
                    || feedback.contains("已授予")
                    || feedback.contains("已投递至"));
            let (fb_bg, fb_fg) = if is_err {
                (palette.amber_soft, palette.amber)
            } else if is_ok {
                (palette.green_soft, palette.green)
            } else {
                (palette.bg_subtle, palette.text_secondary)
            };
            quiet_section = quiet_section.child(
                div()
                    .w_full()
                    .px_2p5()
                    .py_1p5()
                    .rounded_md()
                    .bg(fb_bg)
                    .text_xs()
                    .text_color(fb_fg)
                    .child(feedback.clone()),
            );
        }

        quiet_section = quiet_section
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_1()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_secondary)
                            .child("允许弹窗提醒的事件类别（秘书确认永不发系统通知）"),
                    )
                    .child(pref_pills),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(format!(
                        "全部走常规通知（不做强通知，遵守夜间静默时段）。当前状态：{}",
                        if self.snapshot.is_quiet_hours {
                            "夜间静默中"
                        } else {
                            "常规提醒中"
                        }
                    )),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(self.action_button(
                        "settings-quiet-on".into(),
                        "开启 23:00–09:00 夜间静默",
                        palette.accent_soft,
                        palette.accent,
                        cx.listener(|this, _, _, cx| {
                            this.daemon.send(DaemonCommand::SetQuietHours {
                                enabled: true,
                                start_hour: 23,
                                end_hour: 9,
                            });
                            cx.notify();
                        }),
                    ))
                    .child(self.action_button(
                        "settings-quiet-off".into(),
                        "关闭夜间静默",
                        palette.bg_subtle,
                        palette.text_secondary,
                        cx.listener(|this, _, _, cx| {
                            this.daemon.send(DaemonCommand::SetQuietHours {
                                enabled: false,
                                start_hour: 23,
                                end_hour: 9,
                            });
                            cx.notify();
                        }),
                    )),
            );

        let migrate_section = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_2()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child("从 devbox 导入旧版数据（高优主题 & TODO）"),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child("将 devbox ~/.codex/router/state.sqlite 中现有活跃高优主题和候选 TODO 幂等迁入本机 SQLite（也可在终端运行 codex-router-cli import-devbox）。"),
            )
            .child(
                div().flex().items_center().child(self.action_button(
                    "settings-import-devbox".into(),
                    "一键从 devbox 导入",
                    palette.purple_soft,
                    palette.purple,
                    cx.listener(|this, _, _, cx| {
                        this.daemon.send(DaemonCommand::ImportLegacyFromDevbox {
                            ssh_alias: "devbox".to_string(),
                            target_host_id: "remote-ssh-discovered:devbox".to_string(),
                        });
                        cx.notify();
                    }),
                )),
            );

        div()
            .w_full()
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_secondary)
                    .child("已纳管宿主（全部逻辑跑在 Mac 本地，支持逐宿主开关）"),
            )
            .child(host_list)
            .child(quiet_section)
            .child(migrate_section)
    }

    /// 设置页签 2：模型与推理档位配置（默认模型与 Provider 完全继承 `~/.codex/config.toml`，支持一键切换与重算）。
    fn render_settings_models_tab(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let ms = self.snapshot.model_settings.clone();
        let default_model_label = ms
            .codex_default_model
            .as_deref()
            .map(|m| format!("跟随本机 Codex 默认 ({m})"))
            .unwrap_or_else(|| "跟随本机 Codex 默认".to_string());

        let codex_info = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_1p5()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child("本机 Codex 默认配置（~/.codex/config.toml）"),
            )
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_3()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(format!(
                        "默认模型：{}",
                        ms.codex_default_model
                            .as_deref()
                            .unwrap_or("由 Codex 自动决定")
                    ))
                    .child(format!("Provider：{}", ms.codex_provider_label)),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child("全部后台任务默认统一跟随本机 Codex 主模型 + low 思考强度（鉴权与 Provider 自动继承 config.toml），下方可按需单独切换；SuperAgent 对话请在 Codex Desktop 顶部置顶会话中直接切换模型。"),
            );

        // 区块 1：项目级白话汇总模型与推理档位
        let digest_section = self.render_model_picker_section(
            "digest",
            "项目级白话汇总（Project Digest）",
            "用于一屏总览和项目下钻页的按事项进展梳理；60 秒防抖且仅源变更触发，默认跟随 Codex 主模型 + low。",
            &default_model_label,
            &ms.available_models,
            ms.project_digest_model.as_deref(),
            &ms.project_digest_effort,
            ModelPickerTarget::ProjectDigest,
            palette,
            cx,
        );

        // 区块 2：单会话滚动摘要模型与推理档位
        let summary_section = self.render_model_picker_section(
            "summary",
            "单会话滚动摘要（Living Summary）",
            "用于后台增量维护单个会话的目标、进展和待拍板状态；默认跟随 Codex 主模型 + low，可按需切为更轻量模型。",
            &default_model_label,
            &ms.available_models,
            ms.summary_model.as_deref(),
            &ms.summary_effort,
            ModelPickerTarget::LivingSummary,
            palette,
            cx,
        );

        // 区块 3：后台归类、高优精判与深度 TODO 扫描
        let background_section = self.render_model_picker_section(
            "background",
            "后台归类与高优扫描（会话归类 / 高优精判 / TODO 扫描）",
            "用于未归属会话自动归类、高优主题语义精判和每 6 小时深度 TODO 扫描；默认跟随 Codex 主模型 + low。",
            &default_model_label,
            &ms.available_models,
            ms.background_model.as_deref(),
            &ms.background_effort,
            ModelPickerTarget::BackgroundTasks,
            palette,
            cx,
        );

        let refresh_bar = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .items_center()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child("切换项目汇总模型或推理档位后，可一键立即重算全部活跃项目的结构化白话进展。"),
            )
            .child(self.action_button(
                "settings-recompute-all-digests".into(),
                "↻ 立即重算全部项目汇总",
                palette.accent,
                gpui::rgb(0xffffff).into(),
                cx.listener(|this, _, _, cx| {
                    this.daemon
                        .send(DaemonCommand::ForceRefreshAllProjectDigests);
                    cx.notify();
                }),
            ));

        div()
            .w_full()
            .flex()
            .flex_col()
            .gap_3()
            .child(codex_info)
            .child(digest_section)
            .child(summary_section)
            .child(background_section)
            .child(refresh_bar)
    }

    /// 渲染单个对话或后台任务的模型胶囊选择器与推理档位切换条。
    #[allow(clippy::too_many_arguments)]
    fn render_model_picker_section(
        &self,
        section_id: &'static str,
        title: &'static str,
        subtitle: &'static str,
        default_label: &str,
        available_models: &[router_core::models::ModelOption],
        selected_model: Option<&str>,
        selected_effort: &str,
        target: ModelPickerTarget,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement + use<> {
        let mut model_chips = div().w_full().flex().flex_wrap().items_center().gap_1p5();

        // 第一项固定为「跟随本机 Codex 默认」
        let is_default = selected_model.is_none();
        model_chips = model_chips.child(
            div()
                .id(SharedString::from(format!("model-pick-{section_id}-default")))
                .cursor(CursorStyle::PointingHand)
                .px_2p5()
                .py_1()
                .rounded_md()
                .border_1()
                .border_color(if is_default {
                    palette.accent
                } else {
                    palette.border
                })
                .bg(if is_default {
                    palette.accent_soft
                } else {
                    palette.bg_surface
                })
                .hover(|s| s.bg(palette.bg_hover))
                .text_xs()
                .font_weight(if is_default {
                    gpui::FontWeight::SEMIBOLD
                } else {
                    gpui::FontWeight::NORMAL
                })
                .text_color(if is_default {
                    palette.accent
                } else {
                    palette.text_secondary
                })
                .on_click(cx.listener(move |this, _, _, cx| {
                    let cmd = build_update_model_settings_cmd(
                        &this.snapshot.model_settings,
                        target,
                        Some(None),
                        None,
                    );
                    this.daemon.send(cmd);
                    cx.notify();
                }))
                .child(default_label.to_string()),
        );

        for (idx, opt) in available_models.iter().enumerate() {
            let slug = opt.slug.clone();
            let active = selected_model == Some(opt.slug.as_str());
            // 去掉冗长的 ` · routing group` 后缀让胶囊紧凑易读
            let clean_name = opt
                .display_name
                .split(" · ")
                .next()
                .unwrap_or(&opt.display_name)
                .trim();
            let chip_label = if clean_name.eq_ignore_ascii_case(&opt.slug) {
                opt.slug.clone()
            } else {
                format!("{clean_name} ({})", opt.slug)
            };
            model_chips = model_chips.child(
                div()
                    .id(SharedString::from(format!("model-pick-{section_id}-{idx}")))
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .border_1()
                    .border_color(if active {
                        palette.accent
                    } else {
                        palette.border
                    })
                    .bg(if active {
                        palette.accent_soft
                    } else {
                        palette.bg_surface
                    })
                    .hover(|s| s.bg(palette.bg_hover))
                    .text_xs()
                    .font_weight(if active {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::NORMAL
                    })
                    .text_color(if active {
                        palette.accent
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        let cmd = build_update_model_settings_cmd(
                            &this.snapshot.model_settings,
                            target,
                            Some(Some(slug.clone())),
                            None,
                        );
                        this.daemon.send(cmd);
                        cx.notify();
                    }))
                    .child(chip_label),
            );
        }

        // 若环境变量或历史配置指定了一个不在 catalog 中的自定义模型 slug，依然回显为当前选中项
        if let Some(custom_slug) = selected_model {
            if !available_models.iter().any(|m| m.slug == custom_slug) {
                model_chips = model_chips.child(
                    div()
                        .px_2p5()
                        .py_1()
                        .rounded_md()
                        .border_1()
                        .border_color(palette.accent)
                        .bg(palette.accent_soft)
                        .text_xs()
                        .font_weight(gpui::FontWeight::SEMIBOLD)
                        .text_color(palette.accent)
                        .child(format!("自定义: {custom_slug}")),
                );
            }
        }

        let mut effort_row = div()
            .flex()
            .items_center()
            .gap_1p5()
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child("推理强度："),
            );
        for (effort_val, effort_label) in [
            ("low", "low（快速）"),
            ("medium", "medium（均衡）"),
            ("high", "high（深度）"),
        ] {
            let active = selected_effort == effort_val;
            let effort_str = effort_val.to_string();
            effort_row = effort_row.child(
                div()
                    .id(SharedString::from(format!(
                        "effort-pick-{section_id}-{effort_val}"
                    )))
                    .cursor(CursorStyle::PointingHand)
                    .px_2()
                    .py(px(2.0))
                    .rounded_md()
                    .border_1()
                    .border_color(if active {
                        palette.accent
                    } else {
                        palette.border
                    })
                    .bg(if active {
                        palette.accent_soft
                    } else {
                        palette.bg_surface
                    })
                    .hover(|s| s.bg(palette.bg_hover))
                    .text_xs()
                    .font_weight(if active {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::NORMAL
                    })
                    .text_color(if active {
                        palette.accent
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        let cmd = build_update_model_settings_cmd(
                            &this.snapshot.model_settings,
                            target,
                            None,
                            Some(effort_str.clone()),
                        );
                        this.daemon.send(cmd);
                        cx.notify();
                    }))
                    .child(effort_label),
            );
        }

        div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_2()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child(title),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(subtitle),
            )
            .child(model_chips)
            .child(effort_row)
    }

    /// 设置页签 2：高优主题列表、保持/淡出操作与快速新建表单。
    fn render_settings_focuses_tab(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let mut list = div().flex().flex_col().gap_2();
        if self.snapshot.priority_focuses.is_empty() {
            list = list.child(
                div()
                    .p_3()
                    .rounded_lg()
                    .bg(palette.bg_elevated)
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child("暂无高优主题，可在下方新建或从 devbox 一键导入。"),
            );
        } else {
            for focus in &self.snapshot.priority_focuses {
                let fid_keep = focus.focus_id.clone();
                let fid_down = focus.focus_id.clone();
                let is_active = focus.state == "active";
                list = list.child(
                    div()
                        .w_full()
                        .p_3()
                        .rounded_lg()
                        .bg(palette.bg_elevated)
                        .border_1()
                        .border_color(palette.border)
                        .flex()
                        .items_start()
                        .justify_between()
                        .gap_2()
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .flex()
                                .flex_col()
                                .gap_1()
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .text_sm()
                                                .font_weight(gpui::FontWeight::SEMIBOLD)
                                                .text_color(palette.text_primary)
                                                .child(focus.name.clone()),
                                        )
                                        .child(
                                            div()
                                                .px_1p5()
                                                .py(px(1.0))
                                                .rounded_sm()
                                                .bg(if is_active {
                                                    palette.purple_soft
                                                } else {
                                                    palette.bg_subtle
                                                })
                                                .text_xs()
                                                .text_color(if is_active {
                                                    palette.purple
                                                } else {
                                                    palette.text_muted
                                                })
                                                .child(if is_active { "活跃" } else { "已淡出" }),
                                        )
                                        .child(
                                            div()
                                                .text_xs()
                                                .text_color(palette.text_muted)
                                                .child(format!(
                                                    "{} · {} 会话 · {} TODO",
                                                    if focus.scope == "project" {
                                                        "整仓直通"
                                                    } else {
                                                        "两阶段精判"
                                                    },
                                                    focus.matched_session_count,
                                                    focus.open_todo_count
                                                )),
                                        ),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(palette.text_secondary)
                                        .child(focus.description.clone()),
                                ),
                        )
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap_1()
                                .flex_shrink_0()
                                .child(self.action_button(
                                    SharedString::from(format!("focus-keep-{}", focus.focus_id)),
                                    "保持高优",
                                    palette.purple_soft,
                                    palette.purple,
                                    cx.listener(move |this, _, _, cx| {
                                        this.daemon.send(DaemonCommand::KeepFocusHigh {
                                            focus_id: fid_keep.clone(),
                                        });
                                        cx.notify();
                                    }),
                                ))
                                .child(self.action_button(
                                    SharedString::from(format!("focus-down-{}", focus.focus_id)),
                                    "淡出",
                                    palette.bg_subtle,
                                    palette.text_muted,
                                    cx.listener(move |this, _, _, cx| {
                                        this.daemon.send(DaemonCommand::DowngradeFocus {
                                            focus_id: fid_down.clone(),
                                        });
                                        cx.notify();
                                    }),
                                )),
                        ),
                );
            }
        }

        let form = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_2()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child("新增高优主题"),
            )
            .child(self.focus_name_input.clone())
            .child(self.focus_desc_input.clone())
            .child(self.focus_projects_input.clone())
            .child(self.focus_keywords_input.clone())
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2()
                    .child(
                        div()
                            .id("focus-scope-toggle")
                            .cursor(CursorStyle::PointingHand)
                            .text_xs()
                            .text_color(palette.text_secondary)
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.focus_scope_is_project = !this.focus_scope_is_project;
                                cx.notify();
                            }))
                            .child(format!(
                                "{} 整仓直通模式（关闭则默认使用主题两阶段语义精判）",
                                if self.focus_scope_is_project { "☑" } else { "☐" }
                            )),
                    )
                    .child(self.action_button(
                        "focus-create-submit".into(),
                        "创建高优主题",
                        palette.accent,
                        gpui::rgb(0xffffff).into(),
                        cx.listener(|this, _, _, cx| {
                            let name = this.focus_name_input.read(cx).text().trim().to_string();
                            if name.is_empty() {
                                return;
                            }
                            let description =
                                this.focus_desc_input.read(cx).text().trim().to_string();
                            let projects = split_csv(&this.focus_projects_input.read(cx).text());
                            let keywords = split_csv(&this.focus_keywords_input.read(cx).text());
                            let scope = if this.focus_scope_is_project {
                                "project"
                            } else {
                                "topic"
                            }
                            .to_string();
                            this.daemon.send(DaemonCommand::CreatePriorityFocus {
                                name,
                                description,
                                scope,
                                projects,
                                keywords,
                            });
                            this.focus_name_input.update(cx, |i, cx| i.clear(cx));
                            this.focus_desc_input.update(cx, |i, cx| i.clear(cx));
                            this.focus_projects_input.update(cx, |i, cx| i.clear(cx));
                            this.focus_keywords_input.update(cx, |i, cx| i.clear(cx));
                            cx.notify();
                        }),
                    )),
            );

        div().w_full().flex().flex_col().gap_3().child(list).child(form)
    }

    /// 设置页签 4：定时任务退场说明与遗留任务只读清理列表。
    ///
    /// 为彻底避免后台进程主动写入本地 SuperAgent 会话导致 Codex Desktop 锁冲突，
    /// 新建与调度能力已迁移至 Codex Desktop 原生 Automations，此处仅保留遗留条目清理入口。
    fn render_settings_schedules_tab(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let now_ts = self.snapshot.generated_at;
        let notice = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.accent_soft)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_1p5()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.accent)
                    .child("定时任务已迁移至 Codex Desktop 原生 Automations"),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child("Codex Router.app 现已退出对本地会话的主动写入，专注于跨宿主观测与看板。新建或调整定时巡检/提醒，请直接通过置顶 SuperAgent 或 Codex Desktop Automations 管理。"),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .pt_1()
                    .child(self.action_button(
                        "sched-open-superagent".into(),
                        "打开 SuperAgent 管理 Automations ↗",
                        palette.accent,
                        gpui::rgb(0xffffff).into(),
                        cx.listener(|this, _, _, cx| {
                            this.settings_open = false;
                            this.open_superagent_thread(cx);
                        }),
                    )),
            );

        let mut list = div().flex().flex_col().gap_2();
        if self.snapshot.scheduled_tasks.is_empty() {
            list = list.child(
                div()
                    .p_3()
                    .rounded_lg()
                    .bg(palette.bg_elevated)
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child("当前没有遗留的旧版定时任务记录。"),
            );
        } else {
            list = list.child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.text_secondary)
                    .child("历史遗留定时任务（已停止触发，仅支持清理删除）："),
            );
            for task in &self.snapshot.scheduled_tasks {
                let sid_del = task.schedule_id.clone();
                let kind_desc = match task.schedule_kind {
                    ScheduleKind::Once => "单次延迟".to_string(),
                    ScheduleKind::Interval => format!(
                        "每 {} 分钟",
                        task.interval_minutes.unwrap_or(60)
                    ),
                    ScheduleKind::Daily => format!(
                        "每日 {}",
                        task.daily_time.as_deref().unwrap_or("18:00")
                    ),
                };
                let run_meta = match task.last_run_at {
                    Some(ts) => format!(
                        "{} · 已停止触发 · 历史运行 {} 次 · 上次 {}",
                        kind_desc,
                        task.run_count,
                        format_relative_time_zh(ts, now_ts)
                    ),
                    None => format!("{} · 已停止触发", kind_desc),
                };

                list = list.child(
                    div()
                        .w_full()
                        .p_3()
                        .rounded_lg()
                        .bg(palette.bg_elevated)
                        .border_1()
                        .border_color(palette.border)
                        .flex()
                        .items_start()
                        .justify_between()
                        .gap_2()
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .flex()
                                .flex_col()
                                .gap_0p5()
                                .child(
                                    div()
                                        .text_sm()
                                        .font_weight(gpui::FontWeight::SEMIBOLD)
                                        .text_color(palette.text_primary)
                                        .child(task.name.clone()),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(palette.text_muted)
                                        .child(run_meta),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(palette.text_secondary)
                                        .child(truncate_chars(&task.prompt, 100)),
                                ),
                        )
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap_1()
                                .flex_shrink_0()
                                .child(self.action_button(
                                    SharedString::from(format!("sched-del-{}", task.schedule_id)),
                                    "删除",
                                    palette.red_soft,
                                    palette.red,
                                    cx.listener(move |this, _, _, cx| {
                                        this.daemon.send(DaemonCommand::DeleteSchedule {
                                            schedule_id: sid_del.clone(),
                                        });
                                        cx.notify();
                                    }),
                                )),
                        ),
                );
            }
        }

        div().w_full().flex().flex_col().gap_3().child(notice).child(list)
    }

    /// 设置页签 5：长期「秘书偏好」管理（用词/归类/进展表述）与防打扰冷却控制。
    fn render_settings_secretary_tab(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let policy_card = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .items_start()
            .justify_between()
            .gap_3()
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .flex()
                    .flex_col()
                    .gap_1()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child("秘书主动确认的防打扰边界"),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_secondary)
                            .child("全局最多保留 3 条未回答问题、单项目最多 1 条、24 小时内最多新增 3 条；永不弹系统通知、不抬高红/琥珀角标。已忽略项 14 天内不重问，同项目同类 7 天内不追问。"),
                    ),
            )
            .child(
                div().flex_shrink_0().child(self.action_button(
                    "settings-secretary-clear-dismissed".into(),
                    "清空已忽略冷却",
                    palette.bg_subtle,
                    palette.text_secondary,
                    cx.listener(|this, _, _, cx| {
                        this.daemon
                            .send(DaemonCommand::ClearDismissedSecretaryQuestions);
                        cx.notify();
                    }),
                )),
            );

        let categories = [
            SecretaryPrefCategory::Terminology,
            SecretaryPrefCategory::Grouping,
            SecretaryPrefCategory::ProgressStyle,
        ];
        let mut cat_row = div().flex().flex_wrap().items_center().gap_1p5();
        for cat in categories {
            let active = self.pref_category == cat;
            cat_row = cat_row.child(
                div()
                    .id(SharedString::from(format!("settings-pref-cat-{}", cat.as_str())))
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if active {
                        palette.accent
                    } else {
                        palette.bg_subtle
                    })
                    .text_xs()
                    .font_weight(if active {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::NORMAL
                    })
                    .text_color(if active {
                        gpui::rgb(0xffffff).into()
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.pref_category = cat;
                        cx.notify();
                    }))
                    .child(cat.label_zh()),
            );
        }

        let add_form = div()
            .w_full()
            .p_3()
            .rounded_lg()
            .bg(palette.bg_elevated)
            .border_1()
            .border_color(palette.border)
            .flex()
            .flex_col()
            .gap_2()
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child("新增秘书偏好（自动生效于全部摘要、项目汇总与自动归类）"),
            )
            .child(cat_row)
            .child(self.pref_scope_input.clone())
            .child(self.pref_rule_input.clone())
            .child(
                div()
                    .w_full()
                    .flex()
                    .items_center()
                    .justify_end()
                    .child(self.action_button(
                        "settings-pref-submit".into(),
                        "添加偏好",
                        palette.accent,
                        gpui::rgb(0xffffff).into(),
                        cx.listener(|this, _, _, cx| {
                            let rule_text =
                                this.pref_rule_input.read(cx).text().trim().to_string();
                            if rule_text.is_empty() {
                                return;
                            }
                            let raw_scope =
                                this.pref_scope_input.read(cx).text().trim().to_string();
                            let scope_project = if raw_scope.is_empty() {
                                None
                            } else {
                                Some(raw_scope)
                            };
                            this.daemon.send(DaemonCommand::SaveSecretaryPreference {
                                scope_project,
                                category: this.pref_category,
                                rule_text,
                                source: "manual".to_string(),
                                refresh_project: None,
                            });
                            this.pref_scope_input.update(cx, |i, cx| i.clear(cx));
                            this.pref_rule_input.update(cx, |i, cx| i.clear(cx));
                            cx.notify();
                        }),
                    )),
            );

        let mut pref_list = div().flex().flex_col().gap_2();
        if self.snapshot.secretary_preferences.is_empty() {
            pref_list = pref_list.child(
                div()
                    .p_3()
                    .rounded_lg()
                    .bg(palette.bg_elevated)
                    .border_1()
                    .border_color(palette.border)
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child("暂无已记住的秘书偏好。你可以在上方手动添加，或在项目卡片上点击「纠偏」、回答「秘书确认」时自动沉淀。"),
            );
        } else {
            for pref in &self.snapshot.secretary_preferences {
                let pid_del = pref.pref_id.clone();
                let (scope_label, scope_bg, scope_fg) = match pref.scope_project.as_deref() {
                    Some(p) if !p.trim().is_empty() => {
                        (p.to_string(), palette.accent_soft, palette.accent)
                    }
                    _ => ("全局".to_string(), palette.purple_soft, palette.purple),
                };
                pref_list = pref_list.child(
                    div()
                        .w_full()
                        .p_3()
                        .rounded_lg()
                        .bg(palette.bg_elevated)
                        .border_1()
                        .border_color(palette.border)
                        .flex()
                        .items_start()
                        .justify_between()
                        .gap_2()
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .flex()
                                .flex_col()
                                .gap_1()
                                .child(
                                    div()
                                        .flex()
                                        .flex_wrap()
                                        .items_center()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .px_1p5()
                                                .py(px(1.0))
                                                .rounded_sm()
                                                .bg(scope_bg)
                                                .text_xs()
                                                .font_weight(gpui::FontWeight::MEDIUM)
                                                .text_color(scope_fg)
                                                .child(scope_label),
                                        )
                                        .child(
                                            div()
                                                .px_1p5()
                                                .py(px(1.0))
                                                .rounded_sm()
                                                .bg(palette.bg_subtle)
                                                .text_xs()
                                                .text_color(palette.text_secondary)
                                                .child(pref.category.label_zh()),
                                        )
                                        .child(
                                            div()
                                                .text_xs()
                                                .text_color(palette.text_muted)
                                                .child(secretary_pref_source_label_zh(
                                                    &pref.source,
                                                )),
                                        ),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(palette.text_primary)
                                        .child(pref.rule_text.clone()),
                                ),
                        )
                        .child(
                            div().flex_shrink_0().child(self.action_button(
                                SharedString::from(format!("settings-pref-del-{}", pref.pref_id)),
                                "删除",
                                palette.red_soft,
                                palette.red,
                                cx.listener(move |this, _, _, cx| {
                                    this.daemon.send(DaemonCommand::DeleteSecretaryPreference {
                                        pref_id: pid_del.clone(),
                                    });
                                    cx.notify();
                                }),
                            )),
                        ),
                );
            }
        }

        div()
            .w_full()
            .flex()
            .flex_col()
            .gap_3()
            .child(policy_card)
            .child(add_form)
            .child(
                div()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_secondary)
                    .child(format!(
                        "已记住的偏好（{} 条）",
                        self.snapshot.secretary_preferences.len()
                    )),
            )
            .child(pref_list)
    }
}

/// 将「秘书偏好」数据库来源标识映射为面向用户的简短中文标签。
fn secretary_pref_source_label_zh(source: &str) -> &'static str {
    match source.trim() {
        "inline_correction" => "来自纠偏",
        "clarification" => "来自确认",
        "router_chat" => "来自对话",
        _ => "手动添加",
    }
}

/// 将中英文逗号分隔的输入拆分为去空白字符串列表。
fn split_csv(raw: &str) -> Vec<String> {
    raw.split([',', '，'])
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use router_core::models::{FollowupState, LivingSummary, SessionDeferState};

    #[test]
    fn test_resolve_host_display_name() {
        assert_eq!(
            resolve_host_display_name("remote-ssh-discovered:devbox", &[]),
            "devbox"
        );
        assert_eq!(resolve_host_display_name("local", &[]), "local");
    }

    #[test]
    fn test_compute_defer_preset_and_parse_custom_datetime() {
        let base_ndt = NaiveDateTime::parse_from_str("2026-12-29 14:30", "%Y-%m-%d %H:%M").unwrap();
        let now = Local
            .from_local_datetime(&base_ndt)
            .earliest()
            .unwrap()
            .timestamp();

        assert_eq!(
            compute_defer_preset_resume_at(DeferPreset::Hours3, now),
            Some(now + 3 * 3600)
        );
        assert_eq!(
            compute_defer_preset_resume_at(DeferPreset::NeverRemind, now),
            None
        );
        let tomorrow = compute_defer_preset_resume_at(DeferPreset::TomorrowMorning, now).unwrap();
        assert_eq!(format_local_datetime_zh(tomorrow), "2026-12-30 09:00");

        let days3 = compute_defer_preset_resume_at(DeferPreset::Days3, now).unwrap();
        assert_eq!(format_local_datetime_zh(days3), "2027-01-01 09:00");

        // 完整日期时间、纯日期默认 09:00、今日未到时分、今日已过时分顺延次日、全角冒号
        let full = parse_custom_defer_datetime("2026-12-31 16:45", now).unwrap();
        assert_eq!(format_local_datetime_zh(full), "2026-12-31 16:45");

        let date_only = parse_custom_defer_datetime("2027-01-05", now).unwrap();
        assert_eq!(format_local_datetime_zh(date_only), "2027-01-05 09:00");

        let later_today = parse_custom_defer_datetime("18：00", now).unwrap();
        assert_eq!(format_local_datetime_zh(later_today), "2026-12-29 18:00");

        let rolled_tomorrow = parse_custom_defer_datetime("09:30", now).unwrap();
        assert_eq!(format_local_datetime_zh(rolled_tomorrow), "2026-12-30 09:30");

        // 过去时间与非法输入应返回中文错误
        assert!(parse_custom_defer_datetime("2026-12-28 09:00", now).is_err());
        assert!(parse_custom_defer_datetime("   ", now).is_err());
        assert!(parse_custom_defer_datetime("not-a-date", now).is_err());
    }

    #[test]
    fn test_collect_reassign_target_options_dedups_and_appends_other_tasks() {
        let s_devbox = SessionRecord {
            host_id: "remote-ssh-discovered:devbox".to_string(),
            host_display_name: "devbox".to_string(),
            thread_id: "t1".to_string(),
            parent_thread_id: None,
            project_name: "FaultScout".to_string(),
            project_source: "desktop".to_string(),
            project_host_id: None,
            project_classify_fp: String::new(),
            name: None,
            display_title: "t1".to_string(),
            title_source: "preview".to_string(),
            preview: String::new(),
            cwd: None,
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
            last_activity_at: 100,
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
            summary: LivingSummary::default(),
            followup: FollowupState::default(),
            defer: SessionDeferState::default(),
            muted_until: None,
            updated_at: 100,
            subagents: vec![],
            priority_badges: vec![],
            folded_automation_count: 0,
        };
        let mut s_topic = s_devbox.clone();
        s_topic.host_id = "local".to_string();
        s_topic.host_display_name = "local".to_string();
        s_topic.thread_id = "t2".to_string();
        s_topic.project_name = "Codex Router".to_string();
        s_topic.project_source = "auto_topic".to_string();
        s_topic.project_host_id = Some(CROSS_HOST_GROUP_ID.to_string());

        let mut s_manual_to_desktop = s_topic.clone();
        s_manual_to_desktop.thread_id = "t3".to_string();
        s_manual_to_desktop.project_name = "FaultScout".to_string();
        s_manual_to_desktop.project_source = "user_manual".to_string();
        s_manual_to_desktop.project_host_id = Some("remote-ssh-discovered:devbox".to_string());

        let opts = collect_reassign_target_options(
            &[s_devbox, s_topic, s_manual_to_desktop],
            "local",
            &[],
        );
        // FaultScout 仅作为正式项目出现一次（带 devbox 后缀），Codex Router 作为专题，末尾是「其他事项」
        assert_eq!(opts.len(), 3);
        assert_eq!(opts[0].project_name, "FaultScout");
        assert_eq!(opts[0].label, "FaultScout (devbox)");
        assert_eq!(
            opts[0].project_host_id.as_deref(),
            Some("remote-ssh-discovered:devbox")
        );
        assert!(opts[0].is_desktop);
        assert_eq!(opts[1].project_name, "Codex Router");
        assert_eq!(opts[1].project_host_id.as_deref(), Some(CROSS_HOST_GROUP_ID));
        assert!(!opts[1].is_desktop);
        assert_eq!(opts[2].project_name, OTHER_TASKS_PROJECT_NAME);
        assert_eq!(opts[2].project_host_id.as_deref(), Some(CROSS_HOST_GROUP_ID));
    }

    #[test]
    fn test_notification_auth_status_and_pref_source_labels() {
        assert_eq!(NotificationAuthStatus::Authorized.label_zh(), "已授权");
        assert!(NotificationAuthStatus::Denied.label_zh().contains("关闭"));
        assert!(
            NotificationAuthStatus::Unbundled
                .label_zh()
                .contains("Codex Router.app")
        );
        assert_eq!(secretary_pref_source_label_zh("inline_correction"), "来自纠偏");
        assert_eq!(secretary_pref_source_label_zh("clarification"), "来自确认");
        assert_eq!(secretary_pref_source_label_zh("router_chat"), "来自对话");
        assert_eq!(secretary_pref_source_label_zh("manual"), "手动添加");
    }
}
