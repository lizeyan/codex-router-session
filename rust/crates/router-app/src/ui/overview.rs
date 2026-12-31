//! 「一屏总览」看板视图：
//! - 顶部紧凑区：紧急阻塞统计条 + 可点击筛选的高优主题胶囊；
//! - 主体区：自适应多列「项目速览卡片网格」，每张卡片先按独立事项清晰展示白话进展
//!   （合并同事项多会话、拆分彼此无关的并行事项），仅在确实需要用户介入时展示最多 2 条精简行动项。

use crate::macos::open_codex_deep_link;
use crate::theme::{ThemePalette, format_relative_time_zh};
use crate::ui::{
    AttentionFilter, MainViewMode, OverviewCacheKey, OverviewRenderCache, RouterAppView,
    SettingsTab,
};
use gpui::{Context, CursorStyle, SharedString, Window, div, prelude::*, px};
use router_core::config::{CROSS_HOST_GROUP_ID, LOCAL_HOST_ID};
use router_core::models::{
    AttentionKind, AttentionTier, ProjectActionItem, ProjectCardView, ProjectKey,
    ProjectWorkstreamSummary, SessionKey, SessionRecord,
};
use router_core::rules::{
    WorkstreamActionBinding, bind_card_actions_to_workstreams, build_codex_deep_link,
    build_project_cards, fold_automation_sessions, is_session_deferred, session_matches_window,
};
use router_core::store::now_unix_ts;
use router_daemon::DaemonCommand;
use std::collections::HashSet;
use std::sync::Arc;

/// 为项目卡片行动项解析对应的 Codex Desktop `codex://` 深链（优先取已有 `deep_link`，缺失时按 `(host_id, thread_id)` 补齐）。
fn resolve_action_deep_link(host_id: &str, item: &ProjectActionItem) -> Option<String> {
    let effective_host = if item.host_id.trim().is_empty() {
        host_id
    } else {
        item.host_id.as_str()
    };
    item.deep_link.clone().or_else(|| {
        if effective_host == CROSS_HOST_GROUP_ID {
            None
        } else {
            item.thread_id
                .as_deref()
                .map(|tid| build_codex_deep_link(effective_host, tid))
        }
    })
}

