# Opt-in memory target and suspension of an already-created WebView2

This is **not** a new UI, a native Lite window, a renderer reload, a private
memory trim or a change to the Python backend. It is an experiment for the
existing rich WebView2 window after it collapses into the tray. Off by default.

- `AUTOFIND_WEBVIEW_IDLE_MEMORY=1`: set the existing controller invisible,
  request the supported low memory target, then asynchronously request
  suspension. Before any restore the controller resumes, returns to NORMAL
  and is made visible before its parent.
- `AUTOFIND_WEBVIEW_IDLE_MEMORY=low`: diagnostic control arm; same visibility
  and low-memory request, but no explicit suspension.
- Unset/0: original behavior. A missing optional COM interface falls back to
  the supported operations. The async suspend completion reads the current
  restore intent and resumes a view if it completed too late.

All native transitions remain on the existing GUI thread. Notification
construction, profile, global hotkey binding, geometry, tray events, page
and backend remain unchanged. Background screenshot saves and a backend
restart wake the hidden page for its existing script/navigation; they may
temporarily reduce the idle saving until the next ordinary collapse. The
existing lazy WebView startup option is separate. This does not claim that a
visible WebView uses less memory, and it does not cap total app memory.

## Reproduction on a synthetic 10k index

```powershell
cargo build --manifest-path shell-app/Cargo.toml --release --offline --locked
cargo test --manifest-path shell-app/Cargo.toml --release --offline --locked
python tools/bench_idle_webview.py --shell shell-app/target/release/autofind-shell.exe
python tools/bench_idle_webview.py --shell shell-app/target/release/autofind-shell.exe --modes 1 --notification --hidden-seconds 2
```

The benchmark uses separate temporary profiles, Pythonw, local DevTools
only for the synthetic page, and the same shell binary for every arm.
It disables actual tray/hotkey registration to avoid interfering with the
user's real application but exercises the page's collapse IPC and the real
second-launch restore flag. Both cycles retain the same in-memory document
sentinel, the search text and visible results, without a reload. Each resume
runs a different real API-backed query. A third immediate reopen checks the
pending asynchronous suspend path. Real screen capture and global hotkey
activation are deliberately not automated; those would interact with the
person's desktop.

Measured process-tree RSS/WS is a sum and may count shared pages multiple times.
USS is unique resident memory. Neither is a hard RAM cap.

## Actual Windows x64 result: quiet-notification ABBA

One release binary (SHA-256
`7FB45CBEBF20709A211213359A244EB1FEC2E79073230AE56E586C21248AD46F`).
Four independent profiles in order 0,1,1,0, no native tray/hotkey conflict.
Three samples 0.4 s apart per observation, each after 8 s hidden (plus
normal collapse). Medians of the two arms and two cycles per mode;
visible-initial is measured once per arm.

| Metric | Legacy | LOW + suspended |
|---|---:|---:|
| Initial visible WS | 439.01 MiB | 439.12 MiB |
| Initial visible USS | 129.14 MiB | 128.85 MiB |
| Hidden after collapse WS | 449.61 MiB | 398.01 MiB |
| Hidden after collapse USS | 132.71 MiB | 121.83 MiB |
| Shortly reopened WS | 453.19 MiB | 416.70 MiB |
| Shortly reopened USS | 136.19 MiB | 126.64 MiB |
| Restore to parent visible | 38 ms | 55 ms |
| Restore to verified original query/cards/document | 71.5 ms | 69.5 ms |
| Restore and a new visible query result | 256 ms | 250.5 ms |

Individual hidden WS observations, in arm order: 444.35, 449.76;
391.65, 396.90; 399.11, 401.46; 449.46, 455.50 MiB.
Individual hidden USS: 129.89, 134.27; 119.77, 121.62; 122.04, 123.68;
131.14, 135.80 MiB. The observed quiet hidden reduction is 51.60 MiB
summed WS (11.5%) and 10.88 MiB USS (8.2%); this uses the official
WebView2 state APIs, not a process working-set trim. Short-lived savings
after reopen may disappear as pages are touched again, and the timing
differences are small/noisy, not a speedup promise.

All six candidate suspend requests reported LOW and suspend success,
including the immediate restore cycles. Every arm retained the same
document, query and result card, and returned new query results; the
full native release unit suite passed 11/11.

## Existing notification popup

An additional same-binary candidate smoke with notifications on confirmed
two real popup appearances/dismissals, two ordinary preserves/restores,
and a quick third restore. The popup retains its own WebView as before;
it was deliberately NOT destroyed in this experiment. Hidden WS was
457.05 and 463.22 MiB, USS 139.80 and 141.54 MiB. Restore to preserved
document/results was 81 and 92 ms. This is a functional smoke, not an
A/B measurement with notifications enabled, and no saving for that mode
is claimed. LOW-only has the mode parser test but was not separately
benchmarked.

**Decision:** keep this a manual quiet-hidden experiment, not a default
launcher setting. Neither the active rich window nor the hidden view
approaches 100 MiB of summed WS with it. An explicit safe-discard protocol
for a clean hidden page might achieve more, but must first prove that
drafts, selections, active operations and document state are retained.
