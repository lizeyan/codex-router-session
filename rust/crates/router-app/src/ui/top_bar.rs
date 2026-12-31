//! 顶部极简导航与控制栏：
//! - 左侧：视图切换（一屏总览 / 待我处理 (N) / 全部会话）+ 活跃窗口切换（24h / 72h / 7d / 全部）；
//! - 右侧：多宿主实时连接灯（local / devbox，Kerberos 认证过期时高亮并支持一键重连）、搜索框、设置与 `⌘J` 对话开关。

use crate::theme::ThemePalette;
use crate::ui::{MainViewMode, RouterAppView};
use gpui::{Context, CursorStyle, SharedString, div, prelude::*, px};
use router_core::models::{ActiveWindow, HostConnectionState};
use router_daemon::DaemonCommand;

impl RouterAppView {
    /// 渲染顶部极简栏。
    pub fn render_top_bar(
        &self,
        palette: &ThemePalette,
        cx: &mut Context<Self>,
    ) -> impl IntoElement {
        let (red_cnt, amber_cnt) = self.snapshot.attention_counts();
        let total_att = red_cnt + amber_cnt;

        let is_overview = matches!(
            self.view_mode,
            MainViewMode::Overview | MainViewMode::ProjectDrilldown(_)
        );
        let is_attention = self.view_mode == MainViewMode::Attention;
        let is_all = self.view_mode == MainViewMode::AllSessions;

        // 左侧：主视图切换器
        let mut view_tabs = div()
            .flex()
            .items_center()
            .gap_1()
            .p_1()
            .rounded_lg()
            .bg(palette.bg_subtle);

        view_tabs = view_tabs.child(
            div()
                .id("tab-overview")
                .cursor(CursorStyle::PointingHand)
                .px_2p5()
                .py_1()
                .rounded_md()
                .text_xs()
                .font_weight(if is_overview {
                    gpui::FontWeight::SEMIBOLD
                } else {
                    gpui::FontWeight::MEDIUM
                })
                .bg(if is_overview {
                    palette.bg_surface
                } else {
                    gpui::transparent_black()
                })
                .text_color(if is_overview {
                    palette.text_primary
                } else {
                    palette.text_secondary
                })
                .on_click(cx.listener(|this, _, _, cx| {
                    this.view_mode = MainViewMode::Overview;
                    cx.notify();
                }))
                .child("一屏总览"),
        );

        // 待我处理标签 + 实时红/琥珀计数角标
        let att_badge_bg = if red_cnt > 0 {
            palette.red
        } else if amber_cnt > 0 {
            palette.amber
        } else {
            palette.border_strong
        };
        let mut att_tab = div()
            .id("tab-attention")
            .cursor(CursorStyle::PointingHand)
            .px_2p5()
            .py_1()
            .rounded_md()
            .flex()
            .items_center()
            .gap_1p5()
            .text_xs()
            .font_weight(if is_attention {
                gpui::FontWeight::SEMIBOLD
            } else {
                gpui::FontWeight::MEDIUM
            })
            .bg(if is_attention {
                palette.bg_surface
            } else {
                gpui::transparent_black()
            })
            .text_color(if is_attention {
                palette.text_primary
            } else if red_cnt > 0 {
                palette.red
            } else {
                palette.text_secondary
            })
            .on_click(cx.listener(|this, _, _, cx| {
                this.view_mode = MainViewMode::Attention;
                cx.notify();
            }))
            .child("待我处理");
        if total_att > 0 {
            att_tab = att_tab.child(
                div()
                    .px_1p5()
                    .py(px(1.0))
                    .rounded_full()
                    .bg(att_badge_bg)
                    .text_color(gpui::white())
                    .text_xs()
                    .font_weight(gpui::FontWeight::BOLD)
                    .child(total_att.to_string()),
            );
        }
        view_tabs = view_tabs.child(att_tab);

        view_tabs = view_tabs.child(
            div()
                .id("tab-all-sessions")
                .cursor(CursorStyle::PointingHand)
                .px_2p5()
                .py_1()
                .rounded_md()
                .text_xs()
                .font_weight(if is_all {
                    gpui::FontWeight::SEMIBOLD
                } else {
                    gpui::FontWeight::MEDIUM
                })
                .bg(if is_all {
                    palette.bg_surface
                } else {
                    gpui::transparent_black()
                })
                .text_color(if is_all {
                    palette.text_primary
                } else {
                    palette.text_secondary
                })
                .on_click(cx.listener(|this, _, _, cx| {
                    this.view_mode = MainViewMode::AllSessions;
                    this.deferred_only_filter = false;
                    cx.notify();
                }))
                .child(format!("全部会话 ({})", self.snapshot.sessions.len())),
        );

        // 活跃时间窗口切换器（默认 72h）
        let mut win_tabs = div()
            .flex()
            .items_center()
            .gap_0p5()
            .p_1()
            .rounded_lg()
            .bg(palette.bg_subtle);
        for win in [
            ActiveWindow::Hours24,
            ActiveWindow::Hours72,
            ActiveWindow::Days7,
            ActiveWindow::All,
        ] {
            let selected = self.active_window == win;
            let id_str = SharedString::from(format!("win-{:?}", win));
            win_tabs = win_tabs.child(
                div()
                    .id(id_str)
                    .cursor(CursorStyle::PointingHand)
                    .px_2()
                    .py_1()
                    .rounded_md()
                    .text_xs()
                    .bg(if selected {
                        palette.bg_surface
                    } else {
                        gpui::transparent_black()
                    })
                    .text_color(if selected {
                        palette.text_primary
                    } else {
                        palette.text_muted
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.active_window = win;
                        cx.notify();
                    }))
                    .child(win.label_zh()),
            );
        }

