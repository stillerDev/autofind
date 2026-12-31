//! Windows-capable end-to-end Kensaku crawl harness for the AutoFind A/B run.
//!
//! Adapted from `yjid/kensaku/src-tauri/examples/crawl_bench.rs` (MIT).
//! Copy to Kensaku's `src-tauri/examples/crawl_bench.rs` before running.
//! The configured `KENSAKU_DATA_DIR` is cleared for a fresh run; use only an
//! isolated benchmark directory. Set `KENSAKU_BENCH_INCREMENTAL=1` to preserve
//! that index and measure a changed file instead.
//!
//! ```powershell
//! $env:KENSAKU_DATA_DIR = "$env:TEMP\kensaku-crawl-bench-$PID"
//! $env:KENSAKU_BENCH_KEEP = '1'
//! cargo run --release --example crawl_bench -- C:\temp\benchmark-corpus
//! # Edit one file, then:
//! $env:KENSAKU_BENCH_INCREMENTAL = '1'
//! cargo run --release --example crawl_bench -- C:\temp\benchmark-corpus
//! ```

use kensaku_lib::config::KensakuConfig;
use kensaku_lib::indexer::IndexerManager;
use std::path::PathBuf;
use std::time::{Duration, Instant};

fn peak_rss_mb() -> Option<u64> {
    std::fs::read_to_string("/proc/self/status")
        .ok()
        .and_then(|status| {
            status
                .lines()
                .find(|line| line.starts_with("VmHWM:"))
                .and_then(|line| line.split_whitespace().nth(1)?.parse::<u64>().ok())
        })
        .map(|kb| kb / 1024)
}

fn crawl(manager: &IndexerManager) -> (Duration, kensaku_lib::indexer::IndexingStatus) {
    let started = Instant::now();
    manager.start_indexing();
    std::thread::sleep(Duration::from_millis(200));
    while manager.get_status().is_indexing {
        std::thread::sleep(Duration::from_millis(100));
    }
    (started.elapsed(), manager.get_status())
}

fn main() {
    let root = PathBuf::from(std::env::args().nth(1).expect("fixture dir"));
    let incremental_mode = std::env::var("KENSAKU_BENCH_INCREMENTAL").as_deref() == Ok("1");
    let config_dir = std::env::var_os("KENSAKU_DATA_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            std::env::temp_dir().join(format!("kensaku-crawl-bench-{}", std::process::id()))
        });
    let temp_dir = std::env::temp_dir();
    let actual_parent = std::fs::canonicalize(
        config_dir.parent().expect("benchmark home must have a parent"),
    )
    .expect("benchmark home parent must exist");
    let expected_parent = std::fs::canonicalize(&temp_dir).expect("system temp dir must exist");
    let safe_name = config_dir
        .file_name()
        .and_then(|name| name.to_str())
        .is_some_and(|name| name.starts_with("kensaku-crawl-bench-"));
    assert!(
        actual_parent == expected_parent && safe_name,
        "KENSAKU_DATA_DIR must be a dedicated kensaku-crawl-bench-* folder directly under the system temp directory"
    );
    if !incremental_mode {
        let _ = std::fs::remove_dir_all(&config_dir);
    }
    // SAFETY: single-threaded setup before any config or index code runs.
    unsafe {
        std::env::set_var("KENSAKU_DATA_DIR", &config_dir);
    }

    let config = KensakuConfig {
        watched_dirs: vec![root],
        semantic_enabled: false,
        ocr_enabled: false,
        is_setup_complete: true,
        ..KensakuConfig::default()
    };
    let manager = IndexerManager::new(config);
    let (elapsed, status) = crawl(&manager);
    println!(
        "{}: {:.2}s files={} content={} units={} docs={} peak_rss={}",
        if incremental_mode { "changed-file" } else { "fresh" },
        elapsed.as_secs_f64(),
        status.files_indexed,
        status.content_indexed,
        status.units_indexed,
        manager
            .content_index
            .read()
            .as_ref()
            .map(|index| index.num_docs())
            .unwrap_or(0),
        peak_rss_mb()
            .map(|mb| format!("{mb} MB"))
            .unwrap_or_else(|| "n/a".to_string())
    );

    if !incremental_mode {
        let (elapsed, status) = crawl(&manager);
        println!(
            "incremental: {:.3}s files={} content={} units={} peak_rss={}",
            elapsed.as_secs_f64(),
            status.files_indexed,
            status.content_indexed,
            status.units_indexed,
            peak_rss_mb()
                .map(|mb| format!("{mb} MB"))
                .unwrap_or_else(|| "n/a".to_string())
        );
    }

    drop(manager);
    let keep_index = std::env::var("KENSAKU_BENCH_KEEP").as_deref() == Ok("1");
    if !keep_index {
        let _ = std::fs::remove_dir_all(&config_dir);
    }
}
