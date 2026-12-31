//! Isolated top-k fuzzy name scorer. Matches the existing AutoFind ranking.
//! No database, file access, tokenization or persistent allocation.
use std::cmp::Ordering;
use std::collections::BinaryHeap;
use std::slice;

#[derive(Clone, Copy, Debug)]
struct Hit { score: f64, ordinal: usize, position: i64 }
impl PartialEq for Hit { fn eq(&self, other: &Self) -> bool { self.cmp(other) == Ordering::Equal } }
impl Eq for Hit {}
impl PartialOrd for Hit { fn partial_cmp(&self, other: &Self) -> Option<Ordering> { Some(self.cmp(other)) } }
impl Ord for Hit {
    // Worst retained hit first. Stable ties follow candidate order.
    fn cmp(&self, other: &Self) -> Ordering {
        other.score.total_cmp(&self.score).then(self.ordinal.cmp(&other.ordinal))
    }
}
#[inline]
fn boundary(byte: u8) -> bool { matches!(byte, b' ' | b'.' | b'_' | b'-' | b'(') }
#[inline]
fn literal_score(pos: usize, prev_is_boundary: bool, qlen: usize, hlen: usize) -> f64 {
    let bonus = if pos == 0 { 40.0 } else if prev_is_boundary { 20.0 } else { 0.0 };
    120.0 + bonus + 30.0 * (qlen as f64 / hlen.max(1) as f64)
}
#[inline]
fn ascii_score(q: &[u8], hay: &[u8], chars: usize) -> Option<f64> {
    if chars < q.len() { return None; }
    if q.len() == 1 {
        let p = hay.iter().position(|&b| b == q[0])?;
        return Some(literal_score(p, p > 0 && boundary(hay[p-1]), 1, chars));
    }
    let (mut matched, mut run, mut score) = (0, 0, 0.0_f64);
    for (p, &byte) in hay.iter().enumerate() {
        if byte == q[matched] {
            matched += 1;
            run += 1;
            score += 6.0 + 2.0 * run as f64;
            if p == 0 || boundary(hay[p-1]) { score += 8.0; }
            // Greedy score has no contribution after the final match.
            if matched == q.len() { return Some((score - 0.4 * (chars - q.len()) as f64).max(1.0)); }
        } else { run = 0; }
    }
    None
}
fn unicode_score(q: &str, qchars: &[char], hay: &str) -> Option<f64> {
    let hlen = hay.chars().count();
    if hlen < qchars.len() { return None; }
    if let Some(p) = hay.find(q) {
        return Some(literal_score(p, p > 0 && boundary(hay.as_bytes()[p-1]), qchars.len(), hlen));
    }
    let (mut matched, mut run, mut score, mut previous) = (0, 0, 0.0_f64, None);
    for ch in hay.chars() {
        if ch == qchars[matched] {
            matched += 1;
            run += 1;
            score += 6.0 + 2.0 * run as f64;
            if previous.is_none() || matches!(previous, Some(' ' | '.' | '_' | '-' | '(')) { score += 8.0; }
            if matched == qchars.len() { return Some((score - 0.4 * (hlen - qchars.len()) as f64).max(1.0)); }
        } else { run = 0; }
        previous = Some(ch);
    }
    None
}

/// Loader ABI guard. Bump when signatures or ranking assumptions change.
#[no_mangle]
pub extern "C" fn af_fuzzy_abi() -> u32 { 1 }

