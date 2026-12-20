//! Tamper evidence for uploaded usage batches (plan 2026-11-22, trust data item 4).
//!
//! The embedded client signs each batch it uploads; the control plane verifies it and records the outcome, so a
//! number that was altered after the client wrote it (in a relay, a log pipeline, a replayed capture) is caught.
//!
//! **Scheme.** `key = HMAC-SHA256(credential token, "cc-embed-batch-key-v1")`: derived from the runtime credential the
//! client already holds and presents (`X-CC-Token`), so no new secret is distributed and the token itself never
//! appears in a signature. `signature = hex(HMAC-SHA256(key, message))` with
//! `message = "ccbatch1\n" + host_id + "\n" + seq + "\n" + canonical(batch)`; `canonical` is the batch's JSON with
//! object keys sorted at every depth and no whitespace, so compression, key order and spacing never change it. `seq`
//! is the client's per-host batch counter (1, 2, ...), carried in `X-CC-Batch-Seq`; the signature in `X-CC-Batch-Sig`.
//!
//! **Verdict.** [`verdict`] decides what the control plane does:
//!
//! | status | when | accepted | label of the rows |
//! |---|---|---|---|
//! | `signed_ok` | valid signature, the next sequence number | yes | `client_reported` |
//! | `out_of_sequence` | valid signature, a sequence number that is neither the next nor a repeat | yes, flagged | `client_reported` |
//! | `replayed` | valid signature, a sequence number already seen for this host | **no** | |
//! | `bad_signature` | a signature that does not verify (or a malformed header) | **no** | |
//! | `unsigned` | neither header (a legacy client) | yes | `client_reported_unsigned` |
//! | `missing_signature` | neither header, from a host that signed before (a downgrade) | yes, flagged | `client_reported_unsigned` |
//!
//! What this proves: the batch is what a holder of the credential produced, unaltered, once. What it does not: that
//! the SDK that produced it was honest. Anyone holding the token can sign anything.

use serde_json::Value;
use sha2::{Digest, Sha256};

/// The signature header.
pub const SIG_HEADER: &str = "X-CC-Batch-Sig";
/// The sequence header.
pub const SEQ_HEADER: &str = "X-CC-Batch-Seq";
/// The largest sequence number.
pub const MAX_SEQ: u64 = 1 << 53;
const KEY_CONTEXT: &[u8] = b"cc-embed-batch-key-v1";

fn hmac(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k = [0u8; 64];
    if key.len() > 64 {
        k[..32].copy_from_slice(&Sha256::digest(key));
    } else {
        k[..key.len()].copy_from_slice(key);
    }
    let mut inner = Sha256::new();
    inner.update(k.map(|b| b ^ 0x36));
    inner.update(msg);
    let ih = inner.finalize();
    let mut outer = Sha256::new();
    outer.update(k.map(|b| b ^ 0x5c));
    outer.update(ih);
    outer.finalize().into()
}

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

/// Constant-time equality of two byte strings of any length.
fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    let mut d = (a.len() ^ b.len()) as u32;
    for i in 0..a.len().max(b.len()) {
        d |= u32::from(a.get(i).copied().unwrap_or(0) ^ b.get(i).copied().unwrap_or(0));
    }
    d == 0
}

/// The batch as signed: object keys sorted at every depth, no whitespace.
pub fn canonical(v: &Value) -> String {
    fn go(v: &Value, out: &mut String) {
        match v {
            Value::Object(m) => {
                let mut keys: Vec<&String> = m.keys().collect();
                keys.sort();
                out.push('{');
                for (i, k) in keys.into_iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    out.push_str(&Value::String(k.clone()).to_string());
                    out.push(':');
                    go(&m[k], out);
                }
                out.push('}');
            }
            Value::Array(a) => {
                out.push('[');
                for (i, x) in a.iter().enumerate() {
                    if i > 0 {
                        out.push(',');
                    }
                    go(x, out);
                }
                out.push(']');
            }
            other => out.push_str(&other.to_string()),
        }
    }
    let mut s = String::new();
    go(v, &mut s);
    s
}

fn signature(token: &str, host_id: &str, seq: u64, batch: &Value) -> Result<String, &'static str> {
    if token.is_empty() || token.len() > 4096 {
        return Err("invalid_token");
    }
    if host_id.is_empty() || host_id.len() > 128 || host_id.contains('\n') {
        return Err("invalid_host");
    }
    if seq == 0 || seq > MAX_SEQ {
        return Err("invalid_seq");
    }
    let key = hmac(token.as_bytes(), KEY_CONTEXT);
    let msg = format!("ccbatch1\n{host_id}\n{seq}\n{}", canonical(batch));
    Ok(hex(&hmac(&key, msg.as_bytes())))
}

/// The signature of `batch` for `host_id` at `seq`, in lowercase hex.
pub fn sign(token: &str, host_id: &str, seq: u64, batch: &Value) -> Result<String, &'static str> {
    signature(token, host_id, seq, batch)
}

/// Whether `sig` is the signature of `batch` (constant time).
pub fn verify(token: &str, host_id: &str, seq: u64, batch: &Value, sig: &str) -> bool {
    match signature(token, host_id, seq, batch) {
        Ok(good) => ct_eq(good.as_bytes(), sig.trim().to_ascii_lowercase().as_bytes()),
        Err(_) => false,
    }
}

/// What the control plane remembers of a host: the sequence numbers it has seen signed, and whether it ever signed.
#[derive(Debug, Clone, Copy, Default)]
pub struct HostFacts {
    /// The highest sequence number accepted from this host.
    pub max_seq: Option<u64>,
    /// This exact sequence number was accepted before.
    pub seq_seen: bool,
    /// This host has uploaded a signed batch before.
    pub signed_before: bool,
}

