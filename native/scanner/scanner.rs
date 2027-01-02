//! Windows directory metadata enumeration; no filesystem reads beyond Win32
//! directory/attribute queries. The caller publishes nothing until a complete
//! verified ordinary listing; unsupported or failed scans use os.scandir.

#![cfg(windows)]

use std::alloc::{alloc, Layout};
use std::ffi::c_void;
use std::mem::{size_of, zeroed};
use std::ptr;

type Handle = *mut c_void;
const INVALID_HANDLE: Handle = -1isize as Handle;
const INVALID_ATTR: u32 = u32::MAX;
const DRIVE_FIXED: u32 = 3;
const ERROR_NO_MORE_FILES: u32 = 18;
const DIRECTORY: u32 = 0x10;
// Ordinary low attributes. Reparse, device, offline, cloud recall and any
// unknown/new attribute all force the original Python listing for this dir.
const ORDINARY: u32 =
    0x1 | 0x2 | 0x4 | DIRECTORY | 0x20 | 0x80 | 0x100 | 0x200 | 0x800 | 0x2000 | 0x4000;
const MAX_ROWS: usize = 1_000_000;
const MAX_BYTES: usize = 96 * 1024 * 1024;

#[repr(C)]
#[derive(Clone, Copy)]
struct FileTime {
    low: u32,
    high: u32,
}
impl FileTime {
    fn ticks(self) -> u64 {
        (u64::from(self.high) << 32) | u64::from(self.low)
    }
}

#[repr(C)]
struct FindData {
    attrs: u32,
    creation: FileTime,
    access: FileTime,
    write: FileTime,
    size_high: u32,
    size_low: u32,
    reserved0: u32,
    reserved1: u32,
    name: [u16; 260],
    alternate: [u16; 14],
}

#[repr(C)]
struct Record {
    size: u64,
    modified: u64,
    offset: u32,
    name_len: u16,
    attrs: u16,
}

#[repr(C)]
pub struct View {
    records: *const Record,
    rows: usize,
    names: *const u8,
    names_len: usize,
}

const _: () = assert!(size_of::<FindData>() == 592);
const _: () = assert!(size_of::<Record>() == 24);

#[link(name = "kernel32")]
extern "system" {
    fn FindFirstFileW(pattern: *const u16, data: *mut FindData) -> Handle;
    fn FindFirstFileExW(
        pattern: *const u16,
        info: u32,
        data: *mut FindData,
        search: u32,
        filter: *mut c_void,
        flags: u32,
    ) -> Handle;
    fn FindNextFileW(handle: Handle, data: *mut FindData) -> i32;
    fn FindClose(handle: Handle) -> i32;
    fn GetLastError() -> u32;
    fn GetFileAttributesW(path: *const u16) -> u32;
    fn GetDriveTypeW(root: *const u16) -> u32;
}

pub struct Scan {
    handle: Handle,
    data: FindData,
    first: bool,
    done: bool,
    failed: bool,
    records: Vec<Record>,
    names: Vec<u8>,
}

impl Scan {
    fn close_find(&mut self) {
        if self.handle != INVALID_HANDLE {
            unsafe {
                FindClose(self.handle);
            }
            self.handle = INVALID_HANDLE;
        }
    }

    fn fail(&mut self) -> i32 {
        self.failed = true;
        self.close_find();
        -1
    }

    fn accept(&mut self) -> bool {
        let n = match self.data.name.iter().position(|&x| x == 0) {
            Some(n) if n > 0 => n,
            _ => return false,
        };
        let name = &self.data.name[..n];
        if name == [46] || name == [46, 46] {
            return true;
        }
        let attrs = self.data.attrs;
        if attrs == INVALID_ATTR || attrs & !ORDINARY != 0 {
            return false;
        }
        // Unexpected separators/colon would alter lexical path semantics.
        if name.iter().any(|&u| matches!(u, 47 | 92 | 58)) {
            return false;
        }
        if self.records.len() >= MAX_ROWS
            || self.records.len() * size_of::<Record>() + self.names.len() + n * 3 > MAX_BYTES
        {
            return false;
        }
        if self.records.try_reserve(1).is_err() || self.names.try_reserve(n * 3).is_err() {
            return false;
        }
        let start = self.names.len();
        for decoded in char::decode_utf16(name.iter().copied()) {
            match decoded {
                Ok(ch) => {
                    let mut bytes = [0; 4];
                    self.names
                        .extend_from_slice(ch.encode_utf8(&mut bytes).as_bytes());
                }
                // Rust's UTF-8 cannot represent lone UTF-16 surrogates.
                // Never replace them with a different filename.
                Err(_) => return false,
            }
        }
        let length = self.names.len() - start;
        if start > u32::MAX as usize || length > u16::MAX as usize {
            return false;
        }
        self.records.push(Record {
            size: (u64::from(self.data.size_high) << 32) | u64::from(self.data.size_low),
            modified: self.data.write.ticks(),
            offset: start as u32,
            name_len: length as u16,
            attrs: attrs as u16,
        });
        true
    }
}

