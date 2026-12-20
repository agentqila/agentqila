//! AgentQila as a CapMesh host (phase 1): the host-side rules around the vendored contract (`cc_capmesh`).
//!
//! CapMesh decides registry questions; AgentQila decides execution. This module only shapes CapMesh facts into
//! catalog facts and owns the host settings (registry configuration, which version of a capability is tracked,
//! staleness, the sync breaker). The capability verdict itself is `cc_capmesh::asset::state_verdict`, applied inside
//! `use_list::decide_facts` (deny wins). Nothing here performs I/O.
//!
//! One JSON entry point, [`handle`]: `{"contract": 1, "op": ...}`. Ops `host_*` are answered here; every other op is
//! the vendored adapter (`cc_capmesh::handle`: `facts`, `asset`, `use_verdict`, `feed_apply`, `peer`,
//! `approval_item`, `decision_request`).
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// Poll intervals (seconds) the registry form offers.
pub const INTERVALS: [u64; 5] = [30, 60, 120, 300, 900];
/// Staleness limits (seconds) after which an unreachable registry is `capmesh_unavailable` (contract section g).
pub const MAX_STALE: [u64; 4] = [300, 900, 1800, 3600];
/// The default staleness limit (15 minutes, contract section g).
pub const DEFAULT_MAX_STALE: u64 = 900;
/// The default poll interval.
pub const DEFAULT_INTERVAL: u64 = 60;
/// The most namespace mappings one registry holds.
pub const MAX_MAPPINGS: usize = 200;
/// Consecutive failures that open the breaker.
pub const BREAKER_THRESHOLD: u64 = 5;
/// How long an open breaker waits before the next attempt (seconds).
pub const BREAKER_OPEN_SECS: u64 = 300;
/// The longest backoff between failed attempts (seconds).
pub const MAX_BACKOFF_SECS: u64 = 900;

fn fail(code: &str) -> Value {
    json!({"ok": false, "error": code})
}

fn id_ok(s: &str) -> bool {
    cc_capmesh::cc_id_ok(s)
}

/// The display of each CapMesh state: shape + colour + text (never colour alone), and its effect on the use list.
fn states() -> Value {
    let row = |state: &str, shape: &str, tone: &str, text: &str| {
        let (v, gov) = cc_capmesh::asset::state_verdict(state, false);
        json!({"state": state, "shape": shape, "tone": tone, "text": text, "effect": v.effect, "reason": v.reason,
               "governance_status": gov})
    };
    json!([
        row("active", "circle", "ok", "Active"),
        row("deprecated", "triangle", "warn", "Deprecated (allowed, flagged)"),
        row("degraded", "triangle", "warn", "Degraded (follows the use-list mode)"),
        row("pending_approval", "hourglass", "info", "Pending approval (follows the use-list mode)"),
        row("suspended", "octagon", "bad", "Suspended in CapMesh (denied in observe and enforce)"),
        row("withdrawn", "square", "bad", "Withdrawn (denied)"),
        row("rejected", "cross", "bad", "Rejected (denied)"),
        row("unknown", "question", "bad", "Unknown to CapMesh (denied)"),
    ])
}

/// The fixed sets the dashboard renders as dropdowns.
pub fn options() -> Value {
    json!({"contract": cc_capmesh::CONTRACT, "intervals": INTERVALS, "default_interval": DEFAULT_INTERVAL,
           "max_stale": MAX_STALE, "default_max_stale": DEFAULT_MAX_STALE, "token_ref_prefixes": ["env:", "file:"],
           "kinds": ["skill", "mcp_server", "tool"], "states": states(),
           "freshness": ["fresh", "stale", "unavailable", "never"],
           "breaker": ["closed", "open"],
           "reasons": crate::use_list::CAPABILITY_REASONS})
}

fn token_ref_ok(s: &str) -> bool {
    if let Some(name) = s.strip_prefix("env:") {
        return (1..=128).contains(&name.len()) && name.bytes().all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_');
    }
    if let Some(path) = s.strip_prefix("file:") {
        return (1..=512).contains(&path.len()) && !path.chars().any(|c| c.is_control());
    }
    false
}

