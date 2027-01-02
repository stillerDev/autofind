//! Small, exact CSR scope lookup and intersection. No scoring or persistent state.
//! All output buffers are private initialized Python arrays of <=512 entries.

const MAX_SCOPE: usize = 512;
const MAX_COMPOUNDS: usize = 32;

#[no_mangle]
pub extern "C" fn af_bm25_scope_abi() -> u32 { 1 }

/// Scan real chunk IDs in their existing row order (not necessarily numeric
/// order after reindex). Prove the document lengths are in the finite
/// arithmetic domain as part of this allocation-free pass.
#[no_mangle]
pub unsafe extern "C" fn af_bm25_scope_rows(
    ids: *const u8, id_width: usize, lengths: *const f32, rows: usize,
    wanted: *const i64, count: usize, output: *mut i64, capacity: usize, avg: f64,
) -> isize {
    if rows == 0 || !matches!(id_width, 4 | 8)
        || rows > isize::MAX as usize / id_width || rows > isize::MAX as usize / 4
        || count == 0 || count > MAX_SCOPE || capacity == 0 || capacity > MAX_SCOPE
        || ids.is_null() || lengths.is_null() || wanted.is_null() || output.is_null()
        || !wanted.is_aligned() || !output.is_aligned()
        || !(1e-8..=16_777_216.0).contains(&avg)
    { return -1; }
    let accepted = std::slice::from_raw_parts(wanted, count);
    if accepted.windows(2).any(|p| p[0] >= p[1]) { return -1; }
    let lo = accepted[0];
    let hi = accepted[count-1];
    let interval = (hi as i128) - (lo as i128) + 1 == count as i128;
    let mut output_count = 0;
    for p in 0..rows {
        let dl = lengths.add(p).read_unaligned();
        if !(0.0..=16_777_216.0).contains(&dl) { return -1; }
        let id = if id_width == 4 {
            (ids as *const i32).add(p).read_unaligned() as i64
        } else {
            (ids as *const i64).add(p).read_unaligned()
        };
        if id < lo || id > hi || (!interval && accepted.binary_search(&id).is_err()) {
            continue;
        }
        if output_count >= capacity { return -1; }
        output.add(output_count).write(p as i64);
        output_count += 1;
    }
    output_count as isize
}

/// Find only scoped postings, validating the *entire* relevant posting list.
/// The sorted scope rows and canonical postings can be walked linearly even
/// when no scoped row matches. Negative/out-of-order/duplicate values decline
/// to the original path rather than inventing semantics for damaged CSR.
#[no_mangle]
pub unsafe extern "C" fn af_bm25_scope_intersect(
    postings: *const i32, df: usize, rows: usize,
    scope: *const i64, count: usize,
    out_scope: *mut i64, out_post: *mut i64,
) -> isize {
    if df > rows || rows == 0 || rows > isize::MAX as usize / 4
        || count == 0 || count > MAX_SCOPE || count > rows
        || postings.is_null() || scope.is_null() || out_scope.is_null() || out_post.is_null()
        || !scope.is_aligned() || !out_scope.is_aligned() || !out_post.is_aligned()
    { return -1; }
    let accepted = std::slice::from_raw_parts(scope, count);
    if accepted[0] < 0 || accepted[count-1] as usize >= rows
        || accepted.windows(2).any(|p| p[0] >= p[1]) { return -1; }
    let mut previous = -1;
    let mut candidate = 0;
    let mut hits = 0;
    for i in 0..df {
        let p = postings.add(i).read_unaligned();
        if p <= previous || p as usize >= rows { return -1; }
        previous = p;
        while candidate < count && accepted[candidate] < p as i64 {
            candidate += 1;
        }
        if candidate < count && accepted[candidate] == p as i64 {
            out_scope.add(hits).write(candidate as i64);
            out_post.add(hits).write(i as i64);
            hits += 1;
            candidate += 1;
        }
    }
    hits as isize
}

/// The compound predicate in the legacy ranker applies only when its
/// intersection is nonempty in the *whole corpus*, not just the directory.
/// The Python caller supplies the same immutable posting arrays previously
/// validated by scope_intersect, with the shortest first. Streaming cursors
/// prove whether a global witness exists without allocating a dense mask.
#[no_mangle]
pub unsafe extern "C" fn af_bm25_scope_any_common(
    pointers: *const *const i32, lengths: *const usize, lists: usize,
    rows: usize,
) -> i32 {
    if lists == 0 || lists > MAX_COMPOUNDS || rows == 0
        || rows > isize::MAX as usize / 4
        || pointers.is_null() || lengths.is_null()
        || !pointers.is_aligned() || !lengths.is_aligned()
    { return -1; }
    let bases = std::slice::from_raw_parts(pointers, lists);
    let lens = std::slice::from_raw_parts(lengths, lists);
    if bases.iter().any(|p| p.is_null()) || lens.iter().any(|&n| n > rows) {
        return -1;
    }
    if lens.contains(&0) { return 0; }
    let mut cursors = [0usize; MAX_COMPOUNDS];
    for i in 0..lens[0] {
        let p = bases[0].add(i).read_unaligned();
        let mut common = true;
        for j in 1..lists {
            while cursors[j] < lens[j] && bases[j].add(cursors[j]).read_unaligned() < p {
                cursors[j] += 1;
            }
            if cursors[j] == lens[j] { return 0; }
            if bases[j].add(cursors[j]).read_unaligned() != p {
                common = false;
                break;
            }
        }
        if common { return 1; }
    }
    0
}
