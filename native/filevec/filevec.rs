#[no_mangle]
pub extern "C" fn af_filevec_abi() -> u32 { 1 }

/// One row's byte contributions are added in the same ascending column order
/// as NumPy's original repeated float32 adds. Inputs are borrowed for this call.
#[no_mangle]
pub unsafe extern "C" fn af_filevec_scores(
    bits: *const u8, rows: usize, cols: usize,
    tables: *const f32, table_len: usize,
    active: *const u32, count: usize,
    output: *mut f32, output_len: usize,
) -> i32 {
    let byte_len = match rows.checked_mul(cols) { Some(v) => v, None => return 0 };
    if rows == 0 || cols == 0 || count == 0 || count > cols || output_len != rows
        || count.checked_mul(256) != Some(table_len)
        || byte_len > isize::MAX as usize || table_len > isize::MAX as usize / 4
        || rows > isize::MAX as usize / 4 || count > isize::MAX as usize / 4
        || bits.is_null() || tables.is_null() || active.is_null() || output.is_null()
        || !tables.is_aligned() || !active.is_aligned() || !output.is_aligned()
    { return 0; }
    let data = std::slice::from_raw_parts(bits, byte_len);
    let lut = std::slice::from_raw_parts(tables, table_len);
    let columns = std::slice::from_raw_parts(active, count);
    let scores = std::slice::from_raw_parts_mut(output, rows);
    if columns.iter().any(|&col| col as usize >= cols)
        || columns.windows(2).any(|p| p[0] >= p[1]) { return 0; }
    for (row, score) in data.chunks_exact(cols).zip(scores.iter_mut()) {
        let mut acc = 0.0f32;
        for (i, &col) in columns.iter().enumerate() {
            let byte = *row.get_unchecked(col as usize) as usize;
            acc += *lut.get_unchecked(i * 256 + byte);
        }
        *score = acc;
    }
    1
}
