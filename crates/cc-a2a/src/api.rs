//! `handle`: the crate's JSON contract (contract 1), what the Python and Node bindings call.
//!
//! A request is one JSON object `{"v": 1, "op": …, …}` read strictly (a repeated key anywhere, an unknown member or a
//! wrong type is `invalid_request`); the answer is one JSON object with `ok`. Errors are `{"ok": false, "error":
//! <code>}` (plus `index` for a part). Ops:
//!
//! | op | fields | answer |
//! |---|---|---|
//! | `contract` | — | `contract`, `supported` |
//! | `card_snapshot` | `card` (object, or its text), `extended`? (same, or null) | `digest`, `canonical`, `skills`, `extended_skills`, `extended`, `interface {url, tenant}`, `extensions`, `push_notifications`, `streaming`, `signed` |
//! | `card_diff` | `old` (canonical snapshot or its text, or null), `new` | [`crate::card::card_diff`] |
//! | `card_republish` | `snapshot` (canonical), `digest`?, `gateway_url`, `push_enabled`, `delegation`, `extended`? | `card`, `signing_input` |
//! | `method_check` | `message` (request text), `version` (string or null) | `action` `forward`/`answer` + `method`, `id`; or `action` `refuse` + `code`, `reason`, `answer` (JSON-RPC error text) |
//! | `id_mint` | `kind` (`task`/`context`) | `id` |
//! | `id_check` | `caller` (binding), `items` `[{kind, id, row: binding or null}]` | `found`; when false `index`, `code`, `reason` |
//! | `chain_digest` | `chain` (principal ids, origin first) | `digest` |
//! | `parts_classify` | `parts` | `parts [{kind, bytes, media_type}]`, `total_bytes` |
//! | `strip_metadata` | `value` | `value`, `removed` |
//! | `push_url` | `url`, `allowed_hosts` | `url`, `host`, `port` |
//! | `address_public` | `address` | `public` |
//!
//! A binding is `{"workspace", "origin", "chain_digest", "agent"}` (no other member).

use crate::card::{card_diff, republish, CardSnapshot, Republish};
use crate::ids::{self, Binding, IdKind};
use crate::json;
use crate::methods;
use crate::parts;
use crate::push;
use serde_json::{json, Map, Value};

/// This crate's contract version.
pub const CONTRACT_VERSION: u64 = 1;
/// The contract versions `handle` answers.
pub const SUPPORTED_CONTRACTS: [u64; 1] = [1];
/// Most bytes of one request (a card or a message plus framing).
pub const MAX_REQUEST_BYTES: usize = 17 * 1024 * 1024;

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

fn only(o: &Map<String, Value>, allowed: &[&str]) -> bool {
    o.keys()
        .all(|k| k == "v" || k == "op" || allowed.contains(&k.as_str()))
}

/// An object given inline or as JSON text (text is parsed strictly; `bad` when it is not JSON or repeats a key).
fn value_or_text(v: Value, bad: &'static str) -> Result<Value, &'static str> {
    match v {
        Value::String(t) => json::parse_strict(&t).ok_or(bad),
        other => Ok(other),
    }
}

fn snapshot_of(v: Option<Value>) -> Result<CardSnapshot, &'static str> {
    let v = value_or_text(v.ok_or("invalid_request")?, "invalid_card")?;
    CardSnapshot::from_canonical(v)
}

fn get_bool(o: &Map<String, Value>, k: &str, default: Option<bool>) -> Result<bool, &'static str> {
    match o.get(k) {
        Some(Value::Bool(b)) => Ok(*b),
        None => default.ok_or("invalid_request"),
        Some(_) => Err("invalid_request"),
    }
}

fn get_str<'a>(o: &'a Map<String, Value>, k: &str) -> Result<&'a str, &'static str> {
    o.get(k).and_then(Value::as_str).ok_or("invalid_request")
}

fn binding(v: &Value) -> Result<Binding, &'static str> {
    serde_json::from_value(v.clone()).map_err(|_| "invalid_request")
}

