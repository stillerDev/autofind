use pyo3::prelude::*;

/// Compute AutoFind's 63-bit SQLite-safe character mask.
///
/// Python owns Unicode lowercasing so Rust sees the exact same scalar values
/// as the existing implementation.
#[pyfunction]
fn char_mask_lowered(text: &str) -> u64 {
    let mut mask = 0_u64;
    for ch in text.chars() {
        let bit = match ch {
            'a'..='z' => ch as u32 - 'a' as u32,
            '0'..='9' => 26 + ch as u32 - '0' as u32,
            '_' => 36,
            '-' => 37,
            '.' => 38,
            '/' | '\\' => 39,
            ' ' => 40,
            _ => 41 + ch as u32 % 21,
        };
        mask |= 1_u64 << (bit % 63);
    }
    mask
}

#[pymodule]
fn afmask(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(char_mask_lowered, module)?)?;
    Ok(())
}
