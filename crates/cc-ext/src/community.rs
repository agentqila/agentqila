//! The Community catalog (spec 2026-11-23): the registry index format, its validation, trust tiers, revocation, the bundled seed and
//! the catalog a host shows. Pure decisions: the host reads the environment and (optionally) fetches a remote index; nothing here
//! opens a socket or reads the clock.
//!
//! An index is `{schema, generated_at, publishers, items[], revoked[], signature?}`. Each item embeds a full extension manifest, so
//! the existing review, integrity and lifecycle apply unchanged. The TIER of an item is computed from evidence here and is never read
//! from the item: `official` (a trusted index and an AgentQila publisher), `verified` (a trusted index, a publisher marked
//! verified there, and a manifest signature that verifies against that publisher's key), otherwise `community`.
use crate::integrity::{self, canonical, hex, sha256_hex, unhex};
use crate::manifest::{self, prob, semver};
use crate::perm;
use ed25519_dalek::{Signature, Signer, SigningKey, Verifier, VerifyingKey};
use serde_json::{json, Map, Value};

/// The index schema version this build reads.
pub const INDEX_SCHEMA: u64 = 1;
/// Publisher ids that may be `official`.
pub const OFFICIAL_PUBLISHERS: &[&str] = &["contextcompiler"];
/// The catalog kinds (what a person shops for) with their labels.
pub const KINDS: &[(&str, &str)] = &[
    ("widget", "Widget"), ("dashboard_pack", "Dashboard pack"), ("extension", "Extension"), ("connector_preset", "Connector preset"),
    ("guard_rule_pack", "Guard rule pack"), ("judge_pack", "Judge pack"), ("compliance_pack", "Compliance framework pack"),
];
const TIERS: &[&str] = &["official", "verified", "community"];
const TOP: &[&str] = &["schema", "generated_at", "publishers", "items", "revoked", "signature"];
const ITEM: &[&str] = &["id", "kind", "title", "summary", "tags", "tier", "publisher", "version", "license", "screenshots", "changelog", "homepage", "manifest"];
const MAX_ITEMS: usize = 2000;
/// The bundled seed index (real items that exist in this repository).
pub const SEED: &str = include_str!("../data/community-seed.json");

/// The bundled seed, parsed.
pub fn seed() -> Value {
    serde_json::from_str(SEED).unwrap_or(Value::Null)
}

fn only(o: &Map<String, Value>, allowed: &[&str], path: &str, out: &mut Vec<Value>) {
    for k in o.keys() {
        if !allowed.contains(&k.as_str()) {
            out.push(prob(&format!("{path}{k}"), "unknown_field", "this field is not part of the index schema"));
        }
    }
}

fn txt<'a>(o: &'a Map<String, Value>, k: &str, max: usize, path: &str, req: bool, out: &mut Vec<Value>) -> Option<&'a str> {
    match o.get(k) {
        None if req => {
            out.push(prob(&format!("{path}{k}"), "required", "this field is required"));
            None
        }
        None => None,
        Some(Value::String(s)) if !s.trim().is_empty() && s.len() <= max && !s.chars().any(|c| c.is_control()) => Some(s.as_str()),
        Some(_) => {
            out.push(prob(&format!("{path}{k}"), "bad_text", &format!("a non-empty text of at most {max} characters, no control characters")));
            None
        }
    }
}

fn https(u: &str) -> bool {
    cc_integrations::egress::split(u).is_some_and(|(s, _, cred)| s == "https" && !cred)
}

fn kind_label(k: &str) -> &'static str {
    KINDS.iter().find(|(i, _)| *i == k).map(|(_, l)| *l).unwrap_or("")
}

