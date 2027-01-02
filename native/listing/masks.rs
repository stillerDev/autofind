//! Allocation-free filename-tab filtering over lowercased, packed UTF-8 paths.
//! This accepts only exact strings, one prefix*suffix, or *literal*. All
//! other fnmatch syntax stays with the existing Unicode implementation.

#[derive(Clone, Copy)]
enum Glob<'a> {
    Exact(&'a [u8]),
    Anchors(&'a [u8], &'a [u8]),
    Contains(&'a [u8]),
}

impl<'a> Glob<'a> {
    fn parse(pattern: &'a [u8]) -> Option<Self> {
        if pattern.is_empty() || pattern.len() > 256
            || pattern.iter().any(|b| matches!(b, b'?' | b'[' | b'/' | b'\\'))
        { return None; }
        let Some(first) = pattern.iter().position(|&b| b == b'*') else {
            return Some(Self::Exact(pattern));
        };
        let suffix = &pattern[first+1..];
        if !suffix.contains(&b'*') {
            return Some(Self::Anchors(&pattern[..first], suffix));
        }
        if first == 0 && suffix.ends_with(b"*") && !suffix[..suffix.len()-1].contains(&b'*') {
            return Some(Self::Contains(&suffix[..suffix.len()-1]));
        }
        None
    }

    fn accepts(self, name: &[u8]) -> bool {
        match self {
            Self::Exact(lit) => name == lit,
            Self::Anchors(left, right) => name.len() >= left.len() + right.len()
                && name.starts_with(left) && name.ends_with(right),
            Self::Contains(lit) => {
                if lit.is_empty() { return true; }
                if lit.len() > name.len() { return false; }
                // Compare only at a possible first byte, not at every byte.
                let mut scan = name;
                while scan.len() >= lit.len() {
                    let Some(i) = scan[..=scan.len()-lit.len()].iter().position(|&b| b == lit[0])
                        else { return false; };
                    if scan[i..].starts_with(lit) { return true; }
                    scan = &scan[i+1..];
                }
                false
            }
        }
    }
}

/// Caller passes disjoint buffers and owns the writable scratch mask. No
/// partial result is published on error, and no data survives the call.
#[no_mangle]
pub unsafe extern "C" fn af_listing_tab_masks(
    data: *const u8, size: usize, offsets: *const i64, n_offsets: usize,
    encoded: *const u8, n_encoded: usize, scratch: *mut u8, rows: usize,
) -> i32 {
    if data.is_null() || size == 0 || size > isize::MAX as usize
        || offsets.is_null() || !(2..=isize::MAX as usize / 8).contains(&n_offsets)
        || rows != n_offsets-1 || encoded.is_null() || !(1..=2048).contains(&n_encoded)
        || scratch.is_null()
    { return 0; }
    let bytes = std::slice::from_raw_parts(data, size);
    let patterns = std::slice::from_raw_parts(encoded, n_encoded);
    let mut globs = [Glob::Exact(&[]); 16];
    let mut count = 0;
    for pattern in patterns.split(|&b| b == 0) {
        let Some(glob) = Glob::parse(pattern) else { return 0; };
        if count == globs.len() { return 0; }
        globs[count] = glob;
        count += 1;
    }
    let mask = std::slice::from_raw_parts_mut(scratch, rows);
    for (i, eligible) in mask.iter_mut().enumerate() {
        if *eligible == 0 { continue; }
        let start = offsets.add(i).read_unaligned();
        let end = offsets.add(i + 1).read_unaligned();
        if start < 0 || end <= start || end as usize > size { return 0; }
        let row = &bytes[start as usize..end as usize];
        if row.last() != Some(&0) { return 0; }
        let path = &row[..row.len()-1];
        // Non-path records containing embedded NULs keep the legacy oracle.
        if path.contains(&0) { return 0; }
        let start_name = path.iter().rposition(|&b| b == b'/' || b == b'\\')
            .map_or(0, |p| p+1);
        let name = &path[start_name..];
        *eligible = globs[..count].iter().any(|&g| g.accepts(name)) as u8;
    }
    1
}
