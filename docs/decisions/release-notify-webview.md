# Release the tray notification WebView2 after dismissal

Opt-in Windows native shell experiment: `AUTOFIND_RELEASE_NOTIFY_WEBVIEW=1`.
The flag closes only the auxiliary notification controller and then its
parent window. The main WebView, browser data directory, backend, tray, and
rich interface are unchanged. Without the flag the notification controller
is retained, as before.

Both arms use generation-tagged lifetime management: a presentation is
invalidated before hide/dispose, and timer threads send tokens to the GUI
thread (never raw HWNDs). Renderer IPC carries both document-instance and
presentation identity. Restart clears pending fade/close/animation timers.
Move/show/reveal and controller Close run on the GUI thread. The notification
waits for its page-ready handshake and the existing 80/40 ms positioning
phases; a missing page falls back to the existing native balloon instead of
showing an empty card. The normal 4.2 s visible timer and 180 ms fade-dismiss
are unchanged. Main reopen, native popup close, rapid subsequent collapse and
quit invalidate stale events before making or destroying another window.

## Verified behavior

- Five pure Rust tests: out-of-order and stale positioning/reveal timers,
  canceled/recreated presentation, stale close/open IPC, late ready/timeout,
  duplicate ready/timers and strict message parsing.
- Integrated Windows Rust release build, Cargo offline/locked. Both A/B arms
  used the identical release binary (local build disabled thin LTO to bound
  temporary disk use).
- Both real WebView2 smoke arms: auto-dismiss, repeated popup, CDP mouse input
  on actual Open and Close buttons, rapid reopen during the 80/120 ms
  positioning stages, isolated Python backend restart while the popup was
  visible, and normal main-window reopen. No pending popup was resurrected.
- Same 324 × 123 actual WebView screenshot; the stable upper 324 × 113 pixels
  of both arms are **exactly identical**. Only the time-varying bottom progress
  region was excluded. CSS, content, and animation timing are preserved.

## Memory and timing

Three alternating pairs (retain/release/release/retain/retain/release) of
fresh isolated shell processes, one synthetic indexed text and a private
WebView2 UDF per run. Nonquiet notification, main controller retained,
main-controller idle-memory policy off. Sample the whole owned process tree
0.8 s after automatic dismissal, then 0.8 s after reopening the main window.
Windows working set (WS) sums include shared pages; USS sums private resident
pages. This is post-dismiss steady-state memory, not maximum memory while the
notification is visible.

| Metric, median of three | Retained | Release | Change |
| --- | ---: | ---: | ---: |
| Hidden tree WS | 520.94 MiB | 466.52 MiB | -54.42 MiB |
| Hidden tree USS | 154.66 MiB | 139.80 MiB | -14.86 MiB |
| Reopened tree WS | 529.37 MiB | 473.74 MiB | -55.63 MiB |
| Reopened tree USS | 162.34 MiB | 146.55 MiB | -15.79 MiB |
| WebView2 descendant count | 7 | 6 | -1 |

Raw hidden WS/USS and reopened WS/USS (MiB), in execution order:

| Mode | Hidden WS | Hidden USS | Visible WS | Visible USS |
| --- | ---: | ---: | ---: | ---: |
| Retain | 523.36 | 154.82 | 531.45 | 162.34 |
| Release | 466.52 | 139.80 | 473.74 | 146.55 |
| Release | 462.64 | 138.85 | 470.93 | 146.40 |
| Retain | 518.92 | 153.77 | 527.77 | 162.13 |
| Retain | 520.94 | 154.66 | 529.37 | 162.52 |
| Release | 474.50 | 147.05 | 476.00 | 147.88 |

First-card render median (main collapse + native placement + observed fade):
716.1 ms retained, 687.5 ms release; no repeatable speed claim. In the separate
smoke, a second card took 715.3 ms retained and 752.7 ms released. The latter
recreates its controller; recreating a WebView can add latency.

The main browser/backend remain alive. The test only established one fewer
WebView2 descendant, not that BrowserProcessExited fired or that a shared
browser/GPU process shut down. Results are not a claim that the application's
entire visible working set is below 100 MiB.

## Reproduce

After building shell-app, from the checkout:

```powershell
python tools/bench_notify_lifetime.py --exe shell-app/target/release/autofind-shell.exe --output .qa-notify-smoke --smoke
python tools/bench_notify_lifetime.py --exe shell-app/target/release/autofind-shell.exe --output .qa-notify-abba --pairs 3
```

The test disables the real tray registration/global hotkeys to avoid a GUID
or hotkey collision with an existing user instance. It drives actual WebView2
IPC and an isolated second-launch show flag instead; no physical cursor or
desktop screenshot is needed. It verifies the isolated test UDF before CDP.
The real global hotkeys, real tray registration, system screenshot capture,
quiet mode, multiple DPI configurations and Russian rendering were not
exercised in this smoke. Their existing paths/content are retained, and
product UDF selection is not modified.
