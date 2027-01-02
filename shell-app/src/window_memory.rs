//! Experimental offscreen WebView2 policy. No navigation or state serialization.
//! All calls, including the completion callback, run on the WebView's STA.
use std::cell::Cell;
use std::rc::Rc;
use webview2_com::{
    Microsoft::Web::WebView2::Win32::{
        ICoreWebView2, ICoreWebView2_19, ICoreWebView2_3,
        COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW, COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL,
    },
    TrySuspendCompletedHandler,
};
use windows::core::Interface;
use wry::{WebView, WebViewExtWindows};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Mode {
    Off,
    Low,
    Suspend,
}

impl Mode {
    fn parse(value: &str) -> Self {
        match value {
            "low" => Self::Low,
            "1" => Self::Suspend,
            _ => Self::Off,
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Phase {
    Visible,
    Parked,
    // Scripts/navigation must continue after hidden screenshot/backend restart.
    // Keep the controller hidden, but stop suspending the renderer.
    HiddenRunning,
}

pub struct WindowMemory {
    mode: Mode,
    phase: Rc<Cell<Phase>>,
    debug: bool,
}

impl WindowMemory {
    pub fn from_env(debug: bool) -> Self {
        Self {
            mode: Mode::parse(&std::env::var("AUTOFIND_WEBVIEW_IDLE_MEMORY").unwrap_or_default()),
            phase: Rc::new(Cell::new(Phase::Visible)),
            debug,
        }
    }

    fn core(web: &WebView) -> Option<ICoreWebView2> {
        unsafe { web.controller().CoreWebView2().ok() }
    }

    fn target_level(core: &ICoreWebView2, low: bool) -> windows::core::Result<()> {
        let v19 = core.cast::<ICoreWebView2_19>()?;
        let level = if low {
            COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW
        } else {
            COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL
        };
        unsafe { v19.SetMemoryUsageTargetLevel(level) }
    }

    /// Called only after the parent has completed its collapse animation.
    pub fn park(&self, web: Option<&WebView>) {
        if self.mode == Mode::Off || self.phase.get() == Phase::Parked {
            return;
        }
        let Some(web) = web else { return };
        // Track the explicit child hide even if SetIsVisible fails after the
        // native child HWND is hidden; the ordinary restore must show it.
        self.phase.set(Phase::Parked);
        if web.set_visible(false).is_err() {
            return;
        }
        let Some(core) = Self::core(web) else { return };
        let ok = Self::target_level(&core, true).is_ok();
        if self.debug {
            eprintln!("[shell] idle-webview-low={ok}");
        }
        if self.mode != Mode::Suspend {
            return;
        }
        let Ok(core3) = core.cast::<ICoreWebView2_3>() else { return };
        let callback_core = core3.clone();
        let phase = self.phase.clone();
        let debug = self.debug;
        // A rapid reopen can precede this callback. Restore resumes immediately
        // and completion checks the CURRENT intent before allowing suspension.
        let completed = TrySuspendCompletedHandler::create(Box::new(move |result, success| {
            if debug {
                eprintln!("[shell] idle-webview-suspended={}", result.is_ok() && success);
            }
            if phase.get() != Phase::Parked {
                let _ = unsafe { callback_core.Resume() };
            }
            Ok(())
        }));
        let _ = unsafe { core3.TrySuspend(&completed) };
    }

    /// Wake before any hidden navigation or user-facing JS. During restore
    /// reactivate the child before the parent becomes visible; if already
    /// visible or in default mode, leave it entirely alone.
    pub fn wake(&self, web: Option<&WebView>, reveal: bool) {
        if self.mode == Mode::Off || self.phase.get() == Phase::Visible {
            return;
        }
        let Some(web) = web else { return };
        self.phase.set(if reveal { Phase::Visible } else { Phase::HiddenRunning });
        if let Some(core) = Self::core(web) {
            if self.mode == Mode::Suspend {
                if let Ok(core3) = core.cast::<ICoreWebView2_3>() {
                    let _ = unsafe { core3.Resume() };
                }
            }
            let _ = Self::target_level(&core, !reveal);
        }
        if reveal {
            let _ = web.set_visible(true);
            if self.debug {
                eprintln!("[shell] idle-webview-restored");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn memory_modes_are_strictly_opt_in() {
        assert_eq!(Mode::parse(""), Mode::Off);
        assert_eq!(Mode::parse("0"), Mode::Off);
        assert_eq!(Mode::parse("junk"), Mode::Off);
        assert_eq!(Mode::parse("low"), Mode::Low);
        assert_eq!(Mode::parse("1"), Mode::Suspend);
    }
}
