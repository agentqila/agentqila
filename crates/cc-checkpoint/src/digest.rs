//! The reuse scope and the keyed digests (CR4, CR6).
//!
//! Every digest is BLAKE3 keyed with the install [`Key`], domain-separated (`"scope"`, `"item"`, `"out"`, `"seen"`,
//! `"mac"`, plus `"fp"` for the key fingerprint), length-framed and truncated to 16 bytes. Item, output and seen
//! digests also include the scope id, so a digest from one conversation or workspace means nothing in another, and
//! two conversations sending the same text store unrelated digests (nothing links them, even with read access to the
//! store). Without the key, a digest cannot be confirmed against guessed text.

use crate::key::Key;
use crate::Error;

/// A 128-bit keyed digest.
pub type Digest = [u8; 16];

/// The separator between the parts of a scope string (ASCII unit separator, U+001F).
pub const SCOPE_SEPARATOR: char = '\u{1f}';
/// The longest accepted scope part (namespace, workspace or conversation), in bytes.
pub const MAX_SCOPE_PART: usize = 512;

/// The reuse scope string `ns ␟ workspace ␟ conv` (CR6) passed to the compiler's result cache as `reuse_scope`, so
/// the result cache is keyed by workspace and conversation too.
///
/// `ns` (`"proxy"` for the proxy) and `conv` must be non-empty; `workspace` is `""` in local mode. A part longer
/// than [`MAX_SCOPE_PART`] bytes or containing [`SCOPE_SEPARATOR`] is refused ([`Error::BadScope`]), so two
/// different triples never give the same string.
pub fn scope(ns: &str, workspace: &str, conv: &str) -> Result<String, Error> {
    if ns.is_empty() || conv.is_empty() {
        return Err(Error::BadScope);
    }
    for part in [ns, workspace, conv] {
        if part.len() > MAX_SCOPE_PART || part.contains(SCOPE_SEPARATOR) {
            return Err(Error::BadScope);
        }
    }
    let mut s = String::with_capacity(ns.len() + workspace.len() + conv.len() + 2);
    s.push_str(ns);
    s.push(SCOPE_SEPARATOR);
    s.push_str(workspace);
    s.push(SCOPE_SEPARATOR);
    s.push_str(conv);
    Ok(s)
}

/// The scope id: `keyed("scope", scope)`. Pins, seen pieces and store rows are keyed by it.
pub fn scope_id(key: &Key, scope: &str) -> Digest {
    key.keyed("scope", &[scope.as_bytes()])
}

/// The fields of one item that decide what may be sent for it: the same fields the compiler's reuse-cache key uses
/// (raw input after vault tokenization, source, name, the dictionary / shorthand / safety / PII switches), without
/// the scope (it is passed separately to [`item_digest`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ItemFields<'a> {
    /// The raw item text, after vault tokenization.
    pub text: &'a str,
    /// `tool`, `agent`, `llm_call`, `system`, ...
    pub source_type: &'a str,
    /// Tool or role name.
    pub source_name: &'a str,
    /// Dictionary substitution on.
    pub dict_compress_enabled: bool,
    /// Shorthand substitution on.
    pub shorthand_enabled: bool,
    /// Safety scanning on.
    pub safety_enabled: bool,
    /// PII redaction on.
    pub redact_pii: bool,
}

impl ItemFields<'_> {
    fn flags(&self) -> u8 {
        u8::from(self.dict_compress_enabled)
            | u8::from(self.shorthand_enabled) << 1
            | u8::from(self.safety_enabled) << 2
            | u8::from(self.redact_pii) << 3
    }
}

/// The item digest: `keyed("item", scope_id, source_type, source_name, flags, text)`, where `flags` is one byte
/// (bit 0 dictionary, 1 shorthand, 2 safety, 3 PII redaction). It names the item inside its scope only.
pub fn item_digest(key: &Key, scope_id: &Digest, item: &ItemFields) -> Digest {
    key.keyed(
        "item",
        &[
            scope_id,
            item.source_type.as_bytes(),
            item.source_name.as_bytes(),
            &[item.flags()],
            item.text.as_bytes(),
        ],
    )
}

/// The output digest: `keyed("out", scope_id, item, output)` over the exact bytes sent (CR3). A pin is used only
/// when recompiling with its parameters reproduces this digest, so a copied, forged or stale pin gives a cold
/// compile, never different bytes.
pub fn out_digest(key: &Key, scope_id: &Digest, item: &Digest, output: &str) -> Digest {
    key.keyed("out", &[scope_id, item, output.as_bytes()])
}

/// The seen-piece digest for record-once (CR16): `keyed("seen", scope_id, position, text)`.
pub fn seen_digest(key: &Key, scope_id: &Digest, position: &str, text: &str) -> Digest {
    seen_digest_bytes(key, scope_id, position, text.as_bytes())
}

/// [`seen_digest`] over the text's bytes (a host whose strings may hold what `&str` cannot, e.g. a lone surrogate
/// encoded with `surrogatepass`; for valid UTF-8 the two agree).
pub fn seen_digest_bytes(key: &Key, scope_id: &Digest, position: &str, text: &[u8]) -> Digest {
    key.keyed("seen", &[scope_id, position.as_bytes(), text])
}

/// The per-record MAC of a stored record (CR14): `keyed("mac", record)`.
pub fn record_mac(key: &Key, record: &[u8]) -> Digest {
    key.keyed("mac", &[record])
}

/// Compare two digests in constant time (no early exit), for verifying a MAC or an output digest.
pub fn digest_eq(a: &Digest, b: &Digest) -> bool {
    std::hint::black_box(a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y))) == 0
}

