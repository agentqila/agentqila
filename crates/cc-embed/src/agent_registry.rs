//! The workspace agent registry's decisions (`application_config` actions `agent_*`).
//!
//! An agent is a workspace-level identity (stable name, optional owner, model and tool list), defined once per
//! workspace and linked many-to-many to the applications that run it. Hosts store the rows; this module decides
//! what a definition may hold, what linking an agent to an application means given what exists, and how one
//! agent's usage splits across the applications that ran it. No I/O, and errors never echo input.
//!
//! - `agent_validate` `{name, owner?, model?, tools?}` -> `{agent}` (normalized: tools de-duplicated and sorted).
//! - `agent_link_decide` `{registered, linked}` -> `{action}`: `create_and_link`, `link` or `noop`.
//! - `agent_usage_split` `{rows: [{application_id, runs, requests, cost_usd}]}` -> `{rows, total}` with each
//!   application's `share_pct` of the agent's cost (of its runs when no cost was recorded).
//! - `pipeline_scope` `{run_ids: [uuid]}` -> `{run_ids, total, truncated, state, reason}`: the run set a scoped
//!   "Pipeline across runs" graph reads (a run, a session or one agent's runs). Ids are lower-cased, de-duplicated
//!   in first-seen order and capped at `PIPELINE_RUNS_CAP`; an id that is not a canonical uuid is refused, never
//!   dropped; `state` is `empty` (with the reason the page shows) when no run is left.
use serde_json::{json, Value};

const NAME_MAX: usize = 64;
const TEXT_MAX: usize = 128;
const TOOLS_MAX: usize = 64;

fn identifier(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= NAME_MAX
        && b[0].is_ascii_alphanumeric()
        && b.iter().all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(c))
}

fn text(v: &Value, code: &'static str) -> Result<Option<String>, &'static str> {
    match v {
        Value::Null => Ok(None),
        Value::String(s) => {
            let t = s.trim();
            if t.is_empty() {
                Ok(None)
            } else if t.chars().count() > TEXT_MAX || t.chars().any(char::is_control) {
                Err(code)
            } else {
                Ok(Some(t.to_string()))
            }
        }
        _ => Err(code),
    }
}

fn validate(input: &Value) -> Result<Value, &'static str> {
    let o = input.as_object().ok_or("invalid_agent")?;
    if o.keys().any(|k| !["name", "owner", "owner_principal_id", "model", "tools"].contains(&k.as_str())) {
        return Err("invalid_agent");
    }
    let name = o.get("name").and_then(Value::as_str).ok_or("invalid_agent_id")?;
    if !identifier(name) {
        return Err("invalid_agent_id");
    }
    let owner = text(o.get("owner").unwrap_or(&Value::Null), "invalid_agent_owner")?;
    let owner_id = text(o.get("owner_principal_id").unwrap_or(&Value::Null), "invalid_agent_owner")?;
    let model = text(o.get("model").unwrap_or(&Value::Null), "invalid_agent_model")?;
    let mut tools: Vec<String> = Vec::new();
    match o.get("tools") {
        None | Some(Value::Null) => {}
        Some(Value::Array(a)) if a.len() <= TOOLS_MAX => {
            for t in a {
                match text(t, "invalid_agent_tools")? {
                    Some(t) => tools.push(t),
                    None => return Err("invalid_agent_tools"),
                }
            }
        }
        _ => return Err("invalid_agent_tools"),
    }
    tools.sort();
    tools.dedup();
    Ok(json!({"agent": {"name": name, "owner": owner, "owner_principal_id": owner_id, "model": model, "tools": tools}}))
}

fn link_decide(input: &Value) -> Result<Value, &'static str> {
    let flag = |k: &str| input.get(k).and_then(Value::as_bool).ok_or("invalid_link_request");
    let (registered, linked) = (flag("registered")?, flag("linked")?);
    let action = match (registered, linked) {
        (false, _) => "create_and_link",
        (true, false) => "link",
        (true, true) => "noop",
    };
    Ok(json!({"action": action}))
}

/// Most runs one scoped pipeline graph reads (the newest first, as the caller lists them).
const PIPELINE_RUNS_CAP: usize = 500;

fn uuid_shape(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 36
        && b.iter().enumerate().all(|(i, c)| if [8, 13, 18, 23].contains(&i) { *c == b'-' } else { c.is_ascii_hexdigit() })
}