/// URL shape only (`http`/`https`, a host, no user info, query or fragment); the address rules are the outbound
/// guard's, applied by the host before saving and at connect time.
fn url_ok(s: &str) -> bool {
    let rest = match s.split_once("://") {
        Some(("https", r)) | Some(("http", r)) => r,
        _ => return false,
    };
    let host = rest.split('/').next().unwrap_or("");
    s.len() <= 512
        && !host.is_empty()
        && !host.contains('@')
        && !s.contains('?')
        && !s.contains('#')
        && !s.chars().any(|c| c.is_whitespace() || c.is_control())
}

/// Validate a registry configuration: the normalised config, or a fixed error code (never echoes input).
/// `{url, token_ref, capmesh_org, interval_s?, max_stale_s?, enabled?, allow_degraded?, mappings?: [{capmesh_namespace,
/// department_id?, namespace_id}]}`.
pub fn validate_config(c: &Value) -> Result<Value, &'static str> {
    let o = c.as_object().ok_or("invalid_capmesh_config")?;
    const KEYS: [&str; 8] = ["url", "token_ref", "capmesh_org", "interval_s", "max_stale_s", "enabled", "allow_degraded", "mappings"];
    if o.keys().any(|k| !KEYS.contains(&k.as_str())) {
        return Err("unknown_capmesh_field");
    }
    let url = o.get("url").and_then(Value::as_str).ok_or("invalid_capmesh_url")?;
    if !url_ok(url) {
        return Err("invalid_capmesh_url");
    }
    let token = o.get("token_ref").and_then(Value::as_str).ok_or("token_ref_required")?;
    if !token_ref_ok(token) {
        return Err("token_must_be_reference");
    }
    let capmesh_org = o.get("capmesh_org").and_then(Value::as_str).filter(|s| id_ok(s)).ok_or("invalid_capmesh_org")?;
    let num = |k: &str, set: &[u64], d: u64| -> Result<u64, &'static str> {
        match o.get(k) {
            None | Some(Value::Null) => Ok(d),
            Some(v) => v.as_u64().filter(|n| set.contains(n)).ok_or("invalid_capmesh_option"),
        }
    };
    let interval = num("interval_s", &INTERVALS, DEFAULT_INTERVAL)?;
    let max_stale = num("max_stale_s", &MAX_STALE, DEFAULT_MAX_STALE)?;
    let flag = |k: &str, d: bool| -> Result<bool, &'static str> {
        match o.get(k) {
            None | Some(Value::Null) => Ok(d),
            Some(Value::Bool(b)) => Ok(*b),
            _ => Err("invalid_capmesh_option"),
        }
    };
    let enabled = flag("enabled", false)?;
    let allow_degraded = flag("allow_degraded", false)?;
    let raw = match o.get("mappings") {
        None | Some(Value::Null) => Vec::new(),
        Some(Value::Array(a)) => a.clone(),
        _ => return Err("invalid_capmesh_mapping"),
    };
    if raw.len() > MAX_MAPPINGS {
        return Err("invalid_capmesh_mapping");
    }
    let mut seen = BTreeSet::new();
    let mut mappings = Vec::new();
    for m in raw {
        let s = |k: &str| m.get(k).and_then(Value::as_str);
        let ns = s("capmesh_namespace").filter(|n| cc_capmesh::cc_name_ok(n)).ok_or("invalid_capmesh_mapping")?;
        let target = s("namespace_id").filter(|n| id_ok(n)).ok_or("invalid_capmesh_mapping")?;
        let dept = match m.get("department_id") {
            None | Some(Value::Null) => None,
            Some(Value::String(d)) if id_ok(d) => Some(d.clone()),
            _ => return Err("invalid_capmesh_mapping"),
        };
        if m.as_object().is_some_and(|mo| mo.keys().any(|k| !["capmesh_namespace", "namespace_id", "department_id"].contains(&k.as_str()))) {
            return Err("invalid_capmesh_mapping");
        }
        if !seen.insert(ns.to_string()) {
            return Err("duplicate_capmesh_mapping");
        }
        mappings.push(json!({"capmesh_namespace": ns, "namespace_id": target, "department_id": dept}));
    }
    Ok(json!({"url": url.trim_end_matches('/'), "token_ref": token, "capmesh_org": capmesh_org, "interval_s": interval, "max_stale_s": max_stale,
              "enabled": enabled, "allow_degraded": allow_degraded, "mappings": mappings}))
}