/// Lower-case hex of `bytes`.
pub fn to_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        s.push(HEX[usize::from(b >> 4)] as char);
        s.push(HEX[usize::from(b & 15)] as char);
    }
    s
}

/// A digest from exactly 32 hex characters (either case), else [`Error::BadDigest`].
pub fn digest_from_hex(hex: &str) -> Result<Digest, Error> {
    crate::key::parse_hex::<16>(hex).ok_or(Error::BadDigest)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key() -> Key {
        Key::from_bytes(*b"0123456789abcdef0123456789abcdef")
    }

    fn fields(text: &str) -> ItemFields<'_> {
        ItemFields {
            text,
            source_type: "tool",
            source_name: "Read",
            dict_compress_enabled: true,
            shorthand_enabled: true,
            safety_enabled: true,
            redact_pii: false,
        }
    }

    #[test]
    fn scope_joins_with_the_unit_separator() {
        assert_eq!(scope("proxy", "", "c1").unwrap(), "proxy\u{1f}\u{1f}c1");
        assert_eq!(scope("proxy", "ws", "c1").unwrap(), "proxy\u{1f}ws\u{1f}c1");
    }

    #[test]
    fn scope_refuses_separators_empty_and_oversized_parts() {
        assert_eq!(scope("proxy", "w\u{1f}s", "c"), Err(Error::BadScope));
        assert_eq!(scope("p\u{1f}", "", "c"), Err(Error::BadScope));
        assert_eq!(scope("p", "", "c\u{1f}x"), Err(Error::BadScope));
        assert_eq!(scope("", "w", "c"), Err(Error::BadScope));
        assert_eq!(scope("p", "w", ""), Err(Error::BadScope));
        assert_eq!(
            scope("p", &"w".repeat(MAX_SCOPE_PART + 1), "c"),
            Err(Error::BadScope)
        );
        assert!(scope("p", &"w".repeat(MAX_SCOPE_PART), "c").is_ok());
    }

    #[test]
    fn digests_are_domain_separated() {
        let k = key();
        let s = scope_id(&k, "x");
        let i = item_digest(&k, &s, &fields("x"));
        let o = out_digest(&k, &s, &i, "x");
        let n = seen_digest(&k, &s, "x", "x");
        let m = record_mac(&k, b"x");
        let all = [s, i, o, n, m];
        for (a, x) in all.iter().enumerate() {
            for y in &all[a + 1..] {
                assert_ne!(x, y);
            }
        }
    }

    #[test]
    fn digests_bind_the_scope_and_every_field() {
        let k = key();
        let s1 = scope_id(&k, &scope("proxy", "ws1", "c").unwrap());
        let s2 = scope_id(&k, &scope("proxy", "ws2", "c").unwrap());
        assert_ne!(s1, s2);
        assert_ne!(
            item_digest(&k, &s1, &fields("t")),
            item_digest(&k, &s2, &fields("t"))
        );
        let base = item_digest(&k, &s1, &fields("t"));
        let mut f = fields("t");
        f.redact_pii = true;
        assert_ne!(base, item_digest(&k, &s1, &f));
        let mut f = fields("t");
        f.source_name = "Bash";
        assert_ne!(base, item_digest(&k, &s1, &f));
        // Framing: moving bytes between fields changes the digest.
        let mut a = fields("t");
        a.source_type = "toolR";
        a.source_name = "ead";
        assert_ne!(base, item_digest(&k, &s1, &a));
        assert_ne!(
            out_digest(&k, &s1, &base, "o"),
            out_digest(&k, &s2, &base, "o")
        );
        assert_ne!(
            seen_digest(&k, &s1, "1", "t"),
            seen_digest(&k, &s2, "1", "t")
        );
        assert_ne!(
            seen_digest(&k, &s1, "1", "2t"),
            seen_digest(&k, &s1, "12", "t")
        );
    }

    /// Vectors computed by an independent pure-Python keyed BLAKE3 with the framing written out by hand.
    #[test]
    fn independent_vectors() {
        let mut kb = [0u8; 32];
        for (i, b) in kb.iter_mut().enumerate() {
            *b = i as u8;
        }
        let k = Key::from_bytes(kb);
        assert_eq!(k.fingerprint(), "f1e8fed6");
        let s = scope_id(&k, &scope("proxy", "", "c1").unwrap());
        assert_eq!(to_hex(&s), "b0e9097136f846baed6d808f71d88560");
        let mut f = fields("hello world");
        f.source_name = "Read";
        let i = item_digest(&k, &s, &f);
        assert_eq!(to_hex(&i), "8b4c904d5795fd564509a3a8e126b31c");
        assert_eq!(
            to_hex(&out_digest(&k, &s, &i, "hello world")),
            "6654a707e08062a716a74503f7e5345f"
        );
        assert_eq!(
            to_hex(&seen_digest(&k, &s, "3", "ok")),
            "6914949f030f595476ea601fd2b7c098"
        );
        assert_eq!(
            to_hex(&record_mac(&k, b"record")),
            "a251d3d14757352bcdfeedd0bedb34e1"
        );
    }

    #[test]
    fn digests_depend_on_the_key() {
        let a = key();
        let b = Key::from_bytes([7; 32]);
        assert_ne!(scope_id(&a, "s"), scope_id(&b, "s"));
    }

    #[test]
    fn hex_round_trip_and_eq() {
        let d = scope_id(&key(), "s");
        assert_eq!(digest_from_hex(&to_hex(&d)).unwrap(), d);
        assert_eq!(digest_from_hex("00"), Err(Error::BadDigest));
        assert!(digest_eq(&d, &d));
        let mut e = d;
        e[15] ^= 1;
        assert!(!digest_eq(&d, &e));
    }
}
