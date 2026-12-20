//! One coarse JSON entry point for every binding: `handle(request) -> response`.
//!
//! Request, contract version 1: `{"v": 1, "op": <op>, ...fields}`. Ops:
//!
//! - `bundle_compile` (control plane): the fields of [`crate::bundle::CompileInput`] (`workspace`, `org`, `chain`,
//!   `issue`, `workspace_facts`, `max_bundle_bytes?`) -> `{"payload", "bytes"}` (the object to sign as kind `bundle`,
//!   and its canonical size) or the refusal `{"ok": false, "refuse": "workspace_not_permitted" |
//!   "embedded_not_permitted" | "bundle_too_large", "status": 403 | 413}` or the error `invalid_chain` /
//!   `invalid_facts` / `invalid_request`. `issue.not_after?` (a delegation ticket's expiry) caps the bundle's
//!   `ttl_s` at [`crate::bundle::DELEGATED_TTL_S`] and at the ticket's expiry (already expired: `invalid_request`).
//! - `bundle_parse` (host): `payload` (the verified canonical text) -> `{"facts"}` (a summary of the parsed facts:
//!   counts for the tool maps and the rules) or the error `invalid_bundle` / `unsupported_contract`.
//! - `bundle_open` (host): `token`, `keys` ([{kid, public}], standard base64 public keys), `iss`, `aud`,
//!   `now_server?` -> `{"facts", "ttl_s"}` or `{"ok": false, "refuse": <cc-identity refusal> | "invalid_bundle" |
//!   "unsupported_contract"}`; a key that does not load is the error `invalid_key`.
//! - `bundle_tools` (host): `payload`, `keys?` (tool keys), `servers?` (MCP servers attached whole) ->
//!   `{"keys": [{key, allowed, reason, asset_id, chain_failed, unregistered}], "servers": [...]}` (the decider the
//!   runtime's tool gate uses).
//! - `ingest_check` (control plane): `batch` (a JSON array of records), `facts` (`{org, workspace, principal, chain,
//!   user_chain?}`) -> `{"accepted": [rows], "refused": [{index, code}]}` or the error `batch_too_large` /
//!   `invalid_facts` / `invalid_batch` ([`crate::ingest::check`]).
//! - `lease_size` (control plane): the fields of [`crate::lease::SizeInput`] -> `{"reason", "lease"}` or the error
//!   `invalid_lease`.
//! - `tool_execute` (host, C3 R5 FM5): `payload` (a verified bundle), `request_id`, `run_id?`, `key`, `server?`, `agent?`, `now`
//!   (unix s) -> `{"outcome": "allowed" | "withheld", "reason", "records": [one `tool_decision` record, direction
//!   `execute`]}` ([`crate::runtime::Runtime::tool_execute`]) or the error `invalid_bundle` / `invalid_request`.
//! - `conversation_id` (host, C3 R5 FM10): `key` (64 hex), `framework`, `thread` -> `{"conversation"}`
//!   ([`crate::runtime::conversation_id`]) or the error `invalid_key` / `invalid_request`.
//! - `agent_presence`: `action` (policy, validate, admit, status, onboarding, agent_proposal) and `input` -> payload validation,
//!   replay/instance admission, freshness/configuration verdicts and the evidence-based onboarding stage
//!   ([`crate::presence`]).
//! - `application_config`: `action` (validate, agents, inherit) and `input` -> validated settings or
//!   restrictive effective evaluation configuration ([`crate::application`]); `rollup_options` / `rollup_evaluate`
//!   answer monitoring roll-ups and alerts from aggregate facts ([`crate::rollup`]).
//! - `batch_sign` (host, trust data): `token`, `host_id`, `seq`, `batch` -> `{"signature"}` ([`crate::signing::sign`]).
//! - `batch_verify` (control plane): `token`, `host_id`, `batch`, `signature?`, `seq?`, `host?` (`{max_seq?, seq_seen?,
//!   signed_before?}`) -> `{"status", "accept", "signature_ok", "label", "flagged"}` ([`crate::signing::verdict`]).
//! - `lease_admit` (host): `lease` (a [`crate::lease::Lease`]), `debits` ([{model, usage} | {micros}]), `now` (unix s)
//!   -> `{"verdict", "debited_micros", "remaining_micros", "refresh"}` (`verdict` is `cc-rules`' budget verdict JSON).
//!
//! Size: a request is at most [`MAX_REQUEST_BYTES`] (16 MiB: a catalog snapshot); anything larger is `too_large`.
//!
//! Response: `{"ok": true, ...}` or `{"ok": false, "error": "<code>"}` with the codes `too_large`, `invalid_request`
//! (not JSON, a missing or mistyped field, an unknown field), `unsupported_version`, `unknown_op`, `internal` and the
//! per-op codes above. Never panics on any input, and never echoes it.
use crate::bundle::{self, BundleDecider, BundleFacts, CompileInput};
use crate::ingest::{self, Facts};
use crate::lease::{self, Lease, LeaseBook, SizeInput};
use crate::runtime::{self, ToolExecute};
use crate::signing;
use cc_catalog::tool_gate::{ToolDecider, ToolVerdict};
use cc_identity::runtime_sign::VerifyKey;
use serde::de::DeserializeOwned;
use serde::Deserialize;
use serde_json::value::RawValue;
use serde_json::{json, Value};

