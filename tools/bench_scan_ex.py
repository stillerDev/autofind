"""Research-only FindFirstFileExW comparison, using the existing packed scanner.

Builds a temporary probe DLL from the pre-optimization W127 Rust source.
No production DLL, loader, flags, filesystem policy or user index is changed.
"""

from __future__ import annotations

import argparse
import ctypes as C
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MODES = {
    0: "FindFirstFileW",
    1: "Ex Basic",
    2: "Ex Standard+LargeFetch",
    3: "Ex Basic+LargeFetch",
}


def build_probe(home: Path) -> Path:
    # The four-arm experiment always starts from the pre-optimization W127
    # source, even after the winning API is installed.
    source = subprocess.check_output(
        ["git", "show", "0589a9c:native/scanner/scanner.rs"], cwd=ROOT, text=True, encoding="utf-8"
    )
    replacements = (
        (
            "    fn FindFirstFileW(pattern: *const u16, data: *mut FindData) -> Handle;",
            """    fn FindFirstFileW(pattern: *const u16, data: *mut FindData) -> Handle;
    fn FindFirstFileExW(pattern: *const u16, info: u32, data: *mut FindData,
                        search: u32, filter: *mut c_void, flags: u32) -> Handle;""",
        ),
        (
            'pub unsafe extern "C" fn af_scan_open(path: *const u16) -> *mut Scan {',
            """pub unsafe extern "C" fn af_scan_open(path: *const u16) -> *mut Scan {
    af_scan_open_variant(path, 0)
}
#[no_mangle]
pub unsafe extern "C" fn af_scan_open_variant(path: *const u16, method: u32) -> *mut Scan {
    if method > 3 { return ptr::null_mut(); }""",
        ),
        (
            "    let handle = FindFirstFileW(pattern.as_ptr(), &mut data);",
            """    let handle = if method == 0 {
        FindFirstFileW(pattern.as_ptr(), &mut data)
    } else {
        // FindExSearchNameMatch=0. Only info level and large-fetch hint
        // change; no on-disk-only/case-sensitive/filter flags.
        FindFirstFileExW(pattern.as_ptr(), method & 1, &mut data,
                         0, ptr::null_mut(), method & 2)
    };""",
        ),
    )
    for before, after in replacements:
        if source.count(before) != 1:
            raise RuntimeError("scanner source changed; re-audit the probe patch")
        source = source.replace(before, after)
    rust = home / "scanner_probe.rs"
    rust.write_text(source, encoding="utf-8")
    dll = home / "af_scan_probe.dll"
    subprocess.run(
        [
            "rustc",
            "--edition=2021",
            "--crate-type",
            "cdylib",
            "-C",
            "opt-level=3",
            "-C",
            "panic=abort",
            "-C",
            "strip=debuginfo",
            "-C",
            "link-arg=/Brepro",
            "-C",
            "link-arg=/DEBUG:NONE",
            str(rust),
            "-o",
            str(dll),
        ],
        check=True,
    )
    print("Probe SHA256", hashlib.sha256(dll.read_bytes()).hexdigest(), flush=True)
    return dll


class Probe:
    def __init__(self, path: Path, method: int):
        from core.native_scanner import _View

        self.method = method
        self.closes = 0
        lib = C.CDLL(str(path.resolve()), winmode=0x1000 | 0x100)
        lib.af_scan_abi.argtypes = []
        lib.af_scan_abi.restype = C.c_uint32
        assert lib.af_scan_abi() == 1
        lib.af_scan_open_variant.argtypes = [C.c_wchar_p, C.c_uint32]
        lib.af_scan_open_variant.restype = C.c_void_p
        lib.af_scan_advance.argtypes = [C.c_void_p, C.c_uint32]
        lib.af_scan_advance.restype = C.c_int32
        lib.af_scan_view.argtypes = [C.c_void_p, C.POINTER(_View)]
        lib.af_scan_view.restype = C.c_int32
        lib.af_scan_close.argtypes = [C.c_void_p]
        lib.af_scan_close.restype = None
        self.lib = lib

    def af_scan_open(self, path: str):
        return self.lib.af_scan_open_variant(path, self.method)

    def af_scan_close(self, state):
        self.closes += 1
        self.lib.af_scan_close(state)

    def __getattr__(self, name):
        return getattr(self.lib, name)


def raw_enumeration(probe, root):
    """Time just native packing and bounded Win32 enumeration, no Python copy."""
    from core.native_scanner import _View

    state = probe.af_scan_open(str(root))
    if not state:
        return None
    try:
        while True:
            status = probe.af_scan_advance(state, 64)
            if status < 0:
                return None
            if status == 1:
                break
            if status != 0:
                return None
        view = _View()
        if probe.af_scan_view(state, C.byref(view)) != 1:
            return None
        return view.rows, view.names_len
    finally:
        probe.af_scan_close(state)


