//! macOS 原生系统能力桥接层：
//! 1. 菜单栏常驻图标与动态「待我处理」计数徽标（`tray-icon` + `muda`）；
//! 2. 常规 macOS 系统通知（`UNUserNotificationCenter`，不做强通知，且自动检测 `.app` bundle 防裸跑崩溃）；
//! 3. 通知点击回跳导航代理；
//! 4. Dock 图标点击恢复钩子与隐藏/最小化窗口强制唤起（修复 GPUI 0.2 在菜单栏常驻时吞掉 Dock 点击的问题）；
//! 5. `codex://` 深度链接一键拉起 Codex Desktop。

use router_core::models::{AttentionTier, NotificationEvent};
use router_core::store::now_unix_ts;
use std::collections::HashMap;
use std::process::Command;
#[cfg(target_os = "macos")]
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use tokio::sync::mpsc;
use tracing::{info, warn};

/// macOS `UNUserNotificationCenter` 当前授权状态（用于设置页实时可见与一键排障）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NotificationAuthStatus {
    Unknown,
    NotDetermined,
    Denied,
    Authorized,
    Provisional,
    Unbundled,
}

impl NotificationAuthStatus {
    /// 返回设置页展示用的简洁中文状态说明。
    pub fn label_zh(&self) -> &'static str {
        match self {
            Self::Unknown => "检测中",
            Self::NotDetermined => "尚未授权（点「申请通知权限」弹窗）",
            Self::Denied => "系统已关闭（请去系统设置开启）",
            Self::Authorized => "已授权",
            Self::Provisional => "临时静默授权（仅入通知中心）",
            Self::Unbundled => "未打包为 .app（需运行 Codex Router.app）",
        }
    }
}

/// 通知权限申请流程的决策动作（将系统状态、窗口激活态与是否用户主动触发解耦，便于单测验证）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NotificationAuthPlan {
    /// 应用尚未进入前台激活态，延迟到主窗口首次前台激活再弹窗，避免启动瞬间锁屏/后台丢弹窗并锁死为 `Denied`。
    DeferUntilActive,
    /// 调用 `UNUserNotificationCenter::requestAuthorizationWithOptions` 触发系统原生授权弹窗。
    PromptSystemDialog,
    /// 已被系统持久化为 `Denied`，macOS 禁止再次弹窗；引导并直达本应用在系统设置中的通知开关页。
    OpenSettingsAfterDenied,
    /// 当前为临时静默授权（`Provisional`），引导用户在系统设置升级为可见横幅。
    OpenSettingsForProvisional,
    /// 已获得完整通知授权，无需重复申请。
    AlreadyAuthorized,
    /// 当前未以 `.app` Bundle 运行，无法注册或请求系统通知权限。
    NotBundled,
    /// 后台自动检查遇到明确关闭/临时授权时静默跳过，避免打扰用户。
    NoOp,
}

/// 根据当前通知授权状态、应用前台激活态以及是否用户主动触发，规划下一步动作。
pub fn plan_notification_auth_action(
    status: NotificationAuthStatus,
    is_app_active: bool,
    user_initiated: bool,
) -> NotificationAuthPlan {
    match status {
        NotificationAuthStatus::Unbundled => NotificationAuthPlan::NotBundled,
        NotificationAuthStatus::Authorized => NotificationAuthPlan::AlreadyAuthorized,
        NotificationAuthStatus::NotDetermined => {
            if is_app_active || user_initiated {
                NotificationAuthPlan::PromptSystemDialog
            } else {
                NotificationAuthPlan::DeferUntilActive
            }
        }
        NotificationAuthStatus::Unknown => {
            if user_initiated {
                NotificationAuthPlan::PromptSystemDialog
            } else {
                NotificationAuthPlan::DeferUntilActive
            }
        }
        NotificationAuthStatus::Denied => {
            if user_initiated {
                NotificationAuthPlan::OpenSettingsAfterDenied
            } else {
                NotificationAuthPlan::NoOp
            }
        }
        NotificationAuthStatus::Provisional => {
            if user_initiated {
                NotificationAuthPlan::OpenSettingsForProvisional
            } else {
                NotificationAuthPlan::NoOp
            }
        }
    }
}

/// 构造 macOS「系统设置 → 通知」深链；传入合法 Bundle ID 时直接定位到当前应用行。
pub fn build_notification_settings_url(bundle_id: Option<&str>) -> String {
    const BASE: &str = "x-apple.systempreferences:com.apple.Notifications-Settings.extension";
    let Some(raw) = bundle_id else {
        return BASE.to_string();
    };
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || !trimmed
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '-' | '_'))
    {
        return BASE.to_string();
    }
    format!("{BASE}?id={trimmed}")
}

/// 判断通知诊断反馈文案是否属于「权限关闭/被拦截/未授权」类旧告警，便于授权生效后自动替换为绿色就绪文案。
pub fn is_stale_denied_notification_feedback(feedback: &str) -> bool {
    feedback.contains("已关闭")
        || feedback.contains("未获得")
        || feedback.contains("拒绝")
        || feedback.contains("拦截")
        || feedback.contains("禁止")
        || feedback.contains("系统设置")
}

/// 点击系统通知后需要主窗口定位的目标位置。
#[derive(Debug, Clone)]
pub struct NotificationTarget {
    pub target_kind: String,
    pub host_id: Option<String>,
    pub project_name: Option<String>,
    pub thread_id: Option<String>,
}

/// 菜单栏或系统通知发往 GPUI 主窗口控制层的事件。
#[derive(Debug, Clone)]
pub enum MacOsEvent {
    ShowMainWindow,
    OpenAttentionView,
    RefreshNow,
    QuitApp,
    OpenNotificationTarget(NotificationTarget),
    NotificationAuthUpdated(NotificationAuthStatus),
    NotificationDeliveryFeedback(String),
}

