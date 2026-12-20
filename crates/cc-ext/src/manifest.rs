//! The extension manifest (`cc-extension.json`, YAML accepted): strict validation. Unknown fields are refused at every
//! level; every problem names its path and a stable code; no problem ever echoes a secret value.
use crate::perm::{self, Perm};
use cc_integrations::egress::split;
use serde_json::{json, Map, Value};

/// The manifest schema version this build reads.
pub const SCHEMA: u64 = 1;
/// The out-of-process contract version (`remote` module).
pub const CONTRACT: u64 = 1;
/// This build's version for `compat` checks.
pub const HOST_VERSION: &str = env!("CARGO_PKG_VERSION");

/// Kinds. `wasm` is reserved (track E12) and refused now.
pub const KINDS: &[&str] = &["pack", "connector", "judge", "enrichment", "wasm"];
const TOP: &[&str] = &["schema", "id", "name", "version", "publisher", "description", "license", "kind", "maturity", "compat", "permissions", "provides", "remote", "integrity"];
const MATURITY: &[&str] = &["experimental", "beta", "stable"];

/// One problem.
pub fn prob(path: &str, code: &str, message: &str) -> Value {
    json!({"path": path, "code": code, "message": message})
}

/// Parse manifest text: JSON first, then YAML.
pub fn parse_text(text: &str) -> Result<Value, String> {
    if text.len() > 512 * 1024 {
        return Err("the manifest is larger than 512 KiB".into());
    }
    if let Ok(v) = serde_json::from_str::<Value>(text) {
        return Ok(v);
    }
    serde_yaml::from_str::<Value>(text).map_err(|_| "the manifest is neither valid JSON nor valid YAML".to_string())
}

/// `a.b.c` (optional `-pre`) as numbers.
pub fn semver(s: &str) -> Option<(u64, u64, u64)> {
    let core = s.split(['-', '+']).next()?;
    let mut it = core.split('.');
    let (a, b, c) = (it.next()?, it.next()?, it.next()?);
    if it.next().is_some() {
        return None;
    }
    let n = |x: &str| if !x.is_empty() && x.len() <= 9 && x.chars().all(|c| c.is_ascii_digit()) { x.parse::<u64>().ok() } else { None };
    Some((n(a)?, n(b)?, n(c)?))
}

fn ver_loose(s: &str) -> Option<(u64, u64, u64)> {
    let mut parts: Vec<&str> = s.split('.').collect();
    while parts.len() < 3 {
        parts.push("0");
    }
    semver(&parts.join("."))
}

/// A range of space-separated comparators (`>=0.5 <0.7`); `Err` when malformed.
pub fn compat_check(range: &str, version: &str) -> Result<bool, &'static str> {
    let v = semver(version).ok_or("bad_version")?;
    let mut any = false;
    for t in range.split_whitespace() {
        let (op, rest) = ["<=", ">=", "<", ">", "="].iter().find_map(|o| t.strip_prefix(o).map(|r| (*o, r))).unwrap_or(("=", t));
        let r = ver_loose(rest).ok_or("bad_range")?;
        let ok = match op {
            "<=" => v <= r,
            ">=" => v >= r,
            "<" => v < r,
            ">" => v > r,
            _ => v == r,
        };
        if !ok {
            return Ok(false);
        }
        any = true;
    }
    if any { Ok(true) } else { Err("bad_range") }
}

fn id_ok(s: &str) -> bool {
    let Some((p, n)) = s.split_once('.') else { return false };
    let part = |x: &str| x.len() >= 2 && x.len() <= 40 && x.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-') && !x.starts_with('-') && !x.ends_with('-');
    part(p) && part(n)
}

fn text<'a>(o: &'a Map<String, Value>, k: &str, max: usize, path: &str, req: bool, out: &mut Vec<Value>) -> Option<&'a str> {
    match o.get(k) {
        None if req => {
            out.push(prob(&format!("{path}{k}"), "required", "this field is required"));
            None
        }
        None => None,
        Some(Value::String(s)) if !s.trim().is_empty() && s.len() <= max && !s.chars().any(|c| c.is_control()) => Some(s.as_str()),
        Some(_) => {
            out.push(prob(&format!("{path}{k}"), "bad_text", &format!("must be a non-empty text of at most {max} characters, no control characters")));
            None
        }
    }
}

fn only<'a>(o: &'a Map<String, Value>, allowed: &[&str], path: &str, out: &mut Vec<Value>) {
    for k in o.keys() {
        if !allowed.contains(&k.as_str()) {
            out.push(prob(&format!("{path}{k}"), "unknown_field", "this field is not part of the manifest schema"));
        }
    }
}

