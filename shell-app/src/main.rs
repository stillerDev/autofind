#![windows_subsystem = "windows"] // GUI subsystem: no conhost spawn on ShellExecute (see below)

//! Minimal native WebView2 host for the existing AutoFind web UI.
//!
//! The window loads http://127.0.0.1:<port>/ — the exact `web/index.html`,
//! `web/style.css` and `web/app.js` served by the Python backend. No visual
//! reimplementation: the menu is byte-for-byte the web UI. Python still owns
//! the index, search and every write path.
//!
//! Window first, WebView second: the top-level window is built before the
//! backend check, so GUI -> visible window costs a few tens of milliseconds
//! even on a cold start. The Python backend is spawned from a background
//! thread and the WebView2 controller is created the moment the port
//! answers — WebView2 initialization overlaps server startup instead of
//! queueing behind it (Microsoft's own guidance: never let a simple window
//! wait on WebView2).
//!
//! `windows_subsystem = "windows"` is load-bearing for the startup benchmark:
//! a console-subsystem exe launched through ShellExecute makes Windows spin up
//! conhost first, which cost ~900 ms here. GUI subsystem removes it; the window
//! appears ~100 ms after launch, which is at or below the kensaku Rust GUI.

// The shell must agree with core/api.py DEFAULT_PORT; a mismatch makes the
// window open against a dead port while the Python server is running.
const DEFAULT_PORT: u16 = 8765;

use std::env;
use std::fs;
use std::net::TcpStream;
use std::path::PathBuf;
use std::process::{Child, Command};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use global_hotkey::{
    hotkey::{Code, HotKey, Modifiers},
    Error as HotkeyError, GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState,
};
use muda::{Menu, MenuItem};
#[cfg(target_os = "windows")]
use tao::platform::windows::WindowExtWindows;
use tao::{
    dpi::{LogicalSize, PhysicalPosition},
    event::{Event, StartCause, WindowEvent},
    event_loop::{ControlFlow, EventLoopBuilder},
    window::WindowBuilder,
};
use tray_icon::{
    menu::MenuEvent, TrayIconBuilder, TrayIconEvent, MouseButton, MouseButtonState,
};
use wry::WebViewBuilder;

#[cfg(target_os = "windows")]
mod window_memory;
mod notification_lifecycle;
use notification_lifecycle::{Action as NotifyAction, Lifecycle as NotifyLifecycle,
    Message as NotifyMessage, Timer as NotifyTimer};

// tao removes the caption when computing the client rect but leaves WS_CAPTION
// in the real window style, so Windows still draws a title bar. Strip it after
// creation and tell the window manager to recompute the frame.
#[cfg(target_os = "windows")]
mod native {
    use std::ffi::c_void;

    pub type Hwnd = *mut c_void;

    #[repr(C)]
    #[derive(Default, Clone, Copy)]
    pub struct Rect {
        pub left: i32,
        pub top: i32,
        pub right: i32,
        pub bottom: i32,
    }

    #[repr(C)]
    #[derive(Default, Clone, Copy)]
    pub struct Point {
        pub x: i32,
        pub y: i32,
    }

    #[link(name = "user32")]
    extern "system" {
        pub fn GetCursorPos(lp_point: *mut Point) -> i32;
        pub fn GetWindowLongW(hwnd: Hwnd, index: i32) -> i32;
        pub fn SetWindowLongW(hwnd: Hwnd, index: i32, value: i32) -> i32;
        pub fn SetWindowPos(hwnd: Hwnd, after: Hwnd, x: i32, y: i32, cx: i32, cy: i32,
                            flags: u32) -> i32;
        pub fn GetWindowRect(hwnd: Hwnd, rect: *mut Rect) -> i32;
        pub fn FindWindowW(class: *const u16, name: *const u16) -> Hwnd;
        pub fn MoveWindow(hwnd: Hwnd, x: i32, y: i32, width: i32, height: i32,
                          repaint: i32) -> i32;
        pub fn SetLayeredWindowAttributes(hwnd: Hwnd, key: u32, alpha: u8, flags: u32) -> i32;
        pub fn IsZoomed(hwnd: Hwnd) -> i32;
        pub fn ShowWindow(hwnd: Hwnd, command: i32) -> i32;
        pub fn SystemParametersInfoW(action: u32, param: u32, value: *mut c_void, flags: u32) -> i32;
    }

    pub const GWL_EXSTYLE: i32 = -20;
    pub const WS_EX_LAYERED: i32 = 0x0008_0000;
    pub const LWA_ALPHA: u32 = 2;
    // SWP_NOZORDER | SWP_NOACTIVATE
    pub const SWP_MOVE: u32 = 0x0004 | 0x0010;
    pub const SW_MAXIMIZE: i32 = 3;
    pub const SW_SHOW: i32 = 5;
    pub const SW_HIDE: i32 = 0;

    pub fn client_animations_enabled() -> bool {
        const SPI_GETCLIENTAREAANIMATION: u32 = 0x1042;
        let mut enabled = 0i32;
        unsafe {
            SystemParametersInfoW(
                SPI_GETCLIENTAREAANIMATION, 0, (&mut enabled as *mut i32).cast(), 0,
            ) != 0 && enabled != 0
        }
    }

    pub fn taskbar_rect() -> Option<(i32, i32, i32, i32)> {
        let class: Vec<u16> = "Shell_TrayWnd".encode_utf16().chain(std::iter::once(0)).collect();
        let hwnd = unsafe { FindWindowW(class.as_ptr(), std::ptr::null()) };
        if hwnd.is_null() { return None; }
        window_rect(hwnd)
    }

    pub fn window_rect(hwnd: Hwnd) -> Option<(i32, i32, i32, i32)> {
        let mut rect = Rect::default();
        if unsafe { GetWindowRect(hwnd, &mut rect) } == 0 {
            return None;
        }
        Some((rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top))
    }

    /// Physical, virtual-screen coordinates. GetCursorPos reports the same
    /// space as tao's MonitorHandle::position/size, so the two compare directly
    /// on a mixed-DPI multi-monitor desktop (no DPI conversion guesswork).
    pub fn cursor_pos() -> (i32, i32) {
        let mut point = Point::default();
        if unsafe { GetCursorPos(&mut point) } == 0 {
            return (0, 0);
        }
        (point.x, point.y)
    }

    pub fn enable_alpha(hwnd: Hwnd) {
        unsafe {
            let ex = GetWindowLongW(hwnd, GWL_EXSTYLE);
            if ex & WS_EX_LAYERED == 0 {
                SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED);
            }
            SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA);
        }
    }

    pub fn alpha(hwnd: Hwnd, value: u8) {
        unsafe { SetLayeredWindowAttributes(hwnd, 0, value, LWA_ALPHA) };
    }

    pub fn set_topmost(hwnd: Hwnd, enabled: bool) -> i32 {
        // tao's set_always_on_top is a no-op on this layered, caption-less
        // window. Set the extended style through the real window manager.
        // Clear the z-order state first, then set it: Windows accepts a direct
        // HWND_TOPMOST call on this layered window but can leave the extended
        // style bit unchanged until a NOTOPMOST → TOPMOST transition happens.
        unsafe {
            let bottom = -2isize as Hwnd;
            SetWindowPos(hwnd, bottom, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0020);
            if enabled {
                let top = -1isize as Hwnd;
                SetWindowPos(hwnd, top, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0020);
            }
        }
        1
    }

    pub fn hide_popup(hwnd: Hwnd) {
        // The popup is shown with ShowWindow directly, so tao's cached visible
        // flag is stale and set_visible(false) may be a no-op. Hide it natively.
        unsafe {
            ShowWindow(hwnd, SW_HIDE);
            SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA);
        }
    }

    pub fn place(hwnd: Hwnd, x: i32, y: i32, width: i32, height: i32) -> i32 {
        unsafe {
            SetWindowPos(hwnd, std::ptr::null_mut(), x, y,
                         width.max(1), height.max(1), SWP_MOVE)
        }
    }
}

enum UserEvent {
    Hide,
    Show,
    Quit,
    CloseMode(bool),
    BackendUp,
    Ready,
    Drag,
    Tick,
    NotifyIpc(u64, NotifyMessage), // instance + document message
    NotifyTimer(u64, NotifyTimer), // presentation generation + phase
    HotkeyToggle,
    HotkeyPalette,
    Screenshot,
    ScreenshotSaved { path: String, indexed: bool },
    AlwaysOnTop,
    Tray(TrayIconEvent),
    Menu(MenuEvent),
}

#[derive(Clone, Copy, PartialEq)]
enum AnimKind {
    Collapse,
    Restore,
}

type Rect4 = (i32, i32, i32, i32);

#[derive(Clone, Copy)]
struct WindowAnimation {
    kind: AnimKind,
    started: Instant,
    duration_ms: u64,
    from: Rect4,
    to: Rect4,
    restore: Rect4,
    was_maximized: bool,
}

#[derive(Debug, PartialEq, Eq)]
enum ShowAction {
    Wait,
    Focus,
    AnimateRestore,
    ExpandNow(Rect4, bool),
}

fn plan_show(current: Option<WindowAnimation>, visible: bool, palette: bool, saved: Rect4) -> ShowAction {
    if let Some(animation) = current {
        if animation.kind == AnimKind::Collapse {
            return ShowAction::ExpandNow(animation.restore, animation.was_maximized);
        }
        // The only restore that cannot satisfy Show on completion is the
        // compact palette animation; a second launch requests the full window.
        if palette {
            return ShowAction::ExpandNow(saved, false);
        }
        return ShowAction::Wait;
    }
    if visible && palette {
        ShowAction::ExpandNow(saved, false)
    } else if visible {
        ShowAction::Focus
    } else {
        ShowAction::AnimateRestore
    }
}

fn should_hide_on_close(quit_on_close: bool, no_tray: bool) -> bool {
    !quit_on_close && !no_tray
}

// Both curves come from the animation craft rules: OutCubic for an exit,
// InOutCubic for a return through the same visual path.
fn out_cubic(t: f32) -> f32 {
    1.0 - (1.0 - t).powi(3)
}

fn in_out_cubic(t: f32) -> f32 {
    if t < 0.5 { 4.0 * t.powi(3) } else { 1.0 - (-2.0 * t + 2.0).powi(3) / 2.0 }
}

const TRAY_GUID: u128 = 0x8f3a2d10_6c7b_4e51_9a42_1d0f7c9e5b23;
const COLLAPSE_MS: u64 = 260;
const RESTORE_MS: u64 = 280;
const REDUCED_MOTION_MS: u64 = 100;
const FRAME_MS: u64 = 16;

fn start_animation(
    kind: AnimKind,
    from: Rect4,
    to: Rect4,
    restore: Rect4,
    was_maximized: bool,
    proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
) -> WindowAnimation {
    let standard_duration_ms = match kind {
        AnimKind::Collapse => COLLAPSE_MS,
        AnimKind::Restore => RESTORE_MS,
    };
    #[cfg(target_os = "windows")]
    let duration_ms = if native::client_animations_enabled() {
        standard_duration_ms
    } else {
        REDUCED_MOTION_MS
    };
    #[cfg(not(target_os = "windows"))]
    let duration_ms = standard_duration_ms;
    // Ticks are sent from a worker thread; every window change is applied on
    // the GUI thread. No sleep or animation math blocks the message loop.
    let tick_proxy = proxy.clone();
    thread::spawn(move || {
        for _ in 0..=((duration_ms / FRAME_MS) + 1) {
            thread::sleep(Duration::from_millis(FRAME_MS));
            if tick_proxy.send_event(UserEvent::Tick).is_err() {
                break;
            }
        }
    });
    WindowAnimation {
        kind, started: Instant::now(), duration_ms,
        from, to, restore, was_maximized,
    }
}

