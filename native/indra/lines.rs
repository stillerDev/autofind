//! Allocation-free reduction of already labelled Indra detector pixels.
//! No segmentation, model inference, decoding of language or reading order.

#[no_mangle]
pub extern "C" fn af_indra_abi() -> u32 {
    1
}

/// Inputs are immutable, contiguous, native-endian, and disjoint from all
/// scratch outputs. Outputs have component_count elements apiece. Failure
/// leaves these *private scratch* outputs unusable; the caller discards them.
#[no_mangle]
pub unsafe extern "C" fn af_indra_reduce_lines(
    labels: *const i32, top: *const f32, bottom: *const f32,
    h: usize, w: usize, component_count: usize,
    counts: *mut i64, top_sum: *mut f64, bottom_sum: *mut f64,
    left: *mut i64, right: *mut i64,
) -> i32 {
    let Some(pixels) = h.checked_mul(w) else { return 0; };
    if h == 0 || w == 0 || h > 8_388_608 || w > 8_388_608
        || pixels > isize::MAX as usize / 4
        || component_count == 0 || component_count > pixels
        || component_count > isize::MAX as usize / 8
        || labels.is_null() || top.is_null() || bottom.is_null()
        || counts.is_null() || top_sum.is_null() || bottom_sum.is_null()
        || left.is_null() || right.is_null()
        || !labels.is_aligned() || !top.is_aligned() || !bottom.is_aligned()
        || !counts.is_aligned() || !top_sum.is_aligned() || !bottom_sum.is_aligned()
        || !left.is_aligned() || !right.is_aligned()
    { return 0; }
    let labels = std::slice::from_raw_parts(labels, pixels);
    let top = std::slice::from_raw_parts(top, pixels);
    let bottom = std::slice::from_raw_parts(bottom, pixels);
    let counts = std::slice::from_raw_parts_mut(counts, component_count);
    let top_sum = std::slice::from_raw_parts_mut(top_sum, component_count);
    let bottom_sum = std::slice::from_raw_parts_mut(bottom_sum, component_count);
    let left = std::slice::from_raw_parts_mut(left, component_count);
    let right = std::slice::from_raw_parts_mut(right, component_count);
    counts.fill(0);
    top_sum.fill(0.0);
    bottom_sum.fill(0.0);
    left.fill(w as i64);
    right.fill(-1);

    // Exactly the NumPy C-order masked rows/columns. Materializing coordinates
    // and weights would duplicate both the detector planes and labels.
    for (r, row) in labels.chunks_exact(w).enumerate() {
        let cy = (r as f32 + 0.5f32) * 2.0f32;
        let base = r*w;
        for (c, &label) in row.iter().enumerate() {
            if label == 0 { continue; }
            if label < 1 || label as usize > component_count { return 0; }
            let at = base+c;
            let a = cy - top[at];
            let b = cy + bottom[at];
            if !a.is_finite() || !b.is_finite() { return 0; }
            let i = label as usize - 1;
            counts[i] += 1;
            // np.bincount casts the float32 weights to f64 and adds in record
            // order, independently for each bin. Keep every operation's width.
            top_sum[i] += a as f64;
            bottom_sum[i] += b as f64;
            left[i] = left[i].min(c as i64);
            right[i] = right[i].max(c as i64);
        }
    }
    1
}