def manifest(root):
    from core.scanner import iter_entries

    sig = hashlib.sha256()
    notices, errors = [], []
    count = 0
    for entry in iter_entries(
        [root], skipped=notices, scan_errors=errors, defer_unknown=True, checkpoint=lambda: None
    ):
        sig.update(
            repr((entry.path, entry.kind, entry.size, entry.mtime.hex())).encode(
                "utf-8", "surrogatepass"
            )
        )
        count += 1
    sig.update(repr((notices, errors)).encode("utf-8", "surrogatepass"))
    assert not errors
    return count, sig.hexdigest()


def screen(dll, root, size):
    from core import native_scanner, scanner

    os.environ["AUTOFIND_NATIVE_SCANNER"] = "1"
    probe = Probe(dll, 0)
    native_scanner._load = lambda: probe
    base = native_scanner.list_directory(str(root))
    assert base is not None
    expected_raw = (len(base.records) // native_scanner._RECORD.size, len(base.names))
    expected_packed = hashlib.sha256(base.records + base.names).hexdigest()
    expected_manifest = manifest(root)
    assert expected_manifest[0] == size
    del base
    rows = {k: [] for k in MODES}
    # Each mode shares the same static, OS-warmed corpus and the same
    # caller/validation overhead. Forward/reverse repeated for six samples.
    for mode in [0, 1, 2, 3, 3, 2, 1, 0] * 3:
        probe.method = mode
        start = time.perf_counter()
        raw = raw_enumeration(probe, root)
        native_ms = (time.perf_counter() - start) * 1000
        if raw is None:
            print("unsupported variant", MODES[mode], flush=True)
            continue
        assert raw == expected_raw
        start = time.perf_counter()
        listing = native_scanner.list_directory(str(root), lambda: None)
        listed_ms = (time.perf_counter() - start) * 1000
        assert listing is not None
        assert hashlib.sha256(listing.records + listing.names).hexdigest() == expected_packed, (
            MODES[mode]
        )
        del listing
        start = time.perf_counter()
        count = sum(
            1 for _ in scanner.iter_entries([root], defer_unknown=True, checkpoint=lambda: None)
        )
        walk_ms = (time.perf_counter() - start) * 1000
        assert count == size
        rows[mode].append((native_ms, listed_ms, walk_ms))
    for mode in MODES:
        if rows[mode]:
            probe.method = mode
            assert manifest(root) == expected_manifest, MODES[mode]
            # Real native cancellation after at least one 64-row poll. The
            # same Python finally-close must run for each opening variant.
            from core.indexer import IndexCancelled

            checks = [0]
            before = probe.closes

            def cancel(checks=checks):
                checks[0] += 1
                if checks[0] >= 3:
                    raise IndexCancelled("synthetic Ex stop")

            try:
                native_scanner.list_directory(str(root), cancel)
            except IndexCancelled:
                assert probe.closes == before + 1
            else:
                raise AssertionError("native cancellation did not propagate")

    # An unsupported opening method cannot expose partial data; the existing
    # scanner consumes the original legacy cursor and its full manifest.
    probe.method = 4
    assert native_scanner.list_directory(str(root)) is None
    assert manifest(root) == expected_manifest

    # Real file symlink/reparse point, if this test host allows its creation.
    guard = root.parent / "guard"
    guard.mkdir()
    target = next(root.glob("*.mp4"))
    try:
        (guard / "link.mp4").symlink_to(target)
    except OSError:
        reparse = "unavailable"
    else:
        for mode in MODES:
            probe.method = mode
            assert native_scanner.list_directory(str(guard)) is None
        reparse = "all variants rejected"
    summary = {
        k: [statistics.median(c[i] for c in v) for i in range(3)] for k, v in rows.items() if v
    }
    print(
        json.dumps(
            {
                "size": size,
                "screen_median_ms": summary,
                "columns": ["native", "validated_listing", "hybrid_walk"],
                "samples": {k: len(v) for k, v in rows.items()},
                "manifest": expected_manifest[1],
                "reparse_control": reparse,
            }
        ),
        flush=True,
    )
    return summary


def arm(root, home, dll, method):
    from tools.bench_native_scanner import fingerprint, sample_tree

    if home.exists():
        raise ValueError("benchmark refuses existing profiles")
    os.environ.update(
        AUTOFIND_HOME=str(home),
        AUTOFIND_EMBEDDER="hashing",
        AUTOFIND_NATIVE_SCANNER="1",
        AUTOFIND_NATIVE_HASHING="1",
        AUTOFIND_RAW_NEW_PATH="1",
        AUTOFIND_RAM_BM25="0",
        AUTOFIND_LOCAL_NAME_ONLY_BATCHES="0",
    )
    from core import api, native_scanner, scanner
    from core.config import IndexConfig

    cfg = IndexConfig(home=home, extract_workers=1, ocr_enabled=False)
    cfg.ensure_home()
    probe = Probe(dll, method)
    native_scanner._load = lambda: probe
    accepted = attempts = 0
    read = native_scanner.list_directory
    compare = native_scanner.NativeDirectory.matches_prefix

    def track(path, checkpoint=None):
        nonlocal attempts
        attempts += 1
        return read(path, checkpoint)

    def prefix(self, listing, checkpoint):
        nonlocal accepted
        ok = compare(self, listing, checkpoint)
        accepted += int(ok)
        return ok

    native_scanner.list_directory = track
    native_scanner.NativeDirectory.matches_prefix = prefix

    def walk():
        return sum(
            1 for _ in scanner.iter_entries([root], defer_unknown=True, checkpoint=lambda: None)
        )

    count, walk_stats = sample_tree(walk)
    m = manifest(root)
    assert m[0] == count

    def index():
        job = api.IndexJob(lambda: False)
        assert job.start([str(root)], cfg, cfg.db_path, True)
        job.thread.join()
        snap = job.snapshot()
        assert not snap["running"] and not snap["error"] and snap["result"], snap
        return snap["result"]

    stats, first = sample_tree(index)
    assert stats["indexed"] == count and not stats["failed"] and stats["sensitive"] == 1, stats
    sig = fingerprint(cfg)
    repeat, noop = sample_tree(index)
    assert repeat["indexed"] == 0 and repeat["skipped"] == count and not repeat["failed"]
    assert fingerprint(cfg) == sig
    print(
        json.dumps(
            {
                "method": method,
                "count": count,
                "walk": walk_stats,
                "first": first,
                "noop": noop,
                "manifest": m[1],
                "fp": sig,
                "attempts": attempts,
                "accepted": accepted,
                "scan_s": stats["timings"].get("scan"),
            }
        )
    )


def compare_actual(root, dll, selected, area, order="0110"):
    rows = []
    for i, side in enumerate(order):
        method = selected if side == "1" else 0
        with tempfile.TemporaryDirectory(prefix=f"arm{i}-", dir=area) as temp:
            result = subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--arm",
                    str(root),
                    str(Path(temp) / "home"),
                    str(dll),
                    str(method),
                ],
                capture_output=True,
                text=True,
            )
            if result.returncode:
                print(result.stderr, file=sys.stderr)
                raise RuntimeError("index arm failed")
            row = json.loads(result.stdout)
        if rows:
            assert row["manifest"] == rows[0]["manifest"] and row["fp"] == rows[0]["fp"]
        print(json.dumps(row), flush=True)
        rows.append(row)
    for stage in ("walk", "first", "noop"):
        for metric in ("wall_ms", "tree_ws_mib", "tree_uss_mib"):
            a, b = [
                statistics.median(r[stage][metric] for r in rows if r["method"] == m)
                for m in (0, selected)
            ]
            print(stage, metric, a, b, (b - a) * 100 / a, flush=True)


