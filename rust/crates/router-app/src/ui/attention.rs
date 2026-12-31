//! 「待我处理」两档视觉分级操作中心（红 = 实时阻塞/异常；琥珀 = 待验收/决策/TODO/高优淡出）。
//!
//! 对齐 Q5 & Q12：所有后台主动事件卡片直接在此处呈现并支持零延迟一键处置，不再污染右侧 Router 对话流。

use crate::macos::open_codex_deep_link;
use crate::theme::{ThemePalette, format_relative_time_zh};
use crate::ui::{AttentionFilter, DeferPreset, MainViewMode, RouterAppView, SettingsTab};
use gpui::{Context, CursorStyle, SharedString, div, prelude::*, px};
use router_core::config::LOCAL_HOST_ID;
use router_core::models::{
    AttentionItem, AttentionKind, AttentionTier, ProgressSuggestion, ProgressSuggestionKind,
    ProjectKey, SecretaryQuestion,
};
use router_core::rules::{build_codex_deep_link, format_session_brief_state};
use router_core::store::now_unix_ts;
use router_daemon::DaemonCommand;

impl RouterAppView {
    /// 渲染「待我处理」视图。
    pub fn render_attention(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let now = now_unix_ts();
        let (red_cnt, amber_cnt) = self.snapshot.attention_counts();
        let sug_cnt = self.snapshot.open_progress_suggestion_count();
        let sec_cnt = self.snapshot.open_secretary_question_count();

        let mut items: Vec<&AttentionItem> = self
            .snapshot
            .attention_items
            .iter()
            .filter(|item| match self.attention_filter {
                AttentionFilter::All => true,
                AttentionFilter::RedOnly => item.tier == AttentionTier::Red,
                AttentionFilter::AmberOnly => item.tier == AttentionTier::Amber,
                AttentionFilter::SuggestionsOnly | AttentionFilter::SecretaryOnly => false,
            })
            .collect();

        if let Some(hid) = self.host_filter.as_deref() {
            items.retain(|i| i.host_id == hid);
        }
        if !self.search_query.is_empty() {
            let q = self.search_query.to_ascii_lowercase();
            items.retain(|i| {
                i.title.to_ascii_lowercase().contains(&q)
                    || i.project_name.to_ascii_lowercase().contains(&q)
                    || i.summary.to_ascii_lowercase().contains(&q)
                    || i.detail.to_ascii_lowercase().contains(&q)
            });
        }

        let mut open_questions: Vec<&SecretaryQuestion> = self
            .snapshot
            .secretary_questions
            .iter()
            .filter(|q| q.state == "open")
            .collect();
        if let Some(hid) = self.host_filter.as_deref() {
            open_questions.retain(|q| q.host_id.as_deref().map(|h| h == hid).unwrap_or(true));
        }
        if !self.search_query.is_empty() {
            let q_lower = self.search_query.to_ascii_lowercase();
            open_questions.retain(|q| {
                q.question.to_ascii_lowercase().contains(&q_lower)
                    || q.context.to_ascii_lowercase().contains(&q_lower)
                    || q.current_guess.to_ascii_lowercase().contains(&q_lower)
                    || q.project_name
                        .as_deref()
                        .unwrap_or("")
                        .to_ascii_lowercase()
                        .contains(&q_lower)
            });
        }

        let mut open_suggestions: Vec<&ProgressSuggestion> = self
            .snapshot
            .progress_suggestions
            .iter()
            .filter(|s| s.state == "open")
            .collect();
        if let Some(hid) = self.host_filter.as_deref() {
            open_suggestions.retain(|s| s.items.iter().any(|it| it.host_id == hid));
        }
        if !self.search_query.is_empty() {
            let q_lower = self.search_query.to_ascii_lowercase();
            open_suggestions.retain(|s| {
                s.title.to_ascii_lowercase().contains(&q_lower)
                    || s.rationale.to_ascii_lowercase().contains(&q_lower)
                    || s.suggested_condition_note
                        .to_ascii_lowercase()
                        .contains(&q_lower)
                    || s.items.iter().any(|it| {
                        it.project_name.to_ascii_lowercase().contains(&q_lower)
                            || it.session_title.to_ascii_lowercase().contains(&q_lower)
                    })
            });
        }

        let mut root = div().w_full().flex().flex_col().gap_3();

        // 顶部筛选栏（红/琥珀紧急两档 + 独立低打扰「秘书确认」筛选胶囊）
        let filter_bar = div()
            .w_full()
            .flex()
            .flex_wrap()
            .items_center()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_2()
                    .child(self.render_attention_filter_pill(
                        "att-f-all",
                        &format!("全部 ({})", red_cnt + amber_cnt),
                        AttentionFilter::All,
                        palette.accent,
                        palette.accent_soft,
                        palette,
                        cx,
                    ))
                    .child(self.render_attention_filter_pill(
                        "att-f-red",
                        &format!("阻塞与异常 ({red_cnt})"),
                        AttentionFilter::RedOnly,
                        palette.red,
                        palette.red_soft,
                        palette,
                        cx,
                    ))
                    .child(self.render_attention_filter_pill(
                        "att-f-amber",
                        &format!("待验收 / TODO / 淡出 ({amber_cnt})"),
                        AttentionFilter::AmberOnly,
                        palette.amber,
                        palette.amber_soft,
                        palette,
                        cx,
                    ))
                    .child(self.render_attention_filter_pill(
                        "att-f-suggestions",
                        &format!("进度建议 ({sug_cnt})"),
                        AttentionFilter::SuggestionsOnly,
                        palette.accent,
                        palette.accent_soft,
                        palette,
                        cx,
                    ))
                    .child(self.render_attention_filter_pill(
                        "att-f-secretary",
                        &format!("秘书确认 ({sec_cnt})"),
                        AttentionFilter::SecretaryOnly,
                        palette.purple,
                        palette.purple_soft,
                        palette,
                        cx,
                    )),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child("后台主动事件均在此原地处置，不刷屏 Router 对话"),
            );
        root = root.child(filter_bar);

