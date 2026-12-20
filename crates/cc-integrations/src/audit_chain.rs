//! The audit log hash chain (`cc_audit_log`). Each chained row stores the hash of the row before it in its chain and
//! its own hash over a canonical encoding of its fields, so a changed, removed, reordered or inserted row breaks every
//! later link. One chain per organization (the table's `org_id` column; rows without one share the chain `""`).
//!
//! Canonical encoding, version 1 (`row_hash = SHA-256(encoding)`, lowercase hex):
//!
//! ```text
//! "cc-audit-chain/v1\n"
//! chain        u64 BE byte length, UTF-8 bytes
//! seq          u64 BE            (1 for the first chained row of a chain, then +1)
//! ts_micros    i64 BE            (the row's timestamp, microseconds since the Unix epoch, UTC)
//! action, resource_id, ip_address, user_agent, detail, actor
//!              each: u64 BE byte length, UTF-8 bytes
//! org_id       0x00 when NULL, else 0x01 then u64 BE byte length, UTF-8 bytes
//! prev_hash    32 raw bytes     (`GENESIS` for seq 1)
//! ```
//!
//! Length prefixes make the encoding injective: no two different rows encode to the same bytes. The database id is
//! not hashed (it is not known before the insert); `seq` carries the order. This module only computes and checks:
//! the host reads and writes the rows and serialises appends in the database.
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

/// The encoding version this module writes and verifies.
pub const CHAIN_VERSION: u32 = 1;
/// The `prev_hash` of the first row of a chain.
pub const GENESIS: &str = "0000000000000000000000000000000000000000000000000000000000000000";
const TAG: &[u8] = b"cc-audit-chain/v1\n";
const EXPORT_TAG: &[u8] = b"cc-audit-heads/v1\n";

/// The hashed fields of one audit row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Row {
    pub chain: String,
    pub seq: u64,
    pub ts_micros: i64,
    pub action: String,
    pub resource_id: String,
    pub ip_address: String,
    pub user_agent: String,
    pub detail: String,
    pub actor: String,
    pub org_id: Option<String>,
}

fn put(buf: &mut Vec<u8>, s: &str) {
    buf.extend_from_slice(&(s.len() as u64).to_be_bytes());
    buf.extend_from_slice(s.as_bytes());
}

fn unhex(h: &str) -> Option<[u8; 32]> {
    let b = h.as_bytes();
    if b.len() != 64 {
        return None;
    }
    let nib = |c: u8| match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        _ => None, // lowercase only: one spelling per hash
    };
    let mut out = [0u8; 32];
    for (i, o) in out.iter_mut().enumerate() {
        *o = nib(b[2 * i])? << 4 | nib(b[2 * i + 1])?;
    }
    Some(out)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// The canonical bytes of a row after `prev_hash` (64 lowercase hex characters). `None` when `prev_hash` is malformed.
pub fn canonical(prev_hash: &str, row: &Row) -> Option<Vec<u8>> {
    let prev = unhex(prev_hash)?;
    let mut buf = Vec::with_capacity(256 + row.detail.len());
    buf.extend_from_slice(TAG);
    put(&mut buf, &row.chain);
    buf.extend_from_slice(&row.seq.to_be_bytes());
    buf.extend_from_slice(&row.ts_micros.to_be_bytes());
    for f in [&row.action, &row.resource_id, &row.ip_address, &row.user_agent, &row.detail, &row.actor] {
        put(&mut buf, f);
    }
    match &row.org_id {
        None => buf.push(0),
        Some(o) => {
            buf.push(1);
            put(&mut buf, o);
        }
    }
    buf.extend_from_slice(&prev);
    Some(buf)
}

/// The row's hash (lowercase hex). `None` when `prev_hash` is malformed.
pub fn row_hash(prev_hash: &str, row: &Row) -> Option<String> {
    canonical(prev_hash, row).map(|b| hex(&Sha256::digest(&b)))
}

/// A row as stored: the hashed fields plus the database id and the two stored hashes.
#[derive(Debug, Clone)]
pub struct Stored {
    pub id: i64,
    pub row: Row,
    pub prev_hash: String,
    pub row_hash: String,
}