fn pipeline_scope(input: &Value) -> Result<Value, &'static str> {
    let ids = input.get("run_ids").and_then(Value::as_array).filter(|r| r.len() <= 100_000).ok_or("invalid_pipeline_scope")?;
    let mut seen = std::collections::HashSet::new();
    let mut out: Vec<String> = Vec::new();
    for v in ids {
        let id = v.as_str().filter(|s| uuid_shape(s)).ok_or("invalid_pipeline_scope")?.to_ascii_lowercase();
        if seen.insert(id.clone()) {
            out.push(id);
        }
    }
    let total = out.len();
    out.truncate(PIPELINE_RUNS_CAP);
    let (state, reason) = if out.is_empty() { ("empty", "no pipeline data for this scope: it has no runs in the selected range") } else { ("ok", "") };
    Ok(json!({"run_ids": out, "total": total, "truncated": total > PIPELINE_RUNS_CAP, "state": state, "reason": reason}))
}

fn usage_split(input: &Value) -> Result<Value, &'static str> {
    let rows = input
        .get("rows")
        .and_then(Value::as_array)
        .filter(|r| r.len() <= 1000)
        .ok_or("invalid_usage_rows")?;
    let num = |r: &Value, k: &str| match r.get(k) {
        None | Some(Value::Null) => Ok(0.0),
        Some(v) => v.as_f64().filter(|n| n.is_finite() && *n >= 0.0).ok_or("invalid_usage_rows"),
    };
    let mut parsed = Vec::with_capacity(rows.len());
    for r in rows {
        let app = r.get("application_id").and_then(Value::as_str).ok_or("invalid_usage_rows")?;
        parsed.push((app.to_string(), num(r, "runs")?, num(r, "requests")?, num(r, "cost_usd")?));
    }
    let (runs, requests, cost) = parsed.iter().fold((0.0, 0.0, 0.0), |a, r| (a.0 + r.1, a.1 + r.2, a.2 + r.3));
    let by_cost = cost > 0.0;
    let denom = if by_cost { cost } else { runs };
    parsed.sort_by(|a, b| b.3.total_cmp(&a.3).then(b.1.total_cmp(&a.1)).then(a.0.cmp(&b.0)));
    let out: Vec<Value> = parsed
        .iter()
        .map(|(app, r, q, c)| {
            let part = if by_cost { *c } else { *r };
            let share = if denom > 0.0 { part / denom * 100.0 } else { 0.0 };
            json!({"application_id": app, "runs": *r as u64, "requests": *q as u64, "cost_usd": c,
                   "share_pct": (share * 100.0).round() / 100.0})
        })
        .collect();
    Ok(json!({"rows": out, "total": {"runs": runs as u64, "requests": requests as u64, "cost_usd": cost}}))
}

/// `agent_source` `{embedded_runs, proxied_runs}` -> `{source}`: how an agent reaches the control plane, from the
/// runs that recorded it (`embedded`: through the embedded runtime, `proxied`: through the proxy, `both`, `none`).
fn source(input: &Value) -> Result<Value, &'static str> {
    let n = |k: &str| match input.get(k) {
        None | Some(Value::Null) => Ok(0u64),
        Some(v) => v.as_u64().ok_or("invalid_agent_source"),
    };
    let s = match (n("embedded_runs")? > 0, n("proxied_runs")? > 0) {
        (true, true) => "both",
        (true, false) => "embedded",
        (false, true) => "proxied",
        (false, false) => "none",
    };
    Ok(json!({"source": s}))
}

/// `agent_proxied_name` `{client}` -> `{agent}`: the registry name a proxied client's runs are recorded under (the
/// run's client label made into a valid identifier; an empty or unusable label becomes `proxied-client`).
fn proxied_name(input: &Value) -> Result<Value, &'static str> {
    let c = input.get("client").and_then(Value::as_str).ok_or("invalid_agent_source")?;
    let mut name: String = c
        .chars()
        .map(|ch| if ch.is_ascii_alphanumeric() || "_.-".contains(ch) { ch } else { '-' })
        .take(NAME_MAX)
        .collect();
    name = name.trim_start_matches(['_', '.', '-']).to_string();
    if !identifier(&name) {
        name = "proxied-client".to_string();
    }
    Ok(json!({"agent": name}))
}

