# Lazy WebView2 on a hidden Windows launch (opt-in)

`AUTOFIND_LAZY_WEBVIEW=1` postpones the main rich view when the native
Tao/wry shell starts hidden (`AUTOFIND_HIDDEN=1`, normally set by `--hidden`,
or the existing start-minimized preference). This is a startup-only profile:
normal visible startup still creates the splash immediately; after the first
open, the live WebView is retained across subsequent hides to preserve the
query, selection, drafts and other page state. Default is off. No installer
or existing profile settings change.

## Why it works

Previously even a hidden window eagerly constructed WebView2 for the splash
and then navigated it on `BackendUp`. The native event loop already owns the
tray, hotkeys, second-launch show flag, geometry, backend supervisor and
screenshot worker independently of the WebView. Create only the native
window and backend initially in this opt-in hidden mode. All three native
restore routes (show/tray, toggle hotkey, palette hotkey) create the same
restricted WebView on the event-loop thread before making the window visible.
If the backend has not reported ready, use the normal splash and navigate
when `BackendUp` arrives. No UI state is destroyed to obtain these savings.

The first open trades some latency for memory savings; later hides and opens
retain the usual live document/notification behavior. It is not a reduction
in visible memory and not a promise that every hidden session is under 100MB.

## Actual Windows ABBA measurements

One release shell executable, same synthetic corpus/index, isolated
`AUTOFIND_HOME` and WebView2 profile per sample; warmed backend with an actual
local HTTP search before sampling. The tray icon and global hotkeys were
intentionally disabled in both benchmark arms to avoid colliding with an
existing desktop shell; the real second-launch `shell-show.flag` route was
exercised. All hidden-start samples in the lazy arm had **zero** WebView2
child processes. Working set (WS) sums the shell process tree, which can count
shared mappings more than once; USS sums the unique set sizes. Values are MiB,
not machine-wide RAM usage. Three idle samples per arm; medians below.

| Corpus / mode | Individual hidden WS | Median hidden WS | Median hidden USS |
| --- | --- | ---: | ---: |
| 32 actual text files, normal | 431.00, 429.74 | 430.37 | 124.68 |
| 32 actual text files, lazy | 80.14, 80.29 | 80.22 | 37.19 |
| 10,000 synthetic metadata records, normal | 438.20, 439.82 | 439.01 | 133.93 |
| 10,000 synthetic metadata records, lazy | 90.58, 99.37 | 94.98 | 51.51 |

- 32 files: median hidden WS −81.4%, median USS −70.2%. First open after
  show-flag reached the real document's `page-ready` mark in 357–408 ms,
  versus roughly 52 ms for an already resident WebView.
- 10k metadata: median hidden WS −78.4%, median USS −61.5%. First open
  page-ready 357–406 ms versus 52–53 ms. The restored real WebView was tested
  with a unique `needle09999` search and a matching visible card in every
  arm, via local DevTools enabled only in the synthetic test profiles.
- Restored visible WS was 424–451 MiB across these samples, so this is not
  a visible-memory reduction. Timing and memory depend on the machine,
  corpus, loaded models, WebView2 runtime and competing processes.

Native `cargo test --release --offline --locked` in `shell-app` passed all
10 tests (tray icon, hotkey parsing/status, geometry, restore/close policy).
The ABBA tests covered actual hidden startup, backend search and restore;
physical global-hotkey presses/tray clicks were not automated against the
user's desktop.

## Build and rollback

From the repository root, with the existing Windows Rust/MSVC toolchain and
locked dependencies:

```powershell
cargo build --manifest-path shell-app/Cargo.toml --release --offline --locked
cargo test --manifest-path shell-app/Cargo.toml --release --offline --locked
$env:AUTOFIND_LAZY_WEBVIEW='1'
# Then launch the normal shell with its existing hidden option/profile.
```

Unsetting the flag restores the eager hidden behavior. The release executable
used for the above same-binary A/B was built with rustc 1.99.1; SHA-256
`B53F8F9307F54AA4CDA7F5CF87B6EB7766AE1CDC559C3F7A101966379C059310`.
The build is locked; the hash identifies the test binary, not a claim that
arbitrary toolchains generate identical PE bytes.
