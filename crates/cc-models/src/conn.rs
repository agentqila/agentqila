//! Model connection validation. A connection stores a credential REFERENCE, never a value: `env:CC_MODEL_SECRET_<NAME>`
//! (or a variable the operator listed) or `file:PATH` inside the operator's secrets directory (`cc_safety::secret_ref`).

use crate::presets::{self, host_class, provider, split_url};
use crate::{err, num, s};
use cc_safety::secret_ref::{self, Plan, Policy};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::sync::OnceLock;

fn secret_res() -> &'static Vec<Regex> {
    static R: OnceLock<Vec<Regex>> = OnceLock::new();
    R.get_or_init(|| {
        [
            r"sk-[A-Za-z0-9_\-]{16,}",
            r"AKIA[0-9A-Z]{16}",
            r"eyJ[A-Za-z0-9_\-]{10,}\.",
            r"(?i)bearer\s+\S{12,}",
            r"gh[pousr]_[A-Za-z0-9]{20,}",
            r"xox[abprs]-[A-Za-z0-9\-]{10,}",
            r"AIza[0-9A-Za-z_\-]{30,}",
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        ]
        .iter()
        .map(|p| Regex::new(p).expect("static pattern"))
        .collect()
    })
}

/// True when the text looks like a secret value: a known token shape, or one long unbroken high-entropy run.
pub fn looks_secret(t: &str) -> bool {
    if secret_res().iter().any(|r| r.is_match(t)) {
        return true;
    }
    t.split_whitespace().any(|w| {
        w.len() >= 32
            && w.chars().all(|c| c.is_ascii_alphanumeric() || "+/_-=".contains(c))
            && w.chars().any(|c| c.is_ascii_digit())
            && w.chars().any(|c| c.is_ascii_alphabetic())
            && !w.contains("--")
    })
}