/// Does the entry's catalog kind agree with what the manifest actually is?
fn kind_matches(kind: &str, m: &Value) -> bool {
    let mk = m.get("kind").and_then(Value::as_str).unwrap_or("");
    let provides = |s: &str| m.get("provides").and_then(|p| p.get(s)).and_then(Value::as_array).is_some_and(|a| !a.is_empty());
    match kind {
        "extension" => ["connector", "judge", "enrichment"].contains(&mk),
        "widget" => mk == "pack" && provides("widgets"),
        "dashboard_pack" => mk == "pack" && provides("dashboards"),
        "connector_preset" => mk == "pack" && provides("connector_presets"),
        "judge_pack" => mk == "pack" && provides("judges"),
        "guard_rule_pack" | "compliance_pack" => mk == "pack" && provides("rule_packs"),
        _ => false,
    }
}

/// Validate one item. Returns the problems; a lone `incompatible` problem (from the manifest's `compat` check) is reported
/// separately by the caller so an item for another version still lists.
fn validate_item(it: &Value, path: &str) -> Vec<Value> {
    let mut out = Vec::new();
    let Some(o) = it.as_object() else { return vec![prob(path, "not_object", "an item is an object")] };
    only(o, ITEM, &format!("{path}."), &mut out);
    let p = format!("{path}.");
    let id = txt(o, "id", 81, &p, true, &mut out).unwrap_or("");
    txt(o, "title", 80, &p, true, &mut out);
    txt(o, "summary", 300, &p, true, &mut out);
    let version = txt(o, "version", 40, &p, true, &mut out).unwrap_or("");
    let license = txt(o, "license", 80, &p, true, &mut out).unwrap_or("");
    txt(o, "homepage", 300, &p, false, &mut out);
    if let Some(h) = o.get("homepage").and_then(Value::as_str) {
        if !https(h) {
            out.push(prob(&format!("{p}homepage"), "bad_url", "an https URL without credentials"));
        }
    }
    let kind = txt(o, "kind", 30, &p, true, &mut out).unwrap_or("");
    if !kind.is_empty() && kind_label(kind).is_empty() {
        out.push(prob(&format!("{p}kind"), "bad_kind", "not a catalog kind"));
    }
    match o.get("tier").and_then(Value::as_str) {
        Some(t) if TIERS.contains(&t) => {}
        _ => out.push(prob(&format!("{p}tier"), "bad_tier", "official, verified or community")),
    }
    if let Some(tags) = o.get("tags") {
        let ok = tags.as_array().is_some_and(|a| a.len() <= 10 && a.iter().all(|t| t.as_str().is_some_and(|s| !s.is_empty() && s.len() <= 30 && s.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-'))));
        if !ok {
            out.push(prob(&format!("{p}tags"), "bad_tags", "at most 10 lower-case tags of letters, digits and dashes"));
        }
    }
    if let Some(s) = o.get("screenshots") {
        let ok = s.as_array().is_some_and(|a| a.len() <= 6 && a.iter().all(|x| x.as_object().is_some_and(|xo| {
            xo.keys().all(|k| k == "url" || k == "alt") && xo.get("url").and_then(Value::as_str).is_some_and(|u| u.len() <= 300 && https(u))
                && xo.get("alt").and_then(Value::as_str).is_some_and(|a| !a.is_empty() && a.len() <= 200)
        })));
        if !ok {
            out.push(prob(&format!("{p}screenshots"), "bad_screenshots", "at most 6 {url (https), alt (the description)}"));
        }
    }
    if let Some(c) = o.get("changelog") {
        let ok = c.as_array().is_some_and(|a| a.len() <= 20 && a.iter().all(|x| x.as_object().is_some_and(|xo| {
            xo.keys().all(|k| k == "version" || k == "date" || k == "notes") && xo.get("version").and_then(Value::as_str).is_some_and(|v| semver(v).is_some())
                && xo.get("notes").and_then(Value::as_str).is_some_and(|n| !n.is_empty() && n.len() <= 500)
                && xo.get("date").is_none_or(|d| d.as_str().is_some_and(|d| d.len() <= 10))
        })));
        if !ok {
            out.push(prob(&format!("{p}changelog"), "bad_changelog", "at most 20 {version, date?, notes}"));
        }
    }
    let pid = match o.get("publisher").and_then(Value::as_object) {
        Some(po) => {
            only(po, &["id", "name", "url"], &format!("{p}publisher."), &mut out);
            let pid = txt(po, "id", 40, &format!("{p}publisher."), true, &mut out).unwrap_or("");
            txt(po, "name", 80, &format!("{p}publisher."), true, &mut out);
            if let Some(u) = po.get("url").and_then(Value::as_str) {
                if !https(u) {
                    out.push(prob(&format!("{p}publisher.url"), "bad_url", "an https URL without credentials"));
                }
            }
            pid
        }
        None => {
            out.push(prob(&format!("{p}publisher"), "required", "this field is required"));
            ""
        }
    };
    match o.get("manifest") {
        None => out.push(prob(&format!("{p}manifest"), "required", "the item embeds its cc-extension.json")),
        Some(m) => {
            let r = manifest::validate(m);
            if !r["ok"].as_bool().unwrap_or(false) {
                for pr in r["problems"].as_array().into_iter().flatten() {
                    let mut q = pr.clone();
                    let path = q["path"].as_str().unwrap_or("").to_string();
                    q["path"] = json!(format!("{p}manifest.{path}"));
                    out.push(q);
                }
            }
            let g = |k: &str| m.get(k).and_then(Value::as_str).unwrap_or("");
            if !id.is_empty() && g("id") != id {
                out.push(prob(&format!("{p}id"), "manifest_mismatch", "the id must equal the manifest id"));
            }
            if !version.is_empty() && g("version") != version {
                out.push(prob(&format!("{p}version"), "manifest_mismatch", "the version must equal the manifest version"));
            }
            if !license.is_empty() && g("license") != license {
                out.push(prob(&format!("{p}license"), "manifest_mismatch", "the license must equal the manifest license"));
            }
            let mpid = m.get("publisher").and_then(|x| x.get("id")).and_then(Value::as_str).unwrap_or("");
            if !pid.is_empty() && mpid != pid {
                out.push(prob(&format!("{p}publisher.id"), "manifest_mismatch", "the publisher id must equal the manifest publisher id"));
            }
            if !kind.is_empty() && !kind_label(kind).is_empty() && !kind_matches(kind, m) {
                out.push(prob(&format!("{p}kind"), "kind_mismatch", "the catalog kind does not match what the manifest provides"));
            }
        }
    }
    out
}

fn revoked_problems(r: &Value, out: &mut Vec<Value>) {
    let Some(a) = r.as_array().filter(|a| a.len() <= 5000) else {
        out.push(prob("revoked", "bad_type", "a list of at most 5000 entries"));
        return;
    };
    for (n, e) in a.iter().enumerate() {
        let p = format!("revoked[{n}].");
        let Some(o) = e.as_object() else {
            out.push(prob(&format!("revoked[{n}]"), "bad_type", "an object"));
            continue;
        };
        only(o, &["id", "versions", "content_hash", "reason", "at"], &p, out);
        txt(o, "id", 81, &p, true, out);
        txt(o, "reason", 300, &p, true, out);
        txt(o, "at", 40, &p, false, out);
        if let Some(v) = o.get("versions") {
            if !v.is_null() && !v.as_str().is_some_and(|r| manifest::compat_check(r, "1.0.0").is_ok()) {
                out.push(prob(&format!("{p}versions"), "bad_range", "a range such as >=1.0.0 <1.2.0, or null for every version"));
            }
        }
        if let Some(h) = o.get("content_hash") {
            if !h.is_null() && !h.as_str().is_some_and(|s| s.len() == 64 && s.chars().all(|c| c.is_ascii_hexdigit())) {
                out.push(prob(&format!("{p}content_hash"), "bad_hash", "64 hex characters (sha256) or null"));
            }
        }
    }
}

/// Validate an index. `{ok, problems[], accepted: [index of each accepted item], rejected: [{id, problems}], incompatible: [id]}`.
/// Index-level problems (schema, shape, duplicates, revocation list) make `ok` false; a bad item is rejected on its own.
pub fn validate_index(idx: &Value) -> Value {
    let mut out: Vec<Value> = Vec::new();
    let Some(o) = idx.as_object() else {
        return json!({"ok": false, "problems": [prob("", "not_object", "the index must be an object")], "accepted": [], "rejected": [], "incompatible": []});
    };
    only(o, TOP, "", &mut out);
    if o.get("schema").and_then(Value::as_u64) != Some(INDEX_SCHEMA) {
        out.push(prob("schema", "bad_schema", &format!("schema must be {INDEX_SCHEMA}")));
    }
    txt(o, "generated_at", 40, "", true, &mut out);
    match o.get("publishers").and_then(Value::as_object) {
        None => out.push(prob("publishers", "required", "an object of publishers")),
        Some(ps) => {
            for (k, v) in ps {
                let p = format!("publishers.{k}.");
                let Some(po) = v.as_object() else {
                    out.push(prob(&format!("publishers.{k}"), "bad_type", "an object"));
                    continue;
                };
                only(po, &["name", "url", "keys", "verified"], &p, &mut out);
                txt(po, "name", 80, &p, true, &mut out);
                if let Some(ks) = po.get("keys") {
                    let ok = ks.as_object().is_some_and(|m| m.len() <= 10 && m.iter().all(|(kid, pk)| !kid.is_empty() && kid.len() <= 80 && pk.as_str().is_some_and(|s| unhex(s, 32).is_some())));
                    if !ok {
                        out.push(prob(&format!("{p}keys"), "bad_keys", "key_id -> 64 hex characters of an Ed25519 public key"));
                    }
                }
                if po.get("verified").is_some_and(|b| !b.is_boolean()) {
                    out.push(prob(&format!("{p}verified"), "bad_type", "true or false"));
                }
            }
        }
    }
    if let Some(r) = o.get("revoked") {
        revoked_problems(r, &mut out);
    }
    if let Some(s) = o.get("signature") {
        let ok = s.as_object().is_some_and(|so| so.keys().all(|k| matches!(k.as_str(), "key_id" | "algorithm" | "value"))
            && so.get("algorithm").and_then(Value::as_str) == Some("ed25519")
            && so.get("key_id").and_then(Value::as_str).is_some_and(|k| !k.is_empty() && k.len() <= 80)
            && so.get("value").and_then(Value::as_str).is_some_and(|v| unhex(v, 64).is_some()));
        if !ok {
            out.push(prob("signature", "bad_signature", "{key_id, algorithm: ed25519, value: 128 hex characters}"));
        }
    }
    let mut accepted: Vec<Value> = Vec::new();
    let mut rejected: Vec<Value> = Vec::new();
    let mut incompatible: Vec<Value> = Vec::new();
    match o.get("items").and_then(Value::as_array) {
        Some(items) if items.len() <= MAX_ITEMS => {
            let mut seen: Vec<&str> = Vec::new();
            for (n, it) in items.iter().enumerate() {
                let id = it.get("id").and_then(Value::as_str).unwrap_or("");
                if !id.is_empty() && seen.contains(&id) {
                    out.push(prob(&format!("items[{n}].id"), "duplicate_id", "an id appears once in an index"));
                    continue;
                }
                seen.push(id);
                let ps = validate_item(it, &format!("items[{n}]"));
                let codes_only_incompat = !ps.is_empty() && ps.iter().all(|p| p["code"] == "incompatible");
                if ps.is_empty() {
                    accepted.push(json!(n));
                } else if codes_only_incompat {
                    accepted.push(json!(n));
                    incompatible.push(json!(id));
                } else {
                    rejected.push(json!({"id": id, "problems": ps}));
                }
            }
        }
        _ => out.push(prob("items", "bad_type", &format!("a list of at most {MAX_ITEMS} items"))),
    }
    json!({"ok": out.is_empty(), "problems": out, "accepted": accepted, "rejected": rejected, "incompatible": incompatible})
}

/// The bytes an index signature covers: `ccidx1\n<sha256 of the canonical index without its signature>`.
pub fn index_hash(idx: &Value) -> String {
    let mut m = idx.clone();
    if let Some(o) = m.as_object_mut() {
        o.remove("signature");
    }
    sha256_hex(canonical(&m).as_bytes())
}

fn index_message(h: &str) -> Vec<u8> {
    format!("ccidx1\n{h}").into_bytes()
}

/// Sign an index with a registry seed (64 hex). Returns the index with `signature` set, or `{error}`.
pub fn seal_index(idx: &Value, seed_hex: &str, key_id: &str) -> Value {
    let Some(seed) = unhex(seed_hex, 32) else { return json!({"error": "bad_seed"}) };
    let mut s = [0u8; 32];
    s.copy_from_slice(&seed);
    let k = SigningKey::from_bytes(&s);
    let sig = k.sign(&index_message(&index_hash(idx)));
    let mut m = idx.clone();
    if let Some(o) = m.as_object_mut() {
        o.insert("signature".into(), json!({"key_id": key_id, "algorithm": "ed25519", "value": hex(&sig.to_bytes())}));
    }
    m
}

/// `unsigned`, `trusted` (verifies against a configured registry key), `untrusted_key` (a key id this install does not hold) or
/// `invalid` (does not verify). `registry_keys`: key_id -> public key hex.
pub fn verify_index(idx: &Value, registry_keys: &Map<String, Value>) -> &'static str {
    let Some(s) = idx.get("signature").and_then(Value::as_object) else { return "unsigned" };
    let (kid, val) = (s.get("key_id").and_then(Value::as_str).unwrap_or(""), s.get("value").and_then(Value::as_str).unwrap_or(""));
    let Some(pk) = registry_keys.get(kid).and_then(Value::as_str) else { return "untrusted_key" };
    let (Some(pk), Some(sg)) = (unhex(pk, 32), unhex(val, 64)) else { return "invalid" };
    let (mut p, mut g) = ([0u8; 32], [0u8; 64]);
    p.copy_from_slice(&pk);
    g.copy_from_slice(&sg);
    let Ok(vk) = VerifyingKey::from_bytes(&p) else { return "invalid" };
    if vk.verify(&index_message(&index_hash(idx)), &Signature::from_bytes(&g)).is_ok() { "trusted" } else { "invalid" }
}

/// The revocation entry that matches `{id, version, content_hash}`, if any. A `versions` range of null or absent revokes every
/// version; a `content_hash` revokes exactly that content (whatever its version); both set must both match.
pub fn revoked_match<'a>(list: &'a [Value], id: &str, version: &str, content_hash: &str) -> Option<&'a Value> {
    list.iter().find(|r| {
        if r.get("id").and_then(Value::as_str) != Some(id) {
            return false;
        }
        let by_range = match r.get("versions").and_then(Value::as_str) {
            Some(range) => manifest::compat_check(range, version).unwrap_or(false),
            None => true,
        };
        let by_hash = match r.get("content_hash").and_then(Value::as_str) {
            Some(h) => !content_hash.is_empty() && h.eq_ignore_ascii_case(content_hash),
            None => true,
        };
        by_range && by_hash
    })
}