        // 右侧：宿主实时连接灯（支持 Kerberos 认证过期高亮与一键重连）
        let mut host_lamps = div().flex().items_center().gap_1p5();
        for host in &self.snapshot.hosts {
            if !host.enabled {
                continue;
            }
            let (dot_color, bg_color, border_color, suffix, needs_reconnect) =
                match &host.connection_state {
                    HostConnectionState::Connected => (
                        palette.green,
                        palette.bg_subtle,
                        palette.border,
                        String::new(),
                        false,
                    ),
                    HostConnectionState::Connecting => (
                        palette.accent,
                        palette.accent_soft,
                        palette.border,
                        " · 连接中".to_string(),
                        false,
                    ),
                    HostConnectionState::AuthExpired(_) => (
                        palette.red,
                        palette.red_soft,
                        palette.red_border,
                        " · 认证过期(点重连)".to_string(),
                        true,
                    ),
                    HostConnectionState::Disconnected(_) => (
                        palette.amber,
                        palette.amber_soft,
                        palette.amber_border,
                        " · 断开(重连)".to_string(),
                        true,
                    ),
                    HostConnectionState::Disabled => continue,
                };
            let hid = host.host_id.clone();
            let is_filtered = self.host_filter.as_deref() == Some(host.host_id.as_str());
            let lamp_id = SharedString::from(format!("host-lamp-{}", host.host_id));
            host_lamps = host_lamps.child(
                div()
                    .id(lamp_id)
                    .cursor(CursorStyle::PointingHand)
                    .px_2()
                    .py_1()
                    .rounded_full()
                    .bg(if is_filtered {
                        palette.accent_soft
                    } else {
                        bg_color
                    })
                    .border_1()
                    .border_color(if is_filtered {
                        palette.accent
                    } else {
                        border_color
                    })
                    .flex()
                    .items_center()
                    .gap_1p5()
                    .text_xs()
                    .text_color(if needs_reconnect {
                        dot_color
                    } else {
                        palette.text_secondary
                    })
                    .on_click(cx.listener(move |this, _, _, cx| {
                        if needs_reconnect {
                            this.daemon
                                .send(DaemonCommand::ReconnectHost { host_id: hid.clone() });
                        } else if this.host_filter.as_deref() == Some(hid.as_str()) {
                            this.host_filter = None;
                        } else {
                            this.host_filter = Some(hid.clone());
                        }
                        cx.notify();
                    }))
                    .child(div().size(px(7.0)).rounded_full().bg(dot_color))
                    .child(format!(
                        "{} ({}){}",
                        host.display_name, host.session_count, suffix
                    )),
            );
        }

        // 顶部右端工具组：搜索框 + 刷新 + 设置 + ⌘J 对话开关
        let search_box = div().w(px(180.0)).child(self.search_input.clone());

        let refresh_btn = div()
            .id("btn-refresh-all")
            .cursor(CursorStyle::PointingHand)
            .px_2()
            .py_1()
            .rounded_md()
            .bg(palette.bg_subtle)
            .hover(|s| s.bg(palette.bg_hover))
            .text_xs()
            .text_color(palette.text_secondary)
            .on_click(cx.listener(|this, _, _, cx| {
                this.daemon.send(DaemonCommand::RefreshNow);
                cx.notify();
            }))
            .child("↻ 刷新");

        let settings_btn = div()
            .id("btn-open-settings")
            .cursor(CursorStyle::PointingHand)
            .px_2()
            .py_1()
            .rounded_md()
            .bg(if self.settings_open {
                palette.accent_soft
            } else {
                palette.bg_subtle
            })
            .hover(|s| s.bg(palette.bg_hover))
            .text_xs()
            .text_color(if self.settings_open {
                palette.accent
            } else {
                palette.text_secondary
            })
            .on_click(cx.listener(|this, _, _, cx| {
                this.settings_open = !this.settings_open;
                if this.settings_open {
                    crate::macos::refresh_notification_auth_status();
                }
                cx.notify();
            }))
            .child(if self.snapshot.is_quiet_hours {
                "设置 · 静默中"
            } else {
                "设置"
            });

        let superagent_btn = div()
            .id("btn-open-superagent")
            .cursor(CursorStyle::PointingHand)
            .px_2p5()
            .py_1()
            .rounded_md()
            .border_1()
            .border_color(palette.purple)
            .bg(palette.purple_soft)
            .text_xs()
            .font_weight(gpui::FontWeight::MEDIUM)
            .text_color(palette.purple)
            .on_click(cx.listener(|this, _, _, cx| {
                this.open_superagent_thread(cx);
            }))
            .child("SuperAgent ↗");

        div()
            .w_full()
            .px_4()
            .py_2()
            .bg(palette.bg_surface)
            .border_b_1()
            .border_color(palette.border)
            .flex()
            .items_center()
            .justify_between()
            .gap_3()
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2p5()
                    .child(view_tabs)
                    .child(win_tabs),
            )
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(host_lamps)
                    .child(search_box)
                    .child(refresh_btn)
                    .child(settings_btn)
                    .child(superagent_btn),
            )
    }
}