impl RouterAppView {
    /// 渲染「一屏总览」主视图。
    pub fn render_overview(
        &mut self,
        window: &Window,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let now = now_unix_ts();
        let cache_key = OverviewCacheKey {
            snapshot_seq: self.snapshot_seq,
            active_window: self.active_window,
            host_filter: self.host_filter.clone(),
            active_focus_filter: self.active_focus_filter.clone(),
            search_query: self.search_query.clone(),
            minute_bucket: now / 60,
        };

        let cache_hit = self
            .overview_cache
            .as_ref()
            .is_some_and(|c| c.key == cache_key);
        if !cache_hit {
            let mut cards = build_project_cards(
                &self.snapshot.sessions,
                &self.snapshot.project_digests,
                &self.snapshot.attention_items,
                &self.snapshot.priority_todos,
                self.active_window,
                now,
            );

            // 应用顶部宿主筛选、高优主题筛选和实时搜索词
            if let Some(hid) = self.host_filter.as_deref() {
                cards.retain(|c| c.host_id == hid || c.member_host_ids.iter().any(|m| m == hid));
            }
            if let Some(fid) = self.active_focus_filter.as_deref() {
                cards.retain(|c| c.priority_focus_ids.iter().any(|id| id == fid));
            }
            if !self.search_query.is_empty() {
                let q = self.search_query.to_ascii_lowercase();
                cards.retain(|c| {
                    c.project_name.to_ascii_lowercase().contains(&q)
                        || c.host_display_name.to_ascii_lowercase().contains(&q)
                        || c.host_badges
                            .iter()
                            .any(|b| b.to_ascii_lowercase().contains(&q))
                        || c.progress_summary.to_ascii_lowercase().contains(&q)
                        || c.workstreams.iter().any(|w| {
                            w.topic.to_ascii_lowercase().contains(&q)
                                || w.done_summary.to_ascii_lowercase().contains(&q)
                                || w.active_summary.to_ascii_lowercase().contains(&q)
                        })
                        || c.action_items.iter().any(|a| {
                            a.subject.to_ascii_lowercase().contains(&q)
                                || a.summary.to_ascii_lowercase().contains(&q)
                        })
                        || c.key_todos
                            .iter()
                            .any(|t| t.title.to_ascii_lowercase().contains(&q))
                });
            }

            let action_bindings: Vec<WorkstreamActionBinding> = cards
                .iter()
                .map(|c| bind_card_actions_to_workstreams(&c.workstreams, &c.action_items, 4))
                .collect();

            let attention_session_keys: HashSet<SessionKey> = self
                .snapshot
                .attention_items
                .iter()
                .filter_map(|i| {
                    i.thread_id
                        .as_ref()
                        .map(|tid| SessionKey::new(&i.host_id, tid))
                })
                .collect();
            let hidden_deferred_count = fold_automation_sessions(&self.snapshot.sessions)
                .into_iter()
                .filter(|s| {
                    is_session_deferred(s, now)
                        && self
                            .host_filter
                            .as_deref()
                            .map(|h| s.host_id == h)
                            .unwrap_or(true)
                        && self
                            .active_focus_filter
                            .as_deref()
                            .map(|fid| s.priority_badges.iter().any(|b| b.focus_id == fid))
                            .unwrap_or(true)
                        && session_matches_window(
                            s,
                            self.active_window,
                            &attention_session_keys,
                            now,
                        )
                })
                .count();

            self.overview_cache = Some(Arc::new(OverviewRenderCache {
                key: cache_key,
                cards,
                action_bindings,
                hidden_deferred_count,
            }));
        }
        let cached = Arc::clone(self.overview_cache.as_ref().unwrap());
        let cards = &cached.cards;
        let action_bindings = &cached.action_bindings;
        let hidden_deferred_count = cached.hidden_deferred_count;

        let (red_cnt, amber_cnt) = self.snapshot.attention_counts();
        let sec_cnt = self.snapshot.open_secretary_question_count();
        let active_focuses: Vec<_> = self
            .snapshot
            .priority_focuses
            .iter()
            .filter(|f| f.state == "active")
            .collect();

        let mut container = div().w_full().flex().flex_col().gap_3p5();

        // 1. 顶部紧凑区：紧急阻塞提醒 + 高优主题条
        let mut strip = div()
            .w_full()
            .px_3()
            .py_2p5()
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(if red_cnt > 0 {
                palette.red_border
            } else {
                palette.border
            })
            .flex()
            .flex_wrap()
            .items_center()
            .justify_between()
            .gap_2();

        let mut left_pills = div().flex().flex_wrap().items_center().gap_2();
        if red_cnt > 0 {
            left_pills = left_pills.child(
                div()
                    .id("strip-red-jump")
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_full()
                    .bg(palette.red_soft)
                    .border_1()
                    .border_color(palette.red_border)
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .text_xs()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.red)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.view_mode = MainViewMode::Attention;
                        this.attention_filter = AttentionFilter::RedOnly;
                        cx.notify();
                    }))
                    .child(div().size(px(7.0)).rounded_full().bg(palette.red))
                    .child(format!("{red_cnt} 项阻塞/异常待处理 →")),
            );
        }
        if amber_cnt > 0 {
            left_pills = left_pills.child(
                div()
                    .id("strip-amber-jump")
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_full()
                    .bg(palette.amber_soft)
                    .border_1()
                    .border_color(palette.amber_border)
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.amber)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.view_mode = MainViewMode::Attention;
                        this.attention_filter = AttentionFilter::AmberOnly;
                        cx.notify();
                    }))
                    .child(div().size(px(7.0)).rounded_full().bg(palette.amber))
                    .child(format!("{amber_cnt} 项待验收 / TODO →")),
            );
        }
        if red_cnt == 0 && amber_cnt == 0 {
            left_pills = left_pills.child(
                div()
                    .px_2p5()
                    .py_1()
                    .rounded_full()
                    .bg(palette.green_soft)
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .text_xs()
                    .text_color(palette.green)
                    .child(div().size(px(7.0)).rounded_full().bg(palette.green))
                    .child("当前无阻塞项，全部会话运转平稳"),
            );
        }
        if sec_cnt > 0 {
            left_pills = left_pills.child(
                div()
                    .id("strip-secretary-jump")
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_full()
                    .bg(palette.purple_soft)
                    .border_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.purple)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.view_mode = MainViewMode::Attention;
                        this.attention_filter = AttentionFilter::SecretaryOnly;
                        cx.notify();
                    }))
                    .child(format!("💬 {sec_cnt} 项秘书确认 →")),
            );
        }

        // 高优主题胶囊筛选器
        let mut focus_pills = div().flex().flex_wrap().items_center().gap_1p5();
        for focus in active_focuses {
            let fid = focus.focus_id.clone();
            let selected = self.active_focus_filter.as_deref() == Some(fid.as_str());
            let pill_id = SharedString::from(format!("focus-pill-{}", focus.focus_id));
            focus_pills = focus_pills.child(
                div()
                    .id(pill_id)
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_full()
                    .bg(if selected {
                        palette.purple
                    } else {
                        palette.purple_soft
                    })
                    .text_color(if selected {
                        gpui::white()
                    } else {
                        palette.purple
                    })
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .on_click(cx.listener(move |this, _, _, cx| {
                        if this.active_focus_filter.as_deref() == Some(fid.as_str()) {
                            this.active_focus_filter = None;
                        } else {
                            this.active_focus_filter = Some(fid.clone());
                        }
                        cx.notify();
                    }))
                    .child(format!(
                        "★ {} ({}会话 · {}待办)",
                        focus.name, focus.matched_session_count, focus.open_todo_count
                    )),
            );
        }
        focus_pills = focus_pills.child(
            div()
                .id("btn-manage-focuses")
                .cursor(CursorStyle::PointingHand)
                .px_2()
                .py_1()
                .rounded_full()
                .bg(palette.bg_subtle)
                .hover(|s| s.bg(palette.bg_hover))
                .text_xs()
                .text_color(palette.text_secondary)
                .on_click(cx.listener(|this, _, _, cx| {
                    this.settings_open = true;
                    this.settings_tab = SettingsTab::PriorityFocuses;
                    crate::macos::refresh_notification_auth_status();
                    cx.notify();
                }))
                .child("+ 高优主题"),
        );

        strip = strip.child(left_pills).child(focus_pills);
        container = container.child(strip);

        // 2. 活动筛选指示与卡片总数提示
        let mut header_row = div()
            .w_full()
            .flex()
            .items_center()
            .justify_between()
            .gap_2()
            .text_xs()
            .text_color(palette.text_muted)
            .child(format!(
                "活跃项目速览（{} 个项目 · 窗口 {} · 同项目重复定时会话已自动折叠）",
                cards.len(),
                self.active_window.label_zh()
            ));
        let mut right_meta = div().flex().items_center().gap_3().flex_shrink_0();
        if hidden_deferred_count > 0 {
            right_meta = right_meta.child(
                div()
                    .id("btn-overview-show-deferred")
                    .cursor(CursorStyle::PointingHand)
                    .text_color(palette.text_secondary)
                    .hover(|s| s.text_color(palette.accent))
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.view_mode = MainViewMode::AllSessions;
                        this.deferred_only_filter = true;
                        cx.notify();
                    }))
                    .child(format!("已隐藏 {hidden_deferred_count} 个暂缓 →")),
            );
        }
        if self.host_filter.is_some() || self.active_focus_filter.is_some() {
            right_meta = right_meta.child(
                div()
                    .id("btn-clear-overview-filters")
                    .cursor(CursorStyle::PointingHand)
                    .text_color(palette.accent)
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.host_filter = None;
                        this.active_focus_filter = None;
                        cx.notify();
                    }))
                    .child("清除筛选"),
            );
        }
        if hidden_deferred_count > 0
            || self.host_filter.is_some()
            || self.active_focus_filter.is_some()
        {
            header_row = header_row.child(right_meta);
        }
        container = container.child(header_row);

        // 3. 自适应多列项目速览卡片网格
        if cards.is_empty() {
            container = container.child(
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
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .text_color(palette.text_primary)
                            .child("当前窗口内暂无匹配活跃项目"),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_muted)
                            .child("可切换顶部时间范围到「7d / 全部」，或点击「↻ 刷新」同步远端宿主。"),
                    ),
            );
            return container;
        }

        // 按窗口可用主区宽度计算固定列数，并用显式 flex_row + 末行透明占位列排版：
        // GPUI 0.2 / Taffy 的 CSS Grid 隐式行高会压扁含自适应换行文本的卡片，显式分行既保住卡片自然高度，
        // 又避免末行仅剩 1–2 张卡片时被 flex_1 横向拉宽变形。
        let viewport_w: f32 = window.viewport_size().width.into();
        let usable_w = (viewport_w - 36.0).max(320.0);
        let max_cols: usize = 4;
        let grid_cols = ((usable_w / 335.0).floor() as usize).clamp(1, max_cols);

        let mut rows_col = div().w_full().flex().flex_col().gap_3();
        let card_indices: Vec<usize> = (0..cards.len()).collect();
        for row_indices in card_indices.chunks(grid_cols) {
            // Flexbox 默认 align-items 即为 stretch，同排卡片自动等高且底部对齐
            let mut row = div().w_full().flex().flex_row().gap_3();
            for &idx in row_indices {
                row = row.child(
                    div()
                        .flex_1()
                        .min_w_0()
                        .flex()
                        .flex_col()
                        .child(self.render_project_card(
                            &cards[idx],
                            &action_bindings[idx],
                            now,
                            palette,
                            cx,
                        )),
                );
            }
            for _ in row_indices.len()..grid_cols {
                row = row.child(div().flex_1().min_w_0());
            }
            rows_col = rows_col.child(row);
        }
        container = container.child(rows_col);
        container
    }

    /// 渲染单张项目级压缩速览卡片（项目名 + 宿主徽章 + 精准角标 + 按独立事项拆条的白话进展 + 零噪音介入项 + 底部计数）。
    fn render_project_card(
        &self,
        card: &ProjectCardView,
        action_binding: &WorkstreamActionBinding,
        now_ts: i64,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let has_red = card.red_attention_count > 0;
        let has_amber = card.amber_attention_count > 0;
        let border_color = if has_red {
            palette.red_border
        } else if has_amber {
            palette.amber_border
        } else {
            palette.border
        };
        let top_bar_color = if has_red {
            Some(palette.red)
        } else if has_amber {
            Some(palette.amber)
        } else if card.running_session_count > 0 {
            Some(palette.green)
        } else {
            None
        };

        let pk_for_click = ProjectKey::new(&card.host_id, &card.project_name);
        let pk_for_footer = pk_for_click.clone();
        let pk_for_red_badge = pk_for_click.clone();
        let pk_for_amber_badge = pk_for_click.clone();
        let pk_for_overflow = pk_for_click.clone();
        let hid_for_refresh = card.host_id.clone();
        let proj_for_refresh = card.project_name.clone();
        let hid_for_corr = card.host_id.clone();
        let proj_for_corr = card.project_name.clone();

        // 卡片头部：项目名 + 宿主徽章 + 高优标签 + 红/琥珀角标 + 手动刷新按钮
        let mut title_group = div().flex().flex_wrap().items_center().gap_1p5().min_w_0();
        title_group = title_group.child(
            div()
                .text_sm()
                .font_weight(gpui::FontWeight::SEMIBOLD)
                .text_color(palette.text_primary)
                .child(card.project_name.clone()),
        );
        let host_badges: Vec<String> = if card.host_badges.is_empty() {
            vec![card.host_display_name.clone()]
        } else {
            card.host_badges.clone()
        };
        for badge in &host_badges {
            title_group = title_group.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.bg_subtle)
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(badge.clone()),
            );
        }
        for fname in card.priority_focus_names.iter().take(2) {
            title_group = title_group.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.purple_soft)
                    .text_xs()
                    .text_color(palette.purple)
                    .child(format!("★ {fname}")),
            );
        }

        let mut right_badges = div().flex().items_center().gap_1().flex_shrink_0();
        if card.red_attention_count > 0 {
            let red_badge_id = SharedString::from(format!(
                "card-red-badge-{}-{}",
                card.host_id, card.project_name
            ));
            right_badges = right_badges.child(
                div()
                    .id(red_badge_id)
                    .cursor(CursorStyle::PointingHand)
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_full()
                    .bg(palette.red)
                    .text_color(gpui::white())
                    .text_xs()
                    .whitespace_nowrap()
                    .font_weight(gpui::FontWeight::BOLD)
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.view_mode = MainViewMode::ProjectDrilldown(pk_for_red_badge.clone());
                        cx.notify();
                    }))
                    .child(format!("{} 阻塞", card.red_attention_count)),
            );
        }
        if card.amber_attention_count > 0 {
            let amber_badge_id = SharedString::from(format!(
                "card-amber-badge-{}-{}",
                card.host_id, card.project_name
            ));
            right_badges = right_badges.child(
                div()
                    .id(amber_badge_id)
                    .cursor(CursorStyle::PointingHand)
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_full()
                    .bg(palette.amber)
                    .text_color(gpui::white())
                    .text_xs()
                    .whitespace_nowrap()
                    .font_weight(gpui::FontWeight::BOLD)
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.view_mode = MainViewMode::ProjectDrilldown(pk_for_amber_badge.clone());
                        cx.notify();
                    }))
                    // 与顶栏「待我处理」口径保持一致：含持久化待办、待验收会话与高优淡出，避免与下方合成建议条数混淆
                    .child(format!("{} 待处理", card.amber_attention_count)),
            );
        }
        let corr_id = SharedString::from(format!(
            "correct-project-{}-{}",
            card.host_id, card.project_name
        ));
        right_badges = right_badges.child(
            div()
                .id(corr_id)
                .cursor(CursorStyle::PointingHand)
                .px_1p5()
                .py(px(1.0))
                .rounded_md()
                .bg(palette.bg_subtle)
                .hover(|s| s.bg(palette.bg_hover))
                .text_xs()
                .whitespace_nowrap()
                .flex_shrink_0()
                .text_color(palette.text_muted)
                .on_click(cx.listener(move |this, _, _, cx| {
                    this.open_correction_modal(&hid_for_corr, &proj_for_corr, cx);
                }))
                .child("纠偏"),
        );
        let refresh_id = SharedString::from(format!(
            "refresh-digest-{}-{}",
            card.host_id, card.project_name
        ));
        right_badges = right_badges.child(
            div()
                .id(refresh_id)
                .cursor(CursorStyle::PointingHand)
                .px_1p5()
                .py(px(1.0))
                .rounded_md()
                .bg(palette.bg_subtle)
                .hover(|s| s.bg(palette.bg_hover))
                .text_xs()
                .whitespace_nowrap()
                .flex_shrink_0()
                .text_color(if card.is_digest_refreshing {
                    palette.accent
                } else {
                    palette.text_muted
                })
                .on_click(cx.listener(move |this, _, _, cx| {
                    this.daemon.send(DaemonCommand::ForceRefreshProjectDigest {
                        host_id: hid_for_refresh.clone(),
                        project_name: proj_for_refresh.clone(),
                    });
                    cx.notify();
                }))
                .child(if card.is_digest_refreshing {
                    "刷新中"
                } else {
                    "↻"
                }),
        );

        let header_click_id = SharedString::from(format!(
            "card-hdr-{}-{}",
            card.host_id, card.project_name
        ));
        let header = div()
            .w_full()
            .flex()
            .items_start()
            .justify_between()
            .gap_2()
            .child(
                div()
                    .id(header_click_id)
                    .cursor(CursorStyle::PointingHand)
                    .flex_1()
                    .min_w_0()
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.view_mode = MainViewMode::ProjectDrilldown(pk_for_click.clone());
                        cx.notify();
                    }))
                    .child(title_group),
            )
            .child(right_badges);

        // 将会话级行动项直接绑定到对应可见事项内原地展示，彻底消除「上方已写待拍板、下方又重复卡片」的噪音
        // 按独立事项拆条的结构化白话进展：每条先说清是哪件事，再给「已落地 / 进行中 / 待拍板 / 阻塞」与原地操作按钮
        let progress_box = self.render_workstreams_block(
            &card.host_id,
            &card.project_name,
            "ov",
            host_badges.len() > 1,
            &card.workstreams,
            &card.progress_summary,
            &card.action_items,
            &action_binding.inline_by_workstream,
            palette,
            cx,
        );

        // 强降噪底部行动区：仅展示未能内联到可见事项的独立待办/淡出项（最多 2 条），全部内联时彻底留白
        let action_section = if action_binding.remaining_indices.is_empty() {
            None
        } else {
            let mut section = div()
                .w_full()
                .pt_2()
                .border_t_1()
                .border_color(palette.border)
                .flex()
                .flex_col()
                .gap_1p5();
            for (idx, &action_idx) in action_binding.remaining_indices.iter().take(2).enumerate() {
                let item = &card.action_items[action_idx];
                section = section.child(self.render_card_action_row(
                    card,
                    item,
                    idx,
                    palette,
                    cx,
                ));
            }
            if action_binding.remaining_indices.len() > 2 {
                let extra = action_binding.remaining_indices.len() - 2;
                let overflow_id = SharedString::from(format!(
                    "card-overflow-{}-{}",
                    card.host_id, card.project_name
                ));
                section = section.child(
                    div()
                        .id(overflow_id)
                        .cursor(CursorStyle::PointingHand)
                        .w_full()
                        .px_1()
                        .py(px(2.0))
                        .text_xs()
                        .text_color(palette.text_muted)
                        .hover(|s| s.text_color(palette.accent))
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.view_mode = MainViewMode::ProjectDrilldown(pk_for_overflow.clone());
                            cx.notify();
                        }))
                        .child(format!("还有 +{extra} 项待处理 →")),
                );
            }
            Some(section)
        };

        // 卡片底部：会话/运行/子代理统计 + 相对时间 + 下钻入口
        let mut meta_text = format!(
            "{} 会话 · {} 运行中",
            card.total_session_count, card.running_session_count
        );
        if card.subagent_count > 0 {
            meta_text.push_str(&format!(" · {} 子代理", card.subagent_count));
        }
        if card.folded_automation_count > 0 {
            meta_text.push_str(&format!(" · 折叠{}定时", card.folded_automation_count));
        }
        let footer_id = SharedString::from(format!(
            "card-ftr-{}-{}",
            card.host_id, card.project_name
        ));
        let footer = div()
            .id(footer_id)
            .cursor(CursorStyle::PointingHand)
            .w_full()
            .pt_2()
            .mt_auto()
            .border_t_1()
            .border_color(palette.border)
            .flex()
            .items_center()
            .justify_between()
            .text_xs()
            .text_color(palette.text_muted)
            .on_click(cx.listener(move |this, _, _, cx| {
                this.view_mode = MainViewMode::ProjectDrilldown(pk_for_footer.clone());
                cx.notify();
            }))
            .child(meta_text)
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(format_relative_time_zh(card.last_activity_at, now_ts))
                    .child(
                        div()
                            .text_color(palette.accent)
                            .font_weight(gpui::FontWeight::MEDIUM)
                            .child("下钻 →"),
                    ),
            );

        let mut card_div = div()
            .flex_1()
            .min_w_0()
            .w_full()
            .rounded_xl()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(border_color)
            .overflow_hidden()
            .flex()
            .flex_col();

        if let Some(accent) = top_bar_color {
            card_div = card_div.child(div().w_full().h(px(3.0)).bg(accent));
        }

        let mut body = div()
            .w_full()
            .flex_1()
            .p_3p5()
            .flex()
            .flex_col()
            .gap_2p5()
            .child(header)
            .child(progress_box);
        if let Some(actions) = action_section {
            body = body.child(actions);
        }
        body = body.child(footer);
        card_div.child(body)
    }

    /// 渲染按独立事项归并的结构化白话进展块（一屏总览与项目下钻页共用，支持原地挂载动作与 Desktop 跳转）。
    #[allow(clippy::too_many_arguments)]
    pub fn render_workstreams_block(
        &self,
        host_id: &str,
        project_name: &str,
        id_scope: &str,
        is_multi_host: bool,
        workstreams: &[ProjectWorkstreamSummary],
        fallback_summary: &str,
        action_items: &[ProjectActionItem],
        inline_by_workstream: &[Vec<usize>],
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> gpui::Div {
        if workstreams.is_empty() {
            return div()
                .w_full()
                .text_sm()
                .text_color(palette.text_secondary)
                .child(fallback_summary.to_string());
        }

        let now_ts = self.snapshot.generated_at;
        let card_pk = ProjectKey::new(host_id, project_name);
        let mut list = div().w_full().flex().flex_col().gap_2();
        for (idx, ws) in workstreams.iter().take(4).enumerate() {
            let inline_indices: &[usize] = inline_by_workstream
                .get(idx)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            let ws_actions: Vec<(usize, &ProjectActionItem)> = inline_indices
                .iter()
                .filter_map(|&ai| action_items.get(ai).map(|item| (ai, item)))
                .collect();

            let has_red_action = ws_actions
                .iter()
                .any(|(_, item)| item.tier == AttentionTier::Red);
            let has_awaiting_action = ws_actions.iter().any(|(_, item)| {
                matches!(item.kind, AttentionKind::AwaitingUser | AttentionKind::ReadIdle)
            });
            let effective_status = if has_red_action {
                "blocked"
            } else if has_awaiting_action && ws.status == "done" {
                "awaiting_user"
            } else {
                ws.status.as_str()
            };

            let (status_label, status_bg, status_fg) = match effective_status {
                "blocked" => ("阻塞", palette.red_soft, palette.red),
                "awaiting_user" => ("待拍板", palette.amber_soft, palette.amber),
                "done" => ("已落地", palette.bg_subtle, palette.text_muted),
                _ => ("进行中", palette.green_soft, palette.green),
            };

            // 先解析该事项实际关联的成员会话（跨宿主专题卡中各会话保留各自的真实 `host_id`）
            let linked_sessions: Vec<&SessionRecord> = ws
                .source_thread_ids
                .iter()
                .filter_map(|tid| {
                    self.snapshot
                        .sessions
                        .iter()
                        .find(|s| s.project_key() == card_pk && s.thread_id == *tid)
                        .or_else(|| {
                            self.snapshot
                                .sessions
                                .iter()
                                .find(|s| s.thread_id == *tid)
                        })
                })
                .collect();

            // 当事项块内尚未自带跳回 Desktop 的动作按钮时，在事项标题右侧提供轻量「打开 ↗」按钮
            let has_inline_jump = ws_actions
                .iter()
                .any(|(_, item)| resolve_action_deep_link(host_id, item).is_some());
            let header_jump_url = if !has_inline_jump {
                linked_sessions
                    .first()
                    .map(|s| build_codex_deep_link(&s.host_id, &s.thread_id))
                    .or_else(|| {
                        if host_id != CROSS_HOST_GROUP_ID {
                            ws.source_thread_ids
                                .first()
                                .map(|tid| build_codex_deep_link(host_id, tid))
                        } else {
                            None
                        }
                    })
            } else {
                None
            };

            // 对于未完成且当前非运行/非阻塞的空闲事项（例如已读未回复的待拍板会话），
            // 若未自带内联待拍板动作栏，直接在标题右侧提供轻量「暂缓」入口
            let any_busy_or_blocked = linked_sessions
                .iter()
                .any(|s| s.is_running() || s.is_waiting_human() || !s.anomalies.is_empty());
            let defer_target = if !has_awaiting_action
                && !has_red_action
                && effective_status != "done"
                && !any_busy_or_blocked
            {
                linked_sessions
                    .iter()
                    .find(|s| !is_session_deferred(s, now_ts))
                    .map(|s| (s.host_id.clone(), s.thread_id.clone()))
            } else {
                None
            };

            let mut header_right = div().flex_shrink_0().flex().items_center().gap_1();
            if is_multi_host && !linked_sessions.is_empty() {
                let mut ws_hosts: Vec<(String, String)> = Vec::new();
                for s in &linked_sessions {
                    if !ws_hosts.iter().any(|(id, _)| id == &s.host_id) {
                        ws_hosts.push((s.host_id.clone(), s.host_display_name.clone()));
                    }
                }
                ws_hosts.sort_by(|a, b| {
                    (a.0 != LOCAL_HOST_ID)
                        .cmp(&(b.0 != LOCAL_HOST_ID))
                        .then_with(|| a.1.cmp(&b.1))
                });
                let ws_host_label = ws_hosts
                    .into_iter()
                    .map(|(_, name)| name)
                    .collect::<Vec<_>>()
                    .join("+");
                header_right = header_right.child(
                    div()
                        .flex_shrink_0()
                        .px_1()
                        .py(px(0.5))
                        .rounded_sm()
                        .bg(palette.bg_subtle)
                        .text_xs()
                        .text_color(palette.text_muted)
                        .child(ws_host_label),
                );
            }
            if let Some((hid_defer, defer_tid)) = defer_target {
                header_right = header_right.child(self.compact_card_btn(
                    SharedString::from(format!(
                        "ws-defer-{id_scope}-{host_id}-{project_name}-{idx}"
                    )),
                    "暂缓",
                    palette.amber,
                    palette,
                    cx.listener(move |this, _, _, cx| {
                        this.open_defer_modal(&hid_defer, &defer_tid, cx);
                    }),
                ));
            }
            if let Some(url) = header_jump_url {
                header_right = header_right.child(self.compact_card_btn(
                    SharedString::from(format!(
                        "ws-open-{id_scope}-{host_id}-{project_name}-{idx}"
                    )),
                    "打开 ↗",
                    palette.text_secondary,
                    palette,
                    cx.listener(move |_, _, _, _| {
                        open_codex_deep_link(&url);
                    }),
                ));
            }
            header_right = header_right.child(
                div()
                    .flex_shrink_0()
                    .px_1p5()
                    .py(px(0.5))
                    .rounded_sm()
                    .bg(status_bg)
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(status_fg)
                    .child(status_label),
            );

            let mut block = div().w_full().flex().flex_col().gap_1();
            if idx > 0 {
                block = block
                    .pt_2()
                    .border_t_1()
                    .border_color(palette.border);
            }

            // 第一行先讲清楚这是哪件事 + 语义状态徽章（必要时带轻量跳转按钮）
            block = block.child(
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
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child(ws.topic.clone()),
                    )
                    .child(header_right),
            );

            if !ws.done_summary.trim().is_empty() {
                block = block.child(
                    div()
                        .w_full()
                        .text_xs()
                        .text_color(palette.text_secondary)
                        .child(format!("已落地：{}", ws.done_summary.trim())),
                );
            }

            let has_ws_active_text = !ws.active_summary.trim().is_empty();
            if has_ws_active_text {
                let (prefix, fg) = match effective_status {
                    "blocked" => ("阻塞：", palette.red),
                    "awaiting_user" => ("待拍板：", palette.amber),
                    _ => ("进行中：", palette.text_primary),
                };
                block = block.child(
                    div()
                        .w_full()
                        .text_xs()
                        .text_color(fg)
                        .child(format!("{prefix}{}", ws.active_summary.trim())),
                );
            }

            // 原地挂载归属该事项的操作按钮，不再在卡片底部重复渲染整张待拍板/异常框
            for (action_idx, item) in &ws_actions {
                let id_prefix = format!(
                    "ws-act-{id_scope}-{host_id}-{project_name}-{idx}-{action_idx}"
                );
                let btns = self.render_card_action_buttons(
                    host_id,
                    project_name,
                    item,
                    &id_prefix,
                    palette,
                    cx,
                );
                if matches!(item.kind, AttentionKind::AwaitingUser | AttentionKind::ReadIdle) {
                    if !(has_ws_active_text && effective_status == "awaiting_user")
                        && !item.summary.trim().is_empty()
                    {
                        block = block.child(
                            div()
                                .w_full()
                                .text_xs()
                                .text_color(palette.amber)
                                .child(format!("待拍板：{}", item.summary.trim())),
                        );
                    }
                    block = block.child(
                        div()
                            .w_full()
                            .pt(px(2.0))
                            .flex()
                            .items_center()
                            .justify_start()
                            .child(btns),
                    );
                } else if item.tier == AttentionTier::Red {
                    let red_tag = match item.kind {
                        AttentionKind::WaitingApproval | AttentionKind::WaitingUserInput => "阻塞",
                        _ => "异常",
                    };
                    let summary_trimmed = item.summary.trim();
                    let mut red_body = div()
                        .flex_1()
                        .min_w_0()
                        .px_2()
                        .py_1()
                        .flex()
                        .flex_col()
                        .gap_1()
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
                                        .text_color(palette.red)
                                        .child(format!("[{red_tag}]")),
                                )
                                .child(btns),
                        );
                    if !summary_trimmed.is_empty() && summary_trimmed != ws.active_summary.trim() {
                        red_body = red_body.child(
                            div()
                                .w_full()
                                .text_xs()
                                .text_color(palette.red)
                                .child(summary_trimmed.to_string()),
                        );
                    }
                    block = block.child(
                        div()
                            .w_full()
                            .mt(px(2.0))
                            .rounded_md()
                            .bg(palette.red_soft)
                            .overflow_hidden()
                            .flex()
                            .child(div().w(px(2.5)).flex_shrink_0().bg(palette.red))
                            .child(red_body),
                    );
                } else {
                    // 实质重复事项主线的 DeepTodo 直接原地挂操作按钮
                    let mut row = div()
                        .w_full()
                        .pt(px(2.0))
                        .flex()
                        .items_center()
                        .gap_1p5()
                        .flex_wrap();
                    if has_awaiting_action {
                        row = row.child(
                            div()
                                .text_xs()
                                .font_weight(gpui::FontWeight::MEDIUM)
                                .text_color(palette.amber)
                                .child("[待办]"),
                        );
                    }
                    row = row.child(btns);
                    block = block.child(row);
                }
            }

            list = list.child(block);
        }
        list
    }

    /// 构造单条项目行动项的紧凑操作按钮组（事项内联与卡片底部行动区共用，确保始终提供 Codex Desktop 跳转入口）。
    fn render_card_action_buttons(
        &self,
        card_host_id: &str,
        project_name: &str,
        item: &ProjectActionItem,
        id_prefix: &str,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> gpui::Div {
        let mut btns = div().flex().items_center().gap_1().flex_shrink_0();
        // 卡片分组键使用 `card_host_id`（下钻兜底），具体会话级操作一律使用行动项自身的真实 `item.host_id`
        let action_host_id = if item.host_id.trim().is_empty() {
            card_host_id
        } else {
            item.host_id.as_str()
        };
        let host_id_owned = action_host_id.to_string();
        let project_name_owned = project_name.to_string();
        let resolved_deep_link = resolve_action_deep_link(action_host_id, item);

        match item.kind {
            AttentionKind::WaitingApproval | AttentionKind::WaitingUserInput => {
                let deep_link = resolved_deep_link;
                let pk = ProjectKey::new(card_host_id, project_name);
                btns = btns.child(self.compact_card_btn(
                    SharedString::from(format!("{id_prefix}-open")),
                    "去处理 ↗",
                    palette.red,
                    palette,
                    cx.listener(move |this, _, _, cx| {
                        if let Some(url) = deep_link.as_deref() {
                            open_codex_deep_link(url);
                        } else {
                            this.view_mode = MainViewMode::ProjectDrilldown(pk.clone());
                            cx.notify();
                        }
                    }),
                ));
                if let Some(tid) = item.thread_id.clone() {
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-mute")),
                        "静音",
                        palette.text_muted,
                        palette,
                        cx.listener(move |this, _, _, cx| {
                            this.daemon.send(DaemonCommand::MuteSession {
                                host_id: host_id_owned.clone(),
                                thread_id: tid.clone(),
                                duration_secs: 2 * 3600,
                            });
                            cx.notify();
                        }),
                    ));
                }
            }
            AttentionKind::HardError | AttentionKind::RetryLoop | AttentionKind::SilentHang => {
                if let Some(url) = resolved_deep_link {
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-open")),
                        "打开 ↗",
                        palette.accent,
                        palette,
                        cx.listener(move |_, _, _, _| {
                            open_codex_deep_link(&url);
                        }),
                    ));
                }
                if let Some(tid) = item.thread_id.clone() {
                    // 本地宿主严格只读，仅远端 SSH 宿主提供一键重试入口
                    if host_id_owned != LOCAL_HOST_ID {
                        let hid_retry = host_id_owned.clone();
                        let tid_retry = tid.clone();
                        btns = btns.child(self.compact_card_btn(
                            SharedString::from(format!("{id_prefix}-retry")),
                            "重试",
                            palette.red,
                            palette,
                            cx.listener(move |this, _, _, cx| {
                                this.daemon.send(DaemonCommand::RetrySession {
                                    host_id: hid_retry.clone(),
                                    thread_id: tid_retry.clone(),
                                    compact_first: false,
                                });
                                cx.notify();
                            }),
                        ));
                    }
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-mute")),
                        "静音",
                        palette.text_muted,
                        palette,
                        cx.listener(move |this, _, _, cx| {
                            this.daemon.send(DaemonCommand::MuteSession {
                                host_id: host_id_owned.clone(),
                                thread_id: tid.clone(),
                                duration_secs: 2 * 3600,
                            });
                            cx.notify();
                        }),
                    ));
                }
            }
            AttentionKind::AwaitingUser | AttentionKind::ReadIdle => {
                let deep_link = resolved_deep_link;
                let pk = ProjectKey::new(card_host_id, project_name);
                btns = btns.child(self.compact_card_btn(
                    SharedString::from(format!("{id_prefix}-jump")),
                    "去确认 ↗",
                    palette.accent,
                    palette,
                    cx.listener(move |this, _, _, cx| {
                        if let Some(url) = deep_link.as_deref() {
                            open_codex_deep_link(url);
                        } else {
                            this.view_mode = MainViewMode::ProjectDrilldown(pk.clone());
                            cx.notify();
                        }
                    }),
                ));
                if let Some(tid) = item.thread_id.clone() {
                    let hid_defer = host_id_owned.clone();
                    let tid_defer = tid.clone();
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-defer")),
                        "暂缓",
                        palette.amber,
                        palette,
                        cx.listener(move |this, _, _, cx| {
                            this.open_defer_modal(&hid_defer, &tid_defer, cx);
                        }),
                    ));
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-done")),
                        "已处理",
                        palette.text_secondary,
                        palette,
                        cx.listener(move |this, _, _, cx| {
                            this.daemon.send(DaemonCommand::MarkSessionDone {
                                host_id: host_id_owned.clone(),
                                thread_id: tid.clone(),
                                forever: false,
                            });
                            cx.notify();
                        }),
                    ));
                }
            }
            AttentionKind::PriorityFadeout => {
                if let Some(fid) = item.focus_id.clone() {
                    let fid_keep = fid.clone();
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-keep")),
                        "保持",
                        palette.accent,
                        palette,
                        cx.listener(move |this, _, _, cx| {
                            this.daemon.send(DaemonCommand::KeepFocusHigh {
                                focus_id: fid_keep.clone(),
                            });
                            cx.notify();
                        }),
                    ));
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-down")),
                        "淡出",
                        palette.text_muted,
                        palette,
                        cx.listener(move |this, _, _, cx| {
                            this.daemon.send(DaemonCommand::DowngradeFocus {
                                focus_id: fid.clone(),
                            });
                            cx.notify();
                        }),
                    ));
                }
            }
            AttentionKind::DeepTodo => {
                let source_tid = item.thread_id.clone();
                let todo_id = item.todo_id.clone();
                let prompt = item
                    .action_prompt
                    .clone()
                    .unwrap_or_else(|| format!("请推进以下事项：{}", item.summary));
                let hid_do = host_id_owned.clone();
                let proj_do = project_name_owned.clone();
                btns = btns.child(self.compact_card_btn(
                    SharedString::from(format!("{id_prefix}-do")),
                    "去 SuperAgent ↗",
                    palette.accent,
                    palette,
                    cx.listener(move |this, _, _, cx| {
                        let target_title = source_tid.as_deref().and_then(|tid| {
                            this.snapshot
                                .sessions
                                .iter()
                                .find(|s| s.host_id == hid_do && s.thread_id == tid)
                                .map(|s| s.display_title.clone())
                        });
                        this.handoff_dispatch_to_superagent(
                            &hid_do,
                            &proj_do,
                            source_tid.as_deref(),
                            target_title.as_deref(),
                            todo_id.as_deref(),
                            &prompt,
                            false,
                            cx,
                        );
                    }),
                ));
                if let Some(real_tid) = item.todo_id.clone() {
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-done")),
                        "完成",
                        palette.text_secondary,
                        palette,
                        cx.listener(move |this, _, _, cx| {
                            this.daemon.send(DaemonCommand::UpdateTodoState {
                                todo_id: real_tid.clone(),
                                state: "done".to_string(),
                                snooze_secs: None,
                            });
                            cx.notify();
                        }),
                    ));
                }
                if let Some(url) = resolved_deep_link {
                    btns = btns.child(self.compact_card_btn(
                        SharedString::from(format!("{id_prefix}-open")),
                        "打开 ↗",
                        palette.text_secondary,
                        palette,
                        cx.listener(move |_, _, _, _| {
                            open_codex_deep_link(&url);
                        }),
                    ));
                }
            }
        }

        btns
    }

    /// 渲染项目卡片内单条精简行动项（带克制轻量按钮，仅呈现真正值得用户停下来处理的高信噪比条目）。
    fn render_card_action_row(
        &self,
        card: &ProjectCardView,
        item: &ProjectActionItem,
        idx: usize,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let is_red = item.tier == AttentionTier::Red;
        let (tag_text, tag_fg, row_bg, bar_color) = match item.kind {
            AttentionKind::WaitingApproval | AttentionKind::WaitingUserInput => {
                ("阻塞", palette.red, palette.red_soft, palette.red)
            }
            AttentionKind::HardError | AttentionKind::RetryLoop | AttentionKind::SilentHang => {
                ("异常", palette.red, palette.red_soft, palette.red)
            }
            AttentionKind::AwaitingUser | AttentionKind::ReadIdle => {
                ("待拍板", palette.amber, palette.amber_soft, palette.amber)
            }
            AttentionKind::PriorityFadeout => {
                ("淡出", palette.amber, palette.amber_soft, palette.amber)
            }
            AttentionKind::DeepTodo => ("待办", palette.amber, palette.amber_soft, palette.amber),
        };

        let id_prefix = format!("card-act-{}-{}-{}", card.host_id, card.project_name, idx);
        let btns = self.render_card_action_buttons(
            &card.host_id,
            &card.project_name,
            item,
            &id_prefix,
            palette,
            cx,
        );

        // 采用「顶行：语义标签 + 右对齐轻量按钮；次行起：满宽主体与前情上下文」分层结构，
        // 避免三列窄卡片中标题与右侧多按钮同行挤压产生单字折行。
        let subject_trimmed = item.subject.trim();
        let summary_trimmed = item.summary.trim();
        let is_todo = item.kind == AttentionKind::DeepTodo;
        let mut content = div()
            .flex_1()
            .min_w_0()
            .px_2()
            .py_1p5()
            .flex()
            .flex_col()
            .gap_1()
            .child(
                div()
                    .w_full()
                    .flex()
                    .items_center()
                    .justify_between()
                    .gap_2()
                    .child(
                        div()
                            .flex_shrink_0()
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(tag_fg)
                            .child(format!("[{tag_text}]")),
                    )
                    .child(btns),
            );

        if !is_todo && !subject_trimmed.is_empty() {
            content = content.child(
                div()
                    .w_full()
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(if is_red {
                        palette.red
                    } else {
                        palette.text_primary
                    })
                    .child(subject_trimmed.to_string()),
            );
        }

        if !summary_trimmed.is_empty() {
            content = content.child(
                div()
                    .w_full()
                    .text_xs()
                    .font_weight(if is_todo {
                        gpui::FontWeight::MEDIUM
                    } else {
                        gpui::FontWeight::NORMAL
                    })
                    .text_color(if is_red {
                        palette.red
                    } else if is_todo || subject_trimmed.is_empty() {
                        palette.text_primary
                    } else {
                        palette.text_secondary
                    })
                    .child(summary_trimmed.to_string()),
            );
        }

        let ctx_opt = item
            .source_context
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let ctx_line = if is_todo {
            match (subject_trimmed.is_empty(), ctx_opt) {
                (false, Some(ctx)) => Some(format!("前情（{subject_trimmed}）：{ctx}")),
                (false, None) => Some(format!("原会话：{subject_trimmed}")),
                (true, Some(ctx)) => Some(format!("前情：{ctx}")),
                (true, None) => None,
            }
        } else {
            ctx_opt.map(|ctx| ctx.to_string())
        };
        if let Some(ctx_text) = ctx_line {
            content = content.child(
                div()
                    .w_full()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(ctx_text),
            );
        }

        div()
            .w_full()
            .rounded_md()
            .bg(row_bg)
            .overflow_hidden()
            .flex()
            .child(div().w(px(2.5)).flex_shrink_0().bg(bar_color))
            .child(content)
    }

    /// 渲染项目卡片行动项右侧的克制轻量文字按钮，避免整张卡片挂满大块彩色按钮造成视觉喧宾夺主。
    fn compact_card_btn(
        &self,
        id: SharedString,
        label: &'static str,
        fg: gpui::Hsla,
        palette: &ThemePalette,
        on_click: impl Fn(&gpui::ClickEvent, &mut gpui::Window, &mut gpui::App) + 'static,
    ) -> impl IntoElement {
        div()
            .id(id)
            .cursor(CursorStyle::PointingHand)
            .flex_shrink_0()
            .px_1p5()
            .py(px(1.0))
            .rounded_sm()
            .bg(palette.bg_surface)
            .border_1()
            .border_color(palette.border)
            .hover(|s| s.bg(palette.bg_hover))
            .text_xs()
            .whitespace_nowrap()
            .text_color(fg)
            .on_click(on_click)
            .child(label)
    }
}