/// `major.minor.patch[-pre]` ordering key (a prerelease sorts before its release); unparseable versions sort first.
fn semver_key(v: &str) -> (u64, u64, u64, bool, String) {
    let (core, pre) = v.split_once('-').map_or((v, ""), |(c, p)| (c, p));
    let core = core.split('+').next().unwrap_or("");
    let mut it = core.split('.').map(|p| p.parse::<u64>().ok());
    match (it.next().flatten(), it.next().flatten(), it.next().flatten()) {
        (Some(a), Some(b), Some(c)) => (a, b, c, pre.is_empty(), pre.to_string()),
        _ => (0, 0, 0, false, String::new()),
    }
}

/// Which version of a capability AgentQila tracks (decided): the highest version that is not `withdrawn` or
/// `rejected`; when every version is, the highest one (so the capability is a hard deny).
fn tracked<'a>(versions: &[&'a Value]) -> &'a Value {
    let key = |v: &&'a Value| semver_key(v.get("version").and_then(Value::as_str).unwrap_or(""));
    let live: Vec<&'a Value> = versions
        .iter()
        .copied()
        .filter(|v| !matches!(v.get("state").and_then(Value::as_str), Some("withdrawn" | "rejected")))
        .collect();
    let pool: Vec<&'a Value> = if live.is_empty() { versions.to_vec() } else { live };
    pool.into_iter().max_by_key(key).unwrap_or(versions[0])
}

/// Map a snapshot (`versions: [{name, version, digest, state, kind, protocol, generation}]`) to catalog assets.
/// One asset per capability name (the tracked version); `mappings` place the CapMesh namespace in a catalog
/// namespace (and department); a capability outside the configured organization or every mapping is skipped with a
/// reason, never placed by guess. Answer `{assets: [...], skipped: [{name, reason}]}`.
pub fn map_snapshot(input: &Value) -> Result<Value, &'static str> {
    let org = input.get("org").and_then(Value::as_str).filter(|o| id_ok(o)).ok_or("invalid_capmesh_request")?;
    let allow_degraded = input.get("allow_degraded").and_then(Value::as_bool).unwrap_or(false);
    let versions = input.get("versions").and_then(Value::as_array).ok_or("invalid_capmesh_request")?;
    if versions.len() > 20_000 {
        return Err("capmesh_snapshot_too_large");
    }
    let mut map: BTreeMap<String, (String, Option<String>)> = BTreeMap::new();
    for m in input.get("mappings").and_then(Value::as_array).into_iter().flatten() {
        if let (Some(ns), Some(t)) = (m.get("capmesh_namespace").and_then(Value::as_str), m.get("namespace_id").and_then(Value::as_str)) {
            map.insert(ns.into(), (t.into(), m.get("department_id").and_then(Value::as_str).map(String::from)));
        }
    }
    let mut by_name: BTreeMap<String, Vec<&Value>> = BTreeMap::new();
    for v in versions {
        let n = v.get("name").and_then(Value::as_str).ok_or("invalid_capmesh_request")?;
        by_name.entry(n.to_string()).or_default().push(v);
    }
    let (mut assets, mut skipped) = (Vec::new(), Vec::new());
    for (name, vs) in by_name {
        let v = tracked(&vs);
        let mut status = Map::new();
        for k in ["name", "version", "digest", "state", "kind", "protocol"] {
            status.insert(k.into(), v.get(k).cloned().unwrap_or(Value::String(String::new())));
        }
        status.insert("generation".into(), json!(v.get("generation").and_then(Value::as_u64).unwrap_or(0)));
        if allow_degraded {
            status.insert("allow_degraded".into(), json!(true));
        }
        let parsed: Result<cc_capmesh::asset::CapStatus, _> = serde_json::from_value(Value::Object(status));
        let asset = match parsed.map_err(|_| "invalid_status").and_then(|s| cc_capmesh::asset::asset_for(&s).map_err(|c| c.0)) {
            Ok(a) => a,
            Err(code) => {
                skipped.push(json!({"name": name, "reason": code}));
                continue;
            }
        };
        if asset.kind.is_none() {
            skipped.push(json!({"name": name, "reason": asset.unmapped_reason.as_deref().unwrap_or("kind_not_in_use_list")}));
            continue;
        }
        if asset.org != org {
            skipped.push(json!({"name": name, "reason": "other_organization"}));
            continue;
        }
        let Some((ns_id, dept)) = map.get(&asset.namespace) else {
            skipped.push(json!({"name": name, "reason": "unmapped_namespace"}));
            continue;
        };
        let mut a = serde_json::to_value(&asset).map_err(|_| "engine_error")?;
        a["namespace_id"] = json!(ns_id);
        a["department_id"] = json!(dept);
        a["state"] = json!(v.get("state").and_then(Value::as_str).unwrap_or(""));
        a["versions_seen"] = json!(vs.len());
        assets.push(a);
    }
    Ok(json!({"assets": assets, "skipped": skipped}))
}

