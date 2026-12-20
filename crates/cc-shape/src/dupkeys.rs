//! Duplicate JSON object keys in raw request bytes (C3 R4 follow-up).
//!
//! `serde_json` keeps the last of two equal keys, but a body forwarded unchanged keeps its original bytes, which a
//! first-wins provider parser would read differently from what was scanned. [`has_duplicate_keys`] reads the raw
//! bytes once and reports whether any object, at any depth, repeats a key. Keys are compared after JSON unescaping,
//! so `"a"` and `"\u0061"` are the same key. Work is linear in the body size; nothing panics.
use serde::de::{DeserializeSeed, MapAccess, SeqAccess, Visitor};
use std::cell::Cell;
use std::collections::HashSet;
use std::fmt;

struct Seed<'a>(&'a Cell<bool>);

impl<'de> DeserializeSeed<'de> for Seed<'_> {
    type Value = ();
    fn deserialize<D: serde::Deserializer<'de>>(self, d: D) -> Result<(), D::Error> {
        d.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Seed<'_> {
    type Value = ();
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("any JSON value")
    }
    fn visit_bool<E>(self, _: bool) -> Result<(), E> {
        Ok(())
    }
    fn visit_i64<E>(self, _: i64) -> Result<(), E> {
        Ok(())
    }
    fn visit_u64<E>(self, _: u64) -> Result<(), E> {
        Ok(())
    }
    fn visit_f64<E>(self, _: f64) -> Result<(), E> {
        Ok(())
    }
    fn visit_str<E>(self, _: &str) -> Result<(), E> {
        Ok(())
    }
    fn visit_unit<E>(self) -> Result<(), E> {
        Ok(())
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        while seq.next_element_seed(Seed(self.0))?.is_some() {}
        Ok(())
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<(), A::Error> {
        let mut seen: HashSet<String> = HashSet::new();
        while let Some(k) = map.next_key::<String>()? {
            if !seen.insert(k) {
                self.0.set(true);
            }
            map.next_value_seed(Seed(self.0))?;
        }
        Ok(())
    }
}

/// True when any JSON object in `body` (at any depth) has the same key twice, compared after unescaping. A body
/// that does not parse (or nests deeper than serde_json's limit) reports what was found before the error; callers
/// refuse such a body as `invalid_body` anyway.
pub fn has_duplicate_keys(body: &[u8]) -> bool {
    let found = Cell::new(false);
    let mut de = serde_json::Deserializer::from_slice(body);
    let _ = Seed(&found).deserialize(&mut de);
    found.get()
}

#[cfg(test)]
mod tests {
    use super::has_duplicate_keys as dup;

    #[test]
    fn top_level_and_nested() {
        assert!(dup(br#"{"input":"a","input":"b"}"#));
        assert!(dup(br#"{"x":{"y":1,"z":{"k":1,"k":2}}}"#));
        assert!(!dup(br#"{"input":"a","instructions":"b"}"#));
    }

    #[test]
    fn escapes_are_unified() {
        assert!(dup(br#"{"a":1,"\u0061":2}"#));
        assert!(dup(br#"{"a\n":1,"a\u000a":2}"#));
        assert!(!dup(br#"{"a":1,"\u0062":2}"#));
    }

    #[test]
    fn inside_arrays_of_objects() {
        assert!(dup(br#"{"input":[{"role":"user"},{"type":"m","type":"n"}]}"#));
        assert!(dup(br#"[[{"a":1,"a":1}]]"#));
    }

    #[test]
    fn same_key_in_different_objects_is_fine() {
        assert!(!dup(br#"{"input":[{"type":"m","content":"x"},{"type":"m","content":"y"}],"a":{"type":1}}"#));
        assert!(!dup(br#"{"a":{"a":{"a":1}}}"#));
        assert!(!dup(b"{}"));
        assert!(!dup(b""));
    }

    #[test]
    fn huge_keys_and_junk() {
        let k = "k".repeat(2_000_000);
        assert!(dup(format!(r#"{{"{k}":1,"{k}":2}}"#).as_bytes()));
        assert!(!dup(format!(r#"{{"{k}":1,"{k}x":2}}"#).as_bytes()));
        assert!(!dup(b"{not json"));
        assert!(!dup(&[0xff, 0xfe, 0x7b]));
    }
}