/// The first broken link of a walk. `reason` is a fixed code; nothing here carries row contents.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Break {
    pub id: i64,
    pub seq: u64,
    pub reason: &'static str,
}

/// The result of walking a batch: how many rows verified, and the position after the last verified row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Walk {
    pub checked: u64,
    pub seq: u64,
    pub hash: String,
    pub broken: Option<Break>,
}

/// Walk `rows` (one chain, ascending `seq`) from the position (`seq`, `hash`) of the last row already verified
/// (`0`, `GENESIS` at the start). Stops at the first broken link:
/// `wrong_chain` (the row belongs to another chain), `sequence_repeat` (a seq at or below the last one),
/// `sequence_gap` (one or more rows are missing before this one), `prev_hash_mismatch` (the stored previous hash is
/// not the hash of the row before) and `row_hash_mismatch` (the stored hash is not the hash of the row's fields).
pub fn verify(chain: &str, rows: &[Stored], seq: u64, hash: &str) -> Walk {
    let mut at = Walk { checked: 0, seq, hash: hash.to_string(), broken: None };
    for r in rows {
        let reason = if r.row.chain != chain {
            Some("wrong_chain")
        } else if r.row.seq <= at.seq {
            Some("sequence_repeat")
        } else if r.row.seq != at.seq + 1 {
            Some("sequence_gap")
        } else if r.prev_hash != at.hash {
            Some("prev_hash_mismatch")
        } else if row_hash(&at.hash, &r.row).as_deref() != Some(r.row_hash.as_str()) {
            Some("row_hash_mismatch")
        } else {
            None
        };
        if let Some(reason) = reason {
            at.broken = Some(Break { id: r.id, seq: r.row.seq, reason });
            return at;
        }
        at.checked += 1;
        at.seq = r.row.seq;
        at.hash = r.row_hash.clone();
    }
    at
}

/// Compare the end of a completed walk with the recorded head of the chain: `None` when they agree, else
/// `tail_missing` (the head names a later row than the last one present) or `head_mismatch`.
pub fn head_check(walk_seq: u64, walk_hash: &str, head_seq: u64, head_hash: &str) -> Option<&'static str> {
    if walk_seq == head_seq && walk_hash == head_hash {
        None
    } else if walk_seq < head_seq {
        Some("tail_missing")
    } else {
        Some("head_mismatch")
    }
}