/// `agent_proxied_attribution` `{client, header?, registered_agents, has_application}` -> `{agent, reason, propose}`: the
/// agent a proxied request is recorded under. A caller-stated `X-CC-Agent` is honoured only with an application and only
/// for a registered agent; an unregistered one is proposed (never registered here) and the run keeps the client label.
fn proxied_attribution(input: &Value) -> Result<Value, &'static str> {
    const BAD: &str = "invalid_agent_source";
    let o = input.as_object().ok_or(BAD)?;
    if o.keys().any(|k| !["client", "header", "registered_agents", "has_application"].contains(&k.as_str())) {
        return Err(BAD);
    }
    let has_app = o.get("has_application").and_then(Value::as_bool).ok_or(BAD)?;
    let registered = o.get("registered_agents").and_then(Value::as_array).ok_or(BAD)?;
    if registered.iter().any(|v| !v.is_string()) {
        return Err(BAD);
    }
    let header = match o.get("header") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        Some(_) => return Err(BAD),
    };
    let client = o.get("client").ok_or(BAD)?;
    let fallback = proxied_name(&json!({ "client": client }))?["agent"].clone();
    let out = |agent: Value, reason: &str, propose: Value| Ok(json!({"agent": agent, "reason": reason, "propose": propose}));
    if !has_app {
        return out(fallback, "no_application", Value::Null);
    }
    let Some(h) = header else {
        return out(fallback, "client_label", Value::Null);
    };
    if !identifier(h) {
        return out(fallback, "invalid_header", Value::Null);
    }
    if registered.iter().any(|v| v.as_str() == Some(h)) {
        return out(json!(h), "registered", Value::Null);
    }
    out(fallback, "unregistered", json!(h))
}