/// `{revoked: bool, reason?, at?}` for the install-time check (`list` is the merged revocation list).
pub fn revoked_value(v: &Value) -> Value {
    let list: Vec<Value> = v.get("revoked").and_then(Value::as_array).cloned().unwrap_or_default();
    let g = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("");
    match revoked_match(&list, g("id"), g("version"), g("content_hash")) {
        Some(r) => json!({"revoked": true, "reason": r.get("reason"), "at": r.get("at")}),
        None => json!({"revoked": false}),
    }
}

/// Is this manifest exactly one of the bundled seed's items? Compared by recomputed content hash, so an edited copy is not a member.
/// `trusted` is true only when the instance setting `CC_EXT_TRUST_BUNDLED_SEED` is `on` too; it lets a shared install take the six
/// seed items although their manifests carry no signature (the seed came in the package, so its provenance is the package).
/// Input `{manifest, setting}`; output `{member, trusted, id?}`.
pub fn seed_member_value(v: &Value) -> Value {
    let on = v.get("setting").and_then(Value::as_str).map(|s| matches!(s.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")).unwrap_or(false);
    let Some(m) = v.get("manifest").filter(|m| m.is_object()) else { return json!({"member": false, "trusted": false}) };
    let h = integrity::content_hash(m);
    let seed = seed();
    let hit = seed.get("items").and_then(Value::as_array).into_iter().flatten()
        .find(|it| it.get("manifest").is_some_and(|sm| integrity::content_hash(sm) == h));
    match hit {
        Some(it) => json!({"member": true, "trusted": on, "id": it.get("id")}),
        None => json!({"member": false, "trusted": false}),
    }
}

/// Sign the seed for a release or a private registry: every item's manifest gets a signature by `seed` under `key_id` (its file list and
/// content hash are kept), the signing key's public half is recorded as the `contextcompiler` publisher's key, and the index is
/// sealed with the same key. Returns `{index, public_key, key_id}` or `{error}`. The private seed is never written into the output.
pub fn sign_seed_value(idx: &Value, seed_hex: &str, key_id: &str) -> Value {
    if key_id.is_empty() || key_id.len() > 80 {
        return json!({"error": "bad_key_id"});
    }
    let Some(public_key) = integrity::public_key_hex(seed_hex) else { return json!({"error": "bad_seed"}) };
    let mut out = idx.clone();
    let Some(items) = out.get_mut("items").and_then(Value::as_array_mut) else { return json!({"error": "not_an_index"}) };
    for it in items.iter_mut() {
        let Some(m) = it.get("manifest").cloned() else { continue };
        let files: Map<String, Value> = m.get("integrity").and_then(|i| i.get("files")).and_then(Value::as_array).into_iter().flatten()
            .filter_map(|f| Some((f.get("path")?.as_str()?.to_string(), f.get("sha256")?.clone()))).collect();
        let sealed = integrity::seal_value(&m, &files, Some(seed_hex), key_id);
        if sealed.get("error").is_some() {
            return sealed;
        }
        it["manifest"] = sealed;
    }
    if let Some(p) = out.get_mut("publishers").and_then(|p| p.get_mut("contextcompiler")).and_then(Value::as_object_mut) {
        let keys = p.entry("keys").or_insert_with(|| json!({}));
        if let Some(k) = keys.as_object_mut() {
            k.insert(key_id.to_string(), json!(public_key));
        }
    }
    let sealed = seal_index(&out, seed_hex, key_id);
    if sealed.get("error").is_some() {
        return sealed;
    }
    json!({"index": sealed, "public_key": public_key, "key_id": key_id})
}

fn str_map(v: Option<&Value>) -> Map<String, Value> {
    v.and_then(Value::as_object).cloned().unwrap_or_default()
}

/// The tier of one item and, when it is lower than the declared one, why. `index_trusted`: the index itself is trusted;
/// `bundled`: it came from the package (so an official item needs no signature of its own).
fn tier_of(it: &Value, publishers: &Map<String, Value>, index_trusted: bool, bundled: bool) -> (&'static str, String) {
    let declared = it.get("tier").and_then(Value::as_str).unwrap_or("community");
    let pid = it.get("publisher").and_then(|p| p.get("id")).and_then(Value::as_str).unwrap_or("");
    let pubrec = publishers.get(pid);
    let keys = str_map(pubrec.and_then(|p| p.get("keys")));
    let sig = integrity::verify_value(it.get("manifest").unwrap_or(&Value::Null), None, &keys);
    let signed_ok = sig["signature"] == "trusted";
    let verified_pub = pubrec.and_then(|p| p.get("verified")).and_then(Value::as_bool).unwrap_or(false);
    let computed: &'static str = if !index_trusted {
        "community"
    } else if OFFICIAL_PUBLISHERS.contains(&pid) && (bundled || signed_ok) {
        "official"
    } else if verified_pub && signed_ok {
        "verified"
    } else {
        "community"
    };
    let rank = |t: &str| TIERS.iter().position(|x| *x == t).map(|i| 2 - i).unwrap_or(0);
    let note = if rank(declared) > rank(computed) {
        if !index_trusted { "The index is not signed by a key this install trusts, so every item is shown as community.".to_string() }
        else if declared == "official" { "Claimed official, but the publisher is not an AgentQila publisher or the signature does not verify.".to_string() }
        else { "Claimed verified, but the publisher is not marked verified or the manifest signature does not verify against its key.".to_string() }
    } else { String::new() };
    (computed, note)
}

fn lc(s: &str) -> String {
    s.to_ascii_lowercase()
}

/// Build the catalog. Input `{index, source: bundled|remote, registry_keys{}, trusted{}, installed[{id,version,content_hash,status}],
/// extra_revoked[], filter{kind,tier,q}}`. Output `{source, index_trusted, index_signature, generated_at, total, shown, items[], rejected[],
/// counts{kind{},tier{}}, revoked_installed[], problems[]}`.
pub fn catalog_value(v: &Value) -> Value {
    let idx = v.get("index").cloned().unwrap_or(Value::Null);
    let bundled = v.get("source").and_then(Value::as_str).unwrap_or("bundled") != "remote";
    let reg = str_map(v.get("registry_keys"));
    let trusted = str_map(v.get("trusted"));
    let vi = validate_index(&idx);
    let sig = verify_index(&idx, &reg);
    let index_trusted = bundled || sig == "trusted";
    if !vi["ok"].as_bool().unwrap_or(false) || sig == "invalid" {
        return json!({"source": if bundled { "bundled" } else { "remote" }, "index_trusted": false, "index_signature": sig, "generated_at": null,
                      "total": 0, "shown": 0, "items": [], "rejected": [], "counts": {"kind": {}, "tier": {}}, "revoked_installed": [],
                      "problems": if sig == "invalid" { vec![prob("signature", "signature_invalid", "the index signature does not verify")] } else { vi["problems"].as_array().cloned().unwrap_or_default() }});
    }
    let publishers = str_map(idx.get("publishers"));
    let mut revoked: Vec<Value> = idx.get("revoked").and_then(Value::as_array).cloned().unwrap_or_default();
    if let Some(x) = v.get("extra_revoked").and_then(Value::as_array) {
        revoked.extend(x.iter().cloned());
    }
    let installed: Vec<&Value> = v.get("installed").and_then(Value::as_array).map(|a| a.iter().collect()).unwrap_or_default();
    let flt = v.get("filter").cloned().unwrap_or(Value::Null);
    let (fk, ft, fq) = (flt.get("kind").and_then(Value::as_str).unwrap_or(""), flt.get("tier").and_then(Value::as_str).unwrap_or(""), lc(flt.get("q").and_then(Value::as_str).unwrap_or("").trim()));
    let items = idx.get("items").and_then(Value::as_array).cloned().unwrap_or_default();
    let mut out: Vec<Value> = Vec::new();
    let (mut ck, mut ct): (Map<String, Value>, Map<String, Value>) = (Map::new(), Map::new());
    let mut total = 0usize;
    for n in vi["accepted"].as_array().into_iter().flatten().filter_map(Value::as_u64) {
        let it = &items[n as usize];
        let g = |k: &str| it.get(k).and_then(Value::as_str).unwrap_or("");
        let m = it.get("manifest").unwrap_or(&Value::Null);
        let id = g("id");
        let hash = integrity::content_hash(m);
        let (tier, note) = tier_of(it, &publishers, index_trusted, bundled);
        total += 1;
        for (map, key) in [(&mut ck, g("kind")), (&mut ct, tier)] {
            let c = map.get(key).and_then(Value::as_u64).unwrap_or(0);
            map.insert(key.into(), json!(c + 1));
        }
        let hay = lc(&format!("{} {} {} {} {}", id, g("title"), g("summary"), it["publisher"]["name"].as_str().unwrap_or(""),
                              it.get("tags").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).collect::<Vec<_>>().join(" ")).unwrap_or_default()));
        if (!fk.is_empty() && g("kind") != fk) || (!ft.is_empty() && tier != ft) || (!fq.is_empty() && !hay.contains(&fq)) {
            continue;
        }
        let rev = revoked_match(&revoked, id, g("version"), &hash);
        let inst = installed.iter().find(|r| r.get("id").and_then(Value::as_str) == Some(id) && r.get("status").and_then(Value::as_str) != Some("removed"));
        let incompat = manifest::compat_check(m["compat"]["context_compiler"].as_str().unwrap_or(""), manifest::HOST_VERSION) == Ok(false);
        let state = if rev.is_some() { "revoked" }
            else if incompat { "incompatible" }
            else if let Some(i) = inst {
                match (semver(i["version"].as_str().unwrap_or("")), semver(g("version"))) {
                    (Some(a), Some(b)) if b > a => "update_available",
                    _ => "installed",
                }
            } else { "available" };
        let plist: Vec<String> = m.get("permissions").and_then(Value::as_array).map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_default();
        let cl = perm::classify_value(&plist);
        let ver = integrity::verify_value(m, None, &trusted);
        let applies = if m["kind"] == "pack" { crate::pack::applies(m) } else { Value::Null };
        out.push(json!({"id": id, "kind": g("kind"), "kind_label": kind_label(g("kind")), "title": g("title"), "summary": g("summary"),
            "tags": it.get("tags").cloned().unwrap_or(json!([])), "tier": tier, "declared_tier": g("tier"), "tier_note": note,
            "publisher": it["publisher"], "version": g("version"), "license": g("license"), "maturity": m.get("maturity").cloned().unwrap_or(json!("experimental")),
            "screenshots": it.get("screenshots").cloned().unwrap_or(json!([])), "changelog": it.get("changelog").cloned().unwrap_or(json!([])),
            "homepage": it.get("homepage").cloned().unwrap_or(Value::Null),
            "permissions": cl["items"], "risky": cl["risky"], "egress_hosts": cl["egress_hosts"], "integrity": ver, "label": ver["label"], "applies": applies,
            "content_hash": hash, "state": state, "installed_version": inst.map(|i| i["version"].clone()).unwrap_or(Value::Null),
            "revoked": rev.map(|r| json!({"reason": r["reason"], "at": r.get("at")})).unwrap_or(Value::Null), "manifest": m}));
    }
    // Installed items that are revoked even if the catalog no longer lists them.
    let revoked_installed: Vec<Value> = installed.iter().filter(|r| r.get("status").and_then(Value::as_str) != Some("removed")).filter_map(|r| {
        let (id, ver, h) = (r["id"].as_str().unwrap_or(""), r["version"].as_str().unwrap_or(""), r["content_hash"].as_str().unwrap_or(""));
        revoked_match(&revoked, id, ver, h).map(|x| json!({"id": id, "reason": x["reason"], "at": x.get("at")}))
    }).collect();
    let rank = |t: &str| TIERS.iter().position(|x| *x == t).unwrap_or(9);
    out.sort_by(|a, b| (rank(a["tier"].as_str().unwrap_or("")), a["title"].as_str().unwrap_or("")).cmp(&(rank(b["tier"].as_str().unwrap_or("")), b["title"].as_str().unwrap_or(""))));
    json!({"source": if bundled { "bundled" } else { "remote" }, "index_trusted": index_trusted, "index_signature": sig, "generated_at": idx["generated_at"],
           "total": total, "shown": out.len(), "items": out, "rejected": vi["rejected"], "counts": {"kind": ck, "tier": ct}, "revoked_installed": revoked_installed, "problems": []})
}

/// The closed vocabularies for the UI (kinds, tiers) and the index schema version.
pub fn schema_value() -> Value {
    json!({"index_schema": INDEX_SCHEMA, "kinds": KINDS.iter().map(|(i, l)| json!({"id": i, "label": l})).collect::<Vec<_>>(),
           "tiers": [{"id": "official", "label": "Official"}, {"id": "verified", "label": "Verified"}, {"id": "community", "label": "Community"}]})
}
