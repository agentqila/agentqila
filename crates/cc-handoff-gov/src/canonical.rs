//! Canonical JSON and the project keys: the exact bytes a MAC is computed over, and the keyed digests that let a
//! decision record name content without containing it.
use serde_json::Value;

/// Context string for the package MAC subkey (blake3 `derive_key`).
const MAC_CONTEXT: &str = "cc-handoff-gov 2026-10-16 package mac";
/// Context string for the content digest subkey.
const DIGEST_CONTEXT: &str = "cc-handoff-gov 2026-10-16 content digest";

/// `v` as compact JSON with object keys sorted at every depth. Written by hand so the bytes never depend on
/// serde_json's map-ordering feature, which another crate in the build could switch on.
///
/// Nesting deeper than [`MAX_DEPTH`] (serde_json's own parse limit) is an error, never unbounded recursion.
pub fn canonical_json(v: &Value) -> Result<String, TooDeep> {
    let mut out = String::new();
    write(v, &mut out, 0)?;
    Ok(out)
}

/// The deepest nesting [`canonical_json`] accepts: serde_json's parse limit.
pub const MAX_DEPTH: usize = 128;

/// A value nested deeper than [`MAX_DEPTH`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TooDeep;

impl std::fmt::Display for TooDeep {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "json nested deeper than {MAX_DEPTH}")
    }
}

fn write(v: &Value, out: &mut String, depth: usize) -> Result<(), TooDeep> {
    if depth > MAX_DEPTH {
        return Err(TooDeep);
    }
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            out.push('{');
            for (i, k) in keys.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(&Value::String((*k).clone()).to_string());
                out.push(':');
                write(&m[k.as_str()], out, depth + 1)?;
            }
            out.push('}');
        }
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write(x, out, depth + 1)?;
            }
            out.push(']');
        }
        other => out.push_str(&other.to_string()),
    }
    Ok(())
}

/// Two subkeys derived from one 32-byte project key: one for package MACs, one for content digests. The project
/// key itself is never used directly and never leaves the host.
pub struct Keys {
    mac: [u8; 32],
    digest: [u8; 32],
}

impl Keys {
    /// Derive both subkeys from the project key.
    pub fn new(project_key: &[u8; 32]) -> Self {
        Self { mac: blake3::derive_key(MAC_CONTEXT, project_key), digest: blake3::derive_key(DIGEST_CONTEXT, project_key) }
    }

    /// The keyed MAC of `bytes`. `blake3::Hash` compares in constant time.
    pub fn mac(&self, bytes: &[u8]) -> blake3::Hash {
        blake3::keyed_hash(&self.mac, bytes)
    }

    /// A 32-hex keyed digest of `bytes`: equal inputs give equal digests, but without the key a digest cannot be
    /// checked against a guessed value (so a record naming a short item, such as one SSN, does not reveal it).
    pub fn digest(&self, bytes: &[u8]) -> String {
        blake3::keyed_hash(&self.digest, bytes).to_hex().as_str()[..32].to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn keys_are_sorted_at_every_depth_and_output_is_compact() {
        let v = json!({"b": 1, "a": {"z": [true, null, "x"], "m": 2.5}});
        assert_eq!(canonical_json(&v).unwrap(), r#"{"a":{"m":2.5,"z":[true,null,"x"]},"b":1}"#);
    }

    #[test]
    fn strings_are_escaped_as_json() {
        assert_eq!(canonical_json(&json!({"k\"": "line\nbreak"})).unwrap(), r#"{"k\"":"line\nbreak"}"#);
    }

    #[test]
    fn nesting_beyond_the_bound_is_an_error_not_a_stack_overflow() {
        let mut v = json!(1);
        for _ in 0..MAX_DEPTH {
            v = json!([v]);
        }
        assert!(canonical_json(&v).is_ok(), "{MAX_DEPTH} levels of array around a scalar is the limit");
        let too_deep = json!([v]);
        assert_eq!(canonical_json(&too_deep), Err(TooDeep));
        let mut huge = json!(1);
        for _ in 0..100_000 {
            huge = Value::Array(vec![huge]); // built by hand: json! would clone recursively
        }
        assert_eq!(canonical_json(&huge), Err(TooDeep));
        std::mem::forget(huge); // dropping a 100k-deep value would itself recurse
    }

    #[test]
    fn known_answer_pins_both_derive_key_contexts() {
        let k = Keys::new(&[7u8; 32]);
        assert_eq!(k.mac(b"cc-handoff-gov kat").to_hex().as_str(), "0427e9e666e76efdc58c106a9492dfa370db72201ec8539e3bab32e28603dd7b");
        assert_eq!(k.digest(b"cc-handoff-gov kat"), "2db940159917d7db28829a5f38b92ba7");
    }

    #[test]
    fn digests_depend_on_the_key_and_are_32_hex() {
        let a = Keys::new(&[1u8; 32]);
        let b = Keys::new(&[2u8; 32]);
        let d = a.digest(b"123-45-6789");
        assert_eq!(d.len(), 32);
        assert!(d.chars().all(|c| c.is_ascii_hexdigit()));
        assert_eq!(d, a.digest(b"123-45-6789"));
        assert_ne!(d, b.digest(b"123-45-6789"));
        assert_ne!(d, blake3::hash(b"123-45-6789").to_hex().as_str()[..32].to_string());
    }

    #[test]
    fn mac_and_digest_subkeys_differ() {
        let k = Keys::new(&[7u8; 32]);
        assert_ne!(k.mac(b"x").to_hex().as_str()[..32].to_string(), k.digest(b"x"));
    }
}