fn env_name_ok(n: &str) -> bool {
    !n.is_empty() && n.len() <= 128 && n.chars().next().map_or(false, |c| c.is_ascii_alphabetic() || c == '_') && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

const NOT_ALLOWED: (&str, &str) = (secret_ref::REFUSED, secret_ref::MODEL_REFUSED_MESSAGE);

/// Check one credential reference: `Ok(canonical)` or `Err((code, message))`. The value is never echoed. Which variable
/// or file a reference may name is the shared rule in `cc_safety::secret_ref` under this process's policy (audit H1).
pub fn check_credential(raw: &str) -> Result<String, (&'static str, &'static str)> {
    check_credential_with(raw, &Policy::model_from_env())
}

/// [`check_credential`] under an explicit policy.
pub fn check_credential_with(raw: &str, policy: &Policy) -> Result<String, (&'static str, &'static str)> {
    plan_credential(raw, policy).map(|(canonical, _)| canonical)
}

/// The canonical reference and what the host must read for it (None: no credential).
fn plan_credential(raw: &str, policy: &Policy) -> Result<(String, Option<Plan>), (&'static str, &'static str)> {
    let t = raw.trim();
    if t.is_empty() || t == "none" {
        return Ok((String::new(), None));
    }
    if let Some(n) = t.strip_prefix("env:") {
        if looks_secret(n) {
            return Err(("secret_value_not_allowed", "That looks like a secret value. Store the key in an environment variable and enter env:CC_MODEL_SECRET_<NAME>."));
        }
        if !env_name_ok(n) {
            return Err(("bad_env_reference", "Use env: followed by the name of an environment variable."));
        }
        return secret_ref::plan(t, policy).map(|p| (t.to_string(), Some(p))).map_err(|_| NOT_ALLOWED);
    }
    if let Some(p) = t.strip_prefix("file:") {
        if looks_secret(p) || p.is_empty() || p.len() > 512 || p.chars().any(|c| c.is_whitespace() && c != ' ') {
            return Err(("bad_file_reference", "Use file: followed by the path of a file that holds the key."));
        }
        return secret_ref::plan(t, policy).map(|p| (t.to_string(), Some(p))).map_err(|_| NOT_ALLOWED);
    }
    if looks_secret(t) {
        Err(("secret_value_not_allowed", "That looks like a secret value. Store the key in an environment variable and enter env:CC_MODEL_SECRET_<NAME>."))
    } else {
        Err(("credential_not_reference", "A credential is a reference: env:CC_MODEL_SECRET_<NAME> or file:<path inside CC_MODEL_SECRETS_DIR>. Never the key itself."))
    }
}

/// What the host must read for a stored reference, decided again at use (a stored reference is not trusted):
/// `{"ok": true, "scheme": "none"}`, `{"ok": true, "scheme": "env", "name"}`, `{"ok": true, "scheme": "file", "path"}`
/// or `{"ok": false, "code", "message"}`. No value is involved.
pub fn credential_plan(raw: &str, policy: &Policy) -> Value {
    match plan_credential(raw, policy) {
        Ok((_, None)) => json!({"ok": true, "scheme": "none"}),
        Ok((_, Some(Plan::Env(name)))) => json!({"ok": true, "scheme": "env", "name": name}),
        Ok((_, Some(Plan::File(path)))) => json!({"ok": true, "scheme": "file", "path": path.to_string_lossy()}),
        Err((code, message)) => json!({"ok": false, "code": code, "message": message}),
    }
}

pub fn credential_plan_op(v: &Value) -> Value {
    credential_plan(s(v, "ref"), &Policy::model_from_env())
}

/// The shared rule for the OTHER credential references of the install (the OIDC client secret, MCP, A2A, gateway,
/// connector, alert, identity-sync and runtime keys): each caller names its own variable prefix and hands in the value
/// of its own secrets-directory variable, and gets the decision `cc_safety::secret_ref` makes for model credentials.
/// Input `{ref, env_prefix, secrets_dir, env_allow?}`; output `{"ok": true, "scheme": "env", "name"}`,
/// `{"ok": true, "scheme": "file", "path"}` or `{"ok": false, "code": "credential_reference_not_allowed"}`. An empty
/// prefix allows no prefixed name. No value is involved and nothing is read but the path's location.
pub fn secret_ref_plan_op(v: &Value) -> Value {
    let policy = Policy::new(s(v, "env_prefix"), s(v, "secrets_dir"), s(v, "env_allow"));
    match v.get("ref").and_then(Value::as_str).map(|r| secret_ref::plan(r, &policy)) {
        Some(Ok(Plan::Env(name))) => json!({"ok": true, "scheme": "env", "name": name}),
        Some(Ok(Plan::File(path))) => match path.to_str() {
            Some(p) => json!({"ok": true, "scheme": "file", "path": p}),
            None => json!({"ok": false, "code": secret_ref::REFUSED}), // not text: the host could not open the same file
        },
        _ => json!({"ok": false, "code": secret_ref::REFUSED}),
    }
}

/// The endpoint a provider's calls go to: the connection's own, the preset's default, or one derived from region and project.
pub fn effective_endpoint(c: &Value) -> String {
    let ep = s(c, "endpoint").trim().trim_end_matches('/').to_string();
    if !ep.is_empty() {
        return ep;
    }
    match s(c, "provider") {
        "bedrock" if !s(c, "region").is_empty() => format!("https://bedrock-runtime.{}.amazonaws.com", s(c, "region")),
        "vertex" if !s(c, "region").is_empty() => format!("https://{}-aiplatform.googleapis.com", s(c, "region")),
        p => provider(p).map(|p| p.default_endpoint.to_string()).unwrap_or_default(),
    }
}

/// Validate and normalise a connection. `errors` stop it being saved; `warnings` do not.
pub fn validate(c: &Value) -> Value {
    let mut errors: Vec<Value> = vec![];
    let mut warnings: Vec<Value> = vec![];
    let mut out = Map::new();
    if !c.is_object() {
        return json!({"valid": false, "errors": [err("", "not_an_object", "A connection is an object.")], "warnings": [], "normalized": Value::Null});
    }
    // Any free-text field that looks like a secret is refused outright, whatever the field.
    for (k, v) in c.as_object().unwrap() {
        if k == "credential" || k == "endpoint" {
            continue;
        }
        let texts: Vec<&str> = match v {
            Value::String(t) => vec![t.as_str()],
            Value::Array(a) => a.iter().filter_map(Value::as_str).collect(),
            _ => vec![],
        };
        let hit = if k == "name" { texts.iter().any(|t| secret_res().iter().any(|r| r.is_match(t))) } else { texts.iter().any(|t| looks_secret(t)) };
        if hit {
            errors.push(err(k, "secret_value_not_allowed", "That looks like a secret value; connections hold references only."));
        }
    }
    let name = s(c, "name").trim();
    if name.is_empty() || name.chars().count() > 80 {
        errors.push(err("name", "bad_name", "Give the connection a name of up to 80 characters."));
    }
    out.insert("name".into(), json!(name));
    let pid = s(c, "provider");
    let prov = provider(pid);
    if prov.is_none() {
        errors.push(err("provider", "bad_provider", "Pick a provider from the list."));
    }
    out.insert("provider".into(), json!(pid));
    // endpoint
    let endpoint = effective_endpoint(c);
    let mut host_cls = "";
    let mut scheme = "";
    if let Some(p) = prov {
        if endpoint.is_empty() {
            errors.push(err("endpoint", "endpoint_required", "This provider needs an endpoint URL."));
        } else if endpoint.chars().any(|ch| ch.is_whitespace()) || endpoint.contains('@') || endpoint.contains('?') || endpoint.contains('#') {
            errors.push(err("endpoint", "bad_endpoint", "An endpoint is a plain http(s) URL: no spaces, user name, password, query or fragment."));
        } else if let Some((sc, host)) = split_url(&endpoint) {
            scheme = sc;
            host_cls = host_class(&host);
            let _ = p;
        } else {
            errors.push(err("endpoint", "bad_endpoint", "An endpoint starts with http:// or https://."));
        }
    }
    out.insert("endpoint".into(), json!(s(c, "endpoint").trim().trim_end_matches('/')));
    // credential
    let cred = match check_credential(s(c, "credential")) {
        Ok(v) => v,
        Err((code, msg)) => {
            errors.push(err("credential", code, msg));
            String::new()
        }
    };
    if let Some(p) = prov {
        if p.credential == "required" && cred.is_empty() && !errors.iter().any(|e| e["field"] == "credential") {
            errors.push(err("credential", "credential_required", "This provider needs a reference to its key, for example env:CC_MODEL_SECRET_<NAME>."));
        }
    }
    out.insert("credential".into(), json!(cred));
    // data class
    let declared = s(c, "data_class");
    let class = if declared.is_empty() { prov.map(|p| p.default_class).unwrap_or("third_party") } else { declared };
    if !presets::DATA_CLASSES.contains(&class) {
        errors.push(err("data_class", "bad_data_class", "Pick local, self hosted or third party."));
    } else if let Some(p) = prov {
        if p.hosted && class != "third_party" {
            errors.push(err("data_class", "hosted_provider_is_third_party", "A hosted service is always third party."));
        } else if class == "local" && !host_cls.is_empty() && host_cls != "loopback" {
            errors.push(err("data_class", "local_requires_loopback", "Local means this machine: the endpoint must be localhost or 127.0.0.1."));
        } else if class == "self_hosted" && host_cls == "public" {
            errors.push(err("data_class", "self_hosted_requires_private_endpoint", "Self hosted needs an endpoint on your own network; a public address is third party."));
        }
    }
    out.insert("data_class".into(), json!(class));
    if scheme == "http" && class == "third_party" {
        errors.push(err("endpoint", "insecure_endpoint", "A third party endpoint must use https."));
    }
    if scheme == "http" && host_cls == "private" {
        warnings.push(err("endpoint", "plain_http_private", "Traffic to this endpoint is not encrypted; keep it on a trusted network."));
    }
    // provider extras
    for f in prov.map(|p| p.extra).unwrap_or(&[]) {
        let v = s(c, f).trim();
        if v.is_empty() && *f != "api_version" {
            errors.push(err(f, "field_required", "This provider needs this field."));
        }
        out.insert((*f).into(), json!(v));
    }
    // models
    let models: Vec<String> = c.get("models").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).map(|m| m.trim().to_string()).filter(|m| !m.is_empty()).collect()).unwrap_or_default();
    if models.len() > 100 || models.iter().any(|m| m.chars().count() > 200) {
        errors.push(err("models", "bad_models", "Up to 100 model names of up to 200 characters."));
    }
    out.insert("models".into(), json!(models));
    // cost table: price per million tokens; absent or null is UNKNOWN, never zero
    let mut table = Map::new();
    if let Some(ct) = c.get("cost_table") {
        match ct.as_object() {
            None => errors.push(err("cost_table", "bad_cost_table", "The cost table maps a model name to its prices.")),
            Some(o) => {
                for (m, row) in o {
                    let price = |k: &str| -> Result<Value, ()> {
                        match row.get(k) {
                            None | Some(Value::Null) => Ok(Value::Null),
                            Some(x) => match x.as_f64() {
                                Some(f) if f.is_finite() && (0.0..=1000.0).contains(&f) => Ok(json!(f)),
                                _ => Err(()),
                            },
                        }
                    };
                    match (price("price_in"), price("price_out")) {
                        (Ok(a), Ok(b)) => {
                            table.insert(m.clone(), json!({"price_in": a, "price_out": b}));
                        }
                        _ => errors.push(err("cost_table", "bad_price", "Prices are USD per million tokens, from 0 to 1000, or blank when unknown.")),
                    }
                }
            }
        }
    }
    out.insert("cost_table".into(), Value::Object(table));
    let ca = if s(c, "content_allowed").is_empty() { "none" } else { s(c, "content_allowed") };
    if !["none", "redacted", "full"].contains(&ca) {
        errors.push(err("content_allowed", "bad_content_allowed", "Pick none, redacted or full."));
    }
    out.insert("content_allowed".into(), json!(ca));
    out.insert("enabled".into(), json!(c.get("enabled").and_then(Value::as_bool).unwrap_or(true)));
    if let Some(t) = num(c, "timeout_s") {
        if !(1.0..=600.0).contains(&t) {
            errors.push(err("timeout_s", "bad_timeout", "A timeout is 1 to 600 seconds."));
        }
        out.insert("timeout_s".into(), json!(t));
    }
    json!({"valid": errors.is_empty(), "errors": errors, "warnings": warnings, "normalized": Value::Object(out),
           "effective_endpoint": endpoint, "endpoint_class": host_cls})
}