/// A change-feed entry as the adapter reads it: CapMesh's REST feed names a capability as `{org, namespace, name}`;
/// the adapter's `feed_apply` reads `org/namespace/name`.
pub fn normalise_change(change: &Value) -> Value {
    let mut c = change.clone();
    if let Some(n) = change.get("name").and_then(Value::as_object) {
        let part = |k: &str| n.get(k).and_then(Value::as_str).unwrap_or("");
        c["name"] = json!(format!("{}/{}/{}", part("org"), part("namespace"), part("name")));
    }
    c
}

/// The capability facts of a use list: `{rows: [{grant_id, state, generation, allow_degraded?, last_ok_at}], now,
/// max_stale_s}` -> `{capabilities: {grant_id: {state, generation, allow_degraded?, stale?}}}`. A registry that has
/// not answered for longer than `max_stale_s` marks its capabilities `stale` (contract section g); a registry that
/// never answered is stale.
pub fn capabilities(input: &Value) -> Result<Value, &'static str> {
    let now = input.get("now").and_then(Value::as_u64).ok_or("invalid_capmesh_request")?;
    let rows = input.get("rows").and_then(Value::as_array).ok_or("invalid_capmesh_request")?;
    let mut out = Map::new();
    for r in rows {
        let id = r.get("grant_id").and_then(Value::as_str).ok_or("invalid_capmesh_request")?;
        let state = r.get("state").and_then(Value::as_str).ok_or("invalid_capmesh_request")?;
        let max_stale = r.get("max_stale_s").and_then(Value::as_u64).unwrap_or(DEFAULT_MAX_STALE);
        let stale = match r.get("last_ok_at").and_then(Value::as_u64) {
            Some(t) => now.saturating_sub(t) > max_stale,
            None => true,
        };
        let mut f = json!({"state": state, "generation": r.get("generation").and_then(Value::as_u64).unwrap_or(0)});
        if r.get("allow_degraded").and_then(Value::as_bool) == Some(true) {
            f["allow_degraded"] = json!(true);
        }
        if stale {
            f["stale"] = json!(true);
        }
        // a stricter fact never yields to a weaker one for the same grant id (two registries naming one resource)
        let keep = match out.get(id) {
            Some(prev) => severity(prev) >= severity(&f),
            None => false,
        };
        if !keep {
            out.insert(id.to_string(), f);
        }
    }
    Ok(json!({"capabilities": out}))
}

fn severity(f: &Value) -> u8 {
    let (v, _) = cc_capmesh::asset::state_verdict(f.get("state").and_then(Value::as_str).unwrap_or(""), false);
    match v.effect.as_str() {
        "hard_deny" => 3,
        "soft_deny" => 2,
        _ if f.get("stale") == Some(&Value::Bool(true)) => 1,
        _ => 0,
    }
}