fn op_card_snapshot(mut o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["card", "extended"]) {
        return Err("invalid_request");
    }
    let card = value_or_text(o.remove("card").ok_or("invalid_request")?, "invalid_card")?;
    let extended = match o.remove("extended") {
        None | Some(Value::Null) => None,
        Some(e) => Some(value_or_text(e, "invalid_card")?),
    };
    Ok(CardSnapshot::build(card, extended)?.to_answer())
}

fn op_card_diff(mut o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["old", "new"]) || !o.contains_key("old") {
        return Err("invalid_request");
    }
    let old = match o.remove("old") {
        Some(Value::Null) | None => None,
        Some(v) => Some(snapshot_of(Some(v))?),
    };
    let new = snapshot_of(o.remove("new"))?;
    let mut d = card_diff(old.as_ref(), &new);
    if let Value::Object(m) = &mut d {
        m.insert("ok".into(), Value::Bool(true));
    }
    Ok(d)
}

fn op_card_republish(mut o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(
        &o,
        &[
            "snapshot",
            "digest",
            "gateway_url",
            "push_enabled",
            "delegation",
            "extended",
        ],
    ) {
        return Err("invalid_request");
    }
    let push_enabled = get_bool(&o, "push_enabled", None)?;
    let delegation = get_bool(&o, "delegation", None)?;
    let extended = get_bool(&o, "extended", Some(false))?;
    let gateway_url = get_str(&o, "gateway_url")?.to_owned();
    let digest = match o.get("digest") {
        None | Some(Value::Null) => None,
        Some(Value::String(d)) => Some(d.clone()),
        Some(_) => return Err("invalid_request"),
    };
    let snap = snapshot_of(o.remove("snapshot"))?;
    if digest.is_some_and(|d| d != snap.digest()) {
        return Err("digest_mismatch");
    }
    let (card, signing_input) = republish(
        &snap,
        &Republish {
            gateway_url: &gateway_url,
            push_enabled,
            delegation,
            extended,
        },
    )?;
    Ok(json!({"ok": true, "card": card, "signing_input": signing_input}))
}

fn op_method_check(o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["message", "version"]) {
        return Err("invalid_request");
    }
    let message = get_str(&o, "message")?;
    let version = match o.get("version") {
        None | Some(Value::Null) => None,
        Some(Value::String(v)) => Some(v.as_str()),
        Some(_) => return Err("invalid_request"),
    };
    Ok(match methods::check(message, version) {
        Ok(c) => json!({"ok": true, "action": c.action.as_str(), "method": c.method, "id": c.id}),
        Err(r) => json!({"ok": true, "action": "refuse", "code": r.code, "reason": r.reason,
                         "answer": r.answer().to_string()}),
    })
}

fn kind_of(v: Option<&Value>) -> Result<IdKind, &'static str> {
    serde_json::from_value(v.cloned().ok_or("invalid_request")?).map_err(|_| "invalid_request")
}

fn op_id_mint(o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["kind"]) {
        return Err("invalid_request");
    }
    Ok(json!({"ok": true, "id": ids::mint(kind_of(o.get("kind"))?)?}))
}

fn op_id_check(o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["caller", "items"]) {
        return Err("invalid_request");
    }
    let caller = binding(o.get("caller").ok_or("invalid_request")?)?;
    let items = o
        .get("items")
        .and_then(Value::as_array)
        .ok_or("invalid_request")?;
    // Every item is read before any is decided, so a malformed later item is never hidden by an earlier refusal.
    let mut parsed = Vec::with_capacity(items.len());
    for it in items {
        let m = it.as_object().ok_or("invalid_request")?;
        if m.keys()
            .any(|k| !matches!(k.as_str(), "kind" | "id" | "row"))
        {
            return Err("invalid_request");
        }
        let kind = kind_of(m.get("kind"))?;
        let id = m
            .get("id")
            .and_then(Value::as_str)
            .ok_or("invalid_request")?;
        let row = match m.get("row") {
            None | Some(Value::Null) => None,
            Some(r) => Some(binding(r)?),
        };
        parsed.push((kind, id, row));
    }
    for (i, (kind, id, row)) in parsed.iter().enumerate() {
        if let Err(nf) = ids::check(*kind, id, row.as_ref(), &caller) {
            return Ok(
                json!({"ok": true, "found": false, "index": i, "code": nf.code, "reason": nf.reason}),
            );
        }
    }
    Ok(json!({"ok": true, "found": true}))
}