def main():
    from tools.bench_native_scanner import fixture

    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", nargs=4)
    parser.add_argument("--screen-arm", nargs=3)
    parser.add_argument("--small", type=int, default=8192)
    parser.add_argument("--large", type=int, default=20480)
    parser.add_argument("--screen-only", action="store_true")
    parser.add_argument("--pick", type=int, choices=(1, 2, 3))
    args = parser.parse_args()
    if args.arm:
        arm(Path(args.arm[0]), Path(args.arm[1]), Path(args.arm[2]), int(args.arm[3]))
        return
    if args.screen_arm:
        screen(Path(args.screen_arm[1]), Path(args.screen_arm[0]), int(args.screen_arm[2]))
        return
    if not 128 <= args.small <= args.large <= 40000:
        raise ValueError("fixture size outside research bound")
    with tempfile.TemporaryDirectory(prefix="af-scan-ex-") as tmp:
        base = Path(tmp)
        dll = build_probe(base)
        for size in (args.small, args.large):
            with tempfile.TemporaryDirectory(prefix=f"flat{size}-", dir=base) as area:
                root = Path(area) / "corpus"
                fixture(root, False, count=size)
                # A child process owns the probe DLL handle. The parent can
                # remove the temporary DLL only after every child exits.
                run = subprocess.run(
                    [sys.executable, __file__, "--screen-arm", str(root), str(dll), str(size)],
                    capture_output=True,
                    text=True,
                )
                if run.returncode:
                    print(run.stdout, run.stderr, file=sys.stderr)
                    raise RuntimeError("native screen failed")
                print(run.stdout.strip(), flush=True)
                summary = {
                    int(k): v
                    for k, v in json.loads(run.stdout.strip().splitlines()[-1])[
                        "screen_median_ms"
                    ].items()
                }
                if size == args.large and not args.screen_only:
                    alternatives = [m for m in (1, 2, 3) if m in summary]
                    if not alternatives:
                        raise RuntimeError("no supported Ex variants")
                    best = (
                        args.pick if args.pick else min(alternatives, key=lambda m: summary[m][2])
                    )
                    print("SELECTED", best, MODES[best], flush=True)
                    compare_actual(root, dll, best, Path(area))
        if not args.screen_only:
            with tempfile.TemporaryDirectory(prefix="nested-", dir=base) as area:
                root = Path(area) / "corpus"
                fixture(root, True, count=args.small)
                print("NESTED CONTROL", flush=True)
                compare_actual(root, dll, best, Path(area), order="0110")


if __name__ == "__main__":
    main()