/// Freshness of a registry for display: `fresh`, `stale` (older than `max_stale_s`), `unavailable` (the breaker is
/// open) or `never` (no successful sync).
pub fn freshness(input: &Value) -> Result<Value, &'static str> {
    let now = input.get("now").and_then(Value::as_u64).ok_or("invalid_capmesh_request")?;
    let max_stale = input.get("max_stale_s").and_then(Value::as_u64).unwrap_or(DEFAULT_MAX_STALE);
    let open = input.get("breaker_open_until").and_then(Value::as_u64).is_some_and(|t| t > now);
    let f = match input.get("last_ok_at").and_then(Value::as_u64) {
        None => "never",
        Some(t) if now.saturating_sub(t) > max_stale => "stale",
        Some(_) if open => "unavailable",
        Some(_) => "fresh",
    };
    Ok(json!({"freshness": f, "breaker": if open { "open" } else { "closed" }}))
}

/// The next sync attempt after an outcome: `{failures, outcome: ok|error, now, interval_s}` -> `{failures,
/// next_at, breaker_open_until}`. Exponential backoff from the interval, capped; the breaker opens after
/// BREAKER_THRESHOLD consecutive failures for BREAKER_OPEN_SECS.
pub fn after_attempt(input: &Value) -> Result<Value, &'static str> {
    let now = input.get("now").and_then(Value::as_u64).ok_or("invalid_capmesh_request")?;
    let interval = input.get("interval_s").and_then(Value::as_u64).unwrap_or(DEFAULT_INTERVAL).max(1);
    let failures = input.get("failures").and_then(Value::as_u64).unwrap_or(0);
    match input.get("outcome").and_then(Value::as_str) {
        Some("ok") => Ok(json!({"failures": 0, "next_at": now + interval, "breaker_open_until": null})),
        Some("error") => {
            let f = failures + 1;
            let backoff = interval.saturating_mul(1u64 << f.min(10)).min(MAX_BACKOFF_SECS);
            let open = (f >= BREAKER_THRESHOLD).then_some(now + BREAKER_OPEN_SECS);
            let next = open.unwrap_or(now + backoff);
            Ok(json!({"failures": f, "next_at": next, "breaker_open_until": open}))
        }
        _ => Err("invalid_capmesh_request"),
    }
}

/// Evaluation summary of a `GET .../health` answer: `{score (the lowest of the latest run), outcome (worst),
/// last_run_at, evaluators}`; `null` without evidence.
pub fn evaluation(input: &Value) -> Value {
    let ev = input.get("evidence").and_then(Value::as_array).cloned().unwrap_or_default();
    let Some(last) = ev.iter().filter_map(|e| e.get("finished_at").and_then(Value::as_u64)).max() else {
        return Value::Null;
    };
    let run = ev.iter().filter(|e| e.get("finished_at").and_then(Value::as_u64) == Some(last));
    let (mut score, mut worst, mut n) = (f64::MAX, "pass", 0);
    for e in run {
        n += 1;
        if let Some(s) = e.get("score").and_then(Value::as_f64) {
            score = score.min(s);
        }
        match e.get("outcome").and_then(Value::as_str) {
            Some("fail") => worst = "fail",
            Some(o) if o != "pass" && worst == "pass" => worst = "warn",
            _ => {}
        }
    }
    json!({"score": if score == f64::MAX { Value::Null } else { json!((score * 1000.0).round() / 1000.0) },
           "outcome": worst, "last_run_at": last, "evaluators": n})
}