fn url_ok(u: &str) -> bool {
    split(u).is_some_and(|(s, _, cred)| (s == "https" || s == "http") && !cred)
}

/// Validate a manifest value. Output `{ok, problems[], summary}`; `summary` (when ok) carries the normalised facts a host stores:
/// id, name, version, kind, publisher, permissions, risky, egress_hosts, remote, content_hash.
pub fn validate(m: &Value) -> Value {
    let mut out: Vec<Value> = Vec::new();
    let Some(o) = m.as_object() else {
        return json!({"ok": false, "problems": [prob("", "not_object", "the manifest must be an object")]});
    };
    only(o, TOP, "", &mut out);
    match o.get("schema").and_then(Value::as_u64) {
        Some(SCHEMA) => {}
        _ => out.push(prob("schema", "bad_schema", &format!("schema must be {SCHEMA}"))),
    }
    let id = text(o, "id", 81, "", true, &mut out).unwrap_or("");
    if !id.is_empty() && !id_ok(id) {
        out.push(prob("id", "bad_id", "id is publisher.name in lower-case letters, digits and dashes (for example acme.splunk-hec)"));
    }
    text(o, "name", 80, "", true, &mut out);
    text(o, "description", 500, "", false, &mut out);
    text(o, "license", 80, "", true, &mut out);
    let version = text(o, "version", 40, "", true, &mut out).unwrap_or("");
    if !version.is_empty() && semver(version).is_none() {
        out.push(prob("version", "bad_version", "version must be semver, for example 1.2.3"));
    }
    if let Some(p) = o.get("publisher") {
        match p.as_object() {
            Some(po) => {
                only(po, &["id", "name", "url"], "publisher.", &mut out);
                let pid = text(po, "id", 40, "publisher.", true, &mut out).unwrap_or("");
                text(po, "name", 80, "publisher.", true, &mut out);
                if let Some(u) = text(po, "url", 300, "publisher.", false, &mut out) {
                    if !url_ok(u) {
                        out.push(prob("publisher.url", "bad_url", "url must be an http(s) URL without credentials"));
                    }
                }
                if !id.is_empty() && !pid.is_empty() && id.split('.').next() != Some(pid) {
                    out.push(prob("publisher.id", "publisher_id_mismatch", "the id must start with the publisher id and a dot"));
                }
            }
            None => out.push(prob("publisher", "bad_type", "publisher must be an object {id, name, url?}")),
        }
    } else {
        out.push(prob("publisher", "required", "this field is required"));
    }
    let kind = text(o, "kind", 20, "", true, &mut out).unwrap_or("");
    if !kind.is_empty() && !KINDS.contains(&kind) {
        out.push(prob("kind", "bad_kind", "kind is one of pack, connector, judge, enrichment"));
    }
    if kind == "wasm" {
        out.push(prob("kind", "tier_not_available", "sandboxed code extensions are not available in this build"));
    }
    if let Some(mt) = o.get("maturity") {
        if !mt.as_str().is_some_and(|s| MATURITY.contains(&s)) {
            out.push(prob("maturity", "bad_choice", "maturity is experimental, beta or stable"));
        }
    }
    // compat
    match o.get("compat").and_then(Value::as_object) {
        None => out.push(prob("compat", "required", "compat {context_compiler, contract} is required")),
        Some(c) => {
            only(c, &["context_compiler", "contract"], "compat.", &mut out);
            match c.get("context_compiler").and_then(Value::as_str) {
                Some(r) => match compat_check(r, HOST_VERSION) {
                    Ok(true) => {}
                    Ok(false) => out.push(prob("compat.context_compiler", "incompatible", &format!("this extension needs AgentQila {r}; this is {HOST_VERSION}"))),
                    Err(_) => out.push(prob("compat.context_compiler", "bad_range", "a range such as >=0.5 <0.7")),
                },
                None => out.push(prob("compat.context_compiler", "required", "this field is required")),
            }
            if c.get("contract").and_then(Value::as_u64) != Some(CONTRACT) && kind != "pack" {
                out.push(prob("compat.contract", "contract_mismatch", &format!("this build speaks contract {CONTRACT}")));
            }
        }
    }
    // permissions
    let plist: Vec<String> = match o.get("permissions") {
        None => Vec::new(),
        Some(Value::Array(a)) => a.iter().map(|x| x.as_str().unwrap_or("\u{0}").to_string()).collect(),
        Some(_) => {
            out.push(prob("permissions", "bad_type", "permissions is a list of strings"));
            Vec::new()
        }
    };
    let perms: Vec<Perm> = match perm::parse_all(&plist) {
        Ok(p) => p,
        Err((i, code)) => {
            out.push(prob(&format!("permissions[{i}]"), code, "not a permission this install knows (the set is closed)"));
            Vec::new()
        }
    };
    let has = |f: &dyn Fn(&Perm) -> bool| perms.iter().any(f);
    let hosts: Vec<String> = perms.iter().filter_map(|p| if let Perm::Egress(h) = p { Some(h.clone()) } else { None }).collect();
    if kind == "pack" {
        if o.contains_key("remote") {
            out.push(prob("remote", "pack_has_no_remote", "a declarative pack runs no code and calls nothing"));
        }
        for p in &perms {
            if matches!(p, Perm::Egress(_) | Perm::ContentRead | Perm::ActionWrite(_) | Perm::CodeSandbox | Perm::SecretRef(_) | Perm::Connector(_)) {
                out.push(prob("permissions", "pack_permission_not_allowed", &format!("a declarative pack cannot request {}", p.text())));
            }
        }
        out.extend(crate::pack::validate_provides(o.get("provides"), has(&|p| matches!(p, Perm::UiWidget))));
    } else if ["connector", "judge", "enrichment"].contains(&kind) {
        if o.contains_key("provides") {
            out.push(prob("provides", "only_for_pack", "only a declarative pack provides definitions"));
        }
        let fam_ok = |p: &Perm| match (kind, p) {
            ("connector", Perm::Connector(f)) => ["sink", "alert", "audit_stream"].contains(&f.as_str()),
            ("judge", Perm::Connector(f)) => f == "judge",
            ("enrichment", Perm::Connector(f)) => f == "enrichment",
            _ => false,
        };
        if !has(&fam_ok) {
            out.push(prob("permissions", "family_permission_missing", "declare the connector.<family> permission that matches the kind"));
        }
        match o.get("remote").and_then(Value::as_object) {
            None => out.push(prob("remote", "required", "an out-of-process extension declares remote {endpoint, secret_ref, timeout_ms, failure_mode}")),
            Some(r) => validate_remote(r, kind, &perms, &hosts, &mut out),
        }
    }
    // integrity shape
    if let Some(i) = o.get("integrity") {
        validate_integrity(i, &mut out);
    }
    let risky = perms.iter().any(Perm::risky);
    if out.is_empty() {
        let summary = json!({"id": id, "name": o.get("name"), "version": version, "kind": kind, "publisher": o.get("publisher"),
            "maturity": o.get("maturity").cloned().unwrap_or(json!("experimental")),
            "permissions": plist, "risky": risky, "egress_hosts": hosts, "remote": o.get("remote").cloned().unwrap_or(Value::Null),
            "content_hash": crate::integrity::content_hash(m), "signed": o.get("integrity").and_then(|i| i.get("signature")).is_some()});
        json!({"ok": true, "problems": [], "summary": summary})
    } else {
        json!({"ok": false, "problems": out})
    }
}

