//! Integrity: canonical JSON, the content hash, file hashes, the Ed25519 signature and the trust label.
//!
//! `content_hash` = sha256 over the canonical JSON of the manifest WITHOUT `integrity.content_hash` and `integrity.signature`
//! (so the per-file hashes ARE covered). The signature signs the bytes `ccext1\n<content_hash>`. A manifest with no
//! signature is `unsigned` (allowed in a local install and labelled; refused on a shared one unless the admin allows it).
//! A hash or signature that does not match is ALWAYS refused.
use ed25519_dalek::{Signature, Signer, SigningKey, Verifier, VerifyingKey};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

/// Lower-case hex.
pub fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

/// Parse hex of an exact byte length.
pub fn unhex(s: &str, n: usize) -> Option<Vec<u8>> {
    let s = s.trim();
    if s.len() != n * 2 || !s.is_ascii() {
        return None;
    }
    (0..n).map(|i| u8::from_str_radix(&s[i * 2..i * 2 + 2], 16).ok()).collect()
}

/// sha256 of bytes, hex.
pub fn sha256_hex(b: &[u8]) -> String {
    hex(&Sha256::digest(b))
}

/// Canonical JSON: keys sorted at every level, no whitespace.
pub fn canonical(v: &Value) -> String {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            let parts: Vec<String> = keys.iter().map(|k| format!("{}:{}", Value::String((*k).clone()), canonical(&m[*k]))).collect();
            format!("{{{}}}", parts.join(","))
        }
        Value::Array(a) => format!("[{}]", a.iter().map(canonical).collect::<Vec<_>>().join(",")),
        other => other.to_string(),
    }
}

/// The manifest with the two self-referential integrity fields removed.
pub fn hashable(manifest: &Value) -> Value {
    let mut m = manifest.clone();
    if let Some(i) = m.get_mut("integrity").and_then(Value::as_object_mut) {
        i.remove("content_hash");
        i.remove("signature");
    }
    m
}

/// The content hash of a manifest.
pub fn content_hash(manifest: &Value) -> String {
    sha256_hex(canonical(&hashable(manifest)).as_bytes())
}

fn message(hash: &str) -> Vec<u8> {
    format!("ccext1\n{hash}").into_bytes()
}

/// Sign a content hash. `seed_hex`: 32 bytes. Returns `{public_key, signature}` (hex).
pub fn sign_value(seed_hex: &str, hash: &str) -> Value {
    let Some(seed) = unhex(seed_hex, 32) else { return json!({"error": "bad_seed"}) };
    let mut s = [0u8; 32];
    s.copy_from_slice(&seed);
    let k = SigningKey::from_bytes(&s);
    json!({"public_key": hex(k.verifying_key().as_bytes()), "signature": hex(&k.sign(&message(hash)).to_bytes())})
}

/// The public key for a seed (for `cc ext keygen`).
pub fn public_key_hex(seed_hex: &str) -> Option<String> {
    let seed = unhex(seed_hex, 32)?;
    let mut s = [0u8; 32];
    s.copy_from_slice(&seed);
    Some(hex(SigningKey::from_bytes(&s).verifying_key().as_bytes()))
}

fn verify_sig(public_key: &str, signature: &str, hash: &str) -> bool {
    let (Some(pk), Some(sg)) = (unhex(public_key, 32), unhex(signature, 64)) else { return false };
    let (mut p, mut s) = ([0u8; 32], [0u8; 64]);
    p.copy_from_slice(&pk);
    s.copy_from_slice(&sg);
    let Ok(vk) = VerifyingKey::from_bytes(&p) else { return false };
    vk.verify(&message(hash), &Signature::from_bytes(&s)).is_ok()
}