/// One JSON request in, one JSON reply out: `host_*` ops here, the rest through the vendored adapter.
pub fn handle(request: &str) -> String {
    let req: Value = match serde_json::from_str(request) {
        Ok(v) => v,
        Err(_) => return fail("request_unreadable").to_string(),
    };
    let op = req.get("op").and_then(Value::as_str).unwrap_or("");
    if !op.starts_with("host_") {
        return cc_capmesh::handle(request);
    }
    if req.get("contract").and_then(Value::as_u64) != Some(u64::from(cc_capmesh::CONTRACT)) {
        return fail("unsupported_contract").to_string();
    }
    let input = req.get("input").cloned().unwrap_or(Value::Null);
    let out: Result<Value, &'static str> = match op {
        "host_options" => Ok(options()),
        "host_validate_config" => validate_config(&input).map(|c| json!({"config": c})),
        "host_map" => map_snapshot(&input),
        "host_feed_apply" => {
            let change = normalise_change(input.get("change").unwrap_or(&Value::Null));
            let cur: Option<cc_capmesh::asset::CapStatus> = match input.get("current") {
                None | Some(Value::Null) => None,
                Some(c) => match serde_json::from_value(c.clone()) {
                    Ok(s) => Some(s),
                    Err(_) => return fail("request_unreadable").to_string(),
                },
            };
            Ok(json!({"action": cc_capmesh::asset::feed_apply(cur.as_ref(), &change), "change": change}))
        }
        "host_capabilities" => capabilities(&input),
        "host_freshness" => freshness(&input),
        "host_after_attempt" => after_attempt(&input),
        "host_evaluation" => Ok(json!({"evaluation": evaluation(&input)})),
        _ => Err("unknown_op"),
    };
    match out {
        Ok(mut v) => {
            v["ok"] = json!(true);
            v.to_string()
        }
        Err(code) => fail(code).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn call(op: &str, input: Value) -> Value {
        serde_json::from_str(&handle(&json!({"contract": 1, "op": op, "input": input}).to_string())).unwrap()
    }

    const D: &str = "sha256:1111111111111111111111111111111111111111111111111111111111111111";

    #[test]
    fn adapter_ops_pass_through_unchanged() {
        let req = json!({"contract": 1, "op": "use_verdict", "mode": "observe",
                         "verdict": {"effect": "hard_deny", "reason": "capability_suspended"}});
        assert_eq!(handle(&req.to_string()), cc_capmesh::handle(&req.to_string()));
    }

    #[test]
    fn config_takes_token_references_only() {
        let ok = call("host_validate_config", json!({"url": "https://capmesh.example/", "token_ref": "env:CC_CAPMESH_TOKEN", "capmesh_org": "acme",
                                                      "interval_s": 60, "enabled": true,
                                                      "mappings": [{"capmesh_namespace": "security", "namespace_id": "ns_sec", "department_id": "dept_sec"}]}));
        assert_eq!(ok["config"]["url"], "https://capmesh.example");
        assert_eq!(ok["config"]["max_stale_s"], 900);
        for bad in [json!({"url": "https://x", "token_ref": "cmk_abc_secret"}),
                    json!({"url": "https://x", "token_ref": "env:lower"}),
                    json!({"url": "https://x", "token": "file:/t", "token_ref": "file:/t"})] {
            assert_eq!(call("host_validate_config", bad)["ok"], false);
        }
        assert_eq!(call("host_validate_config", json!({"url": "ftp://x", "token_ref": "env:A"}))["error"], "invalid_capmesh_url");
        assert_eq!(call("host_validate_config", json!({"url": "https://u:p@x", "token_ref": "env:A"}))["error"], "invalid_capmesh_url");
        assert_eq!(call("host_validate_config", json!({"url": "https://x", "token_ref": "env:A", "capmesh_org": "acme", "interval_s": 7}))["error"], "invalid_capmesh_option");
        let dup = json!({"url": "https://x", "token_ref": "env:A", "capmesh_org": "acme", "mappings": [
            {"capmesh_namespace": "a", "namespace_id": "ns_1"}, {"capmesh_namespace": "a", "namespace_id": "ns_2"}]});
        assert_eq!(call("host_validate_config", dup)["error"], "duplicate_capmesh_mapping");
    }

    #[test]
    fn snapshot_maps_tracked_versions_and_skips_with_reasons() {
        let v = |name: &str, version: &str, state: &str, kind: &str, protocol: &str| json!({
            "name": name, "version": version, "digest": D, "state": state, "kind": kind, "protocol": protocol, "generation": 9});
        let out = call("host_map", json!({"org": "acme", "mappings": [{"capmesh_namespace": "security", "namespace_id": "ns_sec", "department_id": "dept_sec"}],
            "versions": [v("acme/security/review", "1.0.0", "active", "skill", "skill"),
                         v("acme/security/review", "1.1.0", "suspended", "skill", "skill"),
                         v("acme/security/review", "2.0.0", "withdrawn", "skill", "skill"),
                         v("acme/security/scanner", "1.0.0", "active", "tool", "mcp"),
                         v("acme/security/bot", "1.0.0", "active", "agent", "a2a"),
                         v("acme/payments/ledger", "1.0.0", "active", "tool", "rest"),
                         v("other/security/x", "1.0.0", "active", "tool", "rest")]}));
        let assets = out["assets"].as_array().unwrap();
        assert_eq!(assets.len(), 2);
        assert_eq!(assets[0]["grant_id"], "skill:review");
        assert_eq!(assets[0]["version"], "1.1.0", "the highest version not withdrawn/rejected");
        assert_eq!(assets[0]["verdict"]["reason"], "capability_suspended");
        assert_eq!(assets[0]["namespace_id"], "ns_sec");
        assert_eq!(assets[1]["kind"], "mcp_server");
        assert!(assets[1]["asset_id"].as_str().unwrap().starts_with("cm_"));
        let reasons: Vec<&str> = out["skipped"].as_array().unwrap().iter().map(|s| s["reason"].as_str().unwrap()).collect();
        assert_eq!(reasons, ["unmapped_namespace", "kind_not_in_use_list", "other_organization"]);
    }

    #[test]
    fn rest_feed_names_are_normalised_for_the_adapter() {
        let cur = json!({"name": "acme/security/scanner", "version": "1.0.0", "digest": D, "state": "active",
                         "kind": "tool", "protocol": "mcp", "generation": 6});
        let change = json!({"generation": 7, "kind": "status_changed", "name": {"org": "acme", "namespace": "security", "name": "scanner"},
                            "version": "1.0.0", "digest": D, "from_state": "active", "to_state": "suspended"});
        let out = call("host_feed_apply", json!({"current": cur, "change": change}));
        assert_eq!(out["action"]["type"], "update");
        assert_eq!(out["action"]["verdict"]["reason"], "capability_suspended");
    }

    #[test]
    fn staleness_breaker_and_capabilities() {
        let caps = call("host_capabilities", json!({"now": 10_000, "rows": [
            {"grant_id": "skill:a", "state": "active", "generation": 3, "last_ok_at": 9_900, "max_stale_s": 900},
            {"grant_id": "skill:b", "state": "active", "generation": 3, "last_ok_at": 1_000, "max_stale_s": 900},
            {"grant_id": "skill:c", "state": "active", "generation": 3},
            {"grant_id": "tool:t", "state": "active", "last_ok_at": 9_900},
            {"grant_id": "tool:t", "state": "suspended", "last_ok_at": 9_900}]}));
        assert!(caps["capabilities"]["skill:a"].get("stale").is_none());
        assert_eq!(caps["capabilities"]["skill:b"]["stale"], true);
        assert_eq!(caps["capabilities"]["skill:c"]["stale"], true);
        assert_eq!(caps["capabilities"]["tool:t"]["state"], "suspended", "the stricter fact wins");
        let mut f = 0;
        let mut last = json!(null);
        for _ in 0..5 {
            last = call("host_after_attempt", json!({"now": 100, "interval_s": 60, "failures": f, "outcome": "error"}));
            f = last["failures"].as_u64().unwrap();
        }
        assert_eq!(last["breaker_open_until"], 400);
        assert_eq!(call("host_after_attempt", json!({"now": 100, "interval_s": 60, "failures": 1, "outcome": "error"}))["next_at"], 340);
        assert_eq!(call("host_after_attempt", json!({"now": 100, "interval_s": 60, "failures": 4, "outcome": "ok"}))["failures"], 0);
        assert_eq!(call("host_freshness", json!({"now": 100}))["freshness"], "never");
        assert_eq!(call("host_freshness", json!({"now": 2000, "last_ok_at": 100, "max_stale_s": 900}))["freshness"], "stale");
        assert_eq!(call("host_freshness", json!({"now": 200, "last_ok_at": 100, "breaker_open_until": 500}))["freshness"], "unavailable");
        let ev = call("host_evaluation", json!({"evidence": [{"finished_at": 5, "score": 0.9, "outcome": "pass"},
                                                              {"finished_at": 9, "score": 0.7, "outcome": "pass"},
                                                              {"finished_at": 9, "score": 0.95, "outcome": "pass"}]}));
        assert_eq!(ev["evaluation"]["score"], 0.7);
        assert_eq!(ev["evaluation"]["evaluators"], 2);
        assert_eq!(call("host_options", json!(null))["intervals"], json!(INTERVALS));
    }
}
