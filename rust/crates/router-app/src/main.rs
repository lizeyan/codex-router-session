//! Codex Router macOS 原生应用入口（纯 Rust + GPUI + 进程内托管多宿主 Daemon）。
//!
//! 生命周期策略：
//! - 启动时初始化日志与 `RouterDaemonHandle`，拉起全宽项目看板主窗口并挂载菜单栏常驻图标；
//! - 关闭主窗口（点红叉或 `⌘W`）仅隐藏窗口，后台 Daemon、SSH 远端订阅、项目防抖汇总与常规通知继续常驻运行；
//! - 点击菜单栏图标、Dock 图标或 macOS 常规通知时自动恢复/拉起主窗口并定位到目标项目或待处理项；
//! - 显式点击「退出」或 `⌘Q` 时向 Daemon 发送 `Shutdown` 信号并优雅退出。

mod macos;
mod text_input;
mod theme;
mod ui;

use crate::macos::{MacOsBridge, MacOsEvent, NotificationAuthStatus};
use crate::text_input::bind_text_input_keys;
use crate::ui::{
    AttentionFilter, HideMainWindow, MainViewMode, OpenSuperAgentThread, QuitRouterApp,
    RefreshDashboard, RouterAppView, SwitchAllSessions, SwitchAttention, SwitchOverview,
    bind_app_keys,
};
use gpui::{
    App, Application, AsyncApp, Bounds, Context, Global, Menu, MenuItem, TitlebarOptions,
    WindowBounds, WindowHandle, WindowOptions, prelude::*, px, size,
};
use router_core::config::RouterConfig;
use router_daemon::{DaemonCommand, RouterDaemonHandle};
use tokio::sync::broadcast::error::RecvError;
use tracing::{error, info, warn};
use tracing_subscriber::EnvFilter;

/// 应用级全局托管状态（保存后台 Daemon、macOS 菜单栏/通知桥与当前主窗口句柄）。
struct AppRuntimeState {
    daemon: RouterDaemonHandle,
    macos: MacOsBridge,
    main_window: Option<WindowHandle<RouterAppView>>,
    notification_auth_status: NotificationAuthStatus,
    notification_feedback: Option<String>,
}

impl Global for AppRuntimeState {}