/// The decision for one upload (see the module docs). `signature_valid` is only read when both headers are present.
pub fn verdict(sig_present: bool, seq: Option<u64>, signature_valid: bool, host: HostFacts) -> Value {
    let (status, accept, signature_ok, label, flagged) = match (sig_present, seq) {
        (false, None) => {
            if host.signed_before {
                ("missing_signature", true, None, "client_reported_unsigned", true)
            } else {
                ("unsigned", true, None, "client_reported_unsigned", false)
            }
        }
        (true, Some(s)) if s >= 1 && s <= MAX_SEQ => {
            if !signature_valid {
                ("bad_signature", false, Some(false), "client_reported_unsigned", true)
            } else if host.seq_seen {
                ("replayed", false, Some(true), "client_reported_unsigned", true)
            } else if s == host.max_seq.unwrap_or(0) + 1 {
                ("signed_ok", true, Some(true), "client_reported", false)
            } else {
                ("out_of_sequence", true, Some(true), "client_reported", true)
            }
        }
        // one header without the other, or a sequence number out of range
        _ => ("bad_signature", false, Some(false), "client_reported_unsigned", true),
    };
    serde_json::json!({"status": status, "accept": accept, "signature_ok": signature_ok, "label": label, "flagged": flagged})
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn hmac_matches_the_rfc_4231_vectors() {
        let k = [0x0bu8; 20];
        assert_eq!(hex(&hmac(&k, b"Hi There")), "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7");
        assert_eq!(
            hex(&hmac(b"Jefe", b"what do ya want for nothing?")),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
        );
        // a key longer than the block is hashed first (case 6)
        assert_eq!(
            hex(&hmac(&[0xaau8; 131], b"Test Using Larger Than Block-Size Key - Hash Key First")),
            "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54"
        );
    }

    fn batch() -> Value {
        json!([{"kind": "usage", "model": "m", "input_tokens": 10, "output_tokens": 2}])
    }

    #[test]
    fn canonical_ignores_key_order_and_spacing() {
        let a: Value = serde_json::from_str(r#"{"b":1,"a":{"y":[1,2],"x":"s"}}"#).unwrap();
        let b: Value = serde_json::from_str(r#"{ "a" : {"x":"s","y":[1, 2]}, "b":1 }"#).unwrap();
        assert_eq!(canonical(&a), canonical(&b));
        assert_eq!(canonical(&a), r#"{"a":{"x":"s","y":[1,2]},"b":1}"#);
    }

    #[test]
    fn sign_verify_roundtrip_and_every_input_is_bound() {
        let s = sign("tok", "host1", 1, &batch()).unwrap();
        assert_eq!(s.len(), 64);
        assert!(verify("tok", "host1", 1, &batch(), &s));
        assert!(verify("tok", "host1", 1, &batch(), &s.to_uppercase()));
        assert!(!verify("tok2", "host1", 1, &batch(), &s), "another credential");
        assert!(!verify("tok", "host2", 1, &batch(), &s), "another host");
        assert!(!verify("tok", "host1", 2, &batch(), &s), "another sequence number");
        let mut altered = batch();
        altered[0]["input_tokens"] = json!(11);
        assert!(!verify("tok", "host1", 1, &altered, &s), "an altered count");
        assert!(!verify("tok", "host1", 1, &batch(), "deadbeef"));
        assert!(!verify("", "host1", 1, &batch(), &s));
        assert!(sign("tok", "host1", 0, &batch()).is_err());
    }

    fn v(sig: bool, seq: Option<u64>, ok: bool, h: HostFacts) -> Value {
        verdict(sig, seq, ok, h)
    }

    #[test]
    fn verdicts() {
        let fresh = HostFacts::default();
        assert_eq!(v(true, Some(1), true, fresh)["status"], "signed_ok");
        let seen3 = HostFacts { max_seq: Some(3), seq_seen: false, signed_before: true };
        assert_eq!(v(true, Some(4), true, seen3)["status"], "signed_ok");
        let gap = v(true, Some(6), true, seen3);
        assert_eq!((gap["status"].as_str(), gap["accept"].as_bool(), gap["flagged"].as_bool()), (Some("out_of_sequence"), Some(true), Some(true)));
        let late = v(true, Some(2), true, seen3); // an earlier number never seen: accepted but flagged
        assert_eq!(late["status"], "out_of_sequence");
        let replay = v(true, Some(3), true, HostFacts { seq_seen: true, ..seen3 });
        assert_eq!((replay["status"].as_str(), replay["accept"].as_bool()), (Some("replayed"), Some(false)));
        let bad = v(true, Some(4), false, seen3);
        assert_eq!((bad["status"].as_str(), bad["accept"].as_bool(), bad["signature_ok"].as_bool()), (Some("bad_signature"), Some(false), Some(false)));
        let unsigned = v(false, None, false, fresh);
        assert_eq!((unsigned["status"].as_str(), unsigned["accept"].as_bool(), unsigned["label"].as_str()), (Some("unsigned"), Some(true), Some("client_reported_unsigned")));
        assert_eq!(v(false, None, false, seen3)["status"], "missing_signature");
        assert_eq!(v(true, None, true, fresh)["status"], "bad_signature"); // one header only
        assert_eq!(v(false, Some(1), true, fresh)["status"], "bad_signature");
        assert_eq!(v(true, Some(0), true, fresh)["status"], "bad_signature");
    }
}