/// 全局事件发射器（供 C/ObjC 回调与 `muda`/`tray-icon` 全局处理器安全转发）。
static MACOS_EVENT_TX: OnceLock<mpsc::UnboundedSender<MacOsEvent>> = OnceLock::new();
/// 按通知 ID 缓存点击导航目标，规避 `NSDictionary` 手动编解码与内存管理复杂度。
static NOTIFICATION_TARGETS: OnceLock<Mutex<HashMap<String, NotificationTarget>>> = OnceLock::new();
/// 确保每轮进程生命周期内「窗口首次前台激活自动弹系统授权框」最多只尝试一次，避免反复打扰。
#[cfg(target_os = "macos")]
static AUTO_AUTH_PROMPT_ATTEMPTED: AtomicBool = AtomicBool::new(false);

/// 打开 `codex://` 深度链接，一键切回 Codex Desktop 对应线程。
pub fn open_codex_deep_link(deep_link: &str) {
    let trimmed = deep_link.trim();
    if trimmed.is_empty() {
        return;
    }
    if let Err(err) = Command::new("/usr/bin/open").arg(trimmed).spawn() {
        warn!("拉起 codex:// 深度链接失败 ({trimmed}): {err}");
    }
}

/// 主动查询当前 macOS 系统通知权限状态并异步推送到前端设置页。
pub fn refresh_notification_auth_status() {
    #[cfg(target_os = "macos")]
    {
        if !is_running_in_app_bundle() {
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationAuthUpdated(
                    NotificationAuthStatus::Unbundled,
                ));
            }
            return;
        }
        notif_impl::query_notification_auth_status();
    }

    #[cfg(not(target_os = "macos"))]
    {
        if let Some(tx) = MACOS_EVENT_TX.get() {
            let _ = tx.send(MacOsEvent::NotificationAuthUpdated(
                NotificationAuthStatus::Unbundled,
            ));
        }
    }
}

/// 一键跳转到 macOS「系统设置 → 通知」并精准定位当前应用，方便用户直接开启横幅提醒。
pub fn open_macos_notification_settings() {
    #[cfg(target_os = "macos")]
    {
        let bundle_id = current_bundle_identifier();
        let url = build_notification_settings_url(bundle_id.as_deref());
        if let Err(err) = Command::new("/usr/bin/open").arg(&url).spawn() {
            warn!("打开 macOS 系统通知设置失败: {err}");
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(format!(
                    "无法打开系统设置：{err}"
                )));
            }
        }
    }
}

/// 主窗口进入前台激活态时调用：
/// 1. 始终刷新一次系统通知权限状态（用户从系统设置切回应用时立刻生效）；
/// 2. 若本次运行尚未自动尝试过授权且应用确已处于前台激活态，则在 `NotDetermined` 时自动弹出一次系统授权框。
pub fn on_main_window_activated() {
    #[cfg(target_os = "macos")]
    {
        if !is_running_in_app_bundle() {
            return;
        }
        notif_impl::query_notification_auth_status();
        if is_app_foreground_active() && !AUTO_AUTH_PROMPT_ATTEMPTED.load(Ordering::SeqCst) {
            notif_impl::maybe_auto_request_notification_auth();
        }
    }
}

/// 响应用户主动点击「申请通知权限」按钮：
/// - `NotDetermined` / `Unknown`：前置窗口并触发 macOS 原生「允许通知」系统弹窗；
/// - `Denied` / `Provisional`：由于 macOS 禁止对已拒绝的 Bundle ID 重复弹窗，给出说明并精准直达系统设置对应应用行；
/// - `Authorized`：直接反馈已授权状态。
pub fn request_notification_authorization() {
    #[cfg(target_os = "macos")]
    {
        if !is_running_in_app_bundle() {
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationAuthUpdated(
                    NotificationAuthStatus::Unbundled,
                ));
                let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                    "当前以非 .app 裸二进制运行，macOS 仅允许打包后的 Codex Router.app 申请并投递系统通知。"
                        .to_string(),
                ));
            }
            return;
        }
        restore_and_activate_app_windows();
        notif_impl::request_notification_authorization_interactive();
    }

    #[cfg(not(target_os = "macos"))]
    {
        if let Some(tx) = MACOS_EVENT_TX.get() {
            let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                "非 macOS 环境不支持 UNUserNotificationCenter 权限申请。".to_string(),
            ));
        }
    }
}

/// 立即发送一条常规测试通知，并返回真实系统投递结果与权限诊断回执。
pub fn send_test_notification() {
    #[cfg(target_os = "macos")]
    {
        if !is_running_in_app_bundle() {
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationAuthUpdated(
                    NotificationAuthStatus::Unbundled,
                ));
                let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                    "当前以非 .app 裸二进制运行，macOS 仅允许打包后的 Codex Router.app 投递系统通知。"
                        .to_string(),
                ));
            }
            return;
        }

        let now = now_unix_ts();
        let evt = NotificationEvent {
            notification_id: format!("codex-router-test-{now}"),
            title: "Codex Router 测试通知".to_string(),
            subtitle: "macOS 常规通知链路正常".to_string(),
            body: "后续出现实时阻塞、高优回合完成、待拍板或暂缓到期时，将按你的通知开关发送常规提醒。"
                .to_string(),
            tier: AttentionTier::Amber,
            target_kind: "attention".to_string(),
            target_host_id: None,
            target_project_name: None,
            target_thread_id: None,
        };
        if let Some(map_lock) = NOTIFICATION_TARGETS.get() {
            if let Ok(mut map) = map_lock.lock() {
                map.insert(
                    evt.notification_id.clone(),
                    NotificationTarget {
                        target_kind: evt.target_kind.clone(),
                        host_id: None,
                        project_name: None,
                        thread_id: None,
                    },
                );
            }
        }
        notif_impl::send_test_notification_with_diagnostics(&evt);
    }

    #[cfg(not(target_os = "macos"))]
    {
        if let Some(tx) = MACOS_EVENT_TX.get() {
            let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                "非 macOS 环境不支持 UNUserNotificationCenter 测试通知。".to_string(),
            ));
        }
    }
}