fn main() {
    // 初始化结构化日志（可通过 RUST_LOG=debug 开启详细排障输出）
    let env_filter = EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| EnvFilter::new("info,router_daemon=info,codex_router=info"));
    tracing_subscriber::fmt()
        .with_env_filter(env_filter)
        .with_target(false)
        .init();

    info!("正在启动 Codex Router macOS 应用与后台 Daemon...");
    let config = RouterConfig::default();
    let daemon = match RouterDaemonHandle::start(config) {
        Ok(handle) => handle,
        Err(err) => {
            error!("启动后台 Router Daemon 失败: {err:#}");
            std::process::exit(1);
        }
    };

    let app = Application::new();

    // 点击 Dock 图标或再次打开应用时自动拉起/恢复主窗口
    app.on_reopen(|cx| {
        open_or_focus_main_window(cx, |_, _| {});
    });

    app.run(move |cx: &mut App| {
        bind_text_input_keys(cx);
        bind_app_keys(cx);

        // 注册 macOS 应用顶部菜单栏（确保窗口隐藏到菜单栏时 ⌘Q 仍可全局退出）
        cx.set_menus(vec![
            Menu {
                name: "Codex Router".into(),
                items: vec![
                    MenuItem::action("刷新全部宿主", RefreshDashboard),
                    MenuItem::action("打开置顶 SuperAgent 会话", OpenSuperAgentThread),
                    MenuItem::separator(),
                    MenuItem::action("隐藏主窗口到菜单栏", HideMainWindow),
                    MenuItem::action("退出 Codex Router", QuitRouterApp),
                ],
            },
            Menu {
                name: "视图".into(),
                items: vec![
                    MenuItem::action("一屏总览", SwitchOverview),
                    MenuItem::action("待我处理", SwitchAttention),
                    MenuItem::action("全部会话", SwitchAllSessions),
                ],
            },
        ]);

        // 全局退出动作：即使主窗口已关闭，仍可响应 ⌘Q 优雅停机
        cx.on_action(|_: &QuitRouterApp, cx| {
            if let Some(state) = cx.try_global::<AppRuntimeState>() {
                state.daemon.send(DaemonCommand::Shutdown);
            }
            cx.quit();
        });

        // 在 macOS 主线程初始化菜单栏常驻图标与常规系统通知中心
        let (mut macos, mut macos_rx) = MacOsBridge::init();
        // 先订阅再读取首帧待处理计数，避免菜单栏徽标漏掉启动瞬间的首批快照更新
        let mut snap_rx = daemon.subscribe_snapshots();
        let init_counts = snap_rx.borrow_and_update().attention_counts();
        macos.update_attention_badge(init_counts.0, init_counts.1);
        let mut notif_rx = daemon.subscribe_notifications();
        let mut act_rx = daemon.subscribe_app_activations();
        let init_auth_status = if macos::is_running_in_app_bundle() {
            NotificationAuthStatus::Unknown
        } else {
            NotificationAuthStatus::Unbundled
        };

        cx.set_global(AppRuntimeState {
            daemon,
            macos,
            main_window: None,
            notification_auth_status: init_auth_status,
            notification_feedback: None,
        });

        // 1) 订阅快照更新 → 实时同步菜单栏「待我处理」红/琥珀计数徽标
        cx.spawn(async move |cx: &mut AsyncApp| {
            while snap_rx.changed().await.is_ok() {
                let (red, amber) = snap_rx.borrow_and_update().attention_counts();
                let _ = cx.update(|cx| {
                    if let Some(state) = cx.try_global::<AppRuntimeState>() {
                        let _ = state;
                        cx.global_mut::<AppRuntimeState>()
                            .macos
                            .update_attention_badge(red, amber);
                    }
                });
            }
        })
        .detach();

        // 2) 订阅常规系统通知事件 → 通过 UNUserNotificationCenter 派发（遵守夜间静默，不做强通知）
        cx.spawn(async move |cx: &mut AsyncApp| {
            loop {
                match notif_rx.recv().await {
                    Ok(evt) => {
                        let _ = cx.update(|cx| {
                            if let Some(state) = cx.try_global::<AppRuntimeState>() {
                                state.macos.post_regular_notification(&evt);
                            }
                        });
                    }
                    Err(RecvError::Lagged(skipped)) => {
                        warn!("系统通知通道丢弃了 {skipped} 条过期通知");
                    }
                    Err(RecvError::Closed) => break,
                }
            }
        })
        .detach();

        // 3) 监听菜单栏图标与系统通知点击回调事件
        cx.spawn(async move |cx: &mut AsyncApp| {
            while let Some(evt) = macos_rx.recv().await {
                let _ = cx.update(|cx| match evt {
                    MacOsEvent::ShowMainWindow => {
                        open_or_focus_main_window(cx, |_, _| {});
                    }
                    MacOsEvent::OpenAttentionView => {
                        open_or_focus_main_window(cx, |view, cx| {
                            view.settings_open = false;
                            view.view_mode = MainViewMode::Attention;
                            view.attention_filter = AttentionFilter::All;
                            cx.notify();
                        });
                    }
                    MacOsEvent::OpenNotificationTarget(target) => {
                        open_or_focus_main_window(cx, move |view, cx| {
                            view.navigate_to_notification_target(target, cx);
                        });
                    }
                    MacOsEvent::NotificationAuthUpdated(status) => {
                        let window_handle = {
                            let state = cx.global_mut::<AppRuntimeState>();
                            state.notification_auth_status = status;
                            if status == NotificationAuthStatus::Authorized
                                && state
                                    .notification_feedback
                                    .as_deref()
                                    .is_some_and(macos::is_stale_denied_notification_feedback)
                            {
                                state.notification_feedback = Some(
                                    "macOS 系统通知已授权，点击「发送测试通知」即可验证右上角横幅。"
                                        .to_string(),
                                );
                            }
                            state.main_window
                        };
                        if let Some(handle) = window_handle {
                            let _ = handle.update(cx, |view, _, cx| {
                                view.sync_notification_auth_status(status, cx);
                            });
                        }
                    }
                    MacOsEvent::NotificationDeliveryFeedback(msg) => {
                        let window_handle = {
                            let state = cx.global_mut::<AppRuntimeState>();
                            state.notification_feedback = Some(msg.clone());
                            state.main_window
                        };
                        if let Some(handle) = window_handle {
                            let _ = handle.update(cx, |view, _, cx| {
                                view.set_notification_feedback(Some(msg), cx);
                            });
                        }
                    }
                    MacOsEvent::RefreshNow => {
                        if let Some(state) = cx.try_global::<AppRuntimeState>() {
                            state.daemon.send(DaemonCommand::RefreshNow);
                        }
                    }
                    MacOsEvent::QuitApp => {
                        if let Some(state) = cx.try_global::<AppRuntimeState>() {
                            state.daemon.send(DaemonCommand::Shutdown);
                        }
                        cx.quit();
                    }
                });
            }
        })
        .detach();

        // 4) 监听来自 SuperAgent 卡片（`card_open_app` MCP IPC）的窗口激活与页面跳转事件
        cx.spawn(async move |cx: &mut AsyncApp| {
            loop {
                match act_rx.recv().await {
                    Ok(req) => {
                        let _ = cx.update(|cx| {
                            open_or_focus_main_window(cx, move |view, cx| {
                                view.apply_app_activation_request(req, cx);
                            });
                        });
                    }
                    Err(RecvError::Lagged(skipped)) => {
                        warn!("应用激活通道丢弃了 {skipped} 条过期跳转请求");
                    }
                    Err(RecvError::Closed) => break,
                }
            }
        })
        .detach();

        // 首次启动拉起主窗口
        open_or_focus_main_window(cx, |_, _| {});
    });
}