/// Find the display under the cursor. The caller passes the monitors from the
/// event loop target (or from the loop at startup), so this works on Windows,
/// macOS and Linux as long as `native::cursor_pos` reports physical pixels.
fn monitor_at_cursor<I>(monitors: I) -> Option<tao::monitor::MonitorHandle>
where
    I: IntoIterator<Item = tao::monitor::MonitorHandle>,
{
    let (x, y) = native::cursor_pos();
    monitors.into_iter().find(|m| {
        let p = m.position();
        let s = m.size();
        x >= p.x && x < p.x.saturating_add(s.width as i32)
            && y >= p.y && y < p.y.saturating_add(s.height as i32)
    })
}

fn monitor_geometry(monitor: Option<tao::monitor::MonitorHandle>) -> (i32, i32, i32, i32) {
    monitor
        .map(|m| {
            let p = m.position();
            let s = m.size();
            (p.x, p.y, s.width as i32, s.height as i32)
        })
        .unwrap_or((0, 0, 1920, 1080))
}

/// True when any part of `rect` is visible on the current desktop. Used to
/// decide whether a saved window rect is still valid after a monitor change.
fn rect_is_onscreen<I>(monitors: I, rect: Rect4) -> bool
where
    I: IntoIterator<Item = tao::monitor::MonitorHandle>,
{
    monitors.into_iter().any(|m| {
        let (mx, my, mw, mh) = monitor_geometry(Some(m));
        rect.0 < mx.saturating_add(mw)
            && rect.0.saturating_add(rect.2) > mx
            && rect.1 < my.saturating_add(mh)
            && rect.1.saturating_add(rect.3) > my
    })
}

fn palette_rect(monitor: Option<tao::monitor::MonitorHandle>) -> Rect4 {
    let (mx, my, mw, mh) = monitor_geometry(monitor);
    let (w, h) = (640, 132);
    // Centre inside the monitor under the cursor, not inside the virtual
    // desktop: the old code ignored MonitorHandle::position and pinned a
    // second monitor's palette to (0, 0).
    ((mx + (mw - w) / 2).max(mx + 8),
     (my + mh / 3 - h / 2).max(my + 8), w, h)
}

fn notify_position(
    icon: Option<tray_icon::Rect>,
    monitor: Option<tao::monitor::MonitorHandle>,
) -> (i32, i32) {
    // Card size matches build_notify's LogicalSize.
    let (width, height) = (340, 132);
    let (mx, my, mw, mh) = monitor_geometry(monitor);

    // Anchor to the real taskbar geometry when that taskbar belongs to the
    // monitor under the cursor; otherwise use that monitor's bottom-right
    // corner. Placement stays bottom-right in both cases.
    #[cfg(target_os = "windows")]
    if let Some((left, top, right, bottom)) = native::taskbar_rect() {
        let cx = left.saturating_add(right) / 2;
        let cy = top.saturating_add(bottom) / 2;
        if cx >= mx && cx < mx.saturating_add(mw) && cy >= my && cy < my.saturating_add(mh) {
            if bottom - top < right - left {
                // Horizontal taskbar: above it (or below, if it sits on top).
                let y = if top >= my + mh / 2 { top - height - 12 } else { bottom + 12 };
                let x = (right - width - 12).min(mx + mw - width - 12);
                return (x.max(mx + 8), y.max(my + 8));
            }
            // Vertical taskbar: to its left or right, bottom-aligned.
            let x = if left <= mx + mw / 2 { right + 12 } else { left - width - 12 };
            return (x.max(mx + 8), (bottom - height - 12).max(my + 8));
        }
    }

    // Fallback to the icon rect itself when the taskbar window is unavailable.
    if let Some(icon) = icon {
        let x = (icon.position.x as i32 - width + icon.size.width as i32)
            .min(mx + mw - width - 12);
        let y = (icon.position.y as i32 - height - 10).min(my + mh - height - 12);
        return (x.max(mx + 8), y.max(my + 8));
    }
    (mx + mw - width - 16, my + mh - height - 16)
}

fn build_notify(
    target: &tao::event_loop::EventLoopWindowTarget<UserEvent>,
    proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
    position: (i32, i32),
    instance: u64,
) -> Option<(tao::window::Window, wry::WebView)> {
    let window = WindowBuilder::new()
        .with_title("AutoFind notification")
        .with_decorations(false)
        .with_transparent(true)
        .with_always_on_top(true)
        // Never created visible: tao would place a blank window at the screen
        // centre for a frame. It is moved first, shown afterwards.
        .with_visible(false)
        .with_position(PhysicalPosition::new(position.0, position.1))
        .with_inner_size(LogicalSize::new(340.0, 132.0))
        .build(target)
        .ok()?;
    // Fully transparent from the first frame: the window is briefly centred
    // by tao before we can move it, and that flash must never be visible.
    let handle = window.hwnd() as native::Hwnd;
    native::enable_alpha(handle);
    native::alpha(handle, 0);
    window.set_visible(false);
    let ipc_proxy = proxy.clone();
    // The web UI follows the system language; the notification must not be
    // the one surface stuck in Russian. AUTOFIND_LANG lets the launcher
    // override it for users whose locale and UI language differ.
    let russian = ui_is_russian();
    let (pill, message, open, close, html_lang) = if russian {
        ("В трее", "AutoFind продолжает работать. Значок — у часов или среди скрытых значков.",
         "Открыть AutoFind", "Закрыть уведомление", "ru")
    } else {
        ("In tray", "AutoFind keeps running. Find its icon by the clock or in hidden icons.",
         "Open app", "Dismiss notification", "en")
    };
    let html = NOTIFY_HTML
        .replace("{ICON_DATA}", &format!("data:image/png;base64,{}", base64(ICON_PNG)))
        .replace("{LANG}", html_lang)
        .replace("{PILL}", pill)
        .replace("{MESSAGE}", message)
        .replace("{OPEN}", open)
        .replace("{CLOSE}", close);
    let web = WebViewBuilder::new()
        .with_html(html)
        .with_transparent(true)
        .with_ipc_handler(move |request: wry::http::Request<String>| {
            if let Some(message) = NotifyMessage::parse(request.body()) {
                let _ = ipc_proxy.send_event(UserEvent::NotifyIpc(instance, message));
            }
        })
        .build(&window)
        .ok()?;
    Some((window, web))
}

/// A delayed event owns only an integer token and a proxy, never a HWND.
fn schedule_notify(
    proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
    generation: u64,
    timer: NotifyTimer,
    delay_ms: u64,
) {
    let proxy = proxy.clone();
    thread::spawn(move || {
        thread::sleep(Duration::from_millis(delay_ms));
        let _ = proxy.send_event(UserEvent::NotifyTimer(generation, timer));
    });
}

#[cfg(target_os = "windows")]
struct TrayNotification {
    popup: Option<(tao::window::Window, wry::WebView)>,
    lifecycle: NotifyLifecycle,
    release_on_dismiss: bool,
    debug: bool,
}

#[cfg(target_os = "windows")]
impl TrayNotification {
    fn new(release_on_dismiss: bool, debug: bool) -> Self {
        Self { popup: None, lifecycle: NotifyLifecycle::default(), release_on_dismiss, debug }
    }

    fn start(
        &mut self,
        target: &tao::event_loop::EventLoopWindowTarget<UserEvent>,
        proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
        position: (i32, i32),
    ) -> bool {
        self.dismiss();
        if self.popup.is_none() {
            let instance = self.lifecycle.new_instance();
            self.popup = build_notify(target, proxy, position, instance);
            if self.popup.is_none() {
                self.lifecycle.dispose();
                return false;
            }
        }
        let Some(generation) = self.lifecycle.begin(position) else {
            self.dispose();
            return false;
        };
        schedule_notify(proxy, generation, NotifyTimer::Position, 80);
        if self.debug {
            eprintln!("[shell] notify-scheduled generation={generation}");
        }
        true
    }

    fn owns_window(&self, id: tao::window::WindowId) -> bool {
        self.popup.as_ref().is_some_and(|(window, _)| window.id() == id)
    }

    fn dismiss(&mut self) {
        // Cancel first: any IPC already queued is no longer authorized to
        // change the window, even while Close() pumps its own COM messages.
        self.lifecycle.cancel();
        if self.release_on_dismiss {
            self.dispose();
        } else if let Some((window, web)) = self.popup.as_ref() {
            native::hide_popup(window.hwnd() as native::Hwnd);
            let _ = web.evaluate_script("window.__afNotifyCancel && window.__afNotifyCancel()");
            if self.debug {
                eprintln!("[shell] notify-dismiss released=false");
            }
        }
    }

    fn dispose(&mut self) {
        self.lifecycle.dispose();
        if let Some((window, web)) = self.popup.take() {
            native::hide_popup(window.hwnd() as native::Hwnd);
            // wry's Drop calls Controller.Close and detaches the parent
            // subclass. The parent HWND must remain valid until that returns.
            drop(web);
            drop(window);
            if self.debug {
                eprintln!("[shell] notify-dismiss released=true");
            }
        }
    }

    /// Returns false only when the caller should use the existing balloon.
    fn apply(
        &mut self, action: NotifyAction,
        proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
    ) -> bool {
        match action {
            NotifyAction::Ignore => true,
            NotifyAction::Fallback => {
                self.dispose();
                false
            }
            NotifyAction::Position(generation, (x, y)) => {
                let Some((window, _)) = self.popup.as_ref() else { return true };
                let handle = window.hwnd() as native::Hwnd;
                native::alpha(handle, 0);
                // Keep the original invisible move/show, then move again
                // after ShowWindow applied tao's cached placement.
                unsafe {
                    native::MoveWindow(handle, x, y, 340, 132, 1);
                    native::ShowWindow(handle, native::SW_SHOW);
                }
                schedule_notify(proxy, generation, NotifyTimer::Reveal, 40);
                true
            }
            NotifyAction::WaitForPage(generation, (x, y)) => {
                if let Some((window, _)) = self.popup.as_ref() {
                    unsafe { native::MoveWindow(window.hwnd() as native::Hwnd, x, y, 340, 132, 1); }
                    schedule_notify(proxy, generation, NotifyTimer::PageTimeout, 3000);
                }
                true
            }
            NotifyAction::Reveal(generation, (x, y)) => {
                let Some((window, web)) = self.popup.as_ref() else { return true };
                let handle = window.hwnd() as native::Hwnd;
                unsafe { native::MoveWindow(handle, x, y, 340, 132, 1); }
                // The ready handshake guarantees the restart function exists.
                // Pass a string so JavaScript does not round a u64 token.
                let script = format!("window.__afNotifyRestart('{}')", generation);
                if web.evaluate_script(&script).is_err() {
                    self.dispose();
                    return false;
                }
                native::alpha(handle, 255);
                if self.debug {
                    eprintln!("[shell] notify-shown generation={generation}");
                }
                true
            }
        }
    }
}

#[cfg(target_os = "windows")]
impl Drop for TrayNotification {
    fn drop(&mut self) {
        self.dispose();
    }
}

#[cfg(target_os = "windows")]
fn notify_balloon(tray: Option<&tray_icon::TrayIcon>) {
    if let Some(tray) = tray {
        let body = if ui_is_russian() {
            "AutoFind продолжает работать. Значок — у часов или среди скрытых значков."
        } else {
            "AutoFind keeps running. Find its icon by the clock or in hidden icons."
        };
        tray_notification(tray.window_handle(), "AutoFind", body);
    }
}