/// 判断当前进程是否位于合法 macOS `.app` Bundle 中。
///
/// 说明：`UNUserNotificationCenter::currentNotificationCenter()` 在无 Bundle ID 的裸二进制
/// （如直接 `cargo run`）中会直接抛出 Objective-C 异常终止进程，因此必须先做安全守卫。
#[cfg(target_os = "macos")]
pub fn is_running_in_app_bundle() -> bool {
    use objc2_foundation::NSBundle;
    let bundle = NSBundle::mainBundle();
    let has_id = bundle.bundleIdentifier().is_some();
    let path_str = bundle.bundlePath().to_string();
    has_id && path_str.ends_with(".app")
}

/// 读取当前进程所在 `.app` Bundle 的 `CFBundleIdentifier`（裸二进制运行时返回 `None`）。
#[cfg(target_os = "macos")]
fn current_bundle_identifier() -> Option<String> {
    use objc2_foundation::NSBundle;
    NSBundle::mainBundle()
        .bundleIdentifier()
        .map(|s| s.to_string())
}

/// 判断当前 macOS 应用是否真正处于前台激活态且持有焦点窗口（防止锁屏或后台启动瞬间误触系统权限弹窗）。
#[cfg(target_os = "macos")]
fn is_app_foreground_active() -> bool {
    use objc2::MainThreadMarker;
    use objc2_app_kit::NSApplication;

    let Some(mtm) = MainThreadMarker::new() else {
        return false;
    };
    let app = NSApplication::sharedApplication(mtm);
    app.isActive() && app.keyWindow().is_some()
}

#[cfg(not(target_os = "macos"))]
pub fn is_running_in_app_bundle() -> bool {
    false
}

/// 修复 GPUI 0.2 在存在菜单栏常驻图标时点击 Dock 图标无法重新打开主窗口的问题。
///
/// 根因：`GPUIApplicationDelegate::applicationShouldHandleReopen:hasVisibleWindows:` 内部用
/// `if !has_open_windows` 守卫，但 `tray-icon` 创建的 `NSStatusBarWindow` 会让 macOS 在主窗口
/// 关闭后依然传入 `hasVisibleWindows = YES`，导致 GPUI 静默丢弃 Dock 点击；同时原方法签名为
/// `void` 而非标准 `BOOL`。通过 Objective-C Runtime 替换该选择器实现后，无论 `hasVisibleWindows`
/// 为何值都统一派发 `MacOsEvent::ShowMainWindow` 并返回 `YES`。
#[cfg(target_os = "macos")]
fn install_dock_reopen_handler() {
    use objc2::runtime::{AnyClass, AnyObject, Bool, Imp, Sel};
    use objc2::sel;

    unsafe extern "C-unwind" fn handle_dock_reopen(
        _this: *mut AnyObject,
        _sel: Sel,
        _app: *mut AnyObject,
        _has_visible_windows: Bool,
    ) -> Bool {
        if let Some(tx) = MACOS_EVENT_TX.get() {
            let _ = tx.send(MacOsEvent::ShowMainWindow);
        }
        Bool::YES
    }

    #[cfg(target_arch = "aarch64")]
    const REOPEN_TYPES: &std::ffi::CStr = c"B@:@B";
    #[cfg(not(target_arch = "aarch64"))]
    const REOPEN_TYPES: &std::ffi::CStr = c"c@:@c";

    let Some(delegate_cls) = AnyClass::get(c"GPUIApplicationDelegate") else {
        warn!("未找到 GPUIApplicationDelegate 类，跳过 Dock 点击恢复钩子安装");
        return;
    };

    unsafe {
        let imp: Imp = std::mem::transmute::<
            unsafe extern "C-unwind" fn(*mut AnyObject, Sel, *mut AnyObject, Bool) -> Bool,
            Imp,
        >(handle_dock_reopen);
        objc2::ffi::class_replaceMethod(
            delegate_cls as *const AnyClass as *mut AnyClass,
            sel!(applicationShouldHandleReopen:hasVisibleWindows:),
            imp,
            REOPEN_TYPES.as_ptr(),
        );
    }
    info!("已安装 macOS Dock 点击恢复主窗口钩子");
}

/// 在 macOS 主线程强制取消应用隐藏（⌘H）、还原最小化主窗口（⌘M）并将其置顶聚焦。
///
/// 仅处理可成为主窗口的应用窗口或已最小化窗口，自动跳过 `NSStatusBarWindow` 等系统辅助窗口。
#[cfg(target_os = "macos")]
pub fn restore_and_activate_app_windows() {
    use objc2::MainThreadMarker;
    use objc2_app_kit::NSApplication;

    let Some(mtm) = MainThreadMarker::new() else {
        return;
    };
    let app = NSApplication::sharedApplication(mtm);
    app.unhide(None);
    for win in app.windows() {
        if win.isMiniaturized() {
            win.deminiaturize(None);
            win.makeKeyAndOrderFront(None);
        } else if win.canBecomeMainWindow() && win.isVisible() {
            win.makeKeyAndOrderFront(None);
        }
    }
    #[allow(deprecated)]
    app.activateIgnoringOtherApps(true);
}

#[cfg(not(target_os = "macos"))]
pub fn restore_and_activate_app_windows() {}

