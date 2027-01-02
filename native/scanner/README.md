# Optional packed Windows scanner

See ../../docs/decisions/native-directory-scanner.md. Default off:
AUTOFIND_NATIVE_SCANNER=1 enables the verified wide directory route.
The current native build uses FindFirstFileExW Basic with a FindFirstFileW
opening fallback; see ../../docs/decisions/native-scanner-basic.md.

Build from repository root (local Windows MSVC Rust toolchain):

    rustc --edition=2021 --crate-type cdylib -C opt-level=3 -C panic=abort -C strip=debuginfo -C link-arg=/Brepro -C link-arg=/DEBUG:NONE native/scanner/scanner.rs -o native/scanner/af_scan.dll
    (Get-FileHash native/scanner/af_scan.dll -Algorithm SHA256).Hash.ToLowerInvariant() | Set-Content native/scanner/af_scan.sha256 -Encoding ascii
    python -m pytest -q tests/test_native_scanner.py

The checksum detects accidental mismatch or corruption, not authenticity
of an untrusted source. Keep the DLL and its checksum next to each other.
The Windows find handle belongs to the native scan until completion, error
or Python's finally-close; no pointers are retained by Python after close.