#[cfg(target_os = "windows")]
fn collapse_animation(
    hwnd: *mut std::ffi::c_void,
    tray_rect: Option<tray_icon::Rect>,
    saved: &mut Rect4,
    keep_saved: bool,
    proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
) -> Option<WindowAnimation> {
    let from = native::window_rect(hwnd)?;
    // Palette mode is a temporary 640x132 view of the same window. Never let
    // its rect replace the remembered full-window geometry.
    if !keep_saved {
        *saved = from;
    }
    let to = tray_destination(tray_rect, from);
    let was_maximized = unsafe { native::IsZoomed(hwnd) != 0 };
    native::enable_alpha(hwnd);
    let restore = if keep_saved { *saved } else { from };
    Some(start_animation(AnimKind::Collapse, from, to, restore, was_maximized, proxy))
}

#[cfg(target_os = "windows")]
fn tray_destination(tray_rect: Option<tray_icon::Rect>, from: Rect4) -> Rect4 {
    if !native::client_animations_enabled() {
        return from;
    }
    tray_rect.map(|r| {
        let (x, y) = (r.position.x as i32, r.position.y as i32);
        let (w, h) = (r.size.width.max(16) as i32, r.size.height.max(16) as i32);
        (x, y, w, h)
    }).unwrap_or_else(|| {
        // No tray geometry: shrink toward the window's own centre instead of
        // guessing a screen corner. Still a real, visible transition.
        ((from.0 + from.2 / 2 - 12), (from.1 + from.3 / 2 - 12), 24, 24)
    })
}

#[cfg(target_os = "windows")]
fn hide_animation(
    hwnd: *mut std::ffi::c_void,
    tray_rect: Option<tray_icon::Rect>,
    saved: &mut Rect4,
    palette_mode: bool,
    current: Option<WindowAnimation>,
    proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
) -> Option<WindowAnimation> {
    if let Some(animation) = current {
        if animation.kind == AnimKind::Collapse {
            return Some(animation);
        }
        let from = native::window_rect(hwnd).unwrap_or(animation.from);
        let restore = if palette_mode { *saved } else { animation.restore };
        let to = tray_destination(tray_rect, from);
        native::enable_alpha(hwnd);
        return Some(start_animation(
            AnimKind::Collapse, from, to, restore, animation.was_maximized, proxy,
        ));
    }
    collapse_animation(hwnd, tray_rect, saved, palette_mode, proxy)
}

#[cfg(target_os = "windows")]
fn restore_animation(
    hwnd: *mut std::ffi::c_void,
    saved: Rect4,
    tray_rect: Option<tray_icon::Rect>,
    proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
) -> WindowAnimation {
    let from = if native::client_animations_enabled() {
        tray_rect
            .map(|r| {
                let (x, y) = (r.position.x as i32, r.position.y as i32);
                (x, y, r.size.width.max(16) as i32, r.size.height.max(16) as i32)
            })
            .unwrap_or((saved.0 + saved.2 / 2 - 12, saved.1 + saved.3 / 2 - 12, 24, 24))
    } else {
        saved
    };
    native::enable_alpha(hwnd);
    native::place(hwnd, from.0, from.1, from.2, from.3);
    native::alpha(hwnd, 0);
    start_animation(AnimKind::Restore, from, saved, saved, false, proxy)
}

#[cfg(target_os = "windows")]
fn animation_frame(hwnd: *mut std::ffi::c_void, anim: &WindowAnimation) -> bool {
    let elapsed = anim.started.elapsed().as_millis() as f32;
    let t = (elapsed / anim.duration_ms as f32).min(1.0);
    let eased = if anim.kind == AnimKind::Collapse { out_cubic(t) } else { in_out_cubic(t) };
    let mix = |a: i32, b: i32| -> i32 { (a as f32 + (b as f32 - a as f32) * eased).round() as i32 };
    native::place(hwnd,
        mix(anim.from.0, anim.to.0),
        mix(anim.from.1, anim.to.1),
        mix(anim.from.2, anim.to.2),
        mix(anim.from.3, anim.to.3));
    let alpha = if anim.kind == AnimKind::Collapse {
        255 - (255.0 * eased).round() as u8
    } else {
        (255.0 * eased).round() as u8
    };
    native::alpha(hwnd, alpha);
    t >= 1.0
}

/// A balloon over the real tray icon, addressed by the same GUID the tray
/// icon was registered with. No second icon is created.
#[cfg(target_os = "windows")]
fn tray_notification(hwnd: *mut std::ffi::c_void, title: &str, body: &str) {
    use windows_sys::Win32::UI::Shell::{
        Shell_NotifyIconW, NIF_GUID, NIF_INFO, NIIF_INFO, NIM_MODIFY, NOTIFYICONDATAW,
    };
    let wide = |text: &str, out: &mut [u16]| {
        for (slot, unit) in out.iter_mut().zip(text.encode_utf16()) {
            *slot = unit;
        }
    };
    let mut data = NOTIFYICONDATAW::default();
    data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
    data.hWnd = hwnd;
    data.uFlags = NIF_GUID | NIF_INFO;
    data.guidItem = windows_sys::core::GUID::from_u128(TRAY_GUID);
    data.dwInfoFlags = NIIF_INFO;
    wide(title, &mut data.szInfoTitle);
    wide(body, &mut data.szInfo);
    unsafe { Shell_NotifyIconW(NIM_MODIFY, &data) };
}

// Compact floating notification. CSS carries the motion; Rust only places it.
const NOTIFY_HTML: &str = include_str!("notify.html");
const ICON_PNG: &[u8] = include_bytes!("../../web/icon.png");

fn base64(data: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity((data.len() + 2) / 3 * 4);
    for chunk in data.chunks(3) {
        let n = (chunk[0] as u32) << 16
            | ((chunk.get(1).copied().unwrap_or(0) as u32) << 8)
            | chunk.get(2).copied().unwrap_or(0) as u32;
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        out.push(if chunk.len() > 1 { TABLE[((n >> 6) & 63) as usize] as char } else { '=' });
        out.push(if chunk.len() > 2 { TABLE[(n & 63) as usize] as char } else { '=' });
    }
    out
}

// ---------------------------------------------------------------------------
// Screenshot hotkey: GDI grab -> dependency-free PNG -> ~/.autofind/screenshots
// ---------------------------------------------------------------------------

/// Escape one string for both a JavaScript literal and a JSON string value.
fn escape_js(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 8);
    for ch in text.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn crc32(bytes: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &byte in bytes {
        crc ^= byte as u32;
        for _ in 0..8 {
            crc = if crc & 1 != 0 { (crc >> 1) ^ 0xEDB8_8320 } else { crc >> 1 };
        }
    }
    !crc
}

fn png_chunk(out: &mut Vec<u8>, kind: &[u8; 4], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(kind);
    out.extend_from_slice(data);
    let mut checked = Vec::with_capacity(4 + data.len());
    checked.extend_from_slice(kind);
    checked.extend_from_slice(data);
    out.extend_from_slice(&crc32(&checked).to_be_bytes());
}

/// zlib stream made of stored (uncompressed) DEFLATE blocks. Screenshots are
/// large but correctness beats a hand-rolled compressor: every byte of the
/// filtered scanlines appears verbatim, so the PNG decodes on any reader.
fn zlib_stored(raw: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(raw.len() + raw.len() / 64 + 16);
    out.push(0x78);
    out.push(0x01); // CM=8, CINFO=0, FCHECK chosen so 0x7801 % 31 == 0
    let mut pos = 0usize;
    while pos < raw.len() {
        let n = (raw.len() - pos).min(0xFFFF);
        let last = if pos + n == raw.len() { 1u8 } else { 0u8 };
        out.push(last); // BFINAL=last, BTYPE=00 (stored)
        out.extend_from_slice(&(n as u16).to_le_bytes());
        out.extend_from_slice(&(!(n as u16)).to_le_bytes());
        out.extend_from_slice(&raw[pos..pos + n]);
        pos += n;
    }
    let (mut a, mut b) = (1u32, 0u32);
    for &byte in raw {
        a = (a + byte as u32) % 65521;
        b = (b + a) % 65521;
    }
    out.extend_from_slice(&((b << 16) | a).to_be_bytes());
    out
}

fn encode_png(rgb: &[u8], width: u32, height: u32) -> Vec<u8> {
    let stride = width as usize * 3;
    let mut scan = Vec::with_capacity((stride + 1) * height as usize);
    for row in rgb.chunks_exact(stride) {
        scan.push(0u8); // filter type: None
        scan.extend_from_slice(row);
    }
    let mut ihdr = Vec::with_capacity(13);
    ihdr.extend_from_slice(&width.to_be_bytes());
    ihdr.extend_from_slice(&height.to_be_bytes());
    ihdr.extend_from_slice(&[8, 2, 0, 0, 0]); // 8-bit RGB, no interlace
    let mut png = Vec::with_capacity(scan.len() + 128);
    png.extend_from_slice(&[137, 80, 78, 71, 13, 10, 26, 10]);
    png_chunk(&mut png, b"IHDR", &ihdr);
    png_chunk(&mut png, b"IDAT", &zlib_stored(&scan));
    png_chunk(&mut png, b"IEND", &[]);
    png
}

#[cfg(target_os = "windows")]
fn capture_screen() -> Option<(Vec<u8>, u32, u32)> {
    use windows_sys::Win32::Graphics::Gdi::{
        BitBlt, CreateCompatibleBitmap, CreateCompatibleDC, DeleteDC, DeleteObject,
        GetDC, GetDIBits, ReleaseDC, SelectObject, BI_RGB, BITMAPINFO, BITMAPINFOHEADER,
        DIB_RGB_COLORS, SRCCOPY,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetSystemMetrics, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN,
        SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
    };
    // Virtual-screen metrics cover every monitor; no hardcoded coordinates.
    let vx = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
    let vy = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
    let vw = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) };
    let vh = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) };
    if vw <= 0 || vh <= 0 {
        return None;
    }
    unsafe {
        let screen = GetDC(std::ptr::null_mut()); // NULL = entire virtual screen
        if screen.is_null() {
            return None;
        }
        let mem = CreateCompatibleDC(screen);
        let bitmap = CreateCompatibleBitmap(screen, vw, vh);
        let old = SelectObject(mem, bitmap);
        let blitted = BitBlt(mem, 0, 0, vw, vh, screen, vx, vy, SRCCOPY);
        let mut info: BITMAPINFO = std::mem::zeroed();
        info.bmiHeader.biSize = std::mem::size_of::<BITMAPINFOHEADER>() as u32;
        info.bmiHeader.biWidth = vw;
        info.bmiHeader.biHeight = -vh; // negative = top-down rows
        info.bmiHeader.biPlanes = 1;
        info.bmiHeader.biBitCount = 32;
        info.bmiHeader.biCompression = BI_RGB;
        let mut bgra = vec![0u8; (vw as usize) * (vh as usize) * 4];
        let read = GetDIBits(
            mem, bitmap, 0, vh as u32,
            bgra.as_mut_ptr() as *mut _, &mut info, DIB_RGB_COLORS,
        );
        SelectObject(mem, old);
        DeleteObject(bitmap);
        DeleteDC(mem);
        ReleaseDC(std::ptr::null_mut(), screen);
        if blitted == 0 || read == 0 {
            return None;
        }
        let mut rgb = Vec::with_capacity(bgra.len() / 4 * 3);
        for px in bgra.chunks_exact(4) {
            rgb.push(px[2]); // BGRA -> RGB
            rgb.push(px[1]);
            rgb.push(px[0]);
        }
        Some((rgb, vw as u32, vh as u32))
    }
}

#[cfg(not(target_os = "windows"))]
fn capture_screen() -> Option<(Vec<u8>, u32, u32)> {
    None
}