/// macOS 菜单栏常驻控制器与常规系统通知派发器。
pub struct MacOsBridge {
    #[cfg(target_os = "macos")]
    tray_icon: Option<tray_icon::TrayIcon>,
    #[cfg(target_os = "macos")]
    attention_menu_item: Option<muda::MenuItem>,
    #[cfg(target_os = "macos")]
    _notification_delegate: Option<objc2::rc::Retained<notif_impl::RouterNotificationDelegate>>,
    last_counts: (usize, usize),
    notifications_enabled: bool,
}

impl MacOsBridge {
    /// 在 macOS 主线程初始化菜单栏图标与常规系统通知中心，返回事件接收通道。
    pub fn init() -> (Self, mpsc::UnboundedReceiver<MacOsEvent>) {
        let (tx, rx) = mpsc::unbounded_channel();
        let _ = MACOS_EVENT_TX.set(tx);
        let _ = NOTIFICATION_TARGETS.set(Mutex::new(HashMap::new()));

        #[cfg(target_os = "macos")]
        {
            install_dock_reopen_handler();
            let (tray_icon, attention_menu_item) = setup_tray_icon();
            let (notifications_enabled, delegate) = if is_running_in_app_bundle() {
                match notif_impl::setup_user_notifications() {
                    Some(del) => {
                        info!("已启用原生 macOS UNUserNotificationCenter 常规通知");
                        (true, Some(del))
                    }
                    None => (false, None),
                }
            } else {
                info!(
                    "当前以非 .app 裸二进制运行，跳过 UNUserNotificationCenter 注册（打包为 Codex Router.app 后自动启用原生系统通知）"
                );
                if let Some(tx) = MACOS_EVENT_TX.get() {
                    let _ = tx.send(MacOsEvent::NotificationAuthUpdated(
                        NotificationAuthStatus::Unbundled,
                    ));
                }
                (false, None)
            };

            (
                Self {
                    tray_icon,
                    attention_menu_item,
                    _notification_delegate: delegate,
                    last_counts: (usize::MAX, usize::MAX),
                    notifications_enabled,
                },
                rx,
            )
        }

        #[cfg(not(target_os = "macos"))]
        {
            (
                Self {
                    last_counts: (usize::MAX, usize::MAX),
                    notifications_enabled: false,
                },
                rx,
            )
        }
    }

    /// 同步菜单栏徽标计数（含红级阻塞时图标切为红色强调圆点）。
    pub fn update_attention_badge(&mut self, red_count: usize, amber_count: usize) {
        if self.last_counts == (red_count, amber_count) {
            return;
        }
        self.last_counts = (red_count, amber_count);
        let total = red_count + amber_count;

        #[cfg(target_os = "macos")]
        {
            if let Some(item) = &self.attention_menu_item {
                let label = if total > 0 {
                    format!("待我处理 ({total} · 红:{red_count} 琥珀:{amber_count})")
                } else {
                    "待我处理 (无)".to_string()
                };
                item.set_text(label);
            }
            if let Some(tray) = &self.tray_icon {
                let title = if red_count > 0 {
                    format!("● {total}")
                } else if total > 0 {
                    format!("{total}")
                } else {
                    String::new()
                };
                tray.set_title(Some(&title));
                let tooltip = if total > 0 {
                    format!("Codex Router — 待处理 {total} 项（红:{red_count}, 琥珀:{amber_count}）")
                } else {
                    "Codex Router — 所有项目与会话正常".to_string()
                };
                let _ = tray.set_tooltip(Some(&tooltip));
                if let Ok(icon) = build_tray_rgba_icon(red_count > 0, amber_count > 0) {
                    let _ = tray.set_icon(Some(icon));
                }
            }
        }
    }

    /// 投递一条常规 macOS 系统通知（全部按常规通知投递，严格遵守夜间静默，不做强通知）。
    pub fn post_regular_notification(&self, evt: &NotificationEvent) {
        if let Some(map_lock) = NOTIFICATION_TARGETS.get() {
            if let Ok(mut map) = map_lock.lock() {
                if map.len() > 200 {
                    map.clear();
                }
                map.insert(
                    evt.notification_id.clone(),
                    NotificationTarget {
                        target_kind: evt.target_kind.clone(),
                        host_id: evt.target_host_id.clone(),
                        project_name: evt.target_project_name.clone(),
                        thread_id: evt.target_thread_id.clone(),
                    },
                );
            }
        }

        if !self.notifications_enabled {
            info!(
                "[常规通知(未打包预览)] {} | {} — {}",
                evt.title, evt.subtitle, evt.body
            );
            return;
        }

        #[cfg(target_os = "macos")]
        notif_impl::dispatch_regular_notification_with_feedback(evt, false);
    }
}