/// One line per chain for anchoring elsewhere (`cc-audit-head/v1 chain=<percent-encoded> seq=<n> hash=<hex>`), sorted
/// by chain, and one digest over all of them. Whoever keeps the digest (or the lines) outside the database can later
/// show that the chain was rewritten: a rewritten chain cannot reproduce an anchored head.
pub fn export(heads: &[(String, u64, String)]) -> (Vec<String>, String) {
    let mut sorted: Vec<&(String, u64, String)> = heads.iter().collect();
    sorted.sort();
    let mut h = Sha256::new();
    h.update(EXPORT_TAG);
    let mut lines = Vec::with_capacity(sorted.len());
    for (chain, seq, hash) in sorted {
        let mut buf = Vec::new();
        put(&mut buf, chain);
        buf.extend_from_slice(&seq.to_be_bytes());
        put(&mut buf, hash);
        h.update(&buf);
        let enc: String = chain
            .bytes()
            .map(|b| if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.') { (b as char).to_string() } else { format!("%{b:02X}") })
            .collect();
        lines.push(format!("cc-audit-head/v1 chain={enc} seq={seq} hash={hash}"));
    }
    (lines, hex(&h.finalize()))
}

fn row_of(v: &Value) -> Result<Row, String> {
    let s = |k: &str| v.get(k).and_then(Value::as_str).map(str::to_string).ok_or_else(|| format!("row field missing: {k}"));
    Ok(Row {
        chain: s("chain")?,
        seq: v.get("seq").and_then(Value::as_u64).ok_or("row field missing: seq")?,
        ts_micros: v.get("ts_micros").and_then(Value::as_i64).ok_or("row field missing: ts_micros")?,
        action: s("action")?,
        resource_id: s("resource_id")?,
        ip_address: s("ip_address")?,
        user_agent: s("user_agent")?,
        detail: s("detail")?,
        actor: s("actor")?,
        org_id: match v.get("org_id") {
            None | Some(Value::Null) => None,
            Some(Value::String(o)) => Some(o.clone()),
            Some(_) => return Err("row field malformed: org_id".into()),
        },
    })
}

/// The JSON entry point for hosts. Errors never echo the input.
///
/// - `genesis` → `{version, genesis}`
/// - `hash` `{prev_hash, row}` → `{row_hash}`
/// - `verify` `{chain, seq, hash, rows: [{id, prev_hash, row_hash, ...row fields}]}` →
///   `{checked, seq, hash, broken: null | {id, seq, reason}}`
/// - `head_check` `{seq, hash, head_seq, head_hash}` → `{reason: null | code}`
/// - `export` `{heads: [{chain, seq, hash}]}` → `{lines, digest}`
pub fn run_op(op: &str, input: &str) -> Result<String, String> {
    let v: Value = serde_json::from_str(input).map_err(|_| "input is not valid JSON".to_string())?;
    let s = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("");
    let u = |k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    let out = match op {
        "genesis" => json!({"version": CHAIN_VERSION, "genesis": GENESIS}),
        "hash" => {
            let row = row_of(v.get("row").ok_or("row missing")?)?;
            json!({"row_hash": row_hash(s("prev_hash"), &row).ok_or("prev_hash malformed")?})
        }
        "verify" => {
            let mut rows = Vec::new();
            for r in v.get("rows").and_then(Value::as_array).ok_or("rows missing")? {
                rows.push(Stored {
                    id: r.get("id").and_then(Value::as_i64).ok_or("row field missing: id")?,
                    row: row_of(r)?,
                    prev_hash: r.get("prev_hash").and_then(Value::as_str).unwrap_or("").to_string(),
                    row_hash: r.get("row_hash").and_then(Value::as_str).unwrap_or("").to_string(),
                });
            }
            let w = verify(s("chain"), &rows, u("seq"), s("hash"));
            json!({"checked": w.checked, "seq": w.seq, "hash": w.hash,
                   "broken": w.broken.map(|b| json!({"id": b.id, "seq": b.seq, "reason": b.reason}))})
        }
        "head_check" => json!({"reason": head_check(u("seq"), s("hash"), u("head_seq"), s("head_hash"))}),
        "export" => {
            let mut heads = Vec::new();
            for h in v.get("heads").and_then(Value::as_array).ok_or("heads missing")? {
                heads.push((
                    h.get("chain").and_then(Value::as_str).ok_or("head field missing: chain")?.to_string(),
                    h.get("seq").and_then(Value::as_u64).ok_or("head field missing: seq")?,
                    h.get("hash").and_then(Value::as_str).ok_or("head field missing: hash")?.to_string(),
                ));
            }
            let (lines, digest) = export(&heads);
            json!({"lines": lines, "digest": digest})
        }
        _ => return Err("unknown audit chain op".into()),
    };
    Ok(out.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(seq: u64, detail: &str) -> Row {
        Row {
            chain: "org-a".into(),
            seq,
            ts_micros: 1_700_000_000_000_000 + seq as i64,
            action: "login".into(),
            resource_id: "/api/auth/login".into(),
            ip_address: "127.0.0.1".into(),
            user_agent: "ua".into(),
            detail: detail.into(),
            actor: "alice".into(),
            org_id: Some("org-a".into()),
        }
    }

    fn chain(n: u64) -> Vec<Stored> {
        let mut prev = GENESIS.to_string();
        (1..=n)
            .map(|i| {
                let r = row(i, &format!("d{i}"));
                let h = row_hash(&prev, &r).unwrap();
                let s = Stored { id: 100 + i as i64, row: r, prev_hash: prev.clone(), row_hash: h.clone() };
                prev = h;
                s
            })
            .collect()
    }

    #[test]
    fn the_hash_is_pinned() {
        // a change to the encoding must be a new version, never a silent change: this value is fixed
        let h = row_hash(GENESIS, &row(1, "d1")).unwrap();
        assert_eq!(h.len(), 64);
        assert_eq!(h, row_hash(GENESIS, &row(1, "d1")).unwrap());
        let expected = {
            let mut b = b"cc-audit-chain/v1\n".to_vec();
            for (i, f) in ["org-a", "", "", "login", "/api/auth/login", "127.0.0.1", "ua", "d1", "alice"].iter().enumerate() {
                match i {
                    1 => b.extend_from_slice(&1u64.to_be_bytes()),
                    2 => b.extend_from_slice(&1_700_000_000_000_001i64.to_be_bytes()),
                    _ => {
                        b.extend_from_slice(&(f.len() as u64).to_be_bytes());
                        b.extend_from_slice(f.as_bytes());
                    }
                }
            }
            b.push(1);
            b.extend_from_slice(&5u64.to_be_bytes());
            b.extend_from_slice(b"org-a");
            b.extend_from_slice(&[0u8; 32]);
            hex(&Sha256::digest(&b))
        };
        assert_eq!(h, expected);
    }

    #[test]
    fn every_field_changes_the_hash() {
        let base = row(1, "d");
        let h = row_hash(GENESIS, &base).unwrap();
        let mut variants = Vec::new();
        for i in 0..10 {
            let mut r = base.clone();
            match i {
                0 => r.chain.push('x'),
                1 => r.seq += 1,
                2 => r.ts_micros += 1,
                3 => r.action.push('x'),
                4 => r.resource_id.push('x'),
                5 => r.ip_address.push('x'),
                6 => r.user_agent.push('x'),
                7 => r.detail.push('x'),
                8 => r.actor.push('x'),
                _ => r.org_id = None,
            }
            variants.push(row_hash(GENESIS, &r).unwrap());
        }
        assert!(variants.iter().all(|v| *v != h));
        assert_ne!(row_hash(&h, &base).unwrap(), h); // the previous hash is part of it
    }

    #[test]
    fn field_boundaries_cannot_be_moved() {
        let mut a = row(1, "");
        let mut b = row(1, "");
        a.action = "ab".into();
        a.resource_id = "c".into();
        b.action = "a".into();
        b.resource_id = "bc".into();
        assert_ne!(row_hash(GENESIS, &a), row_hash(GENESIS, &b));
        let mut c = row(1, "");
        c.org_id = Some(String::new()); // an empty org is not NULL
        let mut d = row(1, "");
        d.org_id = None;
        assert_ne!(row_hash(GENESIS, &c), row_hash(GENESIS, &d));
    }

    #[test]
    fn a_malformed_previous_hash_is_refused() {
        assert!(row_hash("abc", &row(1, "")).is_none());
        assert!(row_hash(&GENESIS.replace('0', "G"), &row(1, "")).is_none());
        assert!(row_hash(&"A".repeat(64), &row(1, "")).is_none()); // uppercase is another spelling
    }

    #[test]
    fn an_intact_chain_verifies_and_continues_in_batches() {
        let rows = chain(7);
        let w = verify("org-a", &rows, 0, GENESIS);
        assert_eq!((w.checked, w.seq, w.broken.clone()), (7, 7, None));
        assert_eq!(w.hash, rows[6].row_hash);
        let first = verify("org-a", &rows[..3], 0, GENESIS);
        let rest = verify("org-a", &rows[3..], first.seq, &first.hash);
        assert_eq!((rest.checked, rest.seq, rest.hash), (4, 7, w.hash));
        assert_eq!(verify("org-a", &[], 0, GENESIS).checked, 0);
    }

    #[test]
    fn a_changed_row_is_the_first_break() {
        let mut rows = chain(5);
        rows[2].row.detail = "edited".into();
        let w = verify("org-a", &rows, 0, GENESIS);
        assert_eq!(w.checked, 2);
        assert_eq!(w.broken, Some(Break { id: 103, seq: 3, reason: "row_hash_mismatch" }));
    }

    #[test]
    fn a_changed_row_with_a_recomputed_hash_breaks_the_next_link() {
        let mut rows = chain(5);
        rows[2].row.detail = "edited".into();
        rows[2].row_hash = row_hash(&rows[2].prev_hash, &rows[2].row).unwrap();
        let w = verify("org-a", &rows, 0, GENESIS);
        assert_eq!(w.broken, Some(Break { id: 104, seq: 4, reason: "prev_hash_mismatch" }));
    }

    #[test]
    fn a_removed_reordered_or_foreign_row_is_reported() {
        let mut rows = chain(5);
        rows.remove(1);
        assert_eq!(verify("org-a", &rows, 0, GENESIS).broken, Some(Break { id: 103, seq: 3, reason: "sequence_gap" }));
        let mut rows = chain(5);
        rows.swap(1, 2);
        assert_eq!(verify("org-a", &rows, 0, GENESIS).broken.unwrap().reason, "sequence_gap");
        let mut rows = chain(3);
        rows.push(rows[2].clone());
        assert_eq!(verify("org-a", &rows, 0, GENESIS).broken.unwrap().reason, "sequence_repeat");
        assert_eq!(verify("org-b", &chain(2), 0, GENESIS).broken.unwrap().reason, "wrong_chain");
        // the first row removed: the chain no longer starts at 1
        assert_eq!(verify("org-a", &chain(3)[1..], 0, GENESIS).broken.unwrap().reason, "sequence_gap");
    }

    #[test]
    fn the_head_check_names_a_missing_tail() {
        assert_eq!(head_check(5, "a", 5, "a"), None);
        assert_eq!(head_check(3, "a", 5, "b"), Some("tail_missing"));
        assert_eq!(head_check(5, "a", 5, "b"), Some("head_mismatch"));
        assert_eq!(head_check(6, "a", 5, "b"), Some("head_mismatch"));
    }

    #[test]
    fn the_export_is_order_independent_and_changes_with_any_head() {
        let a = ("".to_string(), 3, "aa".repeat(32));
        let b = ("org b".to_string(), 9, "bb".repeat(32));
        let (lines, d1) = export(&[a.clone(), b.clone()]);
        let (_, d2) = export(&[b.clone(), a.clone()]);
        assert_eq!(d1, d2);
        assert_eq!(lines[0], format!("cc-audit-head/v1 chain= seq=3 hash={}", "aa".repeat(32)));
        assert!(lines[1].starts_with("cc-audit-head/v1 chain=org%20b seq=9 "));
        let (_, d3) = export(&[a, ("org b".to_string(), 10, "bb".repeat(32))]);
        assert_ne!(d1, d3);
    }

    #[test]
    fn the_json_entry_point_matches_the_functions_and_never_echoes_input() {
        let rows = chain(2);
        let as_json = |s: &Stored| {
            json!({"id": s.id, "chain": s.row.chain, "seq": s.row.seq, "ts_micros": s.row.ts_micros, "action": s.row.action,
                   "resource_id": s.row.resource_id, "ip_address": s.row.ip_address, "user_agent": s.row.user_agent,
                   "detail": s.row.detail, "actor": s.row.actor, "org_id": s.row.org_id, "prev_hash": s.prev_hash, "row_hash": s.row_hash})
        };
        let out: Value = serde_json::from_str(&run_op("hash", &json!({"prev_hash": GENESIS, "row": as_json(&rows[0])}).to_string()).unwrap()).unwrap();
        assert_eq!(out["row_hash"], rows[0].row_hash);
        let payload = json!({"chain": "org-a", "seq": 0, "hash": GENESIS, "rows": rows.iter().map(as_json).collect::<Vec<_>>()});
        let out: Value = serde_json::from_str(&run_op("verify", &payload.to_string()).unwrap()).unwrap();
        assert_eq!((out["checked"].as_u64(), out["broken"].is_null()), (Some(2), true));
        let mut bad = as_json(&rows[0]);
        bad["detail"] = json!("secret-detail");
        let payload = json!({"chain": "org-a", "seq": 0, "hash": GENESIS, "rows": [bad]});
        let text = run_op("verify", &payload.to_string()).unwrap();
        assert!(text.contains("row_hash_mismatch") && !text.contains("secret-detail"));
        let err = run_op("hash", &json!({"prev_hash": "zz", "row": as_json(&rows[0])}).to_string()).unwrap_err();
        assert!(!err.contains("zz"));
        assert!(run_op("nope", "{}").is_err());
        assert!(run_op("verify", "not json").is_err());
        let g: Value = serde_json::from_str(&run_op("genesis", "{}").unwrap()).unwrap();
        assert_eq!(g["genesis"], GENESIS);
    }
}
