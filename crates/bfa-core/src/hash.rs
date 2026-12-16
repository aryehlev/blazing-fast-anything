//! Content hashing for the candidate store.

use sha2::{Digest, Sha256};

pub fn hex_prefix(bytes: &[u8], n: usize) -> String {
    crate::value::hex(bytes).chars().take(n).collect()
}

/// Full SHA-256 of a byte string, hex encoded.
pub fn sha256_hex(bytes: &[u8]) -> String {
    crate::value::hex(&Sha256::digest(bytes))
}

/// Hash a sequence of byte strings with unambiguous framing.
pub fn hash_parts<I, T>(parts: I) -> String
where
    I: IntoIterator<Item = T>,
    T: AsRef<[u8]>,
{
    let mut h = Sha256::new();
    for p in parts {
        let p = p.as_ref();
        h.update((p.len() as u64).to_le_bytes());
        h.update(p);
    }
    hex_prefix(&h.finalize(), 16)
}

#[cfg(test)]
mod tests {
    #[test]
    fn framing_matters() {
        assert_ne!(super::hash_parts(["ab", "c"]), super::hash_parts(["a", "bc"]));
    }
}
