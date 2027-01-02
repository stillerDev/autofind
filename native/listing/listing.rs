mod masks;

use std::collections::BinaryHeap;

#[no_mangle]
pub extern "C" fn af_listing_abi() -> u32 { 1 }

/// Stable smallest path prefix over an immutable packed index. The ordinal
/// provides exactly the original candidate order for equal (trimmed) keys.
#[no_mangle]
pub unsafe extern "C" fn af_listing_prefix(
    paths: *const u8, path_len: usize,
    offsets: *const i64, offset_count: usize,
    positions: *const i64, count: usize,
    output: *mut i64, keep: usize, strict_utf8: u8,
) -> i32 {
    if path_len == 0 || path_len > isize::MAX as usize
        || offset_count < 2 || offset_count > isize::MAX as usize / 8
        || count == 0 || count > isize::MAX as usize / 8
        || keep == 0 || keep > count || keep > 131_072
        || strict_utf8 > 1 || paths.is_null() || offsets.is_null()
        || positions.is_null() || output.is_null()
        || !positions.is_aligned() || !output.is_aligned()
    { return 0; }

    let data = std::slice::from_raw_parts(paths, path_len);
    let admitted = std::slice::from_raw_parts(positions, count);
    // Offsets on a packed/mmap sidecar may be intentionally unaligned.
    // read_unaligned handles that without copying the entire column.
    let mut heap: BinaryHeap<(&[u8], usize, i64)> = BinaryHeap::new();
    if heap.try_reserve_exact(keep).is_err() { return 0; }
    for (ordinal, &position) in admitted.iter().enumerate() {
        if position < 0 || position as usize >= offset_count - 1 { return 0; }
        let p = position as usize;
        let start = offsets.add(p).read_unaligned();
        let end = offsets.add(p + 1).read_unaligned();
        if start < 0 || end < start || end as usize > path_len { return 0; }
        let mut key = &data[start as usize..end as usize];
        while key.last() == Some(&0) { key = &key[..key.len() - 1]; }
        // Numeric sorting originally decodes Unicode with surrogatepass.
        // Standard UTF-8 has byte/codepoint-order parity. Delegate surrogate
        // or malformed strings to that original decoder rather than changing
        // its behavior. Byte-only path sorting does not need this guard.
        if strict_utf8 == 1 && std::str::from_utf8(key).is_err() { return 0; }
        let row = (key, ordinal, position);
        if heap.len() < keep {
            heap.push(row);
        } else if let Some(mut worst) = heap.peek_mut() {
            if row < *worst { *worst = row; }
        }
    }
    // Pop the largest key into the last output position; no extra sort or
    // full-corpus allocation. Output is written only after input validation.
    let out = std::slice::from_raw_parts_mut(output, keep);
    for value in out.iter_mut().rev() {
        if let Some((_, _, position)) = heap.pop() { *value = position; }
        else { return 0; }
    }
    1
}