#[cfg(target_os = "macos")]
fn setup_tray_icon() -> (Option<tray_icon::TrayIcon>, Option<muda::MenuItem>) {
    use muda::{Menu, MenuEvent, MenuItem, PredefinedMenuItem};
    use tray_icon::TrayIconBuilder;

    let open_item = MenuItem::with_id("open_main", "打开 Codex Router 主窗口", true, None);
    let attention_item = MenuItem::with_id("open_attention", "待我处理 (0)", true, None);
    let refresh_item = MenuItem::with_id("refresh_now", "立即刷新全局状态", true, None);
    let quit_item = MenuItem::with_id("quit_app", "退出 Codex Router", true, None);

    let menu = Menu::new();
    let _ = menu.append(&open_item);
    let _ = menu.append(&attention_item);
    let _ = menu.append(&refresh_item);
    let _ = menu.append(&PredefinedMenuItem::separator());
    let _ = menu.append(&quit_item);

    MenuEvent::set_event_handler(Some(std::sync::Arc::new(|evt: MenuEvent| {
        let Some(tx) = MACOS_EVENT_TX.get() else {
            return;
        };
        match evt.id.0.as_str() {
            "open_main" => {
                let _ = tx.send(MacOsEvent::ShowMainWindow);
            }
            "open_attention" => {
                let _ = tx.send(MacOsEvent::OpenAttentionView);
            }
            "refresh_now" => {
                let _ = tx.send(MacOsEvent::RefreshNow);
            }
            "quit_app" => {
                let _ = tx.send(MacOsEvent::QuitApp);
            }
            _ => {}
        }
    })));

    let icon = match build_tray_rgba_icon(false, false) {
        Ok(ic) => ic,
        Err(err) => {
            warn!("生成菜单栏图标失败: {err}");
            return (None, None);
        }
    };

    match TrayIconBuilder::new()
        .with_menu(Box::new(menu))
        .with_tooltip("Codex Router")
        .with_icon(icon)
        .build()
    {
        Ok(tray) => (Some(tray), Some(attention_item)),
        Err(err) => {
            warn!("创建 macOS 菜单栏常驻图标失败: {err}");
            (None, None)
        }
    }
}

/// 程序化绘制 22x22 菜单栏 RGBA 图标：默认蓝靛路由徽章，有红级阻塞或琥珀待办时右上角点亮状态圆点。
#[cfg(target_os = "macos")]
fn build_tray_rgba_icon(has_red: bool, has_amber: bool) -> Result<tray_icon::Icon, String> {
    const SIZE: u32 = 22;
    let mut rgba = vec![0u8; (SIZE * SIZE * 4) as usize];

    let set_px = |buf: &mut [u8], x: i32, y: i32, r: u8, g: u8, b: u8, a: u8| {
        if x < 0 || y < 0 || x >= SIZE as i32 || y >= SIZE as i32 {
            return;
        }
        let idx = ((y as u32 * SIZE + x as u32) * 4) as usize;
        buf[idx] = r;
        buf[idx + 1] = g;
        buf[idx + 2] = b;
        buf[idx + 3] = a;
    };

    // 绘制圆角底座 + 中央三节点路由图标
    for y in 2..20i32 {
        for x in 2..20i32 {
            let dx = (x - 10).abs().max(0);
            let dy = (y - 10).abs().max(0);
            if dx + dy > 14 {
                continue;
            }
            set_px(&mut rgba, x, y, 37, 99, 235, 255);
        }
    }
    // 白色路由连线与节点
    for i in 6..16i32 {
        set_px(&mut rgba, i, 11, 255, 255, 255, 255);
    }
    for &(cx, cy) in &[(7, 8), (14, 8), (11, 14)] {
        for dy in -1..=1i32 {
            for dx in -1..=1i32 {
                set_px(&mut rgba, cx + dx, cy + dy, 255, 255, 255, 255);
            }
        }
    }

    // 右上角状态指示圆点（红级优先于琥珀）
    if has_red || has_amber {
        let (dr, dg, db) = if has_red {
            (220u8, 38u8, 38u8)
        } else {
            (217u8, 119u8, 6u8)
        };
        for y in 0..9i32 {
            for x in 13..22i32 {
                let dist2 = (x - 17) * (x - 17) + (y - 4) * (y - 4);
                if dist2 <= 12 {
                    set_px(&mut rgba, x, y, dr, dg, db, 255);
                } else if dist2 <= 18 {
                    set_px(&mut rgba, x, y, 255, 255, 255, 230);
                }
            }
        }
    }

    tray_icon::Icon::from_rgba(rgba, SIZE, SIZE).map_err(|e| e.to_string())
}

#[cfg(target_os = "macos")]
mod notif_impl {
    use super::{
        AUTO_AUTH_PROMPT_ATTEMPTED, MACOS_EVENT_TX, MacOsEvent, NOTIFICATION_TARGETS,
        NotificationAuthPlan, NotificationAuthStatus, open_macos_notification_settings,
        plan_notification_auth_action,
    };
    use block2::{DynBlock, RcBlock};
    use objc2::rc::Retained;
    use objc2::runtime::{Bool, ProtocolObject};
    use objc2::{AnyThread, MainThreadMarker, define_class, msg_send};
    use objc2_foundation::{NSError, NSObject, NSObjectProtocol, NSString};
    use objc2_user_notifications::{
        UNAuthorizationOptions, UNAuthorizationStatus, UNMutableNotificationContent,
        UNNotification, UNNotificationPresentationOptions, UNNotificationRequest,
        UNNotificationResponse, UNNotificationSettings, UNNotificationSound,
        UNUserNotificationCenter, UNUserNotificationCenterDelegate,
    };
    use router_core::models::NotificationEvent;
    use std::ptr::NonNull;
    use std::sync::atomic::Ordering;
    use tracing::{info, warn};

    /// 将 `UNAuthorizationStatus` 映射为前端可展示的强类型授权状态。
    fn map_auth_status(raw: UNAuthorizationStatus) -> NotificationAuthStatus {
        match raw {
            UNAuthorizationStatus::Authorized => NotificationAuthStatus::Authorized,
            UNAuthorizationStatus::Denied => NotificationAuthStatus::Denied,
            UNAuthorizationStatus::Provisional => NotificationAuthStatus::Provisional,
            UNAuthorizationStatus::NotDetermined => NotificationAuthStatus::NotDetermined,
            _ => NotificationAuthStatus::Unknown,
        }
    }

    /// 安全提取 `NSError` 的可读本地化描述，避免错误被静默吞掉。
    fn describe_ns_error(err: *mut NSError) -> String {
        if err.is_null() {
            return String::new();
        }
        unsafe { (&*err).localizedDescription().to_string() }
    }