/// Returns count >= 0, or -1 on unsupported/damaged buffer. FFI contract:
/// caller owns immutable, contiguous, correctly aligned input arrays for this
/// call, and non-overlapping writable output arrays of `limit` elements.
/// No borrowed pointer survives the call. Python adapter checks dtype/layout.
#[no_mangle]
pub unsafe extern "C" fn af_rank_subsequence(
    blob: *const u8, blob_len: usize,
    offsets: *const i64, chars: *const i32, rows: usize,
    candidates: *const i64, count: usize,
    needle: *const u8, needle_len: usize, ascii_vectorized: bool,
    output_positions: *mut i64, output_scores: *mut f64, limit: usize,
) -> isize {
    if count == 0 || rows == 0 || needle_len == 0 || limit == 0 { return 0; }
    if [blob as usize, offsets as usize, chars as usize, candidates as usize,
        needle as usize, output_positions as usize, output_scores as usize].contains(&0) { return -1; }
    let blob = slice::from_raw_parts(blob, blob_len);
    let offsets = slice::from_raw_parts(offsets, rows + 1);
    let chars = slice::from_raw_parts(chars, rows);
    let candidates = slice::from_raw_parts(candidates, count);
    let needle = slice::from_raw_parts(needle, needle_len);
    let Ok(q) = std::str::from_utf8(needle) else { return -1; };
    if ascii_vectorized && !needle.iter().all(|&b| (0x20..0x7f).contains(&b)) { return -1; }
    let qchars: Vec<char> = q.chars().collect();
    let mut heap = BinaryHeap::with_capacity(limit.min(count));
    for (ordinal, &position) in candidates.iter().enumerate() {
        if position < 0 || position as usize >= rows { return -1; }
        let i = position as usize;
        let (start, end) = (offsets[i], offsets[i+1]);
        if start < 0 || end <= start || end as usize > blob.len() || chars[i] < 0 { return -1; }
        let hay = &blob[start as usize..end as usize-1];
        let score = if ascii_vectorized {
            ascii_score(needle, hay, chars[i] as usize)
        } else {
            // AutoFind has surrogatepass-encoded filenames; Rust strings do
            // not support lone surrogates. Fallback to the exact Python path.
            let Ok(hay) = std::str::from_utf8(hay) else { return -1; };
            unicode_score(q, &qchars, hay.trim_end_matches('\0'))
        };
        if let Some(score) = score {
            let hit = Hit { score, ordinal, position };
            if heap.len() < limit { heap.push(hit); }
            else if heap.peek().is_some_and(|worst| hit < *worst) { heap.pop(); heap.push(hit); }
        }
    }
    // Ascending according to Ord is best score then earliest ordinal.
    let hits = heap.into_sorted_vec();
    for (n, hit) in hits.iter().enumerate() {
        *output_positions.add(n) = hit.position;
        *output_scores.add(n) = hit.score;
    }
    hits.len() as isize
}

/// Exact file positions for a non-NUL literal in a packed, NUL-terminated
/// record array. The caller supplies rows writable i64 output slots.
/// Returns -1 for malformed layout; the Python regex remains the fallback.
#[no_mangle]
pub unsafe extern "C" fn af_literal_positions(
    blob: *const u8, blob_len: usize, offsets: *const i64, rows: usize,
    needle: *const u8, needle_len: usize, output: *mut i64,
) -> isize {
    if rows == 0 { return 0; }
    if needle_len == 0 || blob.is_null() || offsets.is_null()
        || needle.is_null() || output.is_null() { return -1; }
    let blob = slice::from_raw_parts(blob, blob_len);
    let offsets = slice::from_raw_parts(offsets, rows + 1);
    let needle = slice::from_raw_parts(needle, needle_len);
    if needle.contains(&0) { return -1; }
    if offsets[0] != 0 || offsets[rows] != blob_len as i64 { return -1; }

    let first = needle[0];
    let mut count = 0;
    for i in 0..rows {
        let start = offsets[i];
        let end = offsets[i + 1];
        if start < 0 || end <= start || end as usize > blob.len()
            || blob[end as usize - 1] != 0 { return -1; }
        let hay = &blob[start as usize..end as usize - 1];
        if hay.len() < needle.len() { continue; }
        let last = hay.len() - needle.len();
        let mut at = 0;
        while at <= last {
            let Some(pos) = hay[at..=last].iter().position(|&b| b == first) else { break; };
            at += pos;
            if &hay[at..at + needle.len()] == needle {
                *output.add(count) = i as i64;
                count += 1;
                break;
            }
            at += 1;
        }
    }
    count as isize
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test] fn literal_and_greedy() {
        assert_eq!(ascii_score(b"x", b"x", 1), Some(190.0));
        assert_eq!(ascii_score(b"abc", b"axxbyc", 6), Some(30.8));
        assert_eq!(unicode_score("\u{0430}\u{0431}", &['\u{0430}','\u{0431}'], "\u{0430}x\u{0431}"), Some(23.6));
        assert_eq!(ascii_score(b"ab", b"ba", 2), None);
    }
}