/// The newest contract version this crate speaks.
pub const CONTRACT_VERSION: u16 = 1;
/// Every contract version this crate answers.
pub const SUPPORTED_CONTRACTS: [u16; 1] = [1];
/// The largest request accepted, in bytes.
pub const MAX_REQUEST_BYTES: usize = 16 * 1024 * 1024;
/// The ops of contract 1.
pub const V1_OPS: [&str; 13] = [
    "application_config",
    "agent_presence",
    "bundle_compile",
    "bundle_parse",
    "bundle_open",
    "bundle_tools",
    "ingest_check",
    "lease_size",
    "lease_admit",
    "tool_execute",
    "conversation_id",
    "batch_sign",
    "batch_verify",
];

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

fn ok(mut v: Value) -> String {
    if let Some(m) = v.as_object_mut() {
        m.insert("ok".into(), Value::Bool(true));
    }
    serde_json::to_string(&v).unwrap_or_else(|_| err("internal"))
}

#[derive(Deserialize)]
struct Head {
    v: Value,
    op: Value,
}

/// A request object's members in order, each value's raw text; a repeated key is refused.
struct Members(Vec<(String, Box<RawValue>)>);

impl<'de> Deserialize<'de> for Members {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct V;
        impl<'de> serde::de::Visitor<'de> for V {
            type Value = Members;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("an object")
            }
            fn visit_map<A: serde::de::MapAccess<'de>>(self, mut m: A) -> Result<Members, A::Error> {
                let mut out: Vec<(String, Box<RawValue>)> = Vec::new();
                while let Some((k, v)) = m.next_entry::<String, Box<RawValue>>()? {
                    if out.iter().any(|(x, _)| *x == k) {
                        return Err(serde::de::Error::custom("repeated key"));
                    }
                    out.push((k, v));
                }
                Ok(Members(out))
            }
        }
        d.deserialize_map(V)
    }
}

