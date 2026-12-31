//! 项目下钻视图与「全部会话」跨宿主扁平检索视图。
//!
//! 职责边界：
//! - 项目下钻：展示单个 `(host_id, project_name)` 的汇总摘要、关键 TODO 以及按
//!   「待我处理 → 运行中 → 最近更新」排序的会话明细卡；
//! - 全部会话：支持按宿主、时间窗口、关键词检索与自动化折叠查看跨宿主全部受管会话；
//! - 单会话卡片：呈现红/琥珀左强调条、Living Summary、折叠子代理展开、一键 `codex://` 跳回与原地处置按钮。

use crate::macos::open_codex_deep_link;
use crate::theme::{ThemePalette, format_relative_time_zh};
use crate::ui::{MainViewMode, RouterAppView};
use gpui::{Context, CursorStyle, SharedString, div, prelude::*, px};
use router_core::config::{CROSS_HOST_GROUP_ID, LOCAL_HOST_ID};
use router_core::models::{AttentionTier, ProjectKey, SessionKey, SessionRecord};
use router_core::rules::{
    build_codex_deep_link, build_fallback_project_progress, build_fallback_workstreams,
    enrich_workstreams_with_sessions, filter_active_workstreams, fold_automation_sessions,
    format_defer_badge_zh, format_session_brief_state, is_session_deferred,
    reconcile_project_key_todos, session_matches_window, sort_sessions_for_drilldown,
    sort_workstreams_stably, truncate_chars,
};
use router_daemon::DaemonCommand;
use std::collections::{HashMap, HashSet};

