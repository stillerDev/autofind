/// Exact fused thumbnail row sharpness for AutoFind Indra.
///
/// Keep the original f32 expression order. In particular do not replace
/// coordinate products with recurrences or fused multiply-add, and round each
/// pixel to nearest-even before summing it. Only the rotated thumbnail and
/// coordinate/sampling grids are eliminated.
const MAX_SIDE: usize = 800;

#[no_mangle]
pub extern "C" fn af_indra_deskew_abi() -> u32 {
    1
}

#[inline]
fn sample(gray: &[u8], w: usize, h: usize, x: i32, y: i32) -> f32 {
    if x >= 0 && y >= 0 && x < w as i32 && y < h as i32 {
        // Bounds are proven by the coordinate guard and validated input length.
        unsafe { *gray.get_unchecked(y as usize * w + x as usize) as f32 }
    } else {
        0.0
    }
}

fn sharpness(gray: &[u8], w: usize, h: usize, sin: f32, cos: f32) -> u64 {
    let cx = w as f32 * 0.5;
    let cy = h as f32 * 0.5;
    let mut previous = 0i64;
    let mut score = 0u64;
    for y in 0..h {
        let dy = y as f32 - cy;
        let sdy = sin * dy;
        let cdy = cos * dy;
        let mut row = 0i64;
        for x in 0..w {
            let dx = x as f32 - cx;
            let sx = (cos * dx - sdy) + cx;
            let sy = (sin * dx + cdy) + cy;
            let x0 = sx.floor();
            let y0 = sy.floor();
            let fx = sx - x0;
            let fy = sy - y0;
            let ix = x0 as i32;
            let iy = y0 as i32;
            let (a, b, c, d);
            if ix >= 0 && iy >= 0 && ix < w as i32 - 1 && iy < h as i32 - 1 {
                // Common interior case: one proven neighborhood rather than
                // four branches and four independent index computations.
                let at = iy as usize * w + ix as usize;
                unsafe {
                    a = *gray.get_unchecked(at) as f32;
                    b = *gray.get_unchecked(at + 1) as f32;
                    c = *gray.get_unchecked(at + w) as f32;
                    d = *gray.get_unchecked(at + w + 1) as f32;
                }
            } else {
                a = sample(gray, w, h, ix, iy);
                b = sample(gray, w, h, ix + 1, iy);
                c = sample(gray, w, h, ix, iy + 1);
                d = sample(gray, w, h, ix + 1, iy + 1);
            }
            let top = a * (1.0 - fx) + b * fx;
            let bottom = c * (1.0 - fx) + d * fx;
            let out = top * (1.0 - fy) + bottom * fy;
            row += out.round_ties_even().clamp(0.0, 255.0) as i64;
        }
        if y != 0 {
            let diff = row - previous;
            score += (diff * diff) as u64;
        }
        previous = row;
    }
    score
}

/// Borrow a contiguous u8 thumbnail only for this call. Both dimensions are
/// limited to the Python algorithm's 800 px thumbnails; even the worst-case
/// sum (799 * (255 * 800)^2) is below 2^45, exactly representable in f64.
#[no_mangle]
pub unsafe extern "C" fn af_indra_row_sharpness(
    data: *const u8,
    len: usize,
    width: usize,
    height: usize,
    sin: f32,
    cos: f32,
) -> u64 {
    if data.is_null()
        || width == 0
        || width > MAX_SIDE
        || height == 0
        || height > MAX_SIDE
        || width.checked_mul(height) != Some(len)
        || !sin.is_finite()
        || sin.abs() > 1.0
        || !cos.is_finite()
        || cos.abs() > 1.0
    {
        return u64::MAX;
    }
    sharpness(
        std::slice::from_raw_parts(data, len),
        width,
        height,
        sin,
        cos,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_zero_turn() {
        let data = [1u8, 2, 3, 10, 20, 30, 0, 0, 0];
        assert_eq!(sharpness(&data, 3, 3, 0., 1.), 54 * 54 + 60 * 60);
    }

    #[test]
    fn validates_before_dereference() {
        let data = [1u8];
        unsafe {
            assert_eq!(
                af_indra_row_sharpness(data.as_ptr(), 1, 900, 1, 0., 1.),
                u64::MAX
            );
            assert_eq!(
                af_indra_row_sharpness(data.as_ptr(), 1, 1, 2, 0., 1.),
                u64::MAX
            );
            assert_eq!(
                af_indra_row_sharpness(data.as_ptr(), 1, 1, 1, f32::NAN, 1.),
                u64::MAX
            );
            assert_eq!(
                af_indra_row_sharpness(std::ptr::null(), 1, 1, 1, 0., 1.),
                u64::MAX
            );
        }
    }

    #[test]
    fn maximum_exact_bound() {
        let mut pixels = vec![0u8; 800 * 800];
        for row in pixels.chunks_exact_mut(800).skip(1).step_by(2) {
            row.fill(255);
        }
        let expected = 799 * (255u64 * 800).pow(2);
        assert!(expected < (1u64 << 45));
        assert_eq!(sharpness(&pixels, 800, 800, 0., 1.), expected);
    }
}