/// 若主窗口已存在则置顶聚焦并执行定位动作；若已关闭到菜单栏则重新打开主窗口（后台 Daemon 零中断）。
fn open_or_focus_main_window(
    cx: &mut App,
    post_action: impl FnOnce(&mut RouterAppView, &mut Context<RouterAppView>) + 'static,
) {
    if cx.try_global::<AppRuntimeState>().is_none() {
        return;
    }

    let existing = cx.global::<AppRuntimeState>().main_window;
    let mut post_action = Some(post_action);

    if let Some(handle) = existing {
        let updated = handle.update(cx, |view, window, cx| {
            window.activate_window();
            if let Some(action) = post_action.take() {
                action(view, cx);
            }
        });
        if updated.is_ok() {
            macos::restore_and_activate_app_windows();
            cx.activate(true);
            macos::on_main_window_activated();
            return;
        }
    }

    let (daemon, init_auth_status, init_feedback) = {
        let state = cx.global::<AppRuntimeState>();
        (
            state.daemon.clone(),
            state.notification_auth_status,
            state.notification_feedback.clone(),
        )
    };
    let bounds = Bounds::centered(None, size(px(1440.0), px(880.0)), cx);
    let options = WindowOptions {
        window_bounds: Some(WindowBounds::Windowed(bounds)),
        titlebar: Some(TitlebarOptions {
            title: Some("Codex Router".into()),
            appears_transparent: false,
            traffic_light_position: None,
        }),
        focus: true,
        show: true,
        is_movable: true,
        is_resizable: true,
        is_minimizable: true,
        window_min_size: Some(size(px(1024.0), px(640.0))),
        ..Default::default()
    };

    match cx.open_window(options, move |window, cx| {
        cx.new(|cx| {
            let mut view = RouterAppView::new(daemon, cx);
            view.notification_auth_status = init_auth_status;
            view.notification_feedback = init_feedback;
            // 主窗口进入前台激活态时自动刷新通知权限，并在首次激活且尚未授权时按需弹系统授权框
            cx.observe_window_activation(window, |_, window, _| {
                if window.is_window_active() {
                    macos::on_main_window_activated();
                }
            })
            .detach();
            if let Some(action) = post_action.take() {
                action(&mut view, cx);
            }
            view
        })
    }) {
        Ok(handle) => {
            cx.global_mut::<AppRuntimeState>().main_window = Some(handle);
            macos::restore_and_activate_app_windows();
            cx.activate(true);
            macos::on_main_window_activated();
        }
        Err(err) => {
            error!("打开 Codex Router 主窗口失败: {err:#}");
        }
    }
}