pub fn validate_op(v: &Value) -> Value {
    validate(v.get("connection").unwrap_or(v))
}

/// Price of a model on a connection: `(price_in, price_out)` per million tokens, or None when unknown. A local
/// connection with no entry is free (known zero); anything else with no entry is unknown. For `anthropic` the built-in
/// table (shared with evaluation judging) fills a blank.
pub fn price(c: &Value, model: &str) -> Option<(f64, f64)> {
    let class = s(c, "data_class");
    let row = c.get("cost_table").and_then(|t| t.get(model));
    let (pi, po) = (row.and_then(|r| num(r, "price_in")), row.and_then(|r| num(r, "price_out")));
    if let (Some(i), Some(o)) = (pi, po) {
        if class == "local" || i + o > 0.0 {
            return Some((i, o));
        }
        return None;
    }
    if class == "local" {
        return Some((0.0, 0.0));
    }
    if s(c, "provider") == "anthropic" {
        return cc_safety::eval_judging::price("anthropic", model, None, None);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn file_reference_only_inside_the_secrets_directory() {
        let d = std::env::temp_dir().join(format!("cc-models-conn-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(d.join("secrets")).unwrap();
        std::fs::write(d.join("secrets").join("vertex.json"), "{}").unwrap();
        std::fs::write(d.join("outside"), "x").unwrap();
        let p = Policy::model(d.join("secrets").to_str().unwrap(), "AWS_PROFILE");
        assert_eq!(check_credential_with("file:vertex.json", &p), Ok("file:vertex.json".to_string()));
        let plan = credential_plan("file:vertex.json", &p);
        assert_eq!((plan["ok"].as_bool(), plan["scheme"].as_str()), (Some(true), Some("file")));
        assert!(plan["path"].as_str().unwrap().ends_with("vertex.json"));
        for bad in [format!("file:{}", d.join("outside").display()), "file:../outside".to_string(), "file:/etc/passwd".to_string()] {
            assert_eq!(check_credential_with(&bad, &p), Err(NOT_ALLOWED), "{bad}");
            assert_eq!(credential_plan(&bad, &p), json!({"ok": false, "code": "credential_reference_not_allowed", "message": NOT_ALLOWED.1}), "{bad}");
        }
        assert_eq!(check_credential_with("env:AWS_PROFILE", &p), Ok("env:AWS_PROFILE".to_string()));
        assert_eq!(check_credential_with("env:AWS_SECRET_ACCESS_KEY", &p), Err(NOT_ALLOWED));
        assert_eq!(check_credential_with("env:1BAD", &p).unwrap_err().0, "bad_env_reference");
        assert_eq!(check_credential_with("file:", &p).unwrap_err().0, "bad_file_reference");
        assert_eq!(check_credential_with("sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123", &p).unwrap_err().0, "secret_value_not_allowed");
        assert_eq!(check_credential_with("none", &p), Ok(String::new()));
        let _ = std::fs::remove_dir_all(&d);
    }

    /// The rule the other credential kinds share: the caller's own prefix and directory, nothing else.
    #[test]
    fn the_shared_plan_follows_the_callers_prefix_and_directory() {
        let d = std::env::temp_dir().join(format!("cc-models-shared-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(d.join("oidc")).unwrap();
        std::fs::write(d.join("oidc").join("client"), "s").unwrap();
        std::fs::write(d.join("outside"), "x").unwrap();
        let dir = d.join("oidc");
        let ask = |r: &str, prefix: &str, dir: &str| secret_ref_plan_op(&json!({"ref": r, "env_prefix": prefix, "secrets_dir": dir}));
        let refused = json!({"ok": false, "code": "credential_reference_not_allowed"});
        assert_eq!(ask("env:CC_OIDC_SECRET", "CC_OIDC_", ""), json!({"ok": true, "scheme": "env", "name": "CC_OIDC_SECRET"}));
        for bad in ["env:CC_DBX_SECRET", "env:CC_MODEL_SECRET_X", "env:CC_SECRET_KEY", "env:HOME", "env:CC_OIDC_", "env:CC_OIDC_lower", "env:CC_OIDC_A B", "CC_OIDC_SECRET", "", "vault:x"] {
            assert_eq!(ask(bad, "CC_OIDC_", dir.to_str().unwrap()), refused, "{bad}");
        }
        assert_eq!(ask("env:CC_OIDC_SECRET", "", ""), refused); // no prefix: nothing is prefixed
        let got = ask("file:client", "CC_OIDC_", dir.to_str().unwrap());
        assert_eq!((got["ok"].as_bool(), got["scheme"].as_str()), (Some(true), Some("file")));
        assert_eq!(std::fs::read_to_string(got["path"].as_str().unwrap()).unwrap(), "s");
        assert_eq!(ask(&format!("file:{}", dir.join("client").display()), "CC_OIDC_", dir.to_str().unwrap())["ok"], json!(true));
        for bad in [format!("file:{}", d.join("outside").display()), "file:../outside".to_string(), format!("file:{}", dir.join("..").join("outside").display())] {
            assert_eq!(ask(&bad, "CC_OIDC_", dir.to_str().unwrap()), refused, "{bad}");
        }
        assert_eq!(ask("file:client", "CC_OIDC_", ""), refused); // the caller's directory variable is unset
        assert_eq!(secret_ref_plan_op(&json!({"ref": 7, "env_prefix": "CC_OIDC_"})), refused);
        assert_eq!(secret_ref_plan_op(&json!({})), refused);
        // only a caller that passes a list has one, and an install variable can never be on it
        assert_eq!(secret_ref_plan_op(&json!({"ref": "env:HOME", "env_prefix": "CC_OIDC_", "env_allow": "HOME,CC_SECRET_KEY"}))["ok"], json!(true));
        assert_eq!(secret_ref_plan_op(&json!({"ref": "env:CC_SECRET_KEY", "env_prefix": "CC_OIDC_", "env_allow": "HOME,CC_SECRET_KEY"})), refused);
        let _ = std::fs::remove_dir_all(&d);
    }
}