fn op_chain_digest(o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["chain"]) {
        return Err("invalid_request");
    }
    let chain: Vec<String> =
        serde_json::from_value(o.get("chain").cloned().ok_or("invalid_request")?)
            .map_err(|_| "invalid_request")?;
    Ok(json!({"ok": true, "digest": ids::chain_digest(&chain)?}))
}

fn op_parts_classify(o: Map<String, Value>) -> Result<Value, String> {
    if !only(&o, &["parts"]) {
        return Err(err("invalid_request"));
    }
    let list = o.get("parts").ok_or_else(|| err("invalid_request"))?;
    match parts::classify_all(list) {
        Ok(infos) => {
            let total: usize = infos.iter().map(|i| i.bytes).sum();
            let out: Vec<Value> = infos
                .iter()
                .map(|i| json!({"kind": i.kind.as_str(), "bytes": i.bytes, "media_type": i.media_type}))
                .collect();
            Ok(json!({"ok": true, "parts": out, "total_bytes": total}))
        }
        Err(e) => Err(json!({"ok": false, "error": e.reason, "index": e.index}).to_string()),
    }
}

fn op_strip_metadata(mut o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["value"]) {
        return Err("invalid_request");
    }
    let mut v = o.remove("value").ok_or("invalid_request")?;
    let removed = parts::strip_cc_metadata(&mut v);
    Ok(json!({"ok": true, "value": v, "removed": removed}))
}

fn op_push_url(o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["url", "allowed_hosts"]) {
        return Err("invalid_request");
    }
    let url = get_str(&o, "url")?;
    let allowed: Vec<String> =
        serde_json::from_value(o.get("allowed_hosts").cloned().ok_or("invalid_request")?)
            .map_err(|_| "invalid_request")?;
    let p = push::check_url(url, &allowed)?;
    Ok(json!({"ok": true, "url": p.url, "host": p.host, "port": p.port}))
}

fn op_address_public(o: Map<String, Value>) -> Result<Value, &'static str> {
    if !only(&o, &["address"]) {
        return Err("invalid_request");
    }
    Ok(json!({"ok": true, "public": push::address_public(get_str(&o, "address")?)}))
}

/// Answers one request (see the module documentation). Never panics.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return err("request_too_large");
    }
    let Some(Value::Object(o)) = json::parse_strict(request) else {
        return err("invalid_request");
    };
    match o.get("v") {
        Some(Value::Number(n)) if n.as_u64() == Some(CONTRACT_VERSION) => {}
        Some(Value::Number(_)) => return err("unsupported_contract"),
        _ => return err("invalid_request"),
    }
    let Some(op) = o.get("op").and_then(Value::as_str).map(str::to_owned) else {
        return err("invalid_request");
    };
    let answer = match op.as_str() {
        "contract" => {
            if !only(&o, &[]) {
                return err("invalid_request");
            }
            Ok(json!({"ok": true, "contract": CONTRACT_VERSION, "supported": SUPPORTED_CONTRACTS}))
        }
        "card_snapshot" => op_card_snapshot(o),
        "card_diff" => op_card_diff(o),
        "card_republish" => op_card_republish(o),
        "method_check" => op_method_check(o),
        "id_mint" => op_id_mint(o),
        "id_check" => op_id_check(o),
        "chain_digest" => op_chain_digest(o),
        "parts_classify" => return op_parts_classify(o).map_or_else(|e| e, |v| v.to_string()),
        "strip_metadata" => op_strip_metadata(o),
        "push_url" => op_push_url(o),
        "address_public" => op_address_public(o),
        _ => Err("unknown_op"),
    };
    match answer {
        Ok(v) => v.to_string(),
        Err(code) => err(code),
    }
}