/// The request's fields without `v` and `op`, parsed as `T` (unknown fields refused by `T`, a repeated key refused
/// here).
fn fields<T: DeserializeOwned>(request: &str) -> Result<T, &'static str> {
    let raw: Members = serde_json::from_str(request).map_err(|_| "invalid_request")?;
    let mut text = String::with_capacity(request.len());
    text.push('{');
    let mut first = true;
    for (k, v) in &raw.0 {
        if k == "v" || k == "op" {
            continue;
        }
        if !first {
            text.push(',');
        }
        first = false;
        text.push_str(&serde_json::to_string(k).map_err(|_| "invalid_request")?);
        text.push(':');
        text.push_str(v.get());
    }
    text.push('}');
    serde_json::from_str(&text).map_err(|_| "invalid_request")
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ParseReq {
    payload: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct KeyIn {
    kid: String,
    public: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct OpenReq {
    token: String,
    keys: Vec<KeyIn>,
    iss: String,
    aud: Vec<String>,
    #[serde(default, deserialize_with = "some")]
    now_server: Option<i64>,
}

/// An explicit `null` is refused (absent means not given).
fn some<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<i64>, D::Error> {
    i64::deserialize(d).map(Some)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolsReq {
    payload: String,
    #[serde(default)]
    keys: Vec<String>,
    #[serde(default)]
    servers: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct IngestReq {
    batch: Box<RawValue>,
    facts: Facts,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Debit {
    #[serde(default)]
    model: Option<String>,
    #[serde(default)]
    usage: Option<Value>,
    #[serde(default)]
    micros: Option<i64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AdmitReq {
    lease: Lease,
    #[serde(default)]
    debits: Vec<Debit>,
    now: f64,
}

/// An explicit `null` is refused (absent means not given).
fn some_str<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<String>, D::Error> {
    String::deserialize(d).map(Some)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ExecuteReq {
    payload: String,
    request_id: String,
    #[serde(default, deserialize_with = "some_str")]
    run_id: Option<String>,
    key: String,
    #[serde(default, deserialize_with = "some_str")]
    server: Option<String>,
    now: f64,
    #[serde(default, deserialize_with = "some_str")]
    agent: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ConversationReq {
    key: String,
    framework: String,
    thread: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PresenceReq {
    action: String,
    input: Value,
}

fn op_presence(request: &str) -> String {
    let r: PresenceReq = match fields(request) { Ok(r) => r, Err(code) => return err(code) };
    match crate::presence::call(&r.action, r.input) { Ok(value) => ok(value), Err(code) => err(code) }
}

fn op_application(request: &str) -> String {
    let r: PresenceReq = match fields(request) { Ok(r) => r, Err(code) => return err(code) };
    match crate::application::call(&r.action, r.input) { Ok(value) => ok(value), Err(code) => err(code) }
}

/// The most keys or servers one `bundle_tools` request decides.
const MAX_DECIDE: usize = 4_096;

/// A summary of parsed facts (no tool digests, no rule text).
pub(crate) fn facts_value(f: &BundleFacts) -> Value {
    let rules = serde_json::from_str::<Value>(&f.guard.rules)
        .ok()
        .and_then(|v| v.as_array().map(Vec::len))
        .unwrap_or(0);
    let mut out = json!({
        "iss": f.iss, "aud": f.aud, "sub": f.sub, "chain": f.chain, "org": f.org, "workspace": f.workspace,
        "credential_id": f.credential_id, "policy_version": f.policy_version, "auth_epoch": f.auth_epoch,
        "iat": f.iat, "ttl_s": f.ttl_s, "role": f.role,
        "projects": {
            "personal": f.projects.personal,
            "enter": f.projects.enter.iter().map(|e| json!({"id": e.id, "status": match e.status {
                bundle::ProjectState::Active => "active",
                bundle::ProjectState::Archived => "archived",
            }})).collect::<Vec<_>>(),
        },
        "tools": {"in_force": f.tools.in_force, "policy": f.tools.policy},
        "guard": {"rules": rules, "fail": f.guard.fail},
        "moderation": {"fail": f.moderation.fail},
        "vault": f.vault,
        "provider": {"redact_pii": f.provider.redact_pii, "on_secrets": f.provider.on_secrets},
        "budget": {"has_budget": f.budget.has_budget, "enforce": f.budget.enforce, "warn_pct": f.budget.warn_pct},
        "compression_level": f.compression_level,
        "proxy_urls": f.proxy_urls,
        "decision_summary_stored": f.decision_summary_stored,
    });
    if let Some(name) = &f.workspace_name {
        out["workspace_name"] = json!(name);
    }
    if let Some(budgets) = &f.context_budgets {
        out["context_budgets"] = budgets.clone();
    }
    if let Some(policy) = &f.responses {
        out["responses"] = policy.clone();
    }
    if let Some(u) = &f.use_list {
        out["use_list"] = u.summary();
    }
    out
}

fn verdict_json(key: &str, v: &ToolVerdict) -> Value {
    json!({"key": key, "allowed": v.allowed, "reason": v.reason, "asset_id": v.asset_id,
           "chain_failed": v.chain_failed, "unregistered": v.unregistered})
}

fn refuse(code: &str, status: Option<u16>) -> String {
    match status {
        Some(s) => json!({"ok": false, "refuse": code, "status": s}).to_string(),
        None => err(code),
    }
}

fn op_compile(request: &str) -> String {
    let input: CompileInput = match fields(request) {
        Ok(i) => i,
        Err(e) => return err(e),
    };
    match bundle::compile(&input) {
        Ok(payload) => {
            let bytes = cc_identity::runtime_sign::canonical(&payload).map_or(0, |t| t.len());
            ok(json!({"payload": payload, "bytes": bytes}))
        }
        Err(r) => refuse(r.code(), r.status()),
    }
}

fn op_parse(request: &str) -> String {
    let r: ParseReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    match bundle::parse(&r.payload) {
        Ok(f) => ok(json!({"facts": facts_value(&f)})),
        Err(e) => err(e),
    }
}

fn op_open(request: &str) -> String {
    let r: OpenReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    if r.keys.is_empty() || r.keys.len() > cc_identity::runtime_sign::MAX_KEYS {
        return err("invalid_request");
    }
    let mut keys = Vec::with_capacity(r.keys.len());
    for k in &r.keys {
        match VerifyKey::from_b64(&k.kid, &k.public) {
            Some(key) => keys.push(key),
            None => return err("invalid_key"),
        }
    }
    match bundle::open(&r.token, &keys, &r.iss, &r.aud, r.now_server) {
        Ok((f, ttl_s)) => ok(json!({"facts": facts_value(&f), "ttl_s": ttl_s})),
        Err(code) => json!({"ok": false, "refuse": code}).to_string(),
    }
}

fn op_tools(request: &str) -> String {
    let r: ToolsReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    if r.keys.len() > MAX_DECIDE || r.servers.len() > MAX_DECIDE {
        return err("invalid_request");
    }
    let f = match bundle::parse(&r.payload) {
        Ok(f) => f,
        Err(e) => return err(e),
    };
    let d = BundleDecider::new(&f);
    let show = |k: &str| if cc_catalog::tool_key_valid(k) { k.to_string() } else { "-".to_string() };
    let keys: Vec<Value> = r.keys.iter().map(|k| verdict_json(&show(k), &d.decide(k))).collect();
    let servers: Vec<Value> = r
        .servers
        .iter()
        .map(|s| verdict_json(&show(s), &d.decide_server(s)))
        .collect();
    ok(json!({"keys": keys, "servers": servers}))
}

fn op_tool_execute(request: &str) -> String {
    let r: ExecuteReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    let f = match bundle::parse(&r.payload) {
        Ok(f) => f,
        Err(e) => return err(e),
    };
    let opts =
        ToolExecute { request_id: r.request_id, run_id: r.run_id, key: r.key, server: r.server, now: r.now, agent: r.agent };
    match runtime::tool_execute(&f, &BundleDecider::new(&f), &opts) {
        Ok(x) => ok(json!({"outcome": x.outcome, "reason": x.reason, "records": x.records})),
        Err(e) => err(e),
    }
}

fn op_conversation(request: &str) -> String {
    let r: ConversationReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    let key = match runtime::vault_key_from_hex(&r.key) {
        Ok(k) => k,
        Err(e) => return err(e),
    };
    match runtime::conversation_id(&key, &r.framework, &r.thread) {
        Ok(c) => ok(json!({"conversation": c})),
        Err(e) => err(e),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SignReq {
    token: String,
    host_id: String,
    seq: u64,
    batch: Box<RawValue>,
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct HostReq {
    #[serde(default)]
    max_seq: Option<u64>,
    #[serde(default)]
    seq_seen: bool,
    #[serde(default)]
    signed_before: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct VerifyReq {
    token: String,
    host_id: String,
    batch: Box<RawValue>,
    #[serde(default)]
    signature: Option<String>,
    #[serde(default)]
    seq: Option<u64>,
    #[serde(default)]
    host: HostReq,
}

fn op_batch_sign(request: &str) -> String {
    let r: SignReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    let Ok(batch) = serde_json::from_str::<Value>(r.batch.get()) else { return err("invalid_request") };
    match signing::sign(&r.token, &r.host_id, r.seq, &batch) {
        Ok(s) => ok(json!({"signature": s})),
        Err(e) => err(e),
    }
}

fn op_batch_verify(request: &str) -> String {
    let r: VerifyReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    let Ok(batch) = serde_json::from_str::<Value>(r.batch.get()) else { return err("invalid_request") };
    let valid = match (&r.signature, r.seq) {
        (Some(sig), Some(seq)) => signing::verify(&r.token, &r.host_id, seq, &batch, sig),
        _ => false,
    };
    let host = signing::HostFacts { max_seq: r.host.max_seq, seq_seen: r.host.seq_seen, signed_before: r.host.signed_before };
    ok(signing::verdict(r.signature.is_some(), r.seq, valid, host))
}

fn op_ingest(request: &str) -> String {
    let r: IngestReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    match ingest::check(r.batch.get(), &r.facts) {
        Ok(a) => ok(json!({"accepted": a.accepted, "refused": a.refused})),
        Err(e) => err(e),
    }
}

fn op_lease_size(request: &str) -> String {
    let r: SizeInput = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    match lease::size(&r) {
        Ok(g) => ok(json!({"reason": g.reason, "lease": g.lease})),
        Err(e) => err(e),
    }
}

fn op_lease_admit(request: &str) -> String {
    let r: AdmitReq = match fields(request) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    let mut book = match LeaseBook::new(r.lease) {
        Ok(b) => b,
        Err(e) => return err(e),
    };
    for d in &r.debits {
        match (&d.model, &d.usage, d.micros) {
            (Some(m), Some(u), None) => {
                if book.debit_usage(m, &u.to_string(), r.now).is_err() {
                    return err("invalid_request");
                }
            }
            (None, None, Some(m)) if m >= 0 => book.debit_micros(m),
            _ => return err("invalid_request"),
        }
    }
    ok(book.check(r.now).to_json())
}

/// Answer one request (see the module docs).
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return err("too_large");
    }
    let head: Head = match serde_json::from_str(request) {
        Ok(h) => h,
        Err(_) => return err("invalid_request"),
    };
    match head.v.as_u64() {
        Some(1) => {}
        Some(_) => return err("unsupported_version"),
        None => return err("invalid_request"),
    }
    let Some(op) = head.op.as_str() else {
        return err("invalid_request");
    };
    match op {
        "application_config" => op_application(request),
        "agent_presence" => op_presence(request),
        "bundle_compile" => op_compile(request),
        "bundle_parse" => op_parse(request),
        "bundle_open" => op_open(request),
        "bundle_tools" => op_tools(request),
        "ingest_check" => op_ingest(request),
        "lease_size" => op_lease_size(request),
        "lease_admit" => op_lease_admit(request),
        "tool_execute" => op_tool_execute(request),
        "conversation_id" => op_conversation(request),
        "batch_sign" => op_batch_sign(request),
        "batch_verify" => op_batch_verify(request),
        _ => err("unknown_op"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn contract_and_errors() {
        assert_eq!(SUPPORTED_CONTRACTS, [1]);
        let v: Value = serde_json::from_str(&handle("nope")).unwrap();
        assert_eq!(v, json!({"ok": false, "error": "invalid_request"}));
        let v: Value = serde_json::from_str(&handle(r#"{"v": 2, "op": "lease_size"}"#)).unwrap();
        assert_eq!(v["error"], "unsupported_version");
        let v: Value = serde_json::from_str(&handle(r#"{"v": 1, "op": "nope"}"#)).unwrap();
        assert_eq!(v["error"], "unknown_op");
        let dup = r#"{"v": 1, "op": "bundle_parse", "payload": "{}", "payload": "{}"}"#;
        let v: Value = serde_json::from_str(&handle(dup)).unwrap();
        assert_eq!(v["error"], "invalid_request");
        let big = format!(r#"{{"v": 1, "op": "x", "pad": "{}"}}"#, "a".repeat(MAX_REQUEST_BYTES));
        let v: Value = serde_json::from_str(&handle(&big)).unwrap();
        assert_eq!(v["error"], "too_large");
    }

    #[test]
    fn errors_never_echo_input() {
        let secret = "SECRET_MARKER_123";
        for op in V1_OPS {
            let req = format!(r#"{{"v": 1, "op": "{op}", "{secret}": "{secret}"}}"#);
            let out = handle(&req);
            assert!(!out.contains(secret), "{op}: {out}");
            assert!(out.contains("\"ok\":false"), "{op}: {out}");
        }
    }
}