impl Drop for Scan {
    fn drop(&mut self) {
        self.close_find();
    }
}

#[no_mangle]
pub extern "C" fn af_scan_abi() -> u32 {
    1
}

// SAFETY: path is a NUL-terminated aligned wchar_t string supplied by ctypes.
// Restrict the optimization to normal absolute fixed-drive paths, not UNC,
// device paths, remote shares, alternate streams or drive-relative spellings.
#[no_mangle]
pub unsafe extern "C" fn af_scan_open(path: *const u16) -> *mut Scan {
    if path.is_null() {
        return ptr::null_mut();
    }
    let mut n = 0;
    while n < 32760 && *path.add(n) != 0 {
        n += 1;
    }
    if !(3..32760).contains(&n) {
        return ptr::null_mut();
    }
    let source = std::slice::from_raw_parts(path, n);
    if !matches!(source[0], 65..=90 | 97..=122)
        || source[1] != 58
        || !matches!(source[2], 47 | 92)
        || source[3..].contains(&58)
    {
        return ptr::null_mut();
    }
    let root = [source[0], 58, 92, 0];
    if GetDriveTypeW(root.as_ptr()) != DRIVE_FIXED {
        return ptr::null_mut();
    }
    let attrs = GetFileAttributesW(path);
    if attrs == INVALID_ATTR || attrs & DIRECTORY == 0 || attrs & !ORDINARY != 0 {
        return ptr::null_mut();
    }

    let mut pattern = Vec::new();
    if pattern.try_reserve_exact(n + 5).is_err() {
        return ptr::null_mut();
    }
    pattern.extend_from_slice(source);
    if !matches!(source[n - 1], 47 | 92) {
        pattern.push(92);
    }
    // Same wildcard and FindFirst/FindNext interface as CPython scandir.
    pattern.extend([42, 46, 42, 0]);
    let mut data: FindData = zeroed();
    // FindExInfoBasic omits the unused DOS alternate name. The wildcard,
    // find-data layout and search operation remain the same. LARGE_FETCH did
    // not help on the measured host. On unsupported/failed opens rerun the
    // preceding FindFirstFileW path before any metadata has been accepted.
    let mut handle = FindFirstFileExW(pattern.as_ptr(), 1, &mut data, 0, ptr::null_mut(), 0);
    if handle == INVALID_HANDLE {
        data = zeroed();
        handle = FindFirstFileW(pattern.as_ptr(), &mut data);
    }
    if handle == INVALID_HANDLE {
        return ptr::null_mut();
    }

    let state = Scan {
        handle,
        data,
        first: true,
        done: false,
        failed: false,
        records: Vec::new(),
        names: Vec::new(),
    };
    let memory = alloc(Layout::new::<Scan>()) as *mut Scan;
    if memory.is_null() {
        drop(state);
        return ptr::null_mut();
    }
    memory.write(state);
    memory
}

// 0 = continue, 1 = complete, -1 = fallback. One call visits at most 64
// raw entries, including '.' and '..'. Cancellation lives in the Python
// coordinator between calls. A blocked kernel call itself is not interruptible.
#[no_mangle]
pub unsafe extern "C" fn af_scan_advance(state: *mut Scan, count: u32) -> i32 {
    let Some(scan) = state.as_mut() else {
        return -1;
    };
    if scan.failed {
        return -1;
    }
    if scan.done {
        return 1;
    }
    if count == 0 || count > 64 {
        return scan.fail();
    }
    for _ in 0..count {
        if scan.first {
            scan.first = false;
        } else if FindNextFileW(scan.handle, &mut scan.data) == 0 {
            let code = GetLastError();
            if code != ERROR_NO_MORE_FILES {
                return scan.fail();
            }
            scan.done = true;
            scan.close_find();
            return 1;
        }
        if !scan.accept() {
            return scan.fail();
        }
    }
    0
}

// No pointer is exposed before the entire enumeration is successful.
#[no_mangle]
pub unsafe extern "C" fn af_scan_view(state: *const Scan, out: *mut View) -> i32 {
    let (Some(scan), Some(view)) = (state.as_ref(), out.as_mut()) else {
        return 0;
    };
    if !scan.done || scan.failed {
        return 0;
    }
    *view = View {
        records: scan.records.as_ptr(),
        rows: scan.records.len(),
        names: scan.names.as_ptr(),
        names_len: scan.names.len(),
    };
    1
}

#[no_mangle]
pub unsafe extern "C" fn af_scan_close(state: *mut Scan) {
    if !state.is_null() {
        drop(Box::from_raw(state));
    }
}
