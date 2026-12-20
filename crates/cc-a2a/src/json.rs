//! Strict JSON and RFC 8785 canonical JSON (JCS).
//!
//! - [`parse`] reads JSON text and refuses any object that repeats a key (after unescaping), so a message cannot say
//!   one thing to the gate and another to a lenient parser upstream. It tells "not JSON" from "repeats a key" because
//!   the method check answers them with different JSON-RPC codes. The strict visitor is the MCP gate's
//!   (`cc_catalog::mcp_gate`, crate-private there), copied.
//! - [`jcs`] writes a value as RFC 8785 canonical JSON: object members sorted by the UTF-16 code units of their names,
//!   no whitespace, strings escaped as ECMAScript `JSON.stringify` does, numbers written as ECMAScript writes an IEEE
//!   754 double (so `1.0` and `1` are the same, `1e21` is `1e+21`).
//!
//! Numbers are parsed by serde_json without its `float_roundtrip` feature (not enabled here: features unify across
//! the workspace), so a decimal with more than 15-17 significant digits may land one ULP away from the correctly
//! rounded double. The digest stays deterministic for the same text, and the canonical text written from the parsed
//! value round-trips exactly in any conforming parser, which is what the republished card's signature needs.
//!
//! serde_json's own nesting limit (128) bounds every recursion here; nothing panics on any input.

use serde::de::{self, Deserializer, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::fmt;

/// Why text is not accepted as strict JSON.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum JsonError {
    /// Not JSON at all (or a number that is not finite).
    NotJson,
    /// JSON, but an object repeats a key.
    DuplicateKey,
}

struct Strict(Value);

impl<'de> Deserialize<'de> for Strict {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        d.deserialize_any(StrictVisitor).map(Strict)
    }
}

struct StrictVisitor;

impl<'de> Visitor<'de> for StrictVisitor {
    type Value = Value;

    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a JSON value")
    }
    fn visit_bool<E>(self, v: bool) -> Result<Value, E> {
        Ok(Value::Bool(v))
    }
    fn visit_i64<E>(self, v: i64) -> Result<Value, E> {
        Ok(Value::from(v))
    }
    fn visit_u64<E>(self, v: u64) -> Result<Value, E> {
        Ok(Value::from(v))
    }
    fn visit_f64<E: de::Error>(self, v: f64) -> Result<Value, E> {
        serde_json::Number::from_f64(v)
            .map(Value::Number)
            .ok_or_else(|| E::custom("not a finite number"))
    }
    fn visit_str<E>(self, v: &str) -> Result<Value, E> {
        Ok(Value::String(v.to_owned()))
    }
    fn visit_string<E>(self, v: String) -> Result<Value, E> {
        Ok(Value::String(v))
    }
    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_none<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut s: A) -> Result<Value, A::Error> {
        let mut out = Vec::new();
        while let Some(Strict(x)) = s.next_element()? {
            out.push(x);
        }
        Ok(Value::Array(out))
    }
    fn visit_map<A: MapAccess<'de>>(self, mut m: A) -> Result<Value, A::Error> {
        let mut out = Map::new();
        while let Some(k) = m.next_key::<String>()? {
            if out.contains_key(&k) {
                return Err(de::Error::custom("duplicate key"));
            }
            let Strict(v) = m.next_value()?;
            out.insert(k, v);
        }
        Ok(Value::Object(out))
    }
}

/// `text` as JSON; an object that repeats a key anywhere is [`JsonError::DuplicateKey`].
pub fn parse(text: &str) -> Result<Value, JsonError> {
    match serde_json::from_str::<Strict>(text) {
        Ok(Strict(v)) => Ok(v),
        // Only a lenient parse can tell a repeated key from text that is not JSON.
        Err(_) => match serde_json::from_str::<de::IgnoredAny>(text) {
            Ok(_) => Err(JsonError::DuplicateKey),
            Err(_) => Err(JsonError::NotJson),
        },
    }
}

/// `text` as JSON, `None` when it is not JSON or repeats a key.
pub fn parse_strict(text: &str) -> Option<Value> {
    parse(text).ok()
}

/// RFC 8785 canonical JSON text of `v`.
pub fn jcs(v: &Value) -> String {
    let mut out = String::with_capacity(256);
    write_jcs(v, &mut out);
    out
}

/// Appends the RFC 8785 form of `v` to `out`.
pub fn write_jcs(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => write_number(n.as_f64().unwrap_or(0.0), out),
        Value::String(s) => write_string(s, out),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_jcs(x, out);
            }
            out.push(']');
        }
        Value::Object(o) => {
            let mut members: Vec<(&String, &Value)> = o.iter().collect();
            members.sort_by(|a, b| utf16_cmp(a.0, b.0));
            out.push('{');
            for (i, (k, x)) in members.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_string(k, out);
                out.push(':');
                write_jcs(x, out);
            }
            out.push('}');
        }
    }
}

/// Orders two strings by their UTF-16 code units (RFC 8785 §3.2.3).
pub fn utf16_cmp(a: &str, b: &str) -> std::cmp::Ordering {
    a.encode_utf16().cmp(b.encode_utf16())
}

