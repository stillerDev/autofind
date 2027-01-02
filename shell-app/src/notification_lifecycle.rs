//! Generation-tagged tray notification lifecycle. No HWNDs or WebViews here.
//!
//! The GUI thread owns every native operation. Timer messages and renderer IPC
//! carry immutable IDs, so dismissing a popup makes queued work harmless even
//! if Windows subsequently reuses the same HWND.
type Position = (i32, i32);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Timer {
    Position,
    Reveal,
    PageTimeout,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Message {
    Ready,
    Close(u64),
    Open(u64),
}

impl Message {
    pub fn parse(raw: &str) -> Option<Self> {
        if raw == "ready" {
            return Some(Self::Ready);
        }
        let (kind, token) = raw.split_once(':')?;
        let generation = token.parse::<u64>().ok()?;
        if generation == 0 {
            return None;
        }
        match kind {
            "close" => Some(Self::Close(generation)),
            "open" => Some(Self::Open(generation)),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Phase {
    Position,
    Reveal,
    WaitingForPage,
    Visible,
}

#[derive(Clone, Copy, Debug)]
struct Presentation {
    generation: u64,
    position: Position,
    phase: Phase,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Action {
    Ignore,
    Position(u64, Position),
    WaitForPage(u64, Position),
    Reveal(u64, Position),
    Fallback,
}

#[derive(Default)]
pub struct Lifecycle {
    sequence: u64,
    instance: Option<u64>,
    page_ready: bool,
    active: Option<Presentation>,
}

impl Lifecycle {
    fn next_token(&mut self) -> u64 {
        // Tokens remain monotonic even across disposal/recreation.
        self.sequence = self.sequence.checked_add(1).expect("notification token exhausted");
        self.sequence
    }

    pub fn new_instance(&mut self) -> u64 {
        self.dispose();
        let token = self.next_token();
        self.instance = Some(token);
        token
    }

    pub fn dispose(&mut self) {
        self.cancel();
        self.instance = None;
        self.page_ready = false;
    }

    pub fn cancel(&mut self) {
        self.active = None;
    }

    pub fn begin(&mut self, position: Position) -> Option<u64> {
        self.instance?;
        let generation = self.next_token();
        self.active = Some(Presentation { generation, position, phase: Phase::Position });
        Some(generation)
    }

    pub fn accepts_ipc(&self, instance: u64, generation: u64) -> bool {
        self.instance == Some(instance) && self.active.is_some_and(|p|
            p.generation == generation && p.phase == Phase::Visible)
    }

    pub fn ready(&mut self, instance: u64) -> Action {
        if self.instance != Some(instance) {
            return Action::Ignore;
        }
        self.page_ready = true;
        if let Some(p) = self.active.as_mut() {
            if p.phase == Phase::WaitingForPage {
                p.phase = Phase::Visible;
                return Action::Reveal(p.generation, p.position);
            }
        }
        Action::Ignore
    }

    pub fn timer(&mut self, generation: u64, timer: Timer) -> Action {
        let Some(p) = self.active.as_mut().filter(|p| p.generation == generation) else {
            return Action::Ignore;
        };
        match (p.phase, timer) {
            (Phase::Position, Timer::Position) => {
                p.phase = Phase::Reveal;
                Action::Position(generation, p.position)
            }
            (Phase::Reveal, Timer::Reveal) if self.page_ready => {
                p.phase = Phase::Visible;
                Action::Reveal(generation, p.position)
            }
            (Phase::Reveal, Timer::Reveal) => {
                p.phase = Phase::WaitingForPage;
                Action::WaitForPage(generation, p.position)
            }
            (Phase::WaitingForPage, Timer::PageTimeout) => {
                self.cancel();
                Action::Fallback
            }
            _ => Action::Ignore,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn old_timers_cannot_show_reused_or_recreated_window() {
        let mut state = Lifecycle::default();
        let a = state.new_instance();
        state.ready(a);
        let x = state.begin((10, 20)).unwrap();
        assert_eq!(state.timer(x, Timer::Position), Action::Position(x, (10, 20)));
        state.cancel(); // rapid reopen between the 80/120 ms callbacks
        assert_eq!(state.timer(x, Timer::Reveal), Action::Ignore);
        let y = state.begin((30, 40)).unwrap();
        assert_ne!(x, y);
        assert_eq!(state.timer(x, Timer::Position), Action::Ignore);
        assert_eq!(state.timer(y, Timer::Position), Action::Position(y, (30, 40)));
        state.dispose(); // drop the old native window; HWND may later be reused
        let b = state.new_instance();
        let z = state.begin((50, 60)).unwrap();
        assert_ne!(a, b);
        assert_eq!(state.timer(y, Timer::Reveal), Action::Ignore);
        assert_eq!(state.ready(a), Action::Ignore);
        assert_eq!(state.timer(z, Timer::Position), Action::Position(z, (50, 60)));
        assert_eq!(state.timer(z, Timer::Reveal), Action::WaitForPage(z, (50, 60)));
        assert_eq!(state.ready(b), Action::Reveal(z, (50, 60)));
    }

    #[test]
    fn ipc_only_targets_current_visible_presentation() {
        let mut state = Lifecycle::default();
        let a = state.new_instance();
        state.ready(a);
        let x = state.begin((1, 2)).unwrap();
        assert!(!state.accepts_ipc(a, x));
        assert_eq!(state.timer(x, Timer::Reveal), Action::Ignore); // out-of-order
        state.timer(x, Timer::Position);
        state.timer(x, Timer::Reveal);
        assert!(state.accepts_ipc(a, x));
        state.cancel(); // old fade timer or open IPC already in flight
        assert!(!state.accepts_ipc(a, x));
        let y = state.begin((2, 3)).unwrap();
        state.timer(y, Timer::Position);
        state.timer(y, Timer::Reveal);
        assert!(!state.accepts_ipc(a, x));
        assert!(state.accepts_ipc(a, y));
        state.dispose();
        let b = state.new_instance();
        state.ready(b);
        let z = state.begin((3, 4)).unwrap();
        state.timer(z, Timer::Position);
        state.timer(z, Timer::Reveal);
        assert!(!state.accepts_ipc(a, z));
        assert!(!state.accepts_ipc(b, y));
        assert!(state.accepts_ipc(b, z));
    }

    #[test]
    fn late_page_falls_back_once_and_cannot_reveal_after_timeout() {
        let mut state = Lifecycle::default();
        let instance = state.new_instance();
        let generation = state.begin((1, 2)).unwrap();
        assert_eq!(state.timer(generation, Timer::Position), Action::Position(generation, (1, 2)));
        assert_eq!(state.timer(generation, Timer::Position), Action::Ignore);
        assert_eq!(state.timer(generation, Timer::Reveal), Action::WaitForPage(generation, (1, 2)));
        assert_eq!(state.timer(generation, Timer::PageTimeout), Action::Fallback);
        assert_eq!(state.timer(generation, Timer::PageTimeout), Action::Ignore);
        assert_eq!(state.ready(instance), Action::Ignore);
        assert!(!state.accepts_ipc(instance, generation));
    }

    #[test]
    fn ready_during_positioning_reveals_once_and_ignores_timeout() {
        let mut state = Lifecycle::default();
        let instance = state.new_instance();
        let generation = state.begin((1, 2)).unwrap();
        state.timer(generation, Timer::Position);
        assert_eq!(state.ready(instance), Action::Ignore);
        assert_eq!(state.timer(generation, Timer::Reveal), Action::Reveal(generation, (1, 2)));
        assert_eq!(state.ready(instance), Action::Ignore);
        assert_eq!(state.timer(generation, Timer::PageTimeout), Action::Ignore);
    }

    #[test]
    fn renderer_messages_require_a_valid_token() {
        assert_eq!(Message::parse("ready"), Some(Message::Ready));
        assert_eq!(Message::parse("close:42"), Some(Message::Close(42)));
        assert_eq!(Message::parse("open:91"), Some(Message::Open(91)));
        for bad in ["open", "close", "close:0", "open:garbage", "open:1:2", "ready:9"] {
            assert_eq!(Message::parse(bad), None);
        }
    }
}