fn validate_remote(r: &Map<String, Value>, kind: &str, perms: &[Perm], hosts: &[String], out: &mut Vec<Value>) {
    only(r, &["endpoint", "secret_ref", "timeout_ms", "failure_mode", "role"], "remote.", out);
    match r.get("endpoint").and_then(Value::as_str) {
        None => out.push(prob("remote.endpoint", "required", "the extension's base URL")),
        Some(u) => match split(u) {
            Some((s, h, cred)) if (s == "https" || s == "http") && !cred && u.len() <= 300 => {
                if !hosts.iter().any(|d| d.eq_ignore_ascii_case(&h)) {
                    out.push(prob("remote.endpoint", "egress_undeclared", "the endpoint host must be declared as an egress:<host> permission"));
                }
            }
            _ => out.push(prob("remote.endpoint", "bad_url", "an http(s) URL without credentials")),
        },
    }
    match r.get("secret_ref").and_then(Value::as_str).map(cc_integrations::secret::parse_ref) {
        Some(Ok(cc_integrations::secret::SecretRef::Env(n))) => {
            if !perms.iter().any(|p| matches!(p, Perm::SecretRef(x) if *x == n)) {
                out.push(prob("remote.secret_ref", "secret_permission_missing", "declare secret.ref:<NAME> for the signing secret"));
            }
        }
        Some(Ok(_)) => out.push(prob("remote.secret_ref", "env_only", "the signing secret reference is env:NAME")),
        Some(Err(_)) => out.push(prob("remote.secret_ref", "bad_secret_ref", "use a reference such as env:MY_EXT_SECRET, never the value")),
        None => out.push(prob("remote.secret_ref", "required", "calls are HMAC-signed; name the env reference that holds the signing secret")),
    }
    match r.get("timeout_ms") {
        None => {}
        Some(t) => {
            if !t.as_u64().is_some_and(|n| (100..=10_000).contains(&n)) {
                out.push(prob("remote.timeout_ms", "out_of_range", "timeout_ms is between 100 and 10000"));
            }
        }
    }
    let audit = perms.iter().any(|p| matches!(p, Perm::Connector(f) if f == "audit_stream"));
    if let Some(role) = r.get("role") {
        if role.as_str() != Some("audit_sink") || kind != "connector" || !audit {
            out.push(prob("remote.role", "bad_role", "role audit_sink needs kind connector and connector.audit_stream"));
        }
    }
    match r.get("failure_mode").and_then(Value::as_str) {
        None | Some("open") => {}
        Some("closed") if r.get("role").and_then(Value::as_str) == Some("audit_sink") => {}
        Some("closed") => out.push(prob("remote.failure_mode", "fail_closed_not_allowed", "fail-closed is only available on audit sinks")),
        Some(_) => out.push(prob("remote.failure_mode", "bad_choice", "open or closed")),
    }
}