        if self.attention_filter == AttentionFilter::SuggestionsOnly {
            if open_suggestions.is_empty() {
                return root.child(
                    div()
                        .w_full()
                        .p_8()
                        .rounded_xl()
                        .bg(palette.bg_surface)
                        .border_1()
                        .border_color(palette.border)
                        .flex()
                        .flex_col()
                        .items_center()
                        .gap_2()
                        .child(
                            div()
                                .text_sm()
                                .font_weight(gpui::FontWeight::SEMIBOLD)
                                .text_color(palette.text_primary)
                                .child("✓ 当前没有待你确认的跨会话进度建议"),
                        )
                        .child(
                            div()
                                .text_xs()
                                .text_color(palette.text_muted)
                                .child("后台综合所有会话现实状态后，若发现多条会话受同一外部依赖阻塞或已被关联会话收尾，会在此给出可勾选确认的批量暂缓/收尾建议（不弹系统通知，绝不静默改状态）。"),
                        ),
                );
            }
            root = root.child(self.render_progress_suggestions_section_header(palette));
            for sug in open_suggestions {
                root = root.child(self.render_progress_suggestion_card(sug, now, palette, cx));
            }
            return root;
        }

        if self.attention_filter == AttentionFilter::SecretaryOnly {
            if open_questions.is_empty() {
                return root.child(
                    div()
                        .w_full()
                        .p_8()
                        .rounded_xl()
                        .bg(palette.bg_surface)
                        .border_1()
                        .border_color(palette.border)
                        .flex()
                        .flex_col()
                        .items_center()
                        .gap_2()
                        .child(
                            div()
                                .text_sm()
                                .font_weight(gpui::FontWeight::SEMIBOLD)
                                .text_color(palette.text_primary)
                                .child("✓ 当前没有待你确认的口径或分类疑问"),
                        )
                        .child(
                            div()
                                .text_xs()
                                .text_color(palette.text_muted)
                                .child("秘书仅在高杠杆的归类、高频用词或高优项目升级上低频发问（全局上限 3 条，绝不弹系统通知）；平时也可在项目卡片点「纠偏」主动教它。"),
                        )
                        .child(self.action_button(
                            "att-sec-open-prefs-empty".into(),
                            "管理秘书偏好 →",
                            palette.purple_soft,
                            palette.purple,
                            cx.listener(|this, _, _, cx| {
                                this.settings_open = true;
                                this.settings_tab = SettingsTab::Secretary;
                                crate::macos::refresh_notification_auth_status();
                                cx.notify();
                            }),
                        )),
                );
            }
            root = root.child(self.render_secretary_section_header(palette, cx));
            for q in open_questions {
                root = root.child(self.render_secretary_question_card(q, now, palette, cx));
            }
            return root;
        }

        let show_suggestions_in_all =
            self.attention_filter == AttentionFilter::All && !open_suggestions.is_empty();
        let show_secretary_in_all =
            self.attention_filter == AttentionFilter::All && !open_questions.is_empty();