/// A string as ECMAScript `JSON.stringify` writes it (Rust strings hold no lone surrogates).
fn write_string(s: &str, out: &mut String) {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{8}' => out.push_str("\\b"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\u{c}' => out.push_str("\\f"),
            '\r' => out.push_str("\\r"),
            c if (c as u32) < 0x20 => {
                let b = c as u32 as usize;
                out.push_str("\\u00");
                out.push(HEX[b >> 4] as char);
                out.push(HEX[b & 15] as char);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// A finite double as ECMAScript's Number::toString writes it (ECMA-262 §6.1.6.1.20).
fn write_number(f: f64, out: &mut String) {
    if f == 0.0 || !f.is_finite() {
        out.push('0');
        return;
    }
    if f < 0.0 {
        out.push('-');
    }
    // Rust's `{:e}` writes the shortest digits that round-trip: "d[.ddd]e<exp>".
    let sci = format!("{:e}", f.abs());
    let (mantissa, exp) = sci.split_once('e').unwrap_or((sci.as_str(), "0"));
    let digits: String = mantissa.chars().filter(|c| *c != '.').collect();
    let e: i32 = exp.parse().unwrap_or(0);
    let k = digits.len() as i32;
    let n = e + 1;
    if k <= n && n <= 21 {
        out.push_str(&digits);
        out.extend(std::iter::repeat_n('0', (n - k) as usize));
    } else if 0 < n && n <= 21 {
        out.push_str(&digits[..n as usize]);
        out.push('.');
        out.push_str(&digits[n as usize..]);
    } else if -6 < n && n <= 0 {
        out.push_str("0.");
        out.extend(std::iter::repeat_n('0', (-n) as usize));
        out.push_str(&digits);
    } else {
        out.push_str(&digits[..1]);
        if k > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        out.push('e');
        out.push(if n >= 1 { '+' } else { '-' });
        out.push_str(&(n - 1).abs().to_string());
    }
}

/// Lowercase hex of `bytes`.
pub fn hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        s.push(HEX[(b >> 4) as usize] as char);
        s.push(HEX[(b & 15) as usize] as char);
    }
    s
}

/// SHA-256 hex of `bytes`.
pub fn sha256_hex(bytes: &[u8]) -> String {
    hex(&Sha256::digest(bytes))
}

/// Whether `d` is a SHA-256 hex digest (64 lowercase hex characters).
pub fn digest_valid(d: &str) -> bool {
    d.len() == 64 && d.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn num(text: &str) -> String {
        jcs(&parse(text).unwrap())
    }

    #[test]
    fn numbers_follow_ecmascript() {
        // RFC 8785 appendix B and the ECMAScript rules.
        for (input, want) in [
            ("0", "0"),
            ("-0", "0"),
            ("-0.0", "0"),
            ("1", "1"),
            ("1.0", "1"),
            ("-1", "-1"),
            ("4.5", "4.5"),
            ("0.002", "0.002"),
            ("0.000001", "0.000001"),
            ("0.0000001", "1e-7"),
            ("1e21", "1e+21"),
            ("1e20", "100000000000000000000"),
            ("1E400", "0"), // not finite: refused by parse, see below
            ("9007199254740993", "9007199254740992"),
            ("1.5e-10", "1.5e-10"),
            ("333333333.3333333", "333333333.3333333"),
            ("0.1", "0.1"),
            ("-5e-324", "-5e-324"),
            ("1.7976931348623157e308", "1.7976931348623157e+308"),
        ] {
            if input == "1E400" {
                assert!(parse(input).is_err());
                continue;
            }
            assert_eq!(num(input), want, "{input}");
        }
    }

    #[test]
    fn keys_sort_by_utf16_and_strings_escape_like_json_stringify() {
        // U+10000 (surrogates D800 DC00) sorts before U+FB33 in UTF-16, after it in UTF-8 / code points.
        let v = json!({"\u{fb33}": 1, "\u{10000}": 2, "b": 3, "a": "x\u{1}\n\"\\/\u{7f}\u{2028}"});
        assert_eq!(
            jcs(&v),
            "{\"a\":\"x\\u0001\\n\\\"\\\\/\u{7f}\u{2028}\",\"b\":3,\"\u{10000}\":2,\"\u{fb33}\":1}"
        );
    }

    #[test]
    fn duplicate_keys_are_told_apart_from_garbage() {
        assert_eq!(parse("{\"a\":1,\"a\":2}"), Err(JsonError::DuplicateKey));
        assert_eq!(
            parse("[{\"x\":{\"a\":1,\"\\u0061\":2}}]"),
            Err(JsonError::DuplicateKey)
        );
        assert_eq!(parse("{\"a\":"), Err(JsonError::NotJson));
        assert_eq!(parse(""), Err(JsonError::NotJson));
        let deep = "[".repeat(10_000);
        assert_eq!(parse(&deep), Err(JsonError::NotJson));
    }

    #[test]
    fn digests() {
        assert!(digest_valid(&sha256_hex(b"x")));
        assert!(!digest_valid("ABC"));
    }
}