#[cfg(target_os = "windows")]
fn screenshot_stamp() -> String {
    use windows_sys::Win32::Foundation::SYSTEMTIME;
    use windows_sys::Win32::System::SystemInformation::GetLocalTime;
    let mut time = SYSTEMTIME::default();
    unsafe { GetLocalTime(&mut time) };
    format!("{:04}{:02}{:02}-{:02}{:02}{:02}-{:03}",
            time.wYear, time.wMonth, time.wDay,
            time.wHour, time.wMinute, time.wSecond, time.wMilliseconds)
}

#[cfg(not(target_os = "windows"))]
fn screenshot_stamp() -> String {
    let millis = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis();
    format!("{}", millis)
}

/// Minimal loopback HTTP client for the local Python server. The server sends
/// Content-Length on every reply, so `Connection: close` + read-to-end is
/// enough; no HTTP dependency is pulled into the launcher.
fn http_exchange(port: u16, method: &str, route: &str, body: Option<&str>) -> Option<String> {
    use std::io::{Read, Write};
    let address = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&address, Duration::from_millis(900)).ok()?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(3)));
    let host = format!("127.0.0.1:{port}");
    let mut request = format!(
        "{method} {route} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nAccept: */*\r\n"
    );
    if let Some(payload) = body {
        // This is a native loopback client, not a browser: sending a fake
        // Origin made the server demand the page's CSRF token, which only
        // the HTML has. Omitting browser headers keeps the browser gate
        // intact while letting the shell call its own backend.
        request.push_str(&format!(
            "Content-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
            payload.len(), payload
        ));
    } else {
        request.push_str("\r\n");
    }
    stream.write_all(request.as_bytes()).ok()?;
    let mut response = Vec::new();
    stream.read_to_end(&mut response).ok()?;
    let text = String::from_utf8_lossy(&response);
    let status = text.lines().next()?;
    if !status.contains(" 200 ") && !status.contains(" 202 ") {
        return None;
    }
    let split = text.find("\r\n\r\n")? + 4;
    Some(text[split..].to_string())
}

/// Ask the running server what it can do instead of assuming a route exists.
/// Only a POST route whose own path mentions screenshot/capture/shot counts;
/// this repo's server has none, so callers fall back to the web message.
fn discover_shot_endpoint(port: u16) -> Option<String> {
    let doc = http_exchange(port, "GET", "/api/openapi.json", None)?;
    let bytes = doc.as_bytes();
    let mut cursor = 0usize;
    while cursor < bytes.len() {
        let relative = doc[cursor..].find("\"/")?;
        let start = cursor + relative + 1; // skip the opening quote
        let mut end = start;
        while end < bytes.len()
            && (bytes[end].is_ascii_alphanumeric() || b"/-_.{}".contains(&bytes[end]))
        {
            end += 1;
        }
        if end == start {
            cursor = start + 1;
            continue;
        }
        let path = &doc[start..end];
        let lower = path.to_ascii_lowercase();
        if lower.contains("screenshot") || lower.contains("capture") || lower.contains("shot") {
            let lookahead = (end + 320).min(doc.len());
            // OpenAPI is pretty-printed: `"post": {`, not `"post":{`.
            if doc[end..lookahead].replace(' ', "").contains("\"post\":{") {
                return Some(path.to_string());
            }
        }
        cursor = end;
    }
    None
}

/// Runs off the GUI thread. Always saves the PNG; indexing is attempted only
/// through a route the server advertises (or one the operator declared via
/// AUTOFIND_SHOT_INDEX_ENDPOINT). No route is fabricated.
fn screenshot_worker(port: u16, proxy: tao::event_loop::EventLoopProxy<UserEvent>) {
    let done = |path: String, indexed: bool| {
        let _ = proxy.send_event(UserEvent::ScreenshotSaved { path, indexed });
    };
    let (rgb, width, height) = match capture_screen() {
        Some(frame) => frame,
        None => {
            done(String::new(), false);
            return;
        }
    };
    let directory = home().join("screenshots");
    if fs::create_dir_all(&directory).is_err() {
        done(String::new(), false);
        return;
    }
    let file = directory.join(format!("screenshot-{}.png", screenshot_stamp()));
    if fs::write(&file, encode_png(&rgb, width, height)).is_err() {
        done(String::new(), false);
        return;
    }
    let absolute = file.to_string_lossy().into_owned();
    let route = env::var("AUTOFIND_SHOT_INDEX_ENDPOINT")
        .ok()
        .filter(|value| value.starts_with('/'))
        .or_else(|| discover_shot_endpoint(port));
    let indexed = match route {
        Some(path) => {
            let payload = format!("{{\"path\":\"{}\"}}", escape_js(&absolute));
            http_exchange(port, "POST", &path, Some(&payload)).is_some()
        }
        None => false,
    };
    done(absolute, indexed);
}

const INIT: &str = r#"
(function () {
  function send(message) {
    try { window.ipc.postMessage(message); } catch (error) {}
  }
  window.pywebview = {
    api: {
      hide: function () { send('hide'); },
      quit: function () { send('quit'); },
      set_close_mode: function (mode) { send(mode === 'window' ? 'window-mode' : 'launcher-mode'); },
      always_on_top: function () { send('always-on-top'); },
      onboarding_finish: function () {},
      onboarding_reopen: function () {}
    }
  };
  // No native title bar: the app's own header is the drag surface. Ignore
  // inputs/buttons so clicking the search field still puts the caret there.
  document.addEventListener('mousedown', function (event) {
    if (event.button !== 0) return;
    if (event.target.closest('button, a, input, textarea, select, label')) return;
    if (!event.target.closest('.hero-top, .pywebview-drag-region')) return;
    send('drag');
  }, true);
  window.dispatchEvent(new Event('pywebviewready'));
  // The page announces when it is usable. about:blank is only the splash;
  // the real document sends this after DOMContentLoaded. The shell turns it
  // into a timing mark so startup can be measured end to end instead of
  // guessed from WebView construction alone.
  if (location.href !== 'about:blank') {
    function ready() { send('page-ready'); }
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', ready, { once: true });
    } else {
      ready();
    }
  }
})();
"#;

// Painted on an about:blank WebView created on the first event-loop tick, so
// the window shows a branded surface while Python imports instead of an empty
// native frame. The guard keeps it from ever touching the real page: the
// initialization script runs again on navigation to the server.
const SPLASH_JS: &str = r#"
(function () {
  if (location.href !== 'about:blank') return;
  document.open();
  document.write('<!doctype html><html><head><meta charset="utf-8"><style>' +
    'html,body{margin:0;height:100%;background:#101114;color:#e8e8ea;' +
    'font-family:Segoe UI,system-ui,sans-serif}' +
    '.s{height:100%;display:flex;align-items:center;justify-content:center;' +
    'flex-direction:column;gap:16px}.b{font-size:18px;letter-spacing:.02em}' +
    '.p{width:132px;height:2px;background:#2a2c33;overflow:hidden;border-radius:2px}' +
    '.p i{display:block;width:38%;height:100%;background:#7d8cff;' +
    'animation:afslide 1.1s ease-in-out infinite}' +
    '@keyframes afslide{0%{transform:translateX(-100%)}' +
    '100%{transform:translateX(360%)}}' +
    '@media(prefers-reduced-motion:reduce){.p i{animation:none;width:100%}}' +
    '</style></head><body><div class="s"><div class="b">AutoFind</div>' +
    '<div class="p"><i></i></div></div></body></html>');
  document.close();
})();
"#;