        if items.is_empty() && !show_suggestions_in_all && !show_secretary_in_all {
            return root.child(
                div()
                    .w_full()
                    .p_8()
                    .rounded_xl()
                    .bg(palette.bg_surface)
                    .border_1()
                    .border_color(palette.border)
                    .flex()
                    .flex_col()
                    .items_center()
                    .gap_2()
                    .child(
                        div()
                            .text_sm()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.green)
                            .child("✓ 当前没有待你进一步处理的会话或事项"),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_muted)
                            .child("当出现等待审批、异常耗尽、待验收结论或新深度 TODO 时会自动高亮置顶。"),
                    ),
            );
        }

        if items.is_empty() && (show_suggestions_in_all || show_secretary_in_all) {
            root = root.child(
                div()
                    .w_full()
                    .px_3p5()
                    .py_2p5()
                    .rounded_xl()
                    .bg(palette.green_soft)
                    .border_1()
                    .border_color(palette.border)
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.green)
                    .child("✓ 当前没有阻塞、异常或待验收项；下方有低打扰的进度建议或秘书确认，有空时可顺手确认。"),
            );
        }

        for item in items {
            root = root.child(self.render_attention_card(item, now, palette, cx));
        }
        if show_suggestions_in_all {
            root = root.child(self.render_progress_suggestions_section_header(palette));
            for sug in open_suggestions {
                root = root.child(self.render_progress_suggestion_card(sug, now, palette, cx));
            }
        }
        if show_secretary_in_all {
            root = root.child(self.render_secretary_section_header(palette, cx));
            for q in open_questions {
                root = root.child(self.render_secretary_question_card(q, now, palette, cx));
            }
        }
        root
    }

    /// 渲染低打扰「跨会话进度建议」分区标题行（不计入红/琥珀徽标，必须经用户勾选确认才改写会话状态）。
    fn render_progress_suggestions_section_header(
        &self,
        palette: &ThemePalette,
    ) -> impl IntoElement {
        div()
            .w_full()
            .pt_1()
            .flex()
            .items_center()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_2()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.accent)
                            .child("跨会话进度建议 · 仅作确认"),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_muted)
                            .child("综合全局现实状态生成；可自由勾选会话、调整恢复时间，不弹系统通知、绝不静默改状态"),
                    ),
            )
    }

    /// 渲染单张确认式「跨会话进度建议」卡片（支持批量暂缓或跨会话收尾）。
    fn render_progress_suggestion_card(
        &self,
        sug: &ProgressSuggestion,
        now_ts: i64,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let sid = sug.suggestion_id.clone();
        let editor = self.progress_suggestion_editors.get(&sid);
        let selected_count = editor
            .map(|ed| {
                sug.items
                    .iter()
                    .filter(|it| ed.selected.contains(&(it.host_id.clone(), it.thread_id.clone())))
                    .count()
            })
            .unwrap_or(sug.items.len());
        let never_remind = editor
            .map(|ed| ed.never_remind)
            .unwrap_or(sug.suggested_never_remind);

        let (badge_label, stripe_color, badge_bg) = match sug.kind {
            ProgressSuggestionKind::BatchDefer => ("批量暂缓建议", palette.accent, palette.accent_soft),
            ProgressSuggestionKind::CrossSessionComplete => {
                ("跨会话收尾建议", palette.green, palette.green_soft)
            }
        };

        let header = div()
            .w_full()
            .flex()
            .flex_wrap()
            .items_center()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_1p5()
                    .child(
                        div()
                            .px_2()
                            .py(px(1.5))
                            .rounded_full()
                            .bg(badge_bg)
                            .text_color(stripe_color)
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .child(badge_label),
                    )
                    .child(
                        div()
                            .text_sm()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child(sug.title.clone()),
                    ),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(format_relative_time_zh(sug.created_at, now_ts)),
            );

        let mut checklist = div().w_full().flex().flex_col().gap_1p5();
        for (idx, item) in sug.items.iter().enumerate() {
            let target_key = (item.host_id.clone(), item.thread_id.clone());
            let is_checked = editor
                .map(|ed| ed.selected.contains(&target_key))
                .unwrap_or(true);
            let sid_toggle = sid.clone();
            let target_toggle = target_key.clone();
            let link = build_codex_deep_link(&item.host_id, &item.thread_id);

            let checkbox = div()
                .w(px(15.0))
                .h(px(15.0))
                .rounded(px(4.0))
                .flex_shrink_0()
                .flex()
                .items_center()
                .justify_center()
                .bg(if is_checked {
                    stripe_color
                } else {
                    palette.bg_surface
                })
                .border_1()
                .border_color(if is_checked {
                    stripe_color
                } else {
                    palette.border_strong
                })
                .text_xs()
                .font_weight(gpui::FontWeight::BOLD)
                .text_color(gpui::white())
                .when(is_checked, |el| el.child("✓"));

            let row = div()
                .w_full()
                .px_2p5()
                .py_1p5()
                .rounded_lg()
                .bg(if is_checked {
                    palette.bg_elevated
                } else {
                    palette.bg_subtle
                })
                .border_1()
                .border_color(palette.border)
                .flex()
                .items_center()
                .justify_between()
                .gap_2()
                .child(
                    div()
                        .id(SharedString::from(format!("ps-item-{sid}-{idx}")))
                        .flex_1()
                        .min_w_0()
                        .cursor(CursorStyle::PointingHand)
                        .flex()
                        .items_center()
                        .gap_2()
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.toggle_progress_suggestion_target(
                                &sid_toggle,
                                target_toggle.clone(),
                                cx,
                            );
                        }))
                        .child(checkbox)
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .flex()
                                .flex_col()
                                .gap_0p5()
                                .child(
                                    div()
                                        .flex()
                                        .flex_wrap()
                                        .items_center()
                                        .gap_1p5()
                                        .child(
                                            div()
                                                .px_1p5()
                                                .py(px(0.5))
                                                .rounded_sm()
                                                .bg(palette.bg_surface)
                                                .text_xs()
                                                .text_color(palette.text_secondary)
                                                .child(format!(
                                                    "{} · {}",
                                                    item.project_name, item.host_name
                                                )),
                                        )
                                        .child(
                                            div()
                                                .text_xs()
                                                .font_weight(gpui::FontWeight::MEDIUM)
                                                .text_color(if is_checked {
                                                    palette.text_primary
                                                } else {
                                                    palette.text_muted
                                                })
                                                .child(item.session_title.clone()),
                                        ),
                                )
                                .when(!item.reason_snippet.trim().is_empty(), |el| {
                                    el.child(
                                        div()
                                            .text_xs()
                                            .text_color(palette.text_muted)
                                            .child(item.reason_snippet.clone()),
                                    )
                                }),
                        ),
                )
                .child(
                    div()
                        .id(SharedString::from(format!("ps-open-{sid}-{idx}")))
                        .cursor(CursorStyle::PointingHand)
                        .flex_shrink_0()
                        .px_2()
                        .py(px(2.0))
                        .rounded_md()
                        .bg(palette.bg_surface)
                        .border_1()
                        .border_color(palette.border)
                        .text_xs()
                        .text_color(palette.text_secondary)
                        .on_click(cx.listener(move |_, _, _, _| {
                            let _ = open_codex_deep_link(&link);
                        }))
                        .child("打开 ↗"),
                );
            checklist = checklist.child(row);
        }

        let mut body = div()
            .flex_1()
            .min_w_0()
            .p_3p5()
            .flex()
            .flex_col()
            .gap_2()
            .child(header)
            .when(!sug.rationale.trim().is_empty(), |el| {
                el.child(
                    div()
                        .text_xs()
                        .text_color(palette.text_secondary)
                        .child(sug.rationale.clone()),
                )
            })
            .child(checklist);

        if sug.kind == ProgressSuggestionKind::BatchDefer {
            if let Some(ed) = editor {
                let presets = [
                    DeferPreset::TomorrowMorning,
                    DeferPreset::Days3,
                    DeferPreset::Days7,
                    DeferPreset::NeverRemind,
                ];
                let mut preset_row = div().flex().flex_wrap().items_center().gap_1p5().child(
                    div()
                        .text_xs()
                        .text_color(palette.text_muted)
                        .child("恢复时间："),
                );
                for (p_idx, preset) in presets.iter().copied().enumerate() {
                    let sid_p = sid.clone();
                    let is_never_active = preset == DeferPreset::NeverRemind && never_remind;
                    preset_row = preset_row.child(
                        div()
                            .id(SharedString::from(format!("ps-preset-{sid}-{p_idx}")))
                            .cursor(CursorStyle::PointingHand)
                            .px_2()
                            .py(px(2.0))
                            .rounded_full()
                            .bg(if is_never_active {
                                palette.accent_soft
                            } else {
                                palette.bg_subtle
                            })
                            .border_1()
                            .border_color(if is_never_active {
                                palette.accent
                            } else {
                                palette.border
                            })
                            .text_xs()
                            .text_color(if is_never_active {
                                palette.accent
                            } else {
                                palette.text_secondary
                            })
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.apply_progress_suggestion_preset(&sid_p, preset, cx);
                            }))
                            .child(preset.label_zh()),
                    );
                }
                body = body.child(preset_row);

                let mut inputs_row = div().w_full().flex().flex_wrap().items_center().gap_2();
                if !never_remind {
                    inputs_row = inputs_row.child(
                        div()
                            .w(px(210.0))
                            .flex_shrink_0()
                            .child(ed.resume_time_input.clone()),
                    );
                }
                inputs_row = inputs_row.child(
                    div()
                        .flex_1()
                        .min_w(px(220.0))
                        .child(ed.condition_note_input.clone()),
                );
                body = body.child(inputs_row);

                if let Some(err) = &ed.validation_error {
                    body = body.child(
                        div()
                            .text_xs()
                            .text_color(palette.red)
                            .child(err.clone()),
                    );
                }
            }
        } else if let Some(ed) = editor {
            if let Some(err) = &ed.validation_error {
                body = body.child(
                    div()
                        .text_xs()
                        .text_color(palette.red)
                        .child(err.clone()),
                );
            }
        }

        let primary_label = match sug.kind {
            ProgressSuggestionKind::BatchDefer => {
                format!("一键批量暂缓（已选 {selected_count} 条）")
            }
            ProgressSuggestionKind::CrossSessionComplete => {
                format!("一键标记完成（已选 {selected_count} 条）")
            }
        };
        let sug_submit = sug.clone();
        let sid_dismiss = sid.clone();
        let footer = div()
            .w_full()
            .pt_1()
            .flex()
            .flex_wrap()
            .items_center()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_2()
                    .child(self.action_button(
                        SharedString::from(format!("ps-apply-{sid}")),
                        primary_label,
                        stripe_color,
                        gpui::white(),
                        cx.listener(move |this, _, _, cx| {
                            this.submit_progress_suggestion(&sug_submit, cx);
                        }),
                    ))
                    .child(self.action_button(
                        SharedString::from(format!("ps-dismiss-{sid}")),
                        "忽略（72h 不再提示）",
                        palette.bg_subtle,
                        palette.text_secondary,
                        cx.listener(move |this, _, _, cx| {
                            this.daemon.send(DaemonCommand::DismissProgressSuggestion {
                                suggestion_id: sid_dismiss.clone(),
                            });
                            cx.notify();
                        }),
                    )),
            );
        body = body.child(footer);

        div()
            .w_full()
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(palette.border)
            .overflow_hidden()
            .flex()
            .flex_row()
            .child(div().w(px(3.0)).flex_shrink_0().bg(stripe_color))
            .child(body)
    }

    /// 渲染低打扰「秘书确认」分区标题行（明确标注可选非紧急，并提供直达偏好管理入口）。
    fn render_secretary_section_header(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        div()
            .w_full()
            .pt_1()
            .flex()
            .items_center()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.purple)
                            .child("秘书确认 · 低打扰可选"),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_muted)
                            .child("已先按默认猜测处理不阻塞工作；回答后会记住你的口径，绝不弹系统通知"),
                    ),
            )
            .child(
                div()
                    .id("att-sec-manage-prefs")
                    .cursor(CursorStyle::PointingHand)
                    .text_xs()
                    .text_color(palette.purple)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.settings_open = true;
                        this.settings_tab = SettingsTab::Secretary;
                        crate::macos::refresh_notification_auth_status();
                        cx.notify();
                    }))
                    .child("管理秘书偏好 →"),
            )
    }

    /// 渲染单张低打扰「秘书确认」卡片：2~3 个一键选项 + 可展开自定义回答 + 48h 暂缓 / 别问这类 / 去 Router 细聊。
    fn render_secretary_question_card(
        &self,
        q: &SecretaryQuestion,
        now_ts: i64,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let qid = q.question_id.clone();
        let is_custom_open = self.active_secretary_question_id.as_deref() == Some(qid.as_str());

        let mut header_left = div().flex().flex_wrap().items_center().gap_1p5().child(
            div()
                .px_2()
                .py(px(1.5))
                .rounded_full()
                .bg(palette.purple_soft)
                .text_color(palette.purple)
                .text_xs()
                .font_weight(gpui::FontWeight::SEMIBOLD)
                .child(format!("秘书确认 · {}", q.kind.label_zh())),
        );
        if let Some(proj) = q.project_name.as_deref().filter(|s| !s.trim().is_empty()) {
            if let Some(hid) = q.host_id.as_deref().filter(|s| !s.trim().is_empty()) {
                let pk = ProjectKey::new(hid, proj);
                header_left = header_left.child(
                    div()
                        .id(SharedString::from(format!("sec-proj-{qid}")))
                        .cursor(CursorStyle::PointingHand)
                        .px_1p5()
                        .py(px(1.0))
                        .rounded_md()
                        .bg(palette.bg_subtle)
                        .text_xs()
                        .font_weight(gpui::FontWeight::MEDIUM)
                        .text_color(palette.text_primary)
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.view_mode = MainViewMode::ProjectDrilldown(pk.clone());
                            cx.notify();
                        }))
                        .child(proj.to_string()),
                );
            } else {
                header_left = header_left.child(
                    div()
                        .px_1p5()
                        .py(px(1.0))
                        .rounded_md()
                        .bg(palette.bg_subtle)
                        .text_xs()
                        .font_weight(gpui::FontWeight::MEDIUM)
                        .text_color(palette.text_primary)
                        .child(proj.to_string()),
                );
            }
        }

        let header = div()
            .w_full()
            .flex()
            .items_center()
            .justify_between()
            .gap_2()
            .child(header_left)
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(format_relative_time_zh(q.created_at, now_ts)),
            );

        // 一键快捷选项按钮行（选中即回答，按选项配置自动沉淀为「秘书偏好」或执行联动动作）
        let mut option_row = div().flex().flex_wrap().items_center().gap_2().pt_0p5();
        for (idx, opt) in q.options.iter().enumerate() {
            let qid_opt = q.question_id.clone();
            let scope_opt = q.project_name.clone();
            let label_str = opt.label.clone();
            let answer_text = opt
                .pref_rule
                .clone()
                .filter(|s| !s.trim().is_empty())
                .unwrap_or_else(|| opt.label.clone());
            let save_pref = opt
                .pref_rule
                .as_deref()
                .is_some_and(|s| !s.trim().is_empty());
            let pref_cat = opt.pref_category;
            let act_kind = opt.action_kind.clone();
            let act_payload = opt.action_payload.clone();
            let is_primary = idx == 0;
            option_row = option_row.child(
                div()
                    .id(SharedString::from(format!("sec-opt-{qid}-{idx}")))
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if is_primary {
                        palette.purple
                    } else {
                        palette.bg_subtle
                    })
                    .hover(|s| {
                        s.bg(if is_primary {
                            palette.purple
                        } else {
                            palette.bg_hover
                        })
                    })
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(if is_primary {
                        gpui::white()
                    } else {
                        palette.text_primary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        if this.active_secretary_question_id.as_deref() == Some(qid_opt.as_str()) {
                            this.active_secretary_question_id = None;
                        }
                        this.daemon.send(DaemonCommand::AnswerSecretaryQuestion {
                            question_id: qid_opt.clone(),
                            answer_text: answer_text.clone(),
                            save_as_preference: save_pref,
                            pref_category: pref_cat,
                            scope_project: scope_opt.clone(),
                            action_kind: act_kind.clone(),
                            action_payload: act_payload.clone(),
                        });
                        cx.notify();
                    }))
                    .child(label_str),
            );
        }

        // 次要低打扰操作：自定义回答 / 48h 后再问 / 别问这类 / 去 Router 细聊 / 打开原会话
        let qid_custom = q.question_id.clone();
        let qid_snooze = q.question_id.clone();
        let qid_dismiss = q.question_id.clone();
        let q_for_router = q.clone();
        let mut secondary_row = div()
            .flex()
            .flex_wrap()
            .items_center()
            .gap_1p5()
            .pt_0p5()
            .child(self.action_button(
                SharedString::from(format!("sec-custom-toggle-{qid}")),
                if is_custom_open {
                    "收起自定义"
                } else {
                    "自定义回答"
                },
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(move |this, _, window, cx| {
                    this.toggle_secretary_custom_answer(&qid_custom, window, cx);
                }),
            ))
            .child(self.action_button(
                SharedString::from(format!("sec-snooze-{qid}")),
                "48h 后再问",
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(move |this, _, _, cx| {
                    if this.active_secretary_question_id.as_deref() == Some(qid_snooze.as_str()) {
                        this.active_secretary_question_id = None;
                    }
                    this.daemon.send(DaemonCommand::SnoozeSecretaryQuestion {
                        question_id: qid_snooze.clone(),
                        duration_secs: Some(48 * 3600),
                    });
                    cx.notify();
                }),
            ))
            .child(self.action_button(
                SharedString::from(format!("sec-dismiss-{qid}")),
                "别问这类",
                palette.bg_subtle,
                palette.text_muted,
                cx.listener(move |this, _, _, cx| {
                    if this.active_secretary_question_id.as_deref() == Some(qid_dismiss.as_str()) {
                        this.active_secretary_question_id = None;
                    }
                    this.daemon.send(DaemonCommand::DismissSecretaryQuestion {
                        question_id: qid_dismiss.clone(),
                    });
                    cx.notify();
                }),
            ))
            .child(self.action_button(
                SharedString::from(format!("sec-router-{qid}")),
                "去 SuperAgent 细聊 ↗",
                palette.purple_soft,
                palette.purple,
                cx.listener(move |this, _, _, cx| {
                    this.discuss_secretary_question_in_superagent(&q_for_router, cx);
                }),
            ));
        if let (Some(hid), Some(tid)) = (
            q.host_id.as_deref().filter(|s| !s.trim().is_empty()),
            q.thread_id.as_deref().filter(|s| !s.trim().is_empty()),
        ) {
            let link = build_codex_deep_link(hid, tid);
            secondary_row = secondary_row.child(self.action_button(
                SharedString::from(format!("sec-open-thread-{qid}")),
                "打开原会话 ↗",
                palette.bg_subtle,
                palette.accent,
                move |_, _, _| open_codex_deep_link(&link),
            ));
        }

        let mut body = div()
            .flex_1()
            .min_w_0()
            .p_3p5()
            .flex()
            .flex_col()
            .gap_1p5()
            .child(header)
            .child(
                div()
                    .text_sm()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child(q.question.clone()),
            );
        if !q.context.trim().is_empty() {
            body = body.child(
                div()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(q.context.clone()),
            );
        }
        if !q.current_guess.trim().is_empty() {
            body = body.child(
                div()
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(palette.bg_elevated)
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(format!("当前已先按默认处理：{}", q.current_guess.trim())),
            );
        }
        if !q.options.is_empty() {
            body = body.child(option_row);
        }
        body = body.child(secondary_row);

        if is_custom_open {
            let q_submit = q.clone();
            body = body.child(
                div()
                    .w_full()
                    .pt_1()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .child(self.secretary_answer_input.clone()),
                    )
                    .child(self.action_button(
                        SharedString::from(format!("sec-custom-submit-{qid}")),
                        "记住并应用",
                        palette.purple,
                        gpui::white(),
                        cx.listener(move |this, _, _, cx| {
                            this.submit_secretary_custom_answer(&q_submit, cx);
                        }),
                    )),
            );
        }

        div()
            .w_full()
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(palette.border)
            .overflow_hidden()
            .flex()
            .flex_row()
            .child(div().w(px(3.0)).flex_shrink_0().bg(palette.purple))
            .child(body)
    }

    #[allow(clippy::too_many_arguments)]
    fn render_attention_filter_pill(
        &self,
        id: &'static str,
        label: &str,
        target: AttentionFilter,
        active_color: gpui::Hsla,
        active_bg: gpui::Hsla,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let selected = self.attention_filter == target;
        div()
            .id(id)
            .cursor(CursorStyle::PointingHand)
            .px_2p5()
            .py_1()
            .rounded_full()
            .bg(if selected {
                active_bg
            } else {
                palette.bg_surface
            })
            .border_1()
            .border_color(if selected {
                active_color
            } else {
                palette.border
            })
            .text_xs()
            .font_weight(if selected {
                gpui::FontWeight::SEMIBOLD
            } else {
                gpui::FontWeight::MEDIUM
            })
            .text_color(if selected {
                active_color
            } else {
                palette.text_secondary
            })
            .on_click(cx.listener(move |this, _, _, cx| {
                this.attention_filter = target;
                cx.notify();
            }))
            .child(label.to_string())
    }

    /// 渲染单张两档高亮「待我处理」原生操作卡片。
    fn render_attention_card(
        &self,
        item: &AttentionItem,
        now_ts: i64,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let (stripe_color, tint_bg, border_color) = match item.tier {
            AttentionTier::Red => (palette.red, palette.red_soft, palette.red_border),
            AttentionTier::Amber => (palette.amber, palette.amber_soft, palette.amber_border),
        };

        let pk_jump = item.project_key();
        let proj_jump_id = SharedString::from(format!("att-proj-{}", item.item_id));
        let source_session_line = if item.kind == AttentionKind::DeepTodo {
            item.thread_id.as_deref().and_then(|tid| {
                self.snapshot
                    .sessions
                    .iter()
                    .find(|s| s.host_id == item.host_id && s.thread_id == tid)
                    .map(|s| {
                        format!(
                            "原会话：{} · {}",
                            s.display_title,
                            format_session_brief_state(s)
                        )
                    })
            })
        } else {
            None
        };

        let header = div()
            .w_full()
            .flex()
            .flex_wrap()
            .items_center()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_1p5()
                    .child(
                        div()
                            .px_2()
                            .py(px(1.5))
                            .rounded_full()
                            .bg(stripe_color)
                            .text_color(gpui::white())
                            .text_xs()
                            .font_weight(gpui::FontWeight::BOLD)
                            .child(item.kind.label_zh()),
                    )
                    .child(
                        div()
                            .id(proj_jump_id)
                            .cursor(CursorStyle::PointingHand)
                            .px_1p5()
                            .py(px(1.0))
                            .rounded_md()
                            .bg(palette.bg_surface)
                            .text_xs()
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_primary)
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.view_mode = MainViewMode::ProjectDrilldown(pk_jump.clone());
                                cx.notify();
                            }))
                            .child(format!("{} · {}", item.project_name, item.host_display_name)),
                    )
                    .when(item.is_high_priority, |el| {
                        el.child(
                            div()
                                .px_1p5()
                                .py(px(1.0))
                                .rounded_md()
                                .bg(palette.purple_soft)
                                .text_xs()
                                .text_color(palette.purple)
                                .child("★ 高优"),
                        )
                    }),
            )
            .child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(format_relative_time_zh(item.created_at, now_ts)),
            );

        // 卡片底部原生操作按钮栏（零延迟直接触发）
        let mut actions = div().flex().flex_wrap().items_center().gap_2().pt_1();

        match item.kind {
            AttentionKind::HardError | AttentionKind::RetryLoop | AttentionKind::SilentHang => {
                // 本地宿主严格只读，仅远端 SSH 宿主保留「一键重试 / 压缩并续跑」
                if item.host_id != LOCAL_HOST_ID {
                    if let Some(tid) = item.thread_id.clone() {
                        let hid1 = item.host_id.clone();
                        let tid1 = tid.clone();
                        let hid2 = item.host_id.clone();
                        let tid2 = tid;
                        actions = actions
                            .child(self.action_button(
                                SharedString::from(format!("att-retry-{}", item.item_id)),
                                "一键重试",
                                palette.red,
                                gpui::white(),
                                cx.listener(move |this, _, _, cx| {
                                    this.daemon.send(DaemonCommand::RetrySession {
                                        host_id: hid1.clone(),
                                        thread_id: tid1.clone(),
                                        compact_first: false,
                                    });
                                    cx.notify();
                                }),
                            ))
                            .child(self.action_button(
                                SharedString::from(format!("att-compact-{}", item.item_id)),
                                "压缩并续跑",
                                palette.bg_surface,
                                palette.text_primary,
                                cx.listener(move |this, _, _, cx| {
                                    this.daemon.send(DaemonCommand::RetrySession {
                                        host_id: hid2.clone(),
                                        thread_id: tid2.clone(),
                                        compact_first: true,
                                    });
                                    cx.notify();
                                }),
                            ));
                    }
                }
            }
            AttentionKind::DeepTodo => {
                let hid = item.host_id.clone();
                let proj = item.project_name.clone();
                let tid = item.thread_id.clone();
                let todo_id = item.todo_id.clone();
                let prompt = item
                    .action_prompt
                    .clone()
                    .unwrap_or_else(|| item.detail.clone());
                actions = actions.child(self.action_button(
                    SharedString::from(format!("att-do-{}", item.item_id)),
                    "去 SuperAgent 派发 ↗",
                    palette.accent,
                    gpui::white(),
                    cx.listener(move |this, _, _, cx| {
                        let target_title = tid.as_deref().and_then(|t| {
                            this.snapshot
                                .sessions
                                .iter()
                                .find(|s| s.host_id == hid && s.thread_id == t)
                                .map(|s| s.display_title.clone())
                        });
                        this.handoff_dispatch_to_superagent(
                            &hid,
                            &proj,
                            tid.as_deref(),
                            target_title.as_deref(),
                            todo_id.as_deref(),
                            &prompt,
                            false,
                            cx,
                        );
                    }),
                ));
                if let Some(td_id) = item.todo_id.clone() {
                    let td_done = td_id.clone();
                    let td_snooze = td_id.clone();
                    let td_dismiss = td_id;
                    actions = actions
                        .child(self.action_button(
                            SharedString::from(format!("att-td-done-{}", item.item_id)),
                            "标记完成",
                            palette.bg_surface,
                            palette.green,
                            cx.listener(move |this, _, _, cx| {
                                this.daemon.send(DaemonCommand::UpdateTodoState {
                                    todo_id: td_done.clone(),
                                    state: "done".to_string(),
                                    snooze_secs: None,
                                });
                                cx.notify();
                            }),
                        ))
                        .child(self.action_button(
                            SharedString::from(format!("att-td-snooze-{}", item.item_id)),
                            "暂缓 24h",
                            palette.bg_surface,
                            palette.text_secondary,
                            cx.listener(move |this, _, _, cx| {
                                this.daemon.send(DaemonCommand::UpdateTodoState {
                                    todo_id: td_snooze.clone(),
                                    state: "snoozed".to_string(),
                                    snooze_secs: Some(24 * 3600),
                                });
                                cx.notify();
                            }),
                        ))
                        .child(self.action_button(
                            SharedString::from(format!("att-td-dismiss-{}", item.item_id)),
                            "忽略",
                            palette.bg_surface,
                            palette.text_muted,
                            cx.listener(move |this, _, _, cx| {
                                this.daemon.send(DaemonCommand::UpdateTodoState {
                                    todo_id: td_dismiss.clone(),
                                    state: "dismissed".to_string(),
                                    snooze_secs: None,
                                });
                                cx.notify();
                            }),
                        ));
                }
            }
            AttentionKind::PriorityFadeout => {
                if let Some(fid) = item.focus_id.clone() {
                    let f_keep = fid.clone();
                    let f_down = fid;
                    actions = actions
                        .child(self.action_button(
                            SharedString::from(format!("att-keep-{}", item.item_id)),
                            "保持高优 (7天)",
                            palette.purple,
                            gpui::white(),
                            cx.listener(move |this, _, _, cx| {
                                this.daemon.send(DaemonCommand::KeepFocusHigh {
                                    focus_id: f_keep.clone(),
                                });
                                cx.notify();
                            }),
                        ))
                        .child(self.action_button(
                            SharedString::from(format!("att-down-{}", item.item_id)),
                            "确认淡出",
                            palette.bg_surface,
                            palette.text_secondary,
                            cx.listener(move |this, _, _, cx| {
                                this.daemon.send(DaemonCommand::DowngradeFocus {
                                    focus_id: f_down.clone(),
                                });
                                cx.notify();
                            }),
                        ));
                }
            }
            AttentionKind::AwaitingUser | AttentionKind::ReadIdle => {
                if let Some(tid) = item.thread_id.clone() {
                    let hid = item.host_id.clone();
                    let proj = item.project_name.clone();
                    let prompt = item.action_prompt.clone().unwrap_or_default();
                    let hid_done = item.host_id.clone();
                    let tid_done = tid.clone();
                    let hid_defer = item.host_id.clone();
                    let tid_defer = tid.clone();
                    actions = actions
                        .child(self.action_button(
                            SharedString::from(format!("att-send-{}", item.item_id)),
                            "去 SuperAgent 派发 ↗",
                            palette.accent,
                            gpui::white(),
                            cx.listener(move |this, _, _, cx| {
                                let target_title = this
                                    .snapshot
                                    .sessions
                                    .iter()
                                    .find(|s| s.host_id == hid && s.thread_id == tid)
                                    .map(|s| s.display_title.clone());
                                this.handoff_dispatch_to_superagent(
                                    &hid,
                                    &proj,
                                    Some(&tid),
                                    target_title.as_deref(),
                                    None,
                                    &prompt,
                                    false,
                                    cx,
                                );
                            }),
                        ))
                        .child(self.action_button(
                            SharedString::from(format!("att-defer-{}", item.item_id)),
                            "暂缓",
                            palette.bg_surface,
                            palette.amber,
                            cx.listener(move |this, _, _, cx| {
                                this.open_defer_modal(&hid_defer, &tid_defer, cx);
                            }),
                        ))
                        .child(self.action_button(
                            SharedString::from(format!("att-done-{}", item.item_id)),
                            "标记完成",
                            palette.bg_surface,
                            palette.green,
                            cx.listener(move |this, _, _, cx| {
                                this.daemon.send(DaemonCommand::MarkSessionDone {
                                    host_id: hid_done.clone(),
                                    thread_id: tid_done.clone(),
                                    forever: false,
                                });
                                cx.notify();
                            }),
                        ));
                }
            }
            AttentionKind::WaitingApproval | AttentionKind::WaitingUserInput => {}
        }

        // 公共按钮：codex:// 跳转 Desktop + 静音 24h
        let resolved_link = item.deep_link.clone().or_else(|| {
            item.thread_id
                .as_deref()
                .map(|tid| build_codex_deep_link(&item.host_id, tid))
        });
        if let Some(link) = resolved_link {
            actions = actions.child(self.action_button(
                SharedString::from(format!("att-jump-{}", item.item_id)),
                "跳转 Desktop ↗",
                palette.bg_surface,
                palette.accent,
                cx.listener(move |_, _, _, _| {
                    open_codex_deep_link(&link);
                }),
            ));
        }
        if let Some(tid) = item.thread_id.clone() {
            let hid = item.host_id.clone();
            actions = actions.child(self.action_button(
                SharedString::from(format!("att-mute-{}", item.item_id)),
                "静音 24h",
                palette.bg_surface,
                palette.text_muted,
                cx.listener(move |this, _, _, cx| {
                    this.daemon.send(DaemonCommand::MuteSession {
                        host_id: hid.clone(),
                        thread_id: tid.clone(),
                        duration_secs: 24 * 3600,
                    });
                    cx.notify();
                }),
            ));
        }

        div()
            .w_full()
            .rounded_xl()
            .bg(tint_bg)
            .border_1()
            .border_color(border_color)
            .overflow_hidden()
            .flex()
            .flex_row()
            .child(div().w(px(4.0)).flex_shrink_0().bg(stripe_color))
            .child(
                div()
                    .flex_1()
                    .min_w_0()
                    .p_3p5()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(header)
                    .child(
                        div()
                            .text_sm()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child(item.title.clone()),
                    )
                    .when_some(source_session_line, |el, line| {
                        el.child(
                            div()
                                .text_xs()
                                .text_color(palette.text_muted)
                                .child(line),
                        )
                    })
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_secondary)
                            .child(item.summary.clone()),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_primary)
                            .child(item.detail.clone()),
                    )
                    .child(actions),
            )
    }

    /// 轻量原生操作按钮助手。
    pub fn action_button(
        &self,
        id: SharedString,
        label: impl Into<SharedString>,
        bg: gpui::Hsla,
        fg: gpui::Hsla,
        on_click: impl Fn(&gpui::ClickEvent, &mut gpui::Window, &mut gpui::App) + 'static,
    ) -> impl IntoElement {
        let label: SharedString = label.into();
        div()
            .id(id)
            .cursor(CursorStyle::PointingHand)
            .px_2p5()
            .py_1()
            .rounded_md()
            .bg(bg)
            .text_xs()
            .font_weight(gpui::FontWeight::MEDIUM)
            .text_color(fg)
            .on_click(on_click)
            .child(label)
    }
}