/// Verify a manifest (and, when given, the actual file bytes: `files` maps path -> sha256 the host computed).
/// Input trust list: key ids -> public key hex the install trusts. Output
/// `{ok, hash_ok, files_ok, signature: unsigned|trusted|untrusted_key|invalid, label, problems[]}`.
/// `ok` is false for any mismatch or an invalid signature; `unsigned` and `untrusted_key` are `ok` here (policy is the lifecycle's call).
pub fn verify_value(manifest: &Value, actual_files: Option<&Map<String, Value>>, trusted: &Map<String, Value>) -> Value {
    let mut problems: Vec<Value> = Vec::new();
    let integ = manifest.get("integrity").and_then(Value::as_object);
    let claimed = integ.and_then(|i| i.get("content_hash")).and_then(Value::as_str).unwrap_or("");
    let actual = content_hash(manifest);
    let hash_ok = claimed.is_empty() || claimed == actual;
    if !hash_ok {
        problems.push(json!({"code": "hash_mismatch", "message": "the manifest does not match its content hash (it was changed after it was packed)"}));
    }
    let mut files_ok = true;
    if let (Some(files), Some(act)) = (integ.and_then(|i| i.get("files")).and_then(Value::as_array), actual_files) {
        for f in files {
            let (p, h) = (f.get("path").and_then(Value::as_str).unwrap_or(""), f.get("sha256").and_then(Value::as_str).unwrap_or(""));
            match act.get(p).and_then(Value::as_str) {
                Some(a) if a.eq_ignore_ascii_case(h) => {}
                Some(_) => {
                    files_ok = false;
                    problems.push(json!({"code": "file_hash_mismatch", "path": p, "message": "a file does not match the hash in the manifest"}));
                }
                None => {
                    files_ok = false;
                    problems.push(json!({"code": "file_missing", "path": p, "message": "a file listed in the manifest is missing"}));
                }
            }
        }
        for p in act.keys() {
            if !files.iter().any(|f| f.get("path").and_then(Value::as_str) == Some(p.as_str())) {
                files_ok = false;
                problems.push(json!({"code": "file_unlisted", "path": p, "message": "a file is present that the manifest does not list"}));
            }
        }
    }
    let sig = integ.and_then(|i| i.get("signature")).and_then(Value::as_object);
    let signature = match sig {
        None => "unsigned",
        Some(s) => {
            let key_id = s.get("key_id").and_then(Value::as_str).unwrap_or("");
            let pk = s.get("public_key").and_then(Value::as_str).unwrap_or("");
            let sg = s.get("value").and_then(Value::as_str).unwrap_or("");
            if claimed.is_empty() || !hash_ok || !verify_sig(pk, sg, &actual) {
                problems.push(json!({"code": "signature_invalid", "message": "the signature does not verify against the manifest"}));
                "invalid"
            } else if trusted.get(key_id).and_then(Value::as_str).is_some_and(|t| t.eq_ignore_ascii_case(pk)) {
                "trusted"
            } else {
                "untrusted_key"
            }
        }
    };
    let label = match signature {
        "trusted" => "Signed by a trusted publisher key.",
        "untrusted_key" => "Signed, but the publisher key is not one this install trusts.",
        "invalid" => "The signature is INVALID. Do not install.",
        _ => "Unsigned: nobody vouches for who published this.",
    };
    json!({"ok": hash_ok && files_ok && signature != "invalid", "hash_ok": hash_ok, "files_ok": files_ok, "content_hash": actual,
           "signature": signature, "label": label, "problems": problems})
}

/// Fill `integrity.files` and `integrity.content_hash` (and, with a seed, the signature) of a manifest. `files`: path -> sha256.
pub fn seal_value(manifest: &Value, files: &Map<String, Value>, seed_hex: Option<&str>, key_id: &str) -> Value {
    let mut m = manifest.clone();
    let mut list: Vec<(&String, &str)> = files.iter().map(|(k, v)| (k, v.as_str().unwrap_or(""))).collect();
    list.sort();
    let entries: Vec<Value> = list.iter().map(|(p, h)| json!({"path": p, "sha256": h})).collect();
    let Some(mo) = m.as_object_mut() else { return json!({"error": "not_object"}) };
    let integ = mo.entry("integrity").or_insert_with(|| json!({}));
    if let Some(i) = integ.as_object_mut() {
        i.remove("signature");
        i.insert("files".into(), json!(entries));
        i.remove("content_hash");
    }
    let h = content_hash(&m);
    if let Some(i) = m.get_mut("integrity").and_then(Value::as_object_mut) {
        i.insert("content_hash".into(), json!(h));
        if let Some(seed) = seed_hex {
            let s = sign_value(seed, &h);
            if s.get("error").is_some() {
                return s;
            }
            i.insert("signature".into(), json!({"key_id": key_id, "algorithm": "ed25519", "public_key": s["public_key"], "value": s["signature"]}));
        }
    }
    m
}