/// The `agent_*` actions of `application_config`.
pub fn call(action: &str, input: &Value) -> Result<Value, &'static str> {
    match action {
        "agent_source" => source(input),
        "agent_proxied_name" => proxied_name(input),
        "agent_proxied_attribution" => proxied_attribution(input),
        "agent_validate" => validate(input),
        "agent_link_decide" => link_decide(input),
        "agent_usage_split" => usage_split(input),
        "pipeline_scope" => pipeline_scope(input),
        _ => Err("unknown_action"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_definition_is_normalized_and_bad_ones_are_refused() {
        let v = call("agent_validate", &json!({"name": "summarizer", "owner": " team-a ", "tools": ["b", "a", "b"]})).unwrap();
        assert_eq!(v["agent"], json!({"name": "summarizer", "owner": "team-a", "owner_principal_id": null, "model": null, "tools": ["a", "b"]}));
        for bad in [
            json!({}),
            json!({"name": "-x"}),
            json!({"name": "a b"}),
            json!({"name": "a", "extra": 1}),
            json!({"name": "a", "tools": "x"}),
            json!({"name": "a", "tools": [""]}),
            json!({"name": "a", "owner": 3}),
            json!({"name": "a".repeat(65)}),
        ] {
            assert!(call("agent_validate", &bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn linking_creates_only_what_is_missing() {
        let d = |r, l| call("agent_link_decide", &json!({"registered": r, "linked": l})).unwrap()["action"].clone();
        assert_eq!(d(false, false), "create_and_link");
        assert_eq!(d(true, false), "link");
        assert_eq!(d(true, true), "noop");
        assert!(call("agent_link_decide", &json!({"registered": true})).is_err());
    }

    #[test]
    fn an_agents_source_is_how_its_runs_arrived_and_a_proxied_client_gets_a_valid_name() {
        let s = |e, p| call("agent_source", &json!({"embedded_runs": e, "proxied_runs": p})).unwrap()["source"].clone();
        assert_eq!([s(1, 0), s(0, 2), s(3, 1), s(0, 0)], [json!("embedded"), json!("proxied"), json!("both"), json!("none")]);
        assert!(call("agent_source", &json!({"embedded_runs": -1})).is_err());
        let n = |c: &str| call("agent_proxied_name", &json!({"client": c})).unwrap()["agent"].clone();
        assert_eq!(n("claude_code"), "claude_code");
        assert_eq!(n("Claude Code/1.2"), "Claude-Code-1.2");
        assert_eq!([n(""), n("---")], [json!("proxied-client"), json!("proxied-client")]);
        assert!(call("agent_proxied_name", &json!({})).is_err());
    }

    fn attr(header: Value, registered: Value, app: bool) -> Value {
        call("agent_proxied_attribution", &json!({"client": "claude_code", "header": header, "registered_agents": registered, "has_application": app})).unwrap()
    }

    #[test]
    fn a_registered_header_names_the_agent() {
        let v = attr(json!("planner"), json!(["planner"]), true);
        assert_eq!(v, json!({"agent": "planner", "reason": "registered", "propose": null}));
    }

    #[test]
    fn no_application_ignores_the_header() {
        let v = attr(json!("planner"), json!(["planner"]), false);
        assert_eq!(v, json!({"agent": "claude_code", "reason": "no_application", "propose": null}));
    }

    #[test]
    fn an_invalid_header_falls_back_to_the_client_label() {
        for h in ["-x".to_string(), "a b".to_string(), "a".repeat(65)] {
            let v = attr(json!(h), json!(["planner"]), true);
            assert_eq!(v, json!({"agent": "claude_code", "reason": "invalid_header", "propose": null}));
        }
    }

    #[test]
    fn an_unregistered_header_is_proposed_not_used() {
        let v = attr(json!("writer"), json!(["planner"]), true);
        assert_eq!(v, json!({"agent": "claude_code", "reason": "unregistered", "propose": "writer"}));
    }

    #[test]
    fn missing_header_uses_the_client_label() {
        let v = call("agent_proxied_attribution", &json!({"client": "claude_code", "registered_agents": [], "has_application": true})).unwrap();
        assert_eq!(v, json!({"agent": "claude_code", "reason": "client_label", "propose": null}));
        assert_eq!(attr(Value::Null, json!([]), true)["reason"], "client_label");
    }

    #[test]
    fn bad_input_is_refused() {
        for bad in [json!({}), json!({"client": "c", "registered_agents": [], "has_application": true, "extra": 1})] {
            assert_eq!(call("agent_proxied_attribution", &bad), Err("invalid_agent_source"));
        }
    }

    #[test]
    fn a_shared_agents_cost_splits_by_the_application_that_ran_it() {
        let v = call(
            "agent_usage_split",
            &json!({"rows": [
                {"application_id": "a", "runs": 1, "requests": 2, "cost_usd": 1.0},
                {"application_id": "b", "runs": 3, "requests": 6, "cost_usd": 3.0}]}),
        )
        .unwrap();
        assert_eq!(v["rows"][0]["application_id"], "b");
        assert_eq!(v["rows"][0]["share_pct"], 75.0);
        assert_eq!(v["rows"][1]["share_pct"], 25.0);
        assert_eq!(v["total"]["runs"], 4);
        let free = call("agent_usage_split", &json!({"rows": [{"application_id": "a", "runs": 1}, {"application_id": "b", "runs": 1}]})).unwrap();
        assert_eq!(free["rows"][0]["share_pct"], 50.0);
        assert!(call("agent_usage_split", &json!({"rows": [{"application_id": "a", "runs": -1}]})).is_err());
        assert_eq!(call("agent_usage_split", &json!({"rows": []})).unwrap()["rows"], json!([]));
    }

    #[test]
    fn a_pipeline_scope_is_deduplicated_capped_and_never_silently_drops_a_bad_id() {
        let a = "AAAAAAAA-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
        let b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
        let v = call("pipeline_scope", &json!({"run_ids": [a, b, a.to_lowercase()]})).unwrap();
        assert_eq!(v["run_ids"], json!([a.to_lowercase(), b]));
        assert_eq!((v["state"].clone(), v["truncated"].clone(), v["total"].clone()), (json!("ok"), json!(false), json!(2)));
        let none = call("pipeline_scope", &json!({"run_ids": []})).unwrap();
        assert_eq!(none["state"], "empty");
        assert!(none["reason"].as_str().unwrap().starts_with("no pipeline data"));
        for bad in [json!({}), json!({"run_ids": ["nope"]}), json!({"run_ids": [1]}), json!({"run_ids": [a, "x'; drop"]})] {
            assert!(call("pipeline_scope", &bad).is_err(), "{bad}");
        }
        let many: Vec<String> = (0..600).map(|i| format!("00000000-0000-4000-8000-{i:012x}")).collect();
        let c = call("pipeline_scope", &json!({"run_ids": many})).unwrap();
        assert_eq!((c["run_ids"].as_array().unwrap().len(), c["total"].clone(), c["truncated"].clone()), (500, json!(600), json!(true)));
    }
}
