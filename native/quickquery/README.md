# AutoFind-query (optional native warm CLI)

This small Rust executable uses the already-running local AutoFind process. It is not a new disk index and does not replace `run.py` for cold/offline searches.

1. Start `AutoFind-Turbo.cmd`.
2. In PowerShell from the Turbo directory: `./AutoFind-query.exe --limit 10 -- "contract"`.
3. Output: the exact JSON returned by the real search endpoint. For a different test profile use `--home PATH` or `AUTOFIND_HOME`.
4. Cold/offline: `python run.py search --json "contract"`. If the app is not running, the native client exits 2 and does not try a stale port.

The client checks the profile lock, reads the active port, connects only to IPv4 loopback, refuses redirects/invalid/oversized responses and emits the original JSON bytes. It never directly opens or writes to the index and does not bypass search logic; the daemon handles the actual query and normal recent-search history as usual. It carries no separate token, reads no auth files, and uses the same local-only trust boundary as the existing Python CLI. The response is local and can contain private file information; don't pipe it to untrusted external services.

Build locally using the cached dependencies: `cargo build --offline --locked --release --manifest-path native/quickquery/Cargo.toml`. Copy the resulting `target/release/autofind-query.exe` to the project root as `AutoFind-query.exe`. Tests: `cargo test --offline --locked --release --manifest-path native/quickquery/Cargo.toml`.