impl RouterAppView {
    /// 渲染单个项目的下钻明细视图。
    pub fn render_project_drilldown(
        &self,
        pk: &ProjectKey,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let now_ts = self.snapshot.generated_at;
        let raw_project_sessions: Vec<SessionRecord> = self
            .snapshot
            .sessions
            .iter()
            .filter(|s| s.project_key() == *pk)
            .cloned()
            .collect();

        let mut host_pairs: Vec<(String, String)> = Vec::new();
        for s in &raw_project_sessions {
            if !host_pairs.iter().any(|(id, _)| id == &s.host_id) {
                host_pairs.push((s.host_id.clone(), s.host_display_name.clone()));
            }
        }
        host_pairs.sort_by(|a, b| {
            (a.0 != LOCAL_HOST_ID)
                .cmp(&(b.0 != LOCAL_HOST_ID))
                .then_with(|| a.1.cmp(&b.1))
        });
        let host_badges: Vec<String> = if host_pairs.is_empty() {
            let fallback = self
                .snapshot
                .hosts
                .iter()
                .find(|h| h.host_id == pk.host_id)
                .map(|h| h.display_name.clone())
                .unwrap_or_else(|| {
                    if pk.host_id == CROSS_HOST_GROUP_ID {
                        "多宿主".to_string()
                    } else {
                        pk.host_id.clone()
                    }
                });
            vec![fallback]
        } else {
            host_pairs.into_iter().map(|(_, label)| label).collect()
        };
        let is_multi_host = host_badges.len() > 1;

        let has_automations = raw_project_sessions.iter().any(|s| s.is_automation);
        let running_count = raw_project_sessions
            .iter()
            .filter(|s| s.is_running())
            .count();
        let active_project_sessions: Vec<SessionRecord> = raw_project_sessions
            .iter()
            .filter(|s| !is_session_deferred(s, now_ts))
            .cloned()
            .collect();
        let deferred_count = raw_project_sessions.len() - active_project_sessions.len();

        let mut sessions = if self.fold_automations {
            fold_automation_sessions(&raw_project_sessions)
        } else {
            raw_project_sessions.clone()
        };

        let query = self.search_query.to_lowercase();
        if !query.is_empty() {
            sessions.retain(|s| session_matches_query(s, &query));
        }
        sort_sessions_for_drilldown(&mut sessions, &self.snapshot.attention_items);

        let digest = self
            .snapshot
            .project_digests
            .iter()
            .find(|d| d.host_id == pk.host_id && d.project_name == pk.project_name);

        // 顶部返回条 + 项目标题 + 快捷动作
        let host_id_refresh = pk.host_id.clone();
        let proj_refresh = pk.project_name.clone();
        let host_id_corr = pk.host_id.clone();
        let proj_corr = pk.project_name.clone();
        // 跨宿主专题卡的新建会话不能传入逻辑分组 ID `multi`，回落到成员最近活跃宿主或本机
        let host_id_new = if pk.host_id == CROSS_HOST_GROUP_ID {
            raw_project_sessions
                .iter()
                .max_by_key(|s| s.last_activity_at)
                .map(|s| s.host_id.clone())
                .unwrap_or_else(|| LOCAL_HOST_ID.to_string())
        } else {
            pk.host_id.clone()
        };
        let host_id_new_for_btn = host_id_new.clone();
        let proj_new = pk.project_name.clone();

        let mut right_actions = div().flex().items_center().gap_2();
        if has_automations {
            let fold_label = if self.fold_automations {
                "折叠自动化: 开"
            } else {
                "折叠自动化: 关"
            };
            right_actions = right_actions.child(self.action_button(
                "drilldown-toggle-auto".into(),
                fold_label,
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(|this, _, _, cx| {
                    this.fold_automations = !this.fold_automations;
                    cx.notify();
                }),
            ));
        }

        right_actions = right_actions
            .child(self.action_button(
                "drilldown-correct-project".into(),
                "纠偏",
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(move |this, _, _, cx| {
                    this.open_correction_modal(&host_id_corr, &proj_corr, cx);
                }),
            ))
            .child(self.action_button(
                "drilldown-refresh-digest".into(),
                "↻ 刷新项目汇总",
                palette.bg_subtle,
                palette.text_secondary,
                cx.listener(move |this, _, _, cx| {
                    this.daemon.send(DaemonCommand::ForceRefreshProjectDigest {
                        host_id: host_id_refresh.clone(),
                        project_name: proj_refresh.clone(),
                    });
                    cx.notify();
                }),
            ))
            .child(self.action_button(
                "drilldown-new-session".into(),
                "去 SuperAgent 新建 ↗",
                palette.accent,
                gpui::rgb(0xffffff).into(),
                cx.listener(move |this, _, _, cx| {
                    this.handoff_dispatch_to_superagent(
                        &host_id_new_for_btn,
                        &proj_new,
                        None,
                        None,
                        None,
                        "",
                        true,
                        cx,
                    );
                }),
            ));

        let mut header_left = div()
            .flex()
            .items_center()
            .flex_wrap()
            .gap_2p5()
            .child(self.action_button(
                "drilldown-back".into(),
                "← 一屏总览",
                palette.bg_surface,
                palette.text_primary,
                cx.listener(|this, _, _, cx| {
                    this.view_mode = MainViewMode::Overview;
                    this.highlighted_thread = None;
                    cx.notify();
                }),
            ))
            .child(
                div()
                    .text_base()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child(pk.project_name.clone()),
            );
        for badge in &host_badges {
            header_left = header_left.child(
                div()
                    .px_2()
                    .py(px(2.0))
                    .rounded_md()
                    .bg(palette.bg_subtle)
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(badge.clone()),
            );
        }
        header_left = header_left.child(
            div()
                .text_xs()
                .text_color(palette.text_muted)
                .child(if deferred_count > 0 {
                    format!(
                        "{} 个会话 · {} 运行中 · {} 已暂缓",
                        raw_project_sessions.len(),
                        running_count,
                        deferred_count
                    )
                } else {
                    format!(
                        "{} 个会话 · {} 运行中",
                        raw_project_sessions.len(),
                        running_count
                    )
                }),
        );

        let header = div()
            .w_full()
            .flex()
            .items_center()
            .justify_between()
            .gap_3()
            .child(header_left)
            .child(right_actions);

        // 项目级汇总摘要条（与一屏总览同口径：仅展示非暂缓的活跃事项，下方列表保留全部会话供恢复）
        let progress_text = if active_project_sessions.is_empty() {
            "该项目下会话当前均已暂缓，可在下方会话列表随时恢复到一屏总览。".to_string()
        } else {
            digest
                .map(|d| d.progress_summary.clone())
                .filter(|s| !s.trim().is_empty())
                .unwrap_or_else(|| build_fallback_project_progress(&active_project_sessions))
        };
        let mut workstreams = if active_project_sessions.is_empty() {
            Vec::new()
        } else {
            let ws = digest
                .map(|d| filter_active_workstreams(&d.workstreams, &active_project_sessions))
                .filter(|ws| !ws.is_empty())
                .unwrap_or_else(|| build_fallback_workstreams(&active_project_sessions));
            ws
        };
        if !workstreams.is_empty() {
            enrich_workstreams_with_sessions(&mut workstreams, &active_project_sessions);
            sort_workstreams_stably(&mut workstreams);
        }
        let digest_meta = match digest {
            Some(d) if d.is_refreshing => "汇总刷新中...".to_string(),
            Some(d) => format!("汇总更新于 {}", format_relative_time_zh(d.updated_at, now_ts)),
            None => "按项目会话实时综合".to_string(),
        };

        let mut digest_card = div()
            .w_full()
            .p_3p5()
            .rounded_xl()
            .bg(palette.bg_surface)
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
                    .child(
                        div()
                            .text_xs()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.accent)
                            .child("项目整体进展"),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(palette.text_muted)
                            .child(digest_meta),
                    ),
            )
            .child(self.render_workstreams_block(
                &pk.host_id,
                &pk.project_name,
                "dd",
                is_multi_host,
                &workstreams,
                &progress_text,
                &[],
                &[],
                palette,
                cx,
            ));

        let session_project_map: HashMap<SessionKey, ProjectKey> = self
            .snapshot
            .sessions
            .iter()
            .map(|s| (s.key(), s.project_key()))
            .collect();
        let running_keys: HashSet<SessionKey> = raw_project_sessions
            .iter()
            .filter(|s| s.is_running())
            .map(|s| s.key())
            .collect();
        let reconciled_todos = reconcile_project_key_todos(
            pk,
            &raw_project_sessions,
            digest.map(|d| d.key_todos.as_slice()),
            &self.snapshot.priority_todos,
            &session_project_map,
            8,
        );
        if !reconciled_todos.is_empty() {
            let mut todo_list = div()
                .w_full()
                .flex()
                .flex_col()
                .gap_1p5()
                .pt_2()
                .border_t_1()
                .border_color(palette.border);
            for (idx, todo) in reconciled_todos.iter().enumerate() {
                let project_name = pk.project_name.clone();
                let source_tid = todo.source_thread_id.clone();
                let source_session = source_tid.as_deref().and_then(|tid| {
                    todo.source_host_id
                        .as_deref()
                        .and_then(|shid| {
                            raw_project_sessions
                                .iter()
                                .find(|s| s.host_id == shid && s.thread_id == tid)
                        })
                        .or_else(|| raw_project_sessions.iter().find(|s| s.thread_id == tid))
                });
                let todo_host_id = todo
                    .source_host_id
                    .clone()
                    .or_else(|| source_session.map(|s| s.host_id.clone()))
                    .unwrap_or_else(|| host_id_new.clone());
                let source_running = source_tid
                    .as_deref()
                    .map(|tid| running_keys.contains(&SessionKey::new(&todo_host_id, tid)))
                    .unwrap_or(false);
                let todo_id = todo.todo_id.clone();
                let action_prompt = todo.action_prompt.clone();
                let mut btns = div().flex().items_center().gap_1().flex_shrink_0();
                if source_running {
                    btns = btns.child(
                        div()
                            .px_1p5()
                            .py(px(1.0))
                            .rounded_sm()
                            .bg(palette.green_soft)
                            .text_xs()
                            .text_color(palette.green)
                            .child("会话运行中"),
                    );
                }
                let todo_host_for_do = todo_host_id.clone();
                btns = btns.child(self.action_button(
                    SharedString::from(format!("dd-todo-do-{idx}")),
                    "去 SuperAgent 派发 ↗",
                    palette.accent_soft,
                    palette.accent,
                    cx.listener(move |this, _, _, cx| {
                        let target_title = source_tid.as_deref().and_then(|tid| {
                            this.snapshot
                                .sessions
                                .iter()
                                .find(|s| s.host_id == todo_host_for_do && s.thread_id == tid)
                                .map(|s| s.display_title.clone())
                        });
                        this.handoff_dispatch_to_superagent(
                            &todo_host_for_do,
                            &project_name,
                            source_tid.as_deref(),
                            target_title.as_deref(),
                            todo_id.as_deref(),
                            &action_prompt,
                            false,
                            cx,
                        );
                    }),
                ));
                if let Some(tid) = todo.source_thread_id.as_deref() {
                    let jump_url = build_codex_deep_link(&todo_host_id, tid);
                    btns = btns.child(self.action_button(
                        SharedString::from(format!("dd-todo-open-{idx}")),
                        "打开 ↗",
                        palette.bg_surface,
                        palette.accent,
                        cx.listener(move |_, _, _, _| {
                            open_codex_deep_link(&jump_url);
                        }),
                    ));
                }
                if let Some(real_tid) = todo.todo_id.clone() {
                    btns = btns.child(self.action_button(
                        SharedString::from(format!("dd-todo-done-{idx}")),
                        "标记完成",
                        palette.green_soft,
                        palette.green,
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

                let kind_pill = div()
                    .flex_shrink_0()
                    .px_1()
                    .py(px(0.5))
                    .rounded_sm()
                    .bg(if source_running {
                        palette.bg_subtle
                    } else {
                        palette.amber_border
                    })
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(if source_running {
                        palette.text_muted
                    } else {
                        palette.text_primary
                    })
                    .child("待办");

                let mut todo_text_col = div()
                    .flex_1()
                    .min_w_0()
                    .flex()
                    .flex_col()
                    .gap_0p5()
                    .child(
                        div()
                            .w_full()
                            .text_xs()
                            .text_color(palette.text_primary)
                            .child(todo.title.clone()),
                    );
                if let Some(sess) = source_session {
                    todo_text_col = todo_text_col.child(
                        div()
                            .w_full()
                            .text_xs()
                            .text_color(palette.text_muted)
                            .child(format!(
                                "原会话：{} · {}",
                                sess.display_title,
                                format_session_brief_state(sess)
                            )),
                    );
                }

                todo_list = todo_list.child(
                    div()
                        .w_full()
                        .px_2p5()
                        .py_1p5()
                        .rounded_md()
                        .bg(if source_running {
                            palette.bg_elevated
                        } else {
                            palette.amber_soft
                        })
                        .flex()
                        .items_start()
                        .justify_between()
                        .gap_2()
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .flex()
                                .items_start()
                                .gap_1p5()
                                .child(kind_pill)
                                .child(todo_text_col),
                        )
                        .child(btns),
                );
            }
            digest_card = digest_card.child(todo_list);
        }

        let mut list = div().w_full().flex().flex_col().gap_2p5();
        if sessions.is_empty() {
            list = list.child(
                div()
                    .w_full()
                    .py_10()
                    .rounded_xl()
                    .bg(palette.bg_surface)
                    .border_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_center()
                    .text_sm()
                    .text_color(palette.text_muted)
                    .child("该项目当前条件下没有匹配的会话"),
            );
        } else {
            for session in &sessions {
            list = list.child(self.render_session_card(session, false, is_multi_host, palette, cx));
            }
        }

        div()
            .w_full()
            .flex()
            .flex_col()
            .gap_3p5()
            .child(header)
            .child(digest_card)
            .child(list)
    }

    /// 渲染跨宿主「全部会话」视图（支持顶部时间窗、宿主过滤、关键词检索与自动化折叠）。
    pub fn render_all_sessions(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let now_ts = self.snapshot.generated_at;
        let attention_keys: HashSet<SessionKey> = self
            .snapshot
            .attention_items
            .iter()
            .filter_map(|i| {
                i.thread_id
                    .as_ref()
                    .map(|tid| SessionKey::new(&i.host_id, tid))
            })
            .collect();

        let mut base: Vec<SessionRecord> = self
            .snapshot
            .sessions
            .iter()
            .filter(|s| {
                if let Some(hf) = &self.host_filter {
                    if &s.host_id != hf {
                        return false;
                    }
                }
                session_matches_window(s, self.active_window, &attention_keys, now_ts)
            })
            .cloned()
            .collect();

        if self.fold_automations {
            base = fold_automation_sessions(&base);
        }

        let query = self.search_query.to_lowercase();
        if !query.is_empty() {
            base.retain(|s| session_matches_query(s, &query));
        }
        let deferred_count = base
            .iter()
            .filter(|s| is_session_deferred(s, now_ts))
            .count();
        if self.deferred_only_filter {
            base.retain(|s| is_session_deferred(s, now_ts));
        }
        sort_sessions_for_drilldown(&mut base, &self.snapshot.attention_items);

        // 顶部宿主过滤条 + 自动化折叠开关
        let mut host_pills = div().flex().items_center().gap_1p5().flex_wrap();
        let all_selected = self.host_filter.is_none();
        host_pills = host_pills.child(
            div()
                .id("all-host-filter-any")
                .cursor(CursorStyle::PointingHand)
                .px_2p5()
                .py_1()
                .rounded_md()
                .bg(if all_selected {
                    palette.accent_soft
                } else {
                    palette.bg_surface
                })
                .border_1()
                .border_color(if all_selected {
                    palette.accent
                } else {
                    palette.border
                })
                .text_xs()
                .text_color(if all_selected {
                    palette.accent
                } else {
                    palette.text_secondary
                })
                .on_click(cx.listener(|this, _, _, cx| {
                    this.host_filter = None;
                    cx.notify();
                }))
                .child("全部宿主"),
        );

        for host in &self.snapshot.hosts {
            let hid = host.host_id.clone();
            let selected = self.host_filter.as_deref() == Some(host.host_id.as_str());
            host_pills = host_pills.child(
                div()
                    .id(SharedString::from(format!("all-host-filter-{}", host.host_id)))
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if selected {
                        palette.accent_soft
                    } else {
                        palette.bg_surface
                    })
                    .border_1()
                    .border_color(if selected {
                        palette.accent
                    } else {
                        palette.border
                    })
                    .text_xs()
                    .text_color(if selected {
                        palette.accent
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.host_filter = Some(hid.clone());
                        cx.notify();
                    }))
                    .child(format!("{} ({})", host.display_name, host.session_count)),
            );
        }

        if deferred_count > 0 || self.deferred_only_filter {
            let only_deferred = self.deferred_only_filter;
            host_pills = host_pills.child(
                div()
                    .id("all-filter-deferred-only")
                    .cursor(CursorStyle::PointingHand)
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(if only_deferred {
                        palette.amber_soft
                    } else {
                        palette.bg_surface
                    })
                    .border_1()
                    .border_color(if only_deferred {
                        palette.amber
                    } else {
                        palette.border
                    })
                    .text_xs()
                    .font_weight(if only_deferred {
                        gpui::FontWeight::SEMIBOLD
                    } else {
                        gpui::FontWeight::MEDIUM
                    })
                    .text_color(if only_deferred {
                        palette.amber
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.deferred_only_filter = !this.deferred_only_filter;
                        cx.notify();
                    }))
                    .child(format!("只看已暂缓 ({deferred_count})")),
            );
        }

        let fold_label = if self.fold_automations {
            "折叠重复自动化: 开"
        } else {
            "折叠重复自动化: 关"
        };

        let header = div()
            .w_full()
            .flex()
            .items_center()
            .justify_between()
            .gap_3()
            .flex_wrap()
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2p5()
                    .child(
                        div()
                            .text_base()
                            .font_weight(gpui::FontWeight::SEMIBOLD)
                            .text_color(palette.text_primary)
                            .child(format!(
                                "全部会话（{} · {}）",
                                base.len(),
                                self.active_window.label_zh()
                            )),
                    )
                    .child(host_pills),
            )
            .child(self.action_button(
                "all-toggle-fold-auto".into(),
                fold_label,
                palette.bg_surface,
                palette.text_secondary,
                cx.listener(|this, _, _, cx| {
                    this.fold_automations = !this.fold_automations;
                    cx.notify();
                }),
            ));

        let mut list = div().w_full().flex().flex_col().gap_2p5();
        if base.is_empty() {
            list = list.child(
                div()
                    .w_full()
                    .py_10()
                    .rounded_xl()
                    .bg(palette.bg_surface)
                    .border_1()
                    .border_color(palette.border)
                    .flex()
                    .items_center()
                    .justify_center()
                    .text_sm()
                    .text_color(palette.text_muted)
                    .child(if self.deferred_only_filter {
                        "当前时间窗内暂无已暂缓会话，可切换顶部「全部」查看历史暂缓，或取消「只看已暂缓」"
                    } else {
                        "当前筛选条件下暂无会话，可切换顶部「全部」时间窗或清空搜索框"
                    }),
            );
        } else {
            for session in &base {
            list = list.child(self.render_session_card(session, true, false, palette, cx));
            }
        }

        div()
            .w_full()
            .flex()
            .flex_col()
            .gap_3p5()
            .child(header)
            .child(list)
    }

    /// 渲染单条会话详情卡（供项目下钻与全部会话视图复用）。
    fn render_session_card(
        &self,
        session: &SessionRecord,
        show_project_badge: bool,
        show_host_badge: bool,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let now_ts = self.snapshot.generated_at;
        let key = session.key();
        let tier = self.session_attention_tier(&session.host_id, &session.thread_id);
        let attention_items = self.session_attention_items(&session.host_id, &session.thread_id);
        let is_highlighted = self.highlighted_thread.as_ref() == Some(&key);
        let is_deferred = is_session_deferred(session, now_ts);
        let defer_badge = format_defer_badge_zh(session, now_ts);

        let (stripe_color, card_bg, border_color) = match tier {
            Some(AttentionTier::Red) => (palette.red, palette.red_soft, palette.red_border),
            Some(AttentionTier::Amber) => (palette.amber, palette.amber_soft, palette.amber_border),
            None => (
                if session.is_running() {
                    palette.green
                } else if is_deferred {
                    palette.border_strong
                } else {
                    palette.border
                },
                if is_deferred {
                    palette.bg_elevated
                } else {
                    palette.bg_surface
                },
                if is_highlighted {
                    palette.accent
                } else {
                    palette.border
                },
            ),
        };

        let (status_label, status_bg, status_fg) = session_status_badge(session, palette);

        // 第一行：标题 + 状态 + 待处理标 + 宿主/项目/高优徽章 + 相对时间
        let mut left_title = div()
            .flex()
            .items_center()
            .gap_1p5()
            .flex_wrap()
            .min_w_0()
            .child(
                div()
                    .text_sm()
                    .font_weight(gpui::FontWeight::SEMIBOLD)
                    .text_color(palette.text_primary)
                    .child(session.display_title.clone()),
            )
            .child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(status_bg)
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(status_fg)
                    .child(status_label),
            );

        if let Some(t) = tier {
            let (t_label, t_bg, t_fg): (&'static str, gpui::Hsla, gpui::Hsla) = match t {
                AttentionTier::Red => ("待处理 · 紧急", palette.red, gpui::rgb(0xffffff).into()),
                AttentionTier::Amber => (
                    "待处理 · 跟进",
                    palette.amber,
                    gpui::rgb(0xffffff).into(),
                ),
            };
            left_title = left_title.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(t_bg)
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(t_fg)
                    .child(t_label),
            );
        }

        if show_project_badge {
            let pk = session.project_key();
            left_title = left_title.child(
                div()
                    .id(SharedString::from(format!(
                        "sess-proj-{}-{}",
                        session.host_id, session.thread_id
                    )))
                    .cursor(CursorStyle::PointingHand)
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.bg_subtle)
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.view_mode = MainViewMode::ProjectDrilldown(pk.clone());
                        cx.notify();
                    }))
                    .child(format!(
                        "{} · {}",
                        session.host_display_name, session.project_name
                    )),
            );
        } else if show_host_badge {
            left_title = left_title.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.bg_subtle)
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(session.host_display_name.clone()),
            );
        }

        if session.project_source == "user_manual" {
            left_title = left_title.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.accent_soft)
                    .text_xs()
                    .text_color(palette.accent)
                    .child("归属已锁定"),
            );
        }

        for badge in session.priority_badges.iter().take(2) {
            left_title = left_title.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.purple_soft)
                    .text_xs()
                    .text_color(palette.purple)
                    .child(format!("★ {}", badge.focus_name)),
            );
        }

        if session.folded_automation_count > 0 {
            left_title = left_title.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.bg_subtle)
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(format!(
                        "已折叠 {} 条历史重复巡检",
                        session.folded_automation_count
                    )),
            );
        }

        if session.is_muted(now_ts) {
            left_title = left_title.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.bg_subtle)
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child("静音中"),
            );
        }

        if let Some(badge_text) = defer_badge {
            left_title = left_title.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_md()
                    .bg(palette.amber_soft)
                    .border_1()
                    .border_color(palette.amber_border)
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.amber)
                    .child(badge_text),
            );
        }

        let top_row = div()
            .w_full()
            .flex()
            .items_center()
            .justify_between()
            .gap_2()
            .child(left_title)
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2()
                    .flex_shrink_0()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(format_relative_time_zh(session.last_activity_at, now_ts))
                    .child(format!("#{}", session.short_id())),
            );

        // 元信息行：分支与工作目录
        let mut meta_parts: Vec<String> = Vec::new();
        if let Some(branch) = &session.git_branch {
            if !branch.trim().is_empty() {
                meta_parts.push(format!("branch: {branch}"));
            }
        }
        if let Some(cwd) = &session.cwd {
            if !cwd.trim().is_empty() {
                meta_parts.push(truncate_chars(cwd, 64));
            }
        }
        if session.has_unread {
            meta_parts.push("Desktop 未读".to_string());
        }

        // Living Summary 内容区
        let mut body = div().w_full().flex().flex_col().gap_1p5();
        if !meta_parts.is_empty() {
            body = body.child(
                div()
                    .text_xs()
                    .text_color(palette.text_muted)
                    .child(meta_parts.join("  ·  ")),
            );
        }

        if !session.summary.mission.trim().is_empty() {
            body = body.child(
                div()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(format!("目标：{}", session.summary.mission.trim())),
            );
        }

        let main_progress = if !session.summary.progress_detail.trim().is_empty() {
            session.summary.progress_detail.trim().to_string()
        } else if !session.summary.progress_short.trim().is_empty() {
            session.summary.progress_short.trim().to_string()
        } else if !session.preview.trim().is_empty() {
            truncate_chars(session.preview.trim(), 160)
        } else {
            "暂无进展摘要，等待下一次会话活动后自动生成。".to_string()
        };
        body = body.child(
            div()
                .text_xs()
                .text_color(palette.text_primary)
                .child(main_progress),
        );

        if !session.summary.blocker_or_risk.trim().is_empty() {
            body = body.child(
                div()
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(palette.amber_soft)
                    .border_1()
                    .border_color(palette.amber_border)
                    .text_xs()
                    .text_color(palette.amber)
                    .child(format!(
                        "风险 / 阻塞：{}",
                        session.summary.blocker_or_risk.trim()
                    )),
            );
        }

        if !session.summary.next_step.trim().is_empty() {
            body = body.child(
                div()
                    .text_xs()
                    .text_color(palette.text_secondary)
                    .child(format!("下一步：{}", session.summary.next_step.trim())),
            );
        }

        if let Some(note) = session
            .defer
            .condition_note
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            let (prefix, bg, border, fg) = if is_deferred {
                (
                    "继续推进条件：",
                    palette.bg_subtle,
                    palette.border,
                    palette.text_secondary,
                )
            } else {
                (
                    "暂缓恢复条件：",
                    palette.amber_soft,
                    palette.amber_border,
                    palette.amber,
                )
            };
            body = body.child(
                div()
                    .px_2p5()
                    .py_1()
                    .rounded_md()
                    .bg(bg)
                    .border_1()
                    .border_color(border)
                    .text_xs()
                    .text_color(fg)
                    .child(format!("{prefix}{note}")),
            );
        }

        if !session.anomalies.is_empty() {
            let mut anom_row = div().flex().items_center().gap_1p5().flex_wrap();
            for anom in &session.anomalies {
                anom_row = anom_row.child(
                    div()
                        .px_2()
                        .py(px(1.0))
                        .rounded_md()
                        .bg(palette.red_soft)
                        .border_1()
                        .border_color(palette.red_border)
                        .text_xs()
                        .text_color(palette.red)
                        .child(format!("[{}] {}", anom.level, truncate_chars(&anom.detail, 72))),
                );
            }
            body = body.child(anom_row);
        }

        // 折叠的子代理列表
        if !session.subagents.is_empty() {
            let expanded = self.expanded_subagents.contains(&key);
            let key_toggle = key.clone();
            let sub_count = session.subagents.len();
            let toggle_text = if expanded {
                format!("▾ 折叠子代理 ({sub_count})")
            } else {
                format!("▸ 展开子代理 ({sub_count})")
            };
            let mut sub_box = div().w_full().flex().flex_col().gap_1().pt_0p5().child(
                div()
                    .id(SharedString::from(format!(
                        "sub-toggle-{}-{}",
                        session.host_id, session.thread_id
                    )))
                    .cursor(CursorStyle::PointingHand)
                    .text_xs()
                    .font_weight(gpui::FontWeight::MEDIUM)
                    .text_color(palette.accent)
                    .on_click(cx.listener(move |this, _, _, cx| {
                        if !this.expanded_subagents.remove(&key_toggle) {
                            this.expanded_subagents.insert(key_toggle.clone());
                        }
                        cx.notify();
                    }))
                    .child(toggle_text),
            );

            if expanded {
                for sub in &session.subagents {
                    let role_str = sub
                        .role
                        .as_deref()
                        .map(|r| format!(" ({r})"))
                        .unwrap_or_default();
                    sub_box = sub_box.child(
                        div()
                            .ml_3()
                            .px_2p5()
                            .py_1()
                            .rounded_md()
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
                                    .child(format!(
                                        "{}{} [{}] · {}",
                                        sub.nickname,
                                        role_str,
                                        sub.status,
                                        truncate_chars(&sub.preview, 72)
                                    )),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(palette.text_muted)
                                    .flex_shrink_0()
                                    .child(format_relative_time_zh(sub.last_activity_at, now_ts)),
                            ),
                    );
                }
            }
            body = body.child(sub_box);
        }

        // 底部原地动作按钮
        let deep_link = build_codex_deep_link(&session.host_id, &session.thread_id);
        let hid_cmd = session.host_id.clone();
        let proj_cmd = session.project_name.clone();
        let tid_cmd = session.thread_id.clone();
        let hid_mute = session.host_id.clone();
        let tid_mute = session.thread_id.clone();

        let mut actions = div()
            .w_full()
            .pt_1p5()
            .border_t_1()
            .border_color(palette.border)
            .flex()
            .items_center()
            .gap_1p5()
            .flex_wrap()
            .child(self.action_button(
                SharedString::from(format!("sess-jump-{}-{}", session.host_id, session.thread_id)),
                "跳转 Desktop ↗",
                palette.bg_subtle,
                palette.text_primary,
                move |_, _, _| open_codex_deep_link(&deep_link),
            ))
            .child(self.action_button(
                SharedString::from(format!("sess-send-{}-{}", session.host_id, session.thread_id)),
                "去 SuperAgent 派发 ↗",
                palette.accent_soft,
                palette.accent,
                cx.listener(move |this, _, _, cx| {
                    let target_title = this
                        .snapshot
                        .sessions
                        .iter()
                        .find(|s| s.host_id == hid_cmd && s.thread_id == tid_cmd)
                        .map(|s| s.display_title.clone());
                    this.handoff_dispatch_to_superagent(
                        &hid_cmd,
                        &proj_cmd,
                        Some(&tid_cmd),
                        target_title.as_deref(),
                        None,
                        "",
                        false,
                        cx,
                    );
                }),
            ));

        let has_error_or_anomaly = !session.anomalies.is_empty()
            || session.status == "systemError"
            || session.latest_turn_status.as_deref() == Some("failed");
        // 本地宿主严格只读，仅远端 SSH 宿主保留「重试续跑 / 压缩续跑」
        if has_error_or_anomaly && session.host_id != LOCAL_HOST_ID {
            let hid_r1 = session.host_id.clone();
            let tid_r1 = session.thread_id.clone();
            let hid_r2 = session.host_id.clone();
            let tid_r2 = session.thread_id.clone();
            actions = actions
                .child(self.action_button(
                    SharedString::from(format!(
                        "sess-retry-{}-{}",
                        session.host_id, session.thread_id
                    )),
                    "重试续跑",
                    palette.red_soft,
                    palette.red,
                    cx.listener(move |this, _, _, cx| {
                        this.daemon.send(DaemonCommand::RetrySession {
                            host_id: hid_r1.clone(),
                            thread_id: tid_r1.clone(),
                            compact_first: false,
                        });
                        cx.notify();
                    }),
                ))
                .child(self.action_button(
                    SharedString::from(format!(
                        "sess-compact-{}-{}",
                        session.host_id, session.thread_id
                    )),
                    "压缩续跑",
                    palette.amber_soft,
                    palette.amber,
                    cx.listener(move |this, _, _, cx| {
                        this.daemon.send(DaemonCommand::RetrySession {
                            host_id: hid_r2.clone(),
                            thread_id: tid_r2.clone(),
                            compact_first: true,
                        });
                        cx.notify();
                    }),
                ));
        }

        let is_awaiting_user = session.followup.status.as_deref() == Some("awaiting_user")
            || attention_items
                .iter()
                .any(|i| i.tier == AttentionTier::Amber && i.todo_id.is_none());
        if is_awaiting_user {
            let hid_done = session.host_id.clone();
            let tid_done = session.thread_id.clone();
            actions = actions.child(self.action_button(
                SharedString::from(format!("sess-done-{}-{}", session.host_id, session.thread_id)),
                "标记完成",
                palette.green_soft,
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

        if is_deferred {
            let hid_resume = session.host_id.clone();
            let tid_resume = session.thread_id.clone();
            let hid_edit = session.host_id.clone();
            let tid_edit = session.thread_id.clone();
            actions = actions
                .child(self.action_button(
                    SharedString::from(format!(
                        "sess-resume-{}-{}",
                        session.host_id, session.thread_id
                    )),
                    "恢复到总览",
                    palette.accent_soft,
                    palette.accent,
                    cx.listener(move |this, _, _, cx| {
                        this.daemon.send(DaemonCommand::ResumeSession {
                            host_id: hid_resume.clone(),
                            thread_id: tid_resume.clone(),
                        });
                        cx.notify();
                    }),
                ))
                .child(self.action_button(
                    SharedString::from(format!(
                        "sess-defer-edit-{}-{}",
                        session.host_id, session.thread_id
                    )),
                    "修改暂缓",
                    palette.bg_subtle,
                    palette.text_secondary,
                    cx.listener(move |this, _, _, cx| {
                        this.open_defer_modal(&hid_edit, &tid_edit, cx);
                    }),
                ));
        } else if !session.is_running()
            && !session.is_waiting_human()
            && tier != Some(AttentionTier::Red)
        {
            let hid_defer = session.host_id.clone();
            let tid_defer = session.thread_id.clone();
            actions = actions.child(self.action_button(
                SharedString::from(format!("sess-defer-{}-{}", session.host_id, session.thread_id)),
                "暂缓",
                palette.bg_subtle,
                palette.amber,
                cx.listener(move |this, _, _, cx| {
                    this.open_defer_modal(&hid_defer, &tid_defer, cx);
                }),
            ));
        }

        let hid_reassign = session.host_id.clone();
        let tid_reassign = session.thread_id.clone();
        actions = actions.child(self.action_button(
            SharedString::from(format!(
                "sess-reassign-{}-{}",
                session.host_id, session.thread_id
            )),
            "改归属",
            palette.bg_subtle,
            palette.text_secondary,
            cx.listener(move |this, _, _, cx| {
                this.open_reassign_modal(&hid_reassign, &tid_reassign, cx);
            }),
        ));

        actions = actions.child(self.action_button(
            SharedString::from(format!("sess-mute-{}-{}", session.host_id, session.thread_id)),
            "静音 24h",
            palette.bg_subtle,
            palette.text_muted,
            cx.listener(move |this, _, _, cx| {
                this.daemon.send(DaemonCommand::MuteSession {
                    host_id: hid_mute.clone(),
                    thread_id: tid_mute.clone(),
                    duration_secs: 24 * 3600,
                });
                cx.notify();
            }),
        ));

        div()
            .w_full()
            .rounded_xl()
            .bg(card_bg)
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
                    .gap_2()
                    .child(top_row)
                    .child(body)
                    .child(actions),
            )
    }
}

