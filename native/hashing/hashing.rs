//! Exact hashing-384 feature counter and CRC32 bucket accumulator.
//! Python still owns lowercasing/tokenization and NumPy normalization.
use std::collections::HashMap;
use std::slice;
const DIM: usize = 384;
const N: usize = 4;
const WG: f64 = 0.35;
const fn crc_table() -> [u32; 256] {
    let mut table = [0; 256]; let mut i = 0;
    while i < 256 {
        let mut c = i as u32; let mut j = 0;
        while j < 8 { c = if c & 1 != 0 { 0xedb88320 ^ (c >> 1) } else { c >> 1 }; j += 1; }
        table[i] = c; i += 1;
    }
    table
}
const CRC: [u32; 256] = crc_table();
#[inline]
fn crc32(bytes: &[u8]) -> u32 {
    let mut c: u32 = !0;
    for &b in bytes { c = CRC[((c ^ b as u32) & 255) as usize] ^ (c >> 8); }
    !c
}
#[inline]
fn add<'a>(key: &'a [u8], weight: f64, slots: &mut HashMap<&'a [u8],usize>, ordered: &mut Vec<(&'a [u8],f64)>) {
    // Python dictionaries update a repeated feature without moving its first
    // insertion position. Float64 addition order matters for repeated grams.
    if let Some(&i) = slots.get(key) { ordered[i].1 += weight; }
    else { slots.insert(key,ordered.len()); ordered.push((key,weight)); }
}
fn accumulate(tokens: &str, float32_add: bool) -> [f32; DIM] {
    let mut vec = [0.0_f32; DIM];
    let mut slots = HashMap::new();
    let mut features = Vec::new();
    let mut boundaries = Vec::new();
    for token in tokens.split('\0') {
        if token.is_ascii() {
            let bytes=token.as_bytes();
            if bytes.len() < 2 { continue; }
            add(bytes,1.0,&mut slots,&mut features);
            if bytes.len() >= N+1 {
                for gram in bytes.windows(N) { add(gram,WG,&mut slots,&mut features); }
            }
        } else {
            boundaries.clear();
            boundaries.extend(token.char_indices().map(|(i,_)|i));
            let chars=boundaries.len();
            if chars < 2 { continue; }
            boundaries.push(token.len());
            let bytes=token.as_bytes();
            add(bytes,1.0,&mut slots,&mut features);
            if chars >= N+1 {
                for i in 0..=chars-N { add(&bytes[boundaries[i]..boundaries[i+N]],WG,&mut slots,&mut features); }
            }
        }
    }
    for (feature,weight) in features {
        let digest=crc32(feature); let i=(digest as usize)%DIM;
        let signed=if (digest>>20)&1 !=0 {weight} else {-weight};
        // NumPy 2 implements weak Python scalar promotion, but NumPy 1 may
        // use float64 then cast. The Python adapter determines which mode is
        // active and validates exact probe arithmetic before trusting native.
        if float32_add { vec[i] += signed as f32; }
        else { vec[i]=(vec[i] as f64 + signed) as f32; }
    }
    vec
}
#[no_mangle]
pub extern "C" fn af_hashing_abi() -> u32 { 1 }
/// Caller owns input byte slice and non-overlapping writable 384 float32
/// buffer. Neither pointer escapes. Returns 1 on success, 0 to fall back.
#[no_mangle]
pub unsafe extern "C" fn af_hash_accumulate(
    tokens: *const u8, len: usize, float32_add: bool, output: *mut f32, output_len: usize,
) -> i32 {
    if output.is_null() || output_len != DIM || tokens.is_null() { return 0; }
    let bytes=slice::from_raw_parts(tokens,len);
    let Ok(text)=std::str::from_utf8(bytes) else { return 0; };
    let vector=accumulate(text,float32_add);
    std::ptr::copy_nonoverlapping(vector.as_ptr(),output,DIM);
    1
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test] fn crc_reference() { assert_eq!(crc32(b"123456789"),0xcbf43926); }
    #[test] fn single_word() { let v=accumulate("abc",true); assert_eq!(v.iter().filter(|x|**x!=0.0).count(),1); }
    #[test] fn empty_and_unicode() { assert_eq!(accumulate("a\0\u{0430}",true),[0.0;DIM]); assert_ne!(accumulate("\u{0430}\u{0431}\u{0432}\u{0433}\u{0434}",true),[0.0;DIM]); }
}