fn home() -> PathBuf {
    if let Some(path) = env::var_os("AUTOFIND_HOME") {
        return PathBuf::from(path);
    }
    let base = env::var_os("USERPROFILE")
        .or_else(|| env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."));
    base.join(".autofind")
}

/// The tray icon must not depend on where the shell was launched from. The
/// thin launcher copies only the exe into ~/.autofind/bin, so none of the
/// relative `web/icon.ico` paths exist there: the icon came back `None`, the
/// tray was skipped, and every hotkey handler bailed out on `tray.is_some()`.
/// Embedding the 30 KB asset in the binary removes that whole class of bug.
fn tray_icon() -> Option<tray_icon::Icon> {
    if let Ok(path) = env::var("AUTOFIND_ICON") {
        if let Ok(icon) = tray_icon::Icon::from_path(&path, None) {
            return Some(icon);
        }
    }
    let home = home();
    if fs::create_dir_all(&home).is_ok() {
        let path = home.join("tray-icon.ico");
        if fs::write(&path, include_bytes!("../../web/icon.ico")).is_ok() {
            if let Ok(icon) = tray_icon::Icon::from_path(&path, None) {
                return Some(icon);
            }
        }
    }
    None
}

fn port() -> u16 {
    if let Ok(text) = env::var("AUTOFIND_PORT") {
        if let Ok(value) = text.trim().parse::<u16>() {
            if value > 0 {
                return value;
            }
        }
    }
    fs::read_to_string(home().join("app.port"))
        .ok()
        .and_then(|text| text.trim().parse::<u16>().ok())
        .filter(|port| *port > 0)
        .unwrap_or(DEFAULT_PORT)
}

fn listening(port: u16) -> bool {
    TcpStream::connect(("127.0.0.1", port)).is_ok()
}

/// Saved launcher state. Plain whitespace-separated text on purpose: no new
/// serialization dependency and the operator can edit the flags by hand.
///
/// `~/.autofind/window.txt`:
///   x y w h always_on_top start_minimized quiet
///
/// The first five fields are the original geometry record. The two flags are
/// optional for backwards compatibility: an older five-field file loads with
/// both flags off. `write_window_state` re-reads them before writing, so an
/// external edit to either flag survives the next collapse.
fn truthy(field: &str) -> bool {
    matches!(field.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

struct WindowState {
    rect: Rect4,
    always_on_top: bool,
    start_minimized: bool,
    quiet: bool,
}

fn read_window_state() -> WindowState {
    let text = fs::read_to_string(home().join("window.txt")).unwrap_or_default();
    let parts: Vec<&str> = text.split_whitespace().collect();
    if parts.len() >= 5 {
        if let (Ok(x), Ok(y), Ok(w), Ok(h)) = (
            parts[0].parse::<i32>(), parts[1].parse::<i32>(),
            parts[2].parse::<i32>(), parts[3].parse::<i32>(),
        ) {
            return WindowState {
                rect: (x, y, w.max(720), h.max(520)),
                always_on_top: parts[4] == "1",
                start_minimized: parts.get(5).map(|f| truthy(f)).unwrap_or(false),
                quiet: parts.get(6).map(|f| truthy(f)).unwrap_or(false),
            };
        }
    }
    WindowState {
        rect: (0, 0, 920, 720),
        always_on_top: false,
        start_minimized: false,
        quiet: false,
    }
}

fn write_window_state(rect: Rect4, always_on_top: bool) {
    // Preserve the two hand-editable flags instead of clobbering them with the
    // values captured at process start.
    let previous = read_window_state();
    let text = format!("{} {} {} {} {} {} {}",
                       rect.0, rect.1, rect.2, rect.3,
                       if always_on_top { 1 } else { 0 },
                       if previous.start_minimized { 1 } else { 0 },
                       if previous.quiet { 1 } else { 0 });
    let _ = fs::write(home().join("window.txt"), text);
}

/// Spawn the Python backend if the port is still dark.
///
/// Sources: `PYTHON` is an interpreter -> `-m core.server_cli serve`.
/// Frozen (PyInstaller): `AUTOFIND_FROZEN=1` and `PYTHON` is the app exe
/// itself -> `AutoFind.exe serve`, which run.py routes to the same CLI.
fn spawn_backend(port: u16) -> Option<Child> {
    let python = env::var_os("PYTHON")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("python"));
    let root = backend_root();
    let port_arg = port.to_string();
    let db_arg = env::var("AUTOFIND_DB").unwrap_or_default();
    let mut extra: Vec<String> = Vec::new();
    if !db_arg.is_empty() {
        extra.push("--db".into());
        extra.push(db_arg);
    }
    let child = if env::var_os("AUTOFIND_FROZEN").is_some() {
        // A one-file launcher's temp directory may already be gone by the
        // time this resident shell starts the backend. Never inherit it as
        // the child's working directory.
        let workdir = python.parent().unwrap_or_else(|| std::path::Path::new("."));
        // `--db` is a top-level parser option: argparse rejects it after the
        // `serve` subcommand, so a portable install with its own index never
        // started the backend at all.
        Command::new(&python)
            .current_dir(workdir)
            .args(&extra)
            .arg("serve")
            .args(["--no-browser", "--port", &port_arg])
            .spawn()
            .ok()?
    } else {
        Command::new(&python)
            .current_dir(root)
            .args(["-m", "core.server_cli", "serve"])
            .args(&extra)
            .args(["--no-browser", "--port", &port_arg])
            .spawn()
            .ok()?
    };
    let pid = child.id();
    // A diagnostic and a shutdown handle: the shell can outlive the backend
    // and the benchmark must not guess which python to stop.
    let _ = fs::write(home().join("backend.pid"), pid.to_string());
    Some(child)
}

/// A backend that dies mid-index must not leave the window pointing at a
/// dead port. The reason goes next to the indexer's own crash log.
fn log_backend_crash(message: &str) {
    let mut path = home();
    let _ = fs::create_dir_all(&path);
    path.push("index-crash.log");
    let line = format!(
        "epoch={} backend exited; {}\n",
        time_now_epoch(),
        message
    );
    use std::io::Write;
    if let Ok(mut out) = fs::OpenOptions::new().create(true).append(true).open(path) {
        let _ = out.write_all(line.as_bytes());
    }
}

fn time_now_epoch() -> u64 {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    // Epoch seconds need no timezone database and sort cleanly.
    secs
}

/// The directory that holds the `core` package: the working directory the
/// shell was started from, or - when it was launched from somewhere else,
/// e.g. a shortcut - the first ancestor of the exe that contains `core`.
fn backend_root() -> PathBuf {
    let cwd = env::current_dir().unwrap_or_default();
    if cwd.join("core").is_dir() {
        return cwd;
    }
    if let Ok(exe) = env::current_exe() {
        for ancestor in exe.ancestors().skip(1) {
            if ancestor.join("core").is_dir() {
                return ancestor.to_path_buf();
            }
        }
    }
    cwd
}

fn env_flag(name: &str) -> bool {
    env::var(name).ok().map(|v| matches!(v.to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")).unwrap_or(false)
}

/// Windows UI language without adding a locale crate: LANG in the environment
/// wins (the launcher sets it from the Python side), then the user's Windows
/// locale. Anything else gets the English notification.
fn locale_is_russian() -> bool {
    #[cfg(target_os = "windows")]
    {
        use windows_sys::Win32::Globalization::GetUserDefaultUILanguage;
        // LANGID: low byte = language, 0x19 = Russian.
        return (unsafe { GetUserDefaultUILanguage() } & 0xff) == 0x19;
    }
    #[cfg(not(target_os = "windows"))]
    {
        false
    }
}

/// The shell's own strings — the tray menu and the "still in the tray" card —
/// follow `AUTOFIND_LANG` when the launcher set it and the system UI language
/// otherwise. The web UI decides for itself; this is only the native chrome.
fn ui_is_russian() -> bool {
    let lang = env::var("AUTOFIND_LANG").unwrap_or_default();
    if lang.is_empty() {
        return locale_is_russian();
    }
    lang.eq_ignore_ascii_case("ru")
}

// The four global actions the native shell owns. The first chord is the
// configured one; the second is a free fallback used when Windows or another
// app already owns the configured chord. No binding fails silently.
const NATIVE_HOTKEY_ACTIONS: [(&str, &str, &str); 4] = [
    ("toggle", "ctrl+alt+space", "ctrl+alt+shift+space"),
    ("palette", "ctrl+alt+p", "ctrl+alt+shift+p"),
    ("screenshot", "ctrl+alt+s", "ctrl+alt+shift+s"),
    ("always_on_top", "ctrl+alt+t", "ctrl+alt+shift+t"),
];

struct HotkeyStatusRow {
    action: &'static str,
    chord: String,
    status: &'static str,
    effective: String,
    reason: String,
}

/// Minimal reader for the flat JSON the Python side writes. A chord is one
/// quoted string in an array; this avoids pulling a JSON crate into a shell
/// that must start in tens of milliseconds.
fn configured_chord(text: &str, action: &str) -> Option<String> {
    let key = format!("\"{}\"", action);
    let start = text.find(&key)? + key.len();
    let rest = &text[start..];
    let colon = rest.find(':')?;
    let rest = &rest[colon + 1..];
    let bracket = rest.find('[')?;
    let rest = &rest[bracket + 1..];
    // An explicit empty list disables the action. None instead means an
    // absent setting, so only that case should select the default binding.
    if rest.trim_start().starts_with(']') {
        return Some(String::new());
    }
    let quote = rest.find('"')?;
    let rest = &rest[quote + 1..];
    let end = rest.find('"')?;
    Some(rest[..end].to_string())
}

fn json_quote(value: &str) -> String {
    let mut out = String::with_capacity(value.len() + 2);
    out.push('"');
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            _ => out.push(ch),
        }
    }
    out.push('"');
    out
}

fn write_hotkey_status(rows: &[HotkeyStatusRow]) {
    let mut out = String::from("{");
    for (index, row) in rows.iter().enumerate() {
        if index > 0 {
            out.push(',');
        }
        out.push_str(&format!(
            "{}:{{\"chord\":{},\"status\":{},\"effective\":{},\"reason\":{}}}",
            json_quote(row.action),
            json_quote(&row.chord),
            json_quote(row.status),
            json_quote(&row.effective),
            json_quote(&row.reason),
        ));
    }
    out.push('}');
    let _ = fs::write(home().join("hotkey-status.json"), out);
}

/// Register every native binding from `hotkeys.json`, falling back to a free
/// chord when the configured one is already taken. Returns only registered
/// bindings in NATIVE_HOTKEY_ACTIONS order, so disabled/failed ones cannot fire.
fn register_native_hotkeys(
    manager: Option<&GlobalHotKeyManager>,
    text: &str,
    no_hotkey: bool,
    toggle_override: Option<String>,
) -> [Option<HotKey>; 4] {
    let mut chosen = Vec::with_capacity(4);
    let mut rows = Vec::with_capacity(4);
    for (action, default_chord, fallback_chord) in NATIVE_HOTKEY_ACTIONS {
        let mut configured = configured_chord(text, action).unwrap_or_else(|| default_chord.to_string());
        if action == "toggle" {
            if let Some(ref override_chord) = toggle_override {
                configured = override_chord.clone();
            }
        }
        let mut active = None;
        let mut status = "disabled";
        let mut effective = String::new();
        let mut reason = String::new();
        if !no_hotkey && !configured.is_empty() {
            if let Some(manager) = manager {
                if let Some(hotkey) = parse_hotkey(&configured) {
                    match manager.register(hotkey) {
                        Ok(()) => {
                            status = "ok";
                            effective = configured.clone();
                            active = Some(hotkey);
                        }
                        Err(HotkeyError::AlreadyRegistered(_)) => {
                            status = "busy";
                            reason = "already registered".to_string();
                            if let Some(fallback) = parse_hotkey(fallback_chord) {
                                if manager.register(fallback).is_ok() {
                                    status = "fallback";
                                    effective = fallback_chord.to_string();
                                    active = Some(fallback);
                                }
                            }
                        }
                        Err(error) => {
                            status = "invalid";
                            reason = error.to_string();
                        }
                    }
                } else {
                    status = "invalid";
                    reason = "unsupported shortcut".to_string();
                }
            }
        }
        rows.push(HotkeyStatusRow {
            action,
            chord: configured,
            status,
            effective,
            reason,
        });
        chosen.push(active);
    }
    write_hotkey_status(&rows);
    [
        chosen[0],
        chosen[1],
        chosen[2],
        chosen[3],
    ]
}

/// Parse the same `ctrl+alt+space` chords the Python side writes to hotkeys.json.
fn parse_hotkey(value: &str) -> Option<HotKey> {
    let mut mods = Modifiers::empty();
    let mut key = None;
    for part in value.split('+') {
        match part.trim().to_ascii_lowercase().as_str() {
            "ctrl" | "control" => mods |= Modifiers::CONTROL,
            "alt" | "option" => mods |= Modifiers::ALT,
            "shift" => mods |= Modifiers::SHIFT,
            "meta" | "win" | "cmd" => mods |= Modifiers::META,
            other => {
                if key.is_some() { return None; }
                let code = match other {
                    "space" => Some(Code::Space),
                    "enter" | "return" => Some(Code::Enter),
                    "escape" | "esc" => Some(Code::Escape),
                    "tab" => Some(Code::Tab),
                    "a" => Some(Code::KeyA), "b" => Some(Code::KeyB), "c" => Some(Code::KeyC),
                    "d" => Some(Code::KeyD), "e" => Some(Code::KeyE), "f" => Some(Code::KeyF),
                    "g" => Some(Code::KeyG), "h" => Some(Code::KeyH), "i" => Some(Code::KeyI),
                    "j" => Some(Code::KeyJ), "k" => Some(Code::KeyK), "l" => Some(Code::KeyL),
                    "m" => Some(Code::KeyM), "n" => Some(Code::KeyN), "o" => Some(Code::KeyO),
                    "p" => Some(Code::KeyP), "q" => Some(Code::KeyQ), "r" => Some(Code::KeyR),
                    "s" => Some(Code::KeyS), "t" => Some(Code::KeyT), "u" => Some(Code::KeyU),
                    "v" => Some(Code::KeyV), "w" => Some(Code::KeyW), "x" => Some(Code::KeyX),
                    "y" => Some(Code::KeyY), "z" => Some(Code::KeyZ),
                    _ => None,
                };
                if code.is_none() { return None; }
                key = code;
            }
        }
    }
    key.map(|code| HotKey::new(Some(mods), code))
}

/// Build the main document on the UI thread, either as the startup splash or
/// directly from the ready backend. A hidden lazy-start shell owns no WebView.
fn build_main_webview(
    window: &tao::window::Window,
    proxy: &tao::event_loop::EventLoopProxy<UserEvent>,
    port: u16,
    url: &str,
    splash: bool,
) -> Option<wry::WebView> {
    let ipc_proxy = proxy.clone();
    let allowed_origin = format!("http://127.0.0.1:{port}/");
    let mut builder = WebViewBuilder::new()
        .with_url(if splash { "about:blank" } else { url })
        // Never allow an indexed document to navigate the trusted IPC bridge
        // to an external origin.
        .with_navigation_handler(move |target: String| {
            target == "about:blank" || target.starts_with(&allowed_origin)
        })
        .with_initialization_script(INIT)
        .with_ipc_handler(move |request: wry::http::Request<String>| {
            let event = match request.body().as_str() {
                "hide" => UserEvent::Hide,
                "quit" => UserEvent::Quit,
                "window-mode" => UserEvent::CloseMode(true),
                "launcher-mode" => UserEvent::CloseMode(false),
                "drag" => UserEvent::Drag,
                "always-on-top" => UserEvent::AlwaysOnTop,
                "page-ready" => UserEvent::Ready,
                _ => return,
            };
            let _ = ipc_proxy.send_event(event);
        });
    if splash {
        builder = builder.with_initialization_script(SPLASH_JS);
    }
    #[cfg(any(target_os = "windows", target_os = "macos", target_os = "ios", target_os = "android"))]
    {
        builder.build(window).ok()
    }
    #[cfg(not(any(target_os = "windows", target_os = "macos", target_os = "ios", target_os = "android")))]
    {
        use tao::platform::unix::WindowExtUnix;
        use wry::WebViewBuilderExtUnix;
        window.default_vbox().and_then(|vbox| builder.build_gtk(vbox).ok())
    }
}

fn main() -> wry::Result<()> {
    let debug = env::var_os("AUTOFIND_SHELL_DEBUG").is_some();
    if debug {
        eprintln!(
            "[shell] main-enter epoch_ms={}",
            SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_millis()
        );
    }
    let t0 = Instant::now();
    let mark = move |label: &str, t0: Instant| {
        if debug {
            eprintln!("[shell] {} {:.1} ms", label, t0.elapsed().as_secs_f64() * 1000.0);
        }
    };
    mark("start", t0);
    let port = port();
    // The minimal menu is the default face of the app; the classic view stays
    // reachable from it ("Классический вид"). The setup screen decides for
    // itself whether to show the first-run flow.
    let url = format!("http://127.0.0.1:{port}/minimal.html");

    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    mark("event-loop", t0);
    let state = read_window_state();
    let scale = event_loop.primary_monitor().map(|m| m.scale_factor()).unwrap_or(1.0);
    // A saved rect from an unplugged monitor must not strand the window off
    // screen. In that case only, re-centre it on the display under the cursor.
    let mut initial_rect = state.rect;
    if !rect_is_onscreen(event_loop.available_monitors(), initial_rect) {
        if let Some(monitor) = monitor_at_cursor(event_loop.available_monitors()) {
            let (mx, my, mw, mh) = monitor_geometry(Some(monitor));
            initial_rect = (
                (mx + (mw - initial_rect.2) / 2).max(mx + 8),
                (my + (mh - initial_rect.3) / 2).max(my + 8),
                initial_rect.2.min(mw.saturating_sub(16)),
                initial_rect.3.min(mh.saturating_sub(16)),
            );
        }
    }
    let (sx, sy, sw, sh) = initial_rect;
    let start_hidden = env_flag("AUTOFIND_HIDDEN");
    // Opt-in Windows idle profile: the native tray and backend are useful
    // before the rich window is requested. Never delay a visible launch.
    let lazy_hidden = cfg!(target_os = "windows") && env_flag("AUTOFIND_LAZY_WEBVIEW");
    let windowed = env_flag("AUTOFIND_WINDOWED");
    let window = WindowBuilder::new()
        .with_title("AutoFind")
        // The web UI already draws its own window controls; the native frame
        // only adds a second title bar on top of the app. `--windowed` opts
        // back into the native frame.
        .with_decorations(windowed)
        .with_resizable(true)
        .with_always_on_top(state.always_on_top)
        .with_inner_size(LogicalSize::new(sw as f64 / scale, sh as f64 / scale))
        .with_min_inner_size(LogicalSize::new(720.0, 560.0))
        // start_minimized is honoured at startup: built hidden, so tao never
        // paints a frame on the wrong monitor before the tray takes over.
        .with_visible(!state.start_minimized && !start_hidden)
        .build(&event_loop)
        .expect("create window");
    #[cfg(target_os = "windows")]
    {
        native::place(window.hwnd() as native::Hwnd, sx, sy, sw, sh);
        native::set_topmost(window.hwnd() as native::Hwnd, state.always_on_top);
    }
    #[cfg(target_os = "windows")]
    {
        use tao::platform::windows::WindowExtWindows;
        const GWL_STYLE: i32 = -16;
        const WS_CAPTION: i32 = 0x00C0_0000;
        // SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED
        const SWP_FRAME: u32 = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020;
        let hwnd = window.hwnd() as native::Hwnd;
        unsafe {
            let style = native::GetWindowLongW(hwnd, GWL_STYLE);
            native::SetWindowLongW(hwnd, GWL_STYLE, style & !WS_CAPTION);
            native::SetWindowPos(hwnd, std::ptr::null_mut(), 0, 0, 0, 0, SWP_FRAME);
        }
    }
    mark("window-built", t0);
    let debug = debug; // plain copy: the run closure below moves it

    let proxy = event_loop.create_proxy();

    // Global hotkeys: the manager must be created on the event-loop thread.
    // All four bindings come from hotkeys.json (saved by /api/hotkeys), with
    // the old CLI --hotkey still overriding only the show/hide chord.
    let hotkeys_manager = GlobalHotKeyManager::new().ok();
    let hotkeys_text = fs::read_to_string(home().join("hotkeys.json")).unwrap_or_default();
    let [hotkey_toggle, hotkey_palette, hotkey_shot, hotkey_top] = register_native_hotkeys(
        hotkeys_manager.as_ref(),
        &hotkeys_text,
        env_flag("AUTOFIND_NO_HOTKEY"),
        env::var("AUTOFIND_HOTKEY").ok(),
    );
    let hotkey_proxy = proxy.clone();
    let toggle_id = hotkey_toggle.map(|key| key.id());
    let palette_id = hotkey_palette.map(|key| key.id());
    let shot_id = hotkey_shot.map(|key| key.id());
    let top_id = hotkey_top.map(|key| key.id());
    GlobalHotKeyEvent::set_event_handler(Some(move |event: global_hotkey::GlobalHotKeyEvent| {
        if event.state != HotKeyState::Pressed {
            return;
        }
        let message = if Some(event.id) == toggle_id {
            UserEvent::HotkeyToggle
        } else if Some(event.id) == palette_id {
            UserEvent::HotkeyPalette
        } else if Some(event.id) == shot_id {
            UserEvent::Screenshot
        } else if Some(event.id) == top_id {
            UserEvent::AlwaysOnTop
        } else {
            return;
        };
        let _ = hotkey_proxy.send_event(message);
    }));

    // Tray icon with a menu, like the old Python app. A left click raises the
    // window; right click opens the menu with an explicit quit entry so the app
    // can be closed without hunting for the tiny ✕ in the corner.
    let russian = ui_is_russian();
    let (show_text, hide_text, quit_text) = if russian {
        ("Открыть приложение", "Свернуть", "Выход")
    } else {
        ("Open AutoFind", "Minimize to tray", "Quit")
    };
    let menu = Menu::new();
    let show_item = MenuItem::with_id("show", show_text, true, None);
    let hide_item = MenuItem::with_id("hide", hide_text, true, None);
    let quit_item = MenuItem::with_id("quit", quit_text, true, None);
    for item in [&show_item as &dyn muda::IsMenuItem, &hide_item, &quit_item] {
        let _ = menu.append(item);
    }
    let tray_proxy = proxy.clone();
    TrayIconEvent::set_event_handler(Some(move |event| {
        let _ = tray_proxy.send_event(UserEvent::Tray(event));
    }));
    let menu_proxy = proxy.clone();
    MenuEvent::set_event_handler(Some(move |event| {
        let _ = menu_proxy.send_event(UserEvent::Menu(event));
    }));
    let icon = tray_icon();
    // One icon only, addressed by a stable GUID so the balloon notification
    // can find it. `event_loop.run` never returns, so keeping it in the
    // closure keeps it alive for the whole process. --no-tray skips it; then
    // closing the window exits instead of hiding into a tray that is not there.
    let tray: Option<tray_icon::TrayIcon> = if env_flag("AUTOFIND_NO_TRAY") {
        None
    } else {
        icon.and_then(|icon| {
            TrayIconBuilder::new()
                .with_id("autofind-tray")
                .with_guid(TRAY_GUID)
                .with_icon(icon)
                .with_menu(Box::new(menu))
                .with_tooltip("AutoFind")
                .build()
                .ok()
        })
    };
    if tray.is_some() && debug {
        eprintln!("[shell] tray ready {:.1} ms", t0.elapsed().as_secs_f64() * 1000.0);
    }

    // Stay resident like the kensaku tray app: a second launch only writes a
    // flag, and the existing window reappears in tens of milliseconds.
    let _ = fs::write(home().join("shell.pid"), std::process::id().to_string());
    let flag = home().join("shell-show.flag");
    let show_proxy = proxy.clone();
    thread::spawn(move || loop {
        if flag.exists() {
            let _ = fs::remove_file(&flag);
            let _ = show_proxy.send_event(UserEvent::Show);
        }
        thread::sleep(Duration::from_millis(40));
    });

    // Backend on a worker thread: the window above is already visible while
    // the interpreter spins up. As soon as the port answers (it may already
    // be listening — the resident-server case) the loop builds the WebView.
    // The same thread also supervises a backend that dies mid-index: a hard
    // MSVCP140.dll fault kills the whole Python process, not just a worker,
    // so the in-indexer restart cannot help there.
    let shutting_down = Arc::new(AtomicBool::new(false));
    let backend_child: Arc<Mutex<Option<Child>>> = Arc::new(Mutex::new(None));
    let shutdown_thread = shutting_down.clone();
    let child_slot = backend_child.clone();
    let backend_proxy = proxy.clone();
    thread::spawn(move || {
        if !listening(port) {
            if debug {
                eprintln!("[shell] backend-spawning {:.1} ms", t0.elapsed().as_secs_f64() * 1000.0);
            }
            if let Ok(mut slot) = child_slot.lock() {
                *slot = spawn_backend(port);
            }
            if debug {
                eprintln!("[shell] backend-spawned {:.1} ms", t0.elapsed().as_secs_f64() * 1000.0);
            }
        }
        let deadline = Instant::now() + Duration::from_secs(15);
        while Instant::now() < deadline && !listening(port) {
            thread::sleep(Duration::from_millis(50));
        }
        if debug {
            eprintln!("[shell] backend-listening {:.1} ms", t0.elapsed().as_secs_f64() * 1000.0);
        }
        let _ = backend_proxy.send_event(UserEvent::BackendUp);
        if debug {
            eprintln!("[shell] backend-event-sent {:.1} ms", t0.elapsed().as_secs_f64() * 1000.0);
        }

        let mut restarts = 0;
        loop {
            if shutdown_thread.load(Ordering::Relaxed) {
                if let Ok(mut slot) = child_slot.lock() {
                    if let Some(process) = slot.as_mut() {
                        let _ = process.kill();
                    }
                    *slot = None;
                }
                break;
            }
            let exited = match child_slot.lock() {
                Ok(mut slot) => match slot.as_mut() {
                    Some(process) => match process.try_wait() {
                        Ok(Some(status)) => Some(status),
                        _ => None,
                    },
                    None => None,
                },
                Err(_) => None,
            };
            if let Some(status) = exited {
                let reason = status.code()
                    .map(|code| format!("exit code {code}"))
                    .unwrap_or_else(|| "terminated by signal".to_string());
                log_backend_crash(&reason);
                if debug {
                    eprintln!("[shell] backend-died {:.1} ms: {reason}", t0.elapsed().as_secs_f64() * 1000.0);
                }
                restarts += 1;
                if restarts > 2 || shutdown_thread.load(Ordering::Relaxed) {
                    break;
                }
                if let Ok(mut slot) = child_slot.lock() {
                    *slot = None;
                }
                // The port may stay warm for a moment after a crash; wait for
                // it to close so the replacement can bind the same address.
                let close_deadline = Instant::now() + Duration::from_secs(5);
                while listening(port) && Instant::now() < close_deadline {
                    thread::sleep(Duration::from_millis(50));
                }
                let replacement = spawn_backend(port);
                if let Ok(mut slot) = child_slot.lock() {
                    *slot = replacement;
                }
                let up_deadline = Instant::now() + Duration::from_secs(15);
                while Instant::now() < up_deadline && !listening(port) {
                    thread::sleep(Duration::from_millis(50));
                }
                // Reload the page: the old document saw the dead server.
                let _ = backend_proxy.send_event(UserEvent::BackendUp);
                if debug {
                    eprintln!("[shell] backend-restarted {restarts} {:.1} ms", t0.elapsed().as_secs_f64() * 1000.0);
                }
            }
            thread::sleep(Duration::from_millis(200));
        }
    });
    let shutdown_for_loop = shutting_down.clone();
    let child_for_loop = backend_child.clone();

    let mut _webview: Option<wry::WebView> = None;
    #[cfg(target_os = "windows")]
    let memory_policy = window_memory::WindowMemory::from_env(debug);
    let mut backend_ready = false;
    let _hotkeys_manager = hotkeys_manager; // registered hotkeys live for the process
    let mut palette_mode = false;
    let mut quit_on_close = false;
    let mut always_on_top = state.always_on_top;
    let quiet = state.quiet;
    #[cfg(target_os = "windows")]
    let hwnd = window.hwnd() as native::Hwnd;
    #[cfg(target_os = "windows")]
    let mut saved_rect: Rect4 = native::window_rect(hwnd).unwrap_or((0, 0, 920, 720));
    #[cfg(target_os = "windows")]
    let mut animation: Option<WindowAnimation> = None;
    #[cfg(not(target_os = "windows"))]
    let mut animation: Option<WindowAnimation> = None;
    // Lazily created on collapse. The experimental release flag affects only
    // the auxiliary notification controller, never the main document.
    #[cfg(target_os = "windows")]
    let mut notify = TrayNotification::new(env_flag("AUTOFIND_RELEASE_NOTIFY_WEBVIEW"), debug);

    event_loop.run(move |event, target, control_flow| {
        *control_flow = ControlFlow::Wait;
        // A current popup's Open button follows the normal Show path in
        // the SAME dispatch, not a second queued event that could run after
        // a newer collapse or another notification's Open message.
        #[cfg(target_os = "windows")]
        let event = match event {
            Event::UserEvent(UserEvent::NotifyIpc(instance, NotifyMessage::Open(generation))) => {
                if !notify.lifecycle.accepts_ipc(instance, generation) {
                    return;
                }
                Event::UserEvent(UserEvent::Show)
            }
            event => event,
        };
        match event {
            Event::NewEvents(StartCause::Init) => {
                mark("init-enter", t0);
                // Keep the eager splash for visible launches. An opted-in
                // hidden native shell does not pay any WebView2 process cost.
                if _webview.is_none() && (!lazy_hidden || window.is_visible()) {
                    _webview = build_main_webview(&window, &proxy, port, &url, true);
                    mark("splash", t0);
                }
            }
            Event::UserEvent(UserEvent::Ready) => {
                mark("page-ready", t0);
            }
            Event::UserEvent(UserEvent::BackendUp) => {
                backend_ready = true;
                if debug {
                    eprintln!("[shell] backend-up {:.1} ms", t0.elapsed().as_secs_f64() * 1000.0);
                }
                if let Some(web) = _webview.as_ref() {
                    #[cfg(target_os = "windows")]
                    memory_policy.wake(Some(web), false);
                    // The splash was already created while Python imported.
                    let _ = web.load_url(&url);
                    mark("navigate", t0);
                } else if !lazy_hidden || window.is_visible() {
                    _webview = build_main_webview(&window, &proxy, port, &url, false);
                }
            }
            Event::UserEvent(UserEvent::Drag) => {
                let _ = window.drag_window();
            }
            Event::UserEvent(UserEvent::AlwaysOnTop) => {
                if env::var_os("AUTOFIND_SHELL_DEBUG").is_some() {
                    eprintln!("[shell] always-on-top event, current={always_on_top}");
                }
                always_on_top = !always_on_top;
                #[cfg(target_os = "windows")]
                {
                    native::set_topmost(hwnd, always_on_top);
                }
                #[cfg(not(target_os = "windows"))]
                window.set_always_on_top(always_on_top);
                write_window_state(saved_rect, always_on_top);
            }
            Event::UserEvent(UserEvent::HotkeyToggle) => {
                // A global hotkey must work even if the tray icon could not be
                // created: the animation accepts a missing tray rect and falls
                // back to the centre of the saved window.
                #[cfg(target_os = "windows")]
                if animation.is_none() {
                    if window.is_visible() {
                        let rect = tray.as_ref().and_then(|t| t.rect());
                        animation = collapse_animation(hwnd, rect, &mut saved_rect, palette_mode, &proxy);
                    } else {
                        notify.dismiss();
                        palette_mode = false;
                        if lazy_hidden && _webview.is_none() {
                            _webview = build_main_webview(&window, &proxy, port, &url, !backend_ready);
                            mark("lazy-webview", t0);
                        }
                        let rect = tray.as_ref().and_then(|t| t.rect());
                        memory_policy.wake(_webview.as_ref(), true);
                        animation = Some(restore_animation(hwnd, saved_rect, rect, &proxy));
                        window.set_visible(true);
                    }
                }
            }
            Event::UserEvent(UserEvent::HotkeyPalette) => {
                #[cfg(target_os = "windows")]
                if animation.is_none() {
                    notify.dismiss();
                    // The palette belongs to the display under the cursor,
                    // not the display that last held the main window.
                    let target = palette_rect(monitor_at_cursor(target.available_monitors())
                        .or_else(|| window.current_monitor()));
                    if palette_mode && window.is_visible() {
                        palette_mode = false;
                        let from = native::window_rect(hwnd).unwrap_or(target);
                        native::enable_alpha(hwnd);
                        native::alpha(hwnd, 255);
                        animation = Some(start_animation(
                            AnimKind::Restore, from, saved_rect, saved_rect, false, &proxy,
                        ));
                    } else {
                        palette_mode = true;
                        if window.is_visible() {
                            let from = native::window_rect(hwnd).unwrap_or(saved_rect);
                            // The user may have moved or resized the full window
                            // since startup. Save that geometry before shrinking.
                            saved_rect = from;
                            native::enable_alpha(hwnd);
                            native::alpha(hwnd, 255);
                            animation = Some(start_animation(
                                AnimKind::Restore, from, target, target, false, &proxy,
                            ));
                        } else {
                            if lazy_hidden && _webview.is_none() {
                                _webview = build_main_webview(&window, &proxy, port, &url, !backend_ready);
                                mark("lazy-webview", t0);
                            }
                            let rect = tray.as_ref().and_then(|t| t.rect());
                            memory_policy.wake(_webview.as_ref(), true);
                            animation = Some(restore_animation(hwnd, target, rect, &proxy));
                            window.set_visible(true);
                        }
                    }
                }
            }
            Event::UserEvent(UserEvent::Screenshot) => {
                // Capture, PNG-encode and the loopback HTTP probe all block;
                // none of them may stall the event loop.
                let shot_proxy = proxy.clone();
                let shot_port = port;
                thread::spawn(move || screenshot_worker(shot_port, shot_proxy));
            }
            Event::UserEvent(UserEvent::ScreenshotSaved { path, indexed }) => {
                if let Some(web) = _webview.as_ref() {
                    // Preserve the screenshot fallback indexing script, even
                    // when the user has not reopened a parked window.
                    #[cfg(target_os = "windows")]
                    memory_policy.wake(Some(web), false);
                    let escaped = escape_js(&path);
                    let script = format!(
                        "window.__autofindLastScreenshot = {{ path: \"{escaped}\", indexed: {indexed} }}; \
                         window.dispatchEvent(new CustomEvent('autofind:screenshot', \
                         {{ detail: {{ path: \"{escaped}\", indexed: {indexed} }} }}));"
                    );
                    let _ = web.evaluate_script(&script);
                }
            }
            Event::UserEvent(UserEvent::NotifyIpc(instance, NotifyMessage::Ready)) => {
                #[cfg(target_os = "windows")]
                {
                    let action = notify.lifecycle.ready(instance);
                    if !notify.apply(action, &proxy) {
                        notify_balloon(tray.as_ref());
                    }
                }
            }
            Event::UserEvent(UserEvent::NotifyIpc(instance, NotifyMessage::Close(generation))) => {
                #[cfg(target_os = "windows")]
                if notify.lifecycle.accepts_ipc(instance, generation) {
                    notify.dismiss();
                }
            }
            Event::UserEvent(UserEvent::NotifyTimer(generation, timer)) => {
                #[cfg(target_os = "windows")]
                {
                    let action = notify.lifecycle.timer(generation, timer);
                    if !notify.apply(action, &proxy) {
                        notify_balloon(tray.as_ref());
                    }
                }
            }
            Event::UserEvent(UserEvent::Tick) => {
                #[cfg(target_os = "windows")]
                if let Some(anim) = animation.as_ref() {
                    if animation_frame(hwnd, anim) {
                        let finished = *anim;
                        animation = None;
                        if finished.kind == AnimKind::Collapse {
                            window.set_visible(false);
                            memory_policy.park(_webview.as_ref());
                            native::alpha(hwnd, 255);
                            native::place(hwnd, finished.restore.0, finished.restore.1,
                                          finished.restore.2, finished.restore.3);
                            write_window_state(finished.restore, always_on_top);
                            // Quiet mode suppresses both the custom card and
                            // the native balloon fallback.
                            #[cfg(target_os = "windows")]
                            if !quiet {
                                let icon = tray.as_ref().and_then(|t| t.rect());
                                let monitor = monitor_at_cursor(target.available_monitors())
                                    .or_else(|| window.current_monitor());
                                let (x, y) = notify_position(icon, monitor);
                                if !notify.start(target, &proxy, (x, y)) {
                                    notify_balloon(tray.as_ref());
                                }
                            }
                            #[cfg(target_os = "windows")]
                            if quiet {
                                notify.dismiss();
                            }
                        } else {
                            window.set_visible(true);
                            native::alpha(hwnd, 255);
                            window.set_focus();
                            if palette_mode {
                                if let Some(web) = _webview.as_ref() {
                                    let _ = web.evaluate_script(
                                        "document.getElementById('q') && document.getElementById('q').focus()",
                                    );
                                }
                            }
                            if finished.was_maximized {
                                unsafe { native::ShowWindow(hwnd, native::SW_MAXIMIZE) };
                            }
                        }
                    }
                }
                #[cfg(not(target_os = "windows"))]
                { animation = None; }
            }
            Event::UserEvent(UserEvent::Hide) => {
                #[cfg(target_os = "windows")]
                {
                    let rect = tray.as_ref().and_then(|t| t.rect());
                    animation = hide_animation(
                        hwnd, rect, &mut saved_rect, palette_mode, animation, &proxy,
                    );
                }
            }
            Event::UserEvent(UserEvent::Show)
            | Event::UserEvent(UserEvent::Tray(TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Down,
                ..
            })) | Event::UserEvent(UserEvent::Tray(TrayIconEvent::DoubleClick {
                button: MouseButton::Left,
                ..
            })) => {
                #[cfg(target_os = "windows")]
                {
                    notify.dismiss();
                    if lazy_hidden && _webview.is_none() {
                        _webview = build_main_webview(&window, &proxy, port, &url, !backend_ready);
                        mark("lazy-webview", t0);
                    }
                    memory_policy.wake(_webview.as_ref(), true);
                    match plan_show(animation, window.is_visible(), palette_mode, saved_rect) {
                        ShowAction::Wait => {}
                        ShowAction::Focus => {
                            if window.is_minimized() {
                                window.set_minimized(false);
                            }
                            window.set_focus();
                        }
                        ShowAction::AnimateRestore => {
                            palette_mode = false;
                            let rect = tray.as_ref().and_then(|t| t.rect());
                            animation = Some(restore_animation(hwnd, saved_rect, rect, &proxy));
                            window.set_visible(true);
                        }
                        ShowAction::ExpandNow(rect, maximized) => {
                            // Drop the interrupted animation so its pending
                            // Tick messages cannot hide or shrink the window.
                            animation = None;
                            palette_mode = false;
                            saved_rect = rect;
                            window.set_visible(true);
                            if window.is_minimized() {
                                window.set_minimized(false);
                            }
                            native::place(hwnd, rect.0, rect.1, rect.2, rect.3);
                            native::alpha(hwnd, 255);
                            if maximized {
                                unsafe { native::ShowWindow(hwnd, native::SW_MAXIMIZE) };
                            }
                            window.set_focus();
                        }
                    }
                }
                #[cfg(not(target_os = "windows"))]
                { window.set_visible(true); window.set_focus(); }
            }
            Event::UserEvent(UserEvent::Menu(event)) => match event.id.as_ref() {
                "quit" => {
                    #[cfg(target_os = "windows")]
                    notify.dispose();
                    *control_flow = ControlFlow::Exit;
                }
                "hide" => {
                    #[cfg(target_os = "windows")]
                    {
                        let rect = tray.as_ref().and_then(|t| t.rect());
                        animation = hide_animation(
                            hwnd, rect, &mut saved_rect, palette_mode, animation, &proxy,
                        );
                    }
                }
                "show" => {
                    let _ = proxy.send_event(UserEvent::Show);
                }
                _ => {}
            },
            Event::UserEvent(UserEvent::Quit) => {
                #[cfg(target_os = "windows")]
                notify.dispose();
                *control_flow = ControlFlow::Exit;
            }
            Event::UserEvent(UserEvent::CloseMode(quit)) => quit_on_close = quit,
            Event::WindowEvent {
                window_id,
                event: WindowEvent::CloseRequested,
                ..
            } => {
                // A notification's native close must not minimize or quit the
                // main application. Unknown/stale window IDs are ignored.
                if window_id != window.id() {
                    #[cfg(target_os = "windows")]
                    if notify.owns_window(window_id) {
                        notify.dismiss();
                    }
                    return;
                }
                // System close (Alt+F4 or native X) follows the same selected
                // mode as the web window chrome. Launcher mode remains resident;
                // explicit Window mode and AUTOFIND_NO_TRAY exit.
                #[cfg(target_os = "windows")]
                if should_hide_on_close(quit_on_close, env_flag("AUTOFIND_NO_TRAY")) {
                    let rect = tray.as_ref().and_then(|t| t.rect());
                    animation = hide_animation(
                        hwnd, rect, &mut saved_rect, palette_mode, animation, &proxy,
                    );
                    return;
                }
                #[cfg(not(target_os = "windows"))]
                { let _ = &tray; }
                #[cfg(target_os = "windows")]
                notify.dispose();
                *control_flow = ControlFlow::Exit;
            }
            Event::LoopDestroyed => {
                #[cfg(target_os = "windows")]
                notify.dispose();
                // `event_loop.run` never returns, so this is the only place
                // that can stop the supervisor and release the port.
                shutdown_for_loop.store(true, Ordering::Relaxed);
                if let Ok(mut slot) = child_for_loop.lock() {
                    if let Some(process) = slot.as_mut() {
                        let _ = process.kill();
                    }
                    *slot = None;
                }
                let _ = fs::remove_file(home().join("backend.pid"));
            }
            _ => {}
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;
    static ENV_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn native_close_respects_configured_mode() {
        assert!(should_hide_on_close(false, false));
        assert!(!should_hide_on_close(true, false));
        assert!(!should_hide_on_close(false, true));
    }

    #[test]
    fn second_launch_during_collapse_restores_full_window() {
        let saved = (10, 20, 920, 720);
        let animation = WindowAnimation {
            kind: AnimKind::Collapse,
            started: Instant::now(),
            duration_ms: COLLAPSE_MS,
            from: saved,
            to: (0, 0, 24, 24),
            restore: saved,
            was_maximized: true,
        };
        assert_eq!(plan_show(Some(animation), true, false, saved), ShowAction::ExpandNow(saved, true));
    }

    #[test]
    fn showing_visible_palette_expands_to_saved_geometry() {
        let saved = (10, 20, 920, 720);
        assert_eq!(plan_show(None, true, true, saved), ShowAction::ExpandNow(saved, false));
    }

    #[test]
    fn ordinary_show_plans_focus_restore_and_wait() {
        let saved = (10, 20, 920, 720);
        assert_eq!(plan_show(None, true, false, saved), ShowAction::Focus);
        assert_eq!(plan_show(None, false, false, saved), ShowAction::AnimateRestore);
        let animation = WindowAnimation {
            kind: AnimKind::Restore,
            started: Instant::now(),
            duration_ms: RESTORE_MS,
            from: (0, 0, 24, 24),
            to: saved,
            restore: saved,
            was_maximized: false,
        };
        assert_eq!(plan_show(Some(animation), true, false, saved), ShowAction::Wait);
        assert_eq!(plan_show(Some(animation), true, true, saved), ShowAction::ExpandNow(saved, false));
    }

    #[test]
    fn configured_chord_reads_the_first_native_binding() {
        let text = r#"{
  "toggle": ["ctrl+alt+space"],
  "palette": ["ctrl+alt+p", "ctrl+alt+shift+p"],
  "screenshot": [],
  "always_on_top": ["ctrl+alt+t"]
}"#;
        assert_eq!(configured_chord(text, "toggle").as_deref(), Some("ctrl+alt+space"));
        assert_eq!(configured_chord(text, "palette").as_deref(), Some("ctrl+alt+p"));
        assert_eq!(configured_chord(text, "screenshot").as_deref(), Some(""));
        assert_eq!(configured_chord(text, "missing").as_deref(), None);
    }

    #[test]
    fn native_parser_rejects_multiple_keys_and_missing_keys() {
        assert!(parse_hotkey("ctrl+a+b").is_none());
        assert!(parse_hotkey("ctrl+alt").is_none());
        assert!(parse_hotkey("ctrl+f12").is_none());
        assert!(parse_hotkey("ctrl+alt+p").is_some());
    }

    #[test]
    fn hotkey_status_escapes_reasons() {
        let row = HotkeyStatusRow {
            action: "toggle",
            chord: "ctrl+alt+space".into(),
            status: "busy",
            effective: "ctrl+alt+shift+space".into(),
            reason: "quoted \"text\"\\".into(),
        };
        let mut out = String::from("{");
        out.push_str(&format!(
            "{}:{{\"chord\":{},\"status\":{},\"effective\":{},\"reason\":{}}}",
            json_quote(row.action),
            json_quote(&row.chord),
            json_quote(row.status),
            json_quote(&row.effective),
            json_quote(&row.reason),
        ));
        out.push('}');
        assert!(out.contains("\\\"text\\\""));
        assert!(out.contains("\\\\"));
    }

    #[test]
    fn embedded_tray_icon_loads_without_relative_paths() {
        // The installed shell lives in ~/.autofind/bin, where none of the old
        // relative `web/icon.ico` paths resolve. This is the exact failure
        // that disabled the tray and every native hotkey handler.
        let _guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());

        let dir = std::env::temp_dir().join(format!("autofind-tray-icon-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let home_before = env::var_os("AUTOFIND_HOME");
        let icon_before = env::var_os("AUTOFIND_ICON");
        env::set_var("AUTOFIND_HOME", &dir);
        env::set_var("AUTOFIND_ICON", dir.join("missing.ico"));

        let loaded = tray_icon();
        let written = dir.join("tray-icon.ico").exists();

        match home_before {
            Some(value) => env::set_var("AUTOFIND_HOME", value),
            None => env::remove_var("AUTOFIND_HOME"),
        }
        match icon_before {
            Some(value) => env::set_var("AUTOFIND_ICON", value),
            None => env::remove_var("AUTOFIND_ICON"),
        }
        let _ = fs::remove_dir_all(&dir);

        assert!(written, "embedded icon must be materialized in AUTOFIND_HOME");
        assert!(loaded.is_some(), "embedded icon must decode without relative paths");
    }

    #[test]
    fn png_round_trips_scanlines() {
        let (width, height) = (3usize, 2usize);
        let rgb: Vec<u8> = (0..width * height * 3).map(|i| (i * 17) as u8).collect();
        let png = encode_png(&rgb, width as u32, height as u32);
        assert_eq!(&png[..8], &[137, 80, 78, 71, 13, 10, 26, 10]);

        let mut chunks: Vec<([u8; 4], Vec<u8>)> = Vec::new();
        let mut pos = 8usize;
        while pos < png.len() {
            let length = u32::from_be_bytes([
                png[pos], png[pos + 1], png[pos + 2], png[pos + 3],
            ]) as usize;
            pos += 4;
            let mut kind = [0u8; 4];
            kind.copy_from_slice(&png[pos..pos + 4]);
            pos += 4;
            let data = png[pos..pos + length].to_vec();
            pos += length;
            let mut checked = kind.to_vec();
            checked.extend_from_slice(&data);
            let crc = u32::from_be_bytes([
                png[pos], png[pos + 1], png[pos + 2], png[pos + 3],
            ]);
            pos += 4;
            assert_eq!(crc, crc32(&checked), "bad CRC in {}", String::from_utf8_lossy(&kind));
            chunks.push((kind, data));
        }
        assert_eq!(chunks.len(), 3);
        assert_eq!(&chunks[0].0, b"IHDR");
        assert_eq!(&chunks[1].0, b"IDAT");
        assert_eq!(&chunks[2].0, b"IEND");
        assert_eq!(&chunks[0].1[..4], &3u32.to_be_bytes());
        assert_eq!(&chunks[0].1[4..8], &2u32.to_be_bytes());

        // Unpack the stored DEFLATE blocks: no compressor to trust here.
        let idat = &chunks[1].1;
        assert_eq!(&idat[..2], &[0x78, 0x01]);
        let mut cursor = 2usize;
        let mut scanlines = Vec::new();
        loop {
            let header = idat[cursor];
            cursor += 1;
            let n = u16::from_le_bytes([idat[cursor], idat[cursor + 1]]) as usize;
            cursor += 4; // LEN + NLEN
            scanlines.extend_from_slice(&idat[cursor..cursor + n]);
            cursor += n;
            if header & 1 != 0 {
                break;
            }
        }
        assert_eq!(cursor + 4, idat.len(), "Adler-32 trailer missing");

        let mut expected = Vec::new();
        for row in rgb.chunks_exact(width * 3) {
            expected.push(0u8);
            expected.extend_from_slice(row);
        }
        assert_eq!(scanlines, expected);
    }

    #[test]
    fn window_state_flags_round_trip() {
        let _guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let home_before = env::var_os("AUTOFIND_HOME");
        let directory = std::env::temp_dir().join(format!("autofind-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&directory);
        std::env::set_var("AUTOFIND_HOME", &directory);
        let file = directory.join("window.txt");

        fs::write(&file, "10 20 900 700 1 1 1").unwrap();
        let state = read_window_state();
        assert_eq!(state.rect, (10, 20, 900, 700));
        assert!(state.always_on_top);
        assert!(state.start_minimized);
        assert!(state.quiet);

        write_window_state((11, 21, 901, 701), false);
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            "11 21 901 701 0 1 1",
            "writing geometry must not clobber the two flags"
        );

        fs::write(&file, "1 2 800 600 0").unwrap(); // legacy five-field file
        let legacy = read_window_state();
        assert_eq!(legacy.rect, (1, 2, 800, 600));
        assert!(!legacy.start_minimized && !legacy.quiet);

        match home_before {
            Some(value) => env::set_var("AUTOFIND_HOME", value),
            None => env::remove_var("AUTOFIND_HOME"),
        }
        let _ = fs::remove_dir_all(&directory);
    }
}
