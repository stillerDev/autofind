//! Allocation-free BM25 per-posting scorer over existing CSR and query buffers.
//! Python owns term lookup, IDF, token reduction, ranking and all index state.

#[no_mangle]
pub extern "C" fn af_bm25_abi() -> u32 {
    1
}

/// Identical operation order to NumPy's uint16 TF / float32 document length
/// formula under weak-Python-scalar promotion. No fused/reassociated arithmetic:
/// the denominator has five float32 stages, then the remaining work is f64.
#[inline]
fn contribution(tf: u16, dl: f32, avg: f32, idf: f64) -> f32 {
    let fraction = (0.75f32 * dl) / avg;
    let adjusted = 0.25f32 + fraction;
    let denominator = (tf as f32) + 1.2f32 * adjusted;
    let numerator = idf * ((tf as f64) * 2.2f64);
    (numerator / (denominator as f64)) as f32
}

/// Inputs must remain immutable and disjoint from the private score buffer.
/// Numeric arrays from packed sidecars may be unaligned.
///
/// Validate the entire posting before changing scores. On invalid input,
/// the caller can fall back to its original NumPy code without restoring a
/// partially updated array. The bounded length/average/IDF domains prove
/// every arithmetic intermediate is finite and denominator strictly positive.
#[no_mangle]
pub unsafe extern "C" fn af_bm25_score(
    positions: *const i32, tfs: *const u16, postings: usize,
    doc_len: *const f32, scores: *mut f32, rows: usize,
    avg: f64, idf: f64,
) -> i32 {
    if rows == 0 || postings == 0 || postings > rows
        || rows > isize::MAX as usize / 4
        || positions.is_null() || tfs.is_null() || doc_len.is_null() || scores.is_null()
        || !scores.is_aligned()
        || !(1e-8..=16_777_216.0).contains(&avg)
        || !(0.0..=128.0).contains(&idf)
    {
        return 0;
    }
    let output = std::slice::from_raw_parts_mut(scores, rows);
    let mut previous = -1;
    for i in 0..postings {
        let p = positions.add(i).read_unaligned();
        // Duplicates would change NumPy fancy-assignment semantics. Delegate
        // both those and malformed position order to the original path.
        if p <= previous || p as usize >= rows { return 0; }
        previous = p;
        let x = doc_len.add(p as usize).read_unaligned();
        if !(0.0..=16_777_216.0).contains(&x)
            || !output[p as usize].is_finite()
            || output[p as usize] < 0.0
        { return 0; }
    }
    let avg = avg as f32;
    for i in 0..postings {
        let p = positions.add(i).read_unaligned() as usize;
        let tf = tfs.add(i).read_unaligned();
        let dl = doc_len.add(p).read_unaligned();
        let score = contribution(tf, dl, avg, idf);
        // NumPy maximum returns the second operand on equality, including
        // signed-zero ties; do not use f32::max's different zero semantics.
        if score >= output[p] { output[p] = score; }
    }
    1
}