fn validate_integrity(i: &Value, out: &mut Vec<Value>) {
    let Some(io) = i.as_object() else {
        out.push(prob("integrity", "bad_type", "integrity must be an object"));
        return;
    };
    only(io, &["files", "content_hash", "signature"], "integrity.", out);
    if let Some(h) = io.get("content_hash") {
        if !h.as_str().is_some_and(|s| s.len() == 64 && s.chars().all(|c| c.is_ascii_hexdigit())) {
            out.push(prob("integrity.content_hash", "bad_hash", "64 hex characters (sha256)"));
        }
    }
    if let Some(f) = io.get("files") {
        match f.as_array() {
            Some(a) if a.len() <= 200 => {
                for (n, e) in a.iter().enumerate() {
                    let ok = e.as_object().is_some_and(|eo| {
                        eo.keys().all(|k| k == "path" || k == "sha256")
                            && eo.get("path").and_then(Value::as_str).is_some_and(|p| !p.is_empty() && p.len() <= 200 && !p.starts_with('/') && !p.contains("..") && !p.contains('\\'))
                            && eo.get("sha256").and_then(Value::as_str).is_some_and(|s| s.len() == 64 && s.chars().all(|c| c.is_ascii_hexdigit()))
                    });
                    if !ok {
                        out.push(prob(&format!("integrity.files[{n}]"), "bad_file_entry", "{path (relative, no ..), sha256 (64 hex)}"));
                    }
                }
            }
            _ => out.push(prob("integrity.files", "bad_type", "a list of at most 200 {path, sha256}")),
        }
    }
    if let Some(s) = io.get("signature") {
        match s.as_object() {
            Some(so) => {
                only(so, &["key_id", "algorithm", "public_key", "value"], "integrity.signature.", out);
                let hexn = |k: &str, n: usize| so.get(k).and_then(Value::as_str).is_some_and(|v| crate::integrity::unhex(v, n).is_some());
                if so.get("algorithm").and_then(Value::as_str) != Some("ed25519") {
                    out.push(prob("integrity.signature.algorithm", "bad_choice", "ed25519"));
                }
                if !so.get("key_id").and_then(Value::as_str).is_some_and(|k| !k.is_empty() && k.len() <= 80) {
                    out.push(prob("integrity.signature.key_id", "required", "the publisher key id"));
                }
                if !hexn("public_key", 32) {
                    out.push(prob("integrity.signature.public_key", "bad_hex", "64 hex characters"));
                }
                if !hexn("value", 64) {
                    out.push(prob("integrity.signature.value", "bad_hex", "128 hex characters"));
                }
            }
            None => out.push(prob("integrity.signature", "bad_type", "an object")),
        }
    }
}

/// Parse text and validate in one step (for the CLI and `install`): `{ok, problems, summary, manifest}`.
pub fn validate_text(text: &str) -> Value {
    match parse_text(text) {
        Err(e) => json!({"ok": false, "problems": [prob("", "unparseable", &e)]}),
        Ok(v) => {
            let mut r = validate(&v);
            if let Some(o) = r.as_object_mut() {
                o.insert("manifest".into(), v);
            }
            r
        }
    }
}