    /// 异步读取 macOS 通知中心实时权限设置，并同步给主窗口状态。
    pub fn query_notification_auth_status() {
        let center = UNUserNotificationCenter::currentNotificationCenter();
        let handler = RcBlock::new(|settings: NonNull<UNNotificationSettings>| {
            let raw_status = unsafe { settings.as_ref().authorizationStatus() };
            let mapped = map_auth_status(raw_status);
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationAuthUpdated(mapped));
            }
        });
        center.getNotificationSettingsWithCompletionHandler(&handler);
    }

    pub struct DelegateIvars;

    define_class!(
        #[unsafe(super(NSObject))]
        #[name = "CodexRouterNotificationDelegate"]
        #[ivars = DelegateIvars]
        pub struct RouterNotificationDelegate;

        unsafe impl NSObjectProtocol for RouterNotificationDelegate {}

        unsafe impl UNUserNotificationCenterDelegate for RouterNotificationDelegate {
            /// 前台运行期间收到常规通知时依然允许以横幅 + 默认提示音呈现。
            #[unsafe(method(userNotificationCenter:willPresentNotification:withCompletionHandler:))]
            fn will_present(
                &self,
                _center: &UNUserNotificationCenter,
                _notification: &UNNotification,
                completion_handler: &DynBlock<dyn Fn(UNNotificationPresentationOptions)>,
            ) {
                let opts = UNNotificationPresentationOptions::Banner
                    | UNNotificationPresentationOptions::List
                    | UNNotificationPresentationOptions::Sound;
                completion_handler.call((opts,));
            }

            /// 用户点击系统通知时拉起主窗口并按通知 ID 定位到目标项目或会话卡片。
            #[unsafe(method(userNotificationCenter:didReceiveNotificationResponse:withCompletionHandler:))]
            fn did_receive(
                &self,
                _center: &UNUserNotificationCenter,
                response: &UNNotificationResponse,
                completion_handler: &DynBlock<dyn Fn()>,
            ) {
                let notif_id = response
                    .notification()
                    .request()
                    .identifier()
                    .to_string();
                let target = NOTIFICATION_TARGETS
                    .get()
                    .and_then(|lock| lock.lock().ok())
                    .and_then(|map| map.get(&notif_id).cloned());
                if let Some(tx) = MACOS_EVENT_TX.get() {
                    match target {
                        Some(t) => {
                            let _ = tx.send(MacOsEvent::OpenNotificationTarget(t));
                        }
                        None => {
                            let _ = tx.send(MacOsEvent::OpenAttentionView);
                        }
                    }
                }
                completion_handler.call(());
            }
        }
    );

    impl RouterNotificationDelegate {
        fn new(_mtm: MainThreadMarker) -> Retained<Self> {
            let this = Self::alloc().set_ivars(DelegateIvars);
            unsafe { msg_send![super(this), init] }
        }
    }

    /// 仅注册常规通知代理并查询当前授权状态，不在启动瞬间过早弹系统权限框。
    ///
    /// 原因：在窗口尚未创建/激活（或锁屏恢复瞬间）调用 `requestAuthorizationWithOptions` 会被 macOS
    /// 静默丢弃并永久记为 `Denied`；授权弹窗延后至主窗口首次前台激活或用户点击「申请通知权限」时触发。
    pub fn setup_user_notifications() -> Option<Retained<RouterNotificationDelegate>> {
        let mtm = MainThreadMarker::new()?;
        let center = UNUserNotificationCenter::currentNotificationCenter();
        let delegate = RouterNotificationDelegate::new(mtm);
        let proto = ProtocolObject::from_ref(&*delegate);
        center.setDelegate(Some(proto));
        query_notification_auth_status();
        Some(delegate)
    }

    /// 向 `UNUserNotificationCenter` 发起常规通知授权弹窗，并在完成回调中刷新实时权限状态。
    fn request_authorization_with_options(emit_feedback: bool) {
        let center = UNUserNotificationCenter::currentNotificationCenter();
        let opts = UNAuthorizationOptions::Alert
            | UNAuthorizationOptions::Sound
            | UNAuthorizationOptions::Badge;
        let handler = RcBlock::new(move |granted: Bool, err: *mut NSError| {
            if !err.is_null() {
                let desc = describe_ns_error(err);
                warn!("请求 macOS 通知权限返回错误: {desc}");
                if emit_feedback {
                    if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(format!(
                            "请求系统通知权限失败：{desc}"
                        )));
                    }
                }
            } else if !granted.as_bool() {
                warn!("用户暂未授予 macOS 系统通知权限");
                if emit_feedback {
                    if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                            "未获得系统通知授权；macOS 禁止已拒绝的应用再次弹窗，请点击「打开系统通知设置」开启允许通知。"
                                .to_string(),
                        ));
                    }
                }
            } else {
                info!("macOS 系统通知权限已授予");
                if emit_feedback {
                    if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                            "已授予 macOS 系统通知权限，点击「发送测试通知」即可验证右上角横幅。"
                                .to_string(),
                        ));
                    }
                }
            }
            query_notification_auth_status();
        });
        center.requestAuthorizationWithOptions_completionHandler(opts, &handler);
    }

    /// 主窗口已前台激活时，若系统通知状态为 `NotDetermined` 则自动触发一次系统授权弹窗。
    pub fn maybe_auto_request_notification_auth() {
        let center = UNUserNotificationCenter::currentNotificationCenter();
        let handler = RcBlock::new(|settings: NonNull<UNNotificationSettings>| {
            let mapped = map_auth_status(unsafe { settings.as_ref().authorizationStatus() });
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationAuthUpdated(mapped));
            }
            match plan_notification_auth_action(mapped, true, false) {
                NotificationAuthPlan::PromptSystemDialog => {
                    if !AUTO_AUTH_PROMPT_ATTEMPTED.swap(true, Ordering::SeqCst) {
                        info!("主窗口已前台激活且通知尚未授权，自动请求 macOS 系统通知权限");
                        request_authorization_with_options(false);
                    }
                }
                NotificationAuthPlan::AlreadyAuthorized
                | NotificationAuthPlan::NoOp
                | NotificationAuthPlan::NotBundled => {
                    AUTO_AUTH_PROMPT_ATTEMPTED.store(true, Ordering::SeqCst);
                }
                NotificationAuthPlan::DeferUntilActive
                | NotificationAuthPlan::OpenSettingsAfterDenied
                | NotificationAuthPlan::OpenSettingsForProvisional => {}
            }
        });
        center.getNotificationSettingsWithCompletionHandler(&handler);
    }

    /// 响应用户主动点击「申请通知权限」按钮：未决定时弹出原生对话框；已拒绝或临时授权时直达本应用的系统通知设置页。
    pub fn request_notification_authorization_interactive() {
        let center = UNUserNotificationCenter::currentNotificationCenter();
        let handler = RcBlock::new(|settings: NonNull<UNNotificationSettings>| {
            let mapped = map_auth_status(unsafe { settings.as_ref().authorizationStatus() });
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationAuthUpdated(mapped));
            }
            match plan_notification_auth_action(mapped, true, true) {
                NotificationAuthPlan::PromptSystemDialog => {
                    AUTO_AUTH_PROMPT_ATTEMPTED.store(true, Ordering::SeqCst);
                    request_authorization_with_options(true);
                }
                NotificationAuthPlan::OpenSettingsAfterDenied => {
                    AUTO_AUTH_PROMPT_ATTEMPTED.store(true, Ordering::SeqCst);
                    if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                            "macOS 禁止已拒绝的应用再次弹出授权框，已为你定位到系统设置 → 通知（Codex Router）；开启「允许通知」后返回应用会自动刷新状态。"
                                .to_string(),
                        ));
                    }
                    open_macos_notification_settings();
                }
                NotificationAuthPlan::OpenSettingsForProvisional => {
                    AUTO_AUTH_PROMPT_ATTEMPTED.store(true, Ordering::SeqCst);
                    if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                            "当前为临时静默授权（仅进入通知中心），已为你打开系统通知设置，可开启横幅与提示音提醒。"
                                .to_string(),
                        ));
                    }
                    open_macos_notification_settings();
                }
                NotificationAuthPlan::AlreadyAuthorized => {
                    AUTO_AUTH_PROMPT_ATTEMPTED.store(true, Ordering::SeqCst);
                    if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                            "macOS 系统通知已授权，点击「发送测试通知」即可验证右上角横幅。"
                                .to_string(),
                        ));
                    }
                }
                NotificationAuthPlan::NotBundled
                | NotificationAuthPlan::DeferUntilActive
                | NotificationAuthPlan::NoOp => {}
            }
        });
        center.getNotificationSettingsWithCompletionHandler(&handler);
    }

    /// 立即向 macOS 通知中心提交一条常规通知（不启用 TimeSensitive/Critical 强通知）。
    pub fn dispatch_regular_notification_with_feedback(
        evt: &NotificationEvent,
        emit_success_feedback: bool,
    ) {
        let center = UNUserNotificationCenter::currentNotificationCenter();
        let content = UNMutableNotificationContent::new();
        content.setTitle(&NSString::from_str(&evt.title));
        content.setSubtitle(&NSString::from_str(&evt.subtitle));
        content.setBody(&NSString::from_str(&evt.body));
        let sound = UNNotificationSound::defaultSound();
        content.setSound(Some(&sound));

        let notif_id_str = evt.notification_id.clone();
        let id = NSString::from_str(&evt.notification_id);
        let request =
            UNNotificationRequest::requestWithIdentifier_content_trigger(&id, &content, None);
        let handler = RcBlock::new(move |err: *mut NSError| {
            if !err.is_null() {
                let desc = describe_ns_error(err);
                warn!("投递 macOS 常规通知失败 ({notif_id_str}): {desc}");
                if let Some(tx) = MACOS_EVENT_TX.get() {
                    let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(format!(
                        "通知投递失败：{desc}"
                    )));
                }
            } else if emit_success_feedback {
                let center_inner = UNUserNotificationCenter::currentNotificationCenter();
                let check = RcBlock::new(|settings: NonNull<UNNotificationSettings>| {
                    let mapped = map_auth_status(unsafe { settings.as_ref().authorizationStatus() });
                    let feedback = match mapped {
                        NotificationAuthStatus::Authorized => {
                            "测试通知已投递至 macOS 通知中心（请留意右上角横幅；若开启了勿扰/专注模式将暂存于通知中心）。"
                        }
                        NotificationAuthStatus::Provisional => {
                            "测试通知已投递，但当前为临时静默授权（仅入通知中心，建议点击「打开系统通知设置」开启横幅）。"
                        }
                        NotificationAuthStatus::Denied => {
                            "系统拦截了本次测试通知：macOS 通知权限当前已关闭，请点击「打开系统通知设置」为 Codex Router 开启允许通知。"
                        }
                        NotificationAuthStatus::NotDetermined => {
                            "系统尚未完成通知授权，已重新发起授权请求；请在系统弹窗点「允许」后再试。"
                        }
                        NotificationAuthStatus::Unknown | NotificationAuthStatus::Unbundled => {
                            "测试通知已提交至系统通知中心。"
                        }
                    };
                    if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationAuthUpdated(mapped));
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                            feedback.to_string(),
                        ));
                    }
                });
                center_inner.getNotificationSettingsWithCompletionHandler(&check);
            }
        });
        center.addNotificationRequest_withCompletionHandler(&request, Some(&handler));
    }

    /// 发送测试通知：若当前权限仍为 `NotDetermined`，先补发一次授权请求再投递，便于首次激活横幅。
    pub fn send_test_notification_with_diagnostics(evt: &NotificationEvent) {
        let evt_cloned = evt.clone();
        let center = UNUserNotificationCenter::currentNotificationCenter();
        let handler = RcBlock::new(move |settings: NonNull<UNNotificationSettings>| {
            let mapped = map_auth_status(unsafe { settings.as_ref().authorizationStatus() });
            if let Some(tx) = MACOS_EVENT_TX.get() {
                let _ = tx.send(MacOsEvent::NotificationAuthUpdated(mapped));
            }
            if mapped == NotificationAuthStatus::NotDetermined {
                let center_req = UNUserNotificationCenter::currentNotificationCenter();
                let opts = UNAuthorizationOptions::Alert
                    | UNAuthorizationOptions::Sound
                    | UNAuthorizationOptions::Badge;
                let evt_after = evt_cloned.clone();
                let req_cb = RcBlock::new(move |granted: Bool, err: *mut NSError| {
                    if !err.is_null() {
                        let desc = describe_ns_error(err);
                        warn!("测试通知补发授权失败: {desc}");
                        if let Some(tx) = MACOS_EVENT_TX.get() {
                            let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(format!(
                                "请求系统通知权限失败：{desc}"
                            )));
                        }
                        query_notification_auth_status();
                        return;
                    }
                    query_notification_auth_status();
                    if granted.as_bool() {
                        dispatch_regular_notification_with_feedback(&evt_after, true);
                    } else if let Some(tx) = MACOS_EVENT_TX.get() {
                        let _ = tx.send(MacOsEvent::NotificationDeliveryFeedback(
                            "未获得系统通知授权，请点击「打开系统通知设置」为 Codex Router 开启允许通知。"
                                .to_string(),
                        ));
                    }
                });
                center_req.requestAuthorizationWithOptions_completionHandler(opts, &req_cb);
            } else {
                dispatch_regular_notification_with_feedback(&evt_cloned, true);
            }
        });
        center.getNotificationSettingsWithCompletionHandler(&handler);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_plan_notification_auth_action_defers_when_inactive_and_prompts_when_active() {
        // 启动瞬间尚未前台激活时，绝不能过早调用系统弹窗，否则锁屏/后台会耗尽 macOS 一次性授权机会并锁死为 Denied
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::NotDetermined, false, false),
            NotificationAuthPlan::DeferUntilActive
        );
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Unknown, false, false),
            NotificationAuthPlan::DeferUntilActive
        );
        // 主窗口前台激活后或用户手动点「申请通知权限」时，才触发系统授权弹窗
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::NotDetermined, true, false),
            NotificationAuthPlan::PromptSystemDialog
        );
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::NotDetermined, false, true),
            NotificationAuthPlan::PromptSystemDialog
        );
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Unknown, false, true),
            NotificationAuthPlan::PromptSystemDialog
        );
        // 已被系统拒绝 / 临时静默时：后台静默跳过不打扰，用户主动点击则精准跳转系统设置
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Denied, true, false),
            NotificationAuthPlan::NoOp
        );
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Denied, true, true),
            NotificationAuthPlan::OpenSettingsAfterDenied
        );
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Provisional, true, false),
            NotificationAuthPlan::NoOp
        );
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Provisional, true, true),
            NotificationAuthPlan::OpenSettingsForProvisional
        );
        // 已授权与未打包场景保持稳定语义
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Authorized, true, true),
            NotificationAuthPlan::AlreadyAuthorized
        );
        assert_eq!(
            plan_notification_auth_action(NotificationAuthStatus::Unbundled, true, true),
            NotificationAuthPlan::NotBundled
        );
    }

    #[test]
    fn test_build_notification_settings_url_appends_safe_bundle_id() {
        assert_eq!(
            build_notification_settings_url(Some("com.codex.router")),
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=com.codex.router"
        );
        assert_eq!(
            build_notification_settings_url(Some("  com.codex.router_dev-1  ")),
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=com.codex.router_dev-1"
        );
        assert_eq!(
            build_notification_settings_url(None),
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension"
        );
        assert_eq!(
            build_notification_settings_url(Some("   ")),
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension"
        );
        assert_eq!(
            build_notification_settings_url(Some("com.codex.router&evil=1")),
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension"
        );
    }

    #[test]
    fn test_is_stale_denied_notification_feedback_filters_old_warnings_only() {
        assert!(is_stale_denied_notification_feedback(
            "系统拦截了本次测试通知：macOS 通知权限当前已关闭，请点击「打开系统通知设置」为 Codex Router 开启允许通知。"
        ));
        assert!(is_stale_denied_notification_feedback(
            "未获得系统通知授权，请前往系统设置开启。"
        ));
        assert!(is_stale_denied_notification_feedback(
            "macOS 系统限制已拒绝的应用不能再次弹窗，请到系统设置开启。"
        ));
        assert!(is_stale_denied_notification_feedback(
            "系统禁止再次弹窗。"
        ));
        assert!(!is_stale_denied_notification_feedback(
            "测试通知已投递至 macOS 通知中心（请留意右上角横幅；若开启了勿扰/专注模式将暂存于通知中心）。"
        ));
        assert!(!is_stale_denied_notification_feedback(
            "正在向 macOS 通知中心投递测试通知..."
        ));
        assert!(
            NotificationAuthStatus::NotDetermined
                .label_zh()
                .contains("申请通知权限")
        );
    }
}