/// 根据会话运行状态与阻塞标记生成语义标签与配色。
fn session_status_badge(
    session: &SessionRecord,
    palette: &ThemePalette,
) -> (&'static str, gpui::Hsla, gpui::Hsla) {
    if session.active_flags.iter().any(|f| f == "waitingOnApproval") {
        return ("等待审批", palette.red_soft, palette.red);
    }
    if session.active_flags.iter().any(|f| f == "waitingOnUserInput") {
        return ("等待输入", palette.red_soft, palette.red);
    }
    match session.status.as_str() {
        "active" => ("运行中", palette.green_soft, palette.green),
        "systemError" => ("系统异常", palette.red_soft, palette.red),
        "notLoaded" => ("未加载", palette.bg_subtle, palette.text_muted),
        _ => ("空闲", palette.bg_subtle, palette.text_secondary),
    }
}

/// 在会话标题、项目、摘要、分支、路径与短 ID 中执行不区分大小写的关键词匹配。
fn session_matches_query(session: &SessionRecord, query_lower: &str) -> bool {
    session.display_title.to_lowercase().contains(query_lower)
        || session.project_name.to_lowercase().contains(query_lower)
        || session
            .host_display_name
            .to_lowercase()
            .contains(query_lower)
        || session.short_id().to_lowercase().contains(query_lower)
        || session
            .summary
            .progress_detail
            .to_lowercase()
            .contains(query_lower)
        || session
            .summary
            .progress_short
            .to_lowercase()
            .contains(query_lower)
        || session.summary.mission.to_lowercase().contains(query_lower)
        || session.preview.to_lowercase().contains(query_lower)
        || session
            .git_branch
            .as_deref()
            .unwrap_or("")
            .to_lowercase()
            .contains(query_lower)
        || session
            .cwd
            .as_deref()
            .unwrap_or("")
            .to_lowercase()
            .contains(query_lower)
}
