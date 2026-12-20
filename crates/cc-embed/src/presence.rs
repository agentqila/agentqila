//! Agent presence rules shared by the service and SDKs. No clock, network or database I/O.
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;

const MAX_SAFE: u64 = 1 << 53;
const CONNECTED_S: f64 = 90.0;
const DELAYED_S: f64 = 300.0;
const MAX_INSTANCES: u64 = 1000;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Heartbeat {
    #[serde(default)]
    agent: Option<String>,
    instance_id: String,
    sdk_version: String,
    config_version: u64,
    workspace_config_version: u64,
    sequence: u64,
    #[serde(default)]
    health: BTreeMap<String, u64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Facts {
    active: bool,
    registered_agents: Vec<String>,
    config_version: u64,
    workspace_config_version: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Validate {
    body: Heartbeat,
    facts: Facts,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Instance {
    age_s: f64,
    config_version: u64,
    workspace_config_version: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Status {
    instances: Vec<Instance>,
    expected_config_version: u64,
    expected_workspace_config_version: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Admit {
    instances: u64,
    previous_sequence: Option<u64>,
    sequence: u64,
}

fn identifier(value: &str, min: usize, max: usize, extra: &str) -> bool {
    (min..=max).contains(&value.len())
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || extra.as_bytes().contains(&b))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Onboarding {
    integration_mode: String,
    application_active: bool,
    embedded_permitted: bool,
    connection: String,
    runs: u64,
    tool_events: u64,
    evaluations: u64,
}

/// The onboarding stage of one roster row, from evidence only: a heartbeat proves contact, an attributed run proves
/// capture, and proxy traffic proves activity, never that an agent is online (`online_claim` stays false for it).
fn onboarding(r: Onboarding) -> Result<Value, &'static str> {
    let mode = r.integration_mode.as_str();
    if !["proxy", "embedded", "both"].contains(&mode)
        || !["connected", "delayed", "not_seen_recently", "unknown"]
            .contains(&r.connection.as_str())
    {
        return Err("invalid_presence_facts");
    }
    let next_capture = if r.tool_events == 0 {
        Some("capture_tool_calls")
    } else if r.evaluations == 0 {
        Some("record_evaluation")
    } else {
        None
    };
    let (stage, label, next, online) = if !r.application_active {
        (
            "disabled",
            "Application disabled",
            Some("enable_application"),
            false,
        )
    } else if mode == "proxy"
        || (mode == "both" && !r.embedded_permitted && r.connection == "unknown")
    {
        if r.runs == 0 {
            (
                "awaiting_first_request",
                "Awaiting first proxied request",
                Some("send_proxied_request"),
                false,
            )
        } else {
            (
                "proxy_activity_seen",
                "Proxy activity seen (not an online signal)",
                None,
                false,
            )
        }
    } else if !r.embedded_permitted {
        (
            "embedded_not_permitted",
            "Embedded runtime not permitted in this workspace",
            Some("permit_embedded_placement"),
            false,
        )
    } else {
        match (r.connection.as_str(), r.runs > 0) {
            ("unknown", false) => (
                "awaiting_connection",
                "Awaiting connection",
                Some("start_runtime_and_connect"),
                false,
            ),
            ("unknown", true) => (
                "runs_without_heartbeat",
                "Runs captured, presence unknown",
                Some("call_connect"),
                false,
            ),
            ("connected", false) => (
                "connected",
                "Connected, no run captured yet",
                Some("run_first_execution"),
                true,
            ),
            ("connected", true) => (
                "first_run_captured",
                "First run captured",
                next_capture,
                true,
            ),
            ("delayed", _) => ("delayed", "Heartbeat delayed", Some("check_runtime"), false),
            _ => ("stale", "Not seen recently", Some("check_runtime"), false),
        }
    };
    Ok(
        json!({"stage": stage, "label": label, "next_step": next, "online_claim": online,
        "evidence": {"heartbeat": r.connection != "unknown", "runs": r.runs, "tool_events": r.tool_events,
            "evaluations": r.evaluations}}),
    )
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AgentProposal {
    agent: String,
    registered_agents: Vec<String>,
    pending: u64,
    already_pending: bool,
    #[serde(default)]
    dismissed: bool,
    auto: bool,
}

const PROXY_RECENT_S: f64 = 900.0;
const PROXY_DAY_S: f64 = 86_400.0;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProxyActivity {
    last_request_age_s: Option<f64>,
    runs_24h: u64,
    requests_24h: u64,
}

/// Activity seen on proxied traffic for one agent. Never an online signal: `online_claim` is always false and no
/// `connection` is produced.
fn proxy_activity(r: ProxyActivity) -> Result<Value, &'static str> {
    if r.last_request_age_s.is_some_and(|a| !a.is_finite() || a < 0.0)
        || r.runs_24h >= MAX_SAFE
        || r.requests_24h >= MAX_SAFE
    {
        return Err("invalid_presence_facts");
    }
    let (state, label) = match r.last_request_age_s {
        None => ("no_activity", "No proxied request yet"),
        Some(a) if a <= PROXY_RECENT_S => ("recent_activity", "Proxied request in the last 15 min"),
        Some(a) if a <= PROXY_DAY_S => ("activity_today", "Proxied requests in the last 24 h"),
        Some(_) => ("no_recent_activity", "No proxied request in 24 h"),
    };
    Ok(json!({"state": state, "label": label, "online_claim": false,
        "evidence": {"last_request_age_s": r.last_request_age_s, "runs_24h": r.runs_24h, "requests_24h": r.requests_24h}}))
}

/// Pending agent proposals kept per application: a flood of distinct names is refused, not stored.
const PROPOSAL_MAX: u64 = 50;

/// An agent id: 1..=64 of `[A-Za-z0-9_.-]`, the first alphanumeric (the application's registered agent ids).
fn valid_agent_id(s: &str) -> bool {
    let mut chars = s.chars();
    s.len() <= 64
        && chars.next().is_some_and(|c| c.is_ascii_alphanumeric())
        && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
}

/// What the control plane does with an agent id a process reported: nothing (registered), register it (the workspace
/// allows it), or keep/refresh a pending proposal an administrator approves. Never registers on its own.
fn agent_proposal(input: Value) -> Result<Value, &'static str> {
    let r: AgentProposal =
        serde_json::from_value(input).map_err(|_| "invalid_agent_proposal")?;
    if !valid_agent_id(&r.agent) {
        return Err("invalid_agent_proposal");
    }
    if r.registered_agents.contains(&r.agent) {
        return Ok(json!({"decision": "registered"}));
    }
    // an administrator's dismissal stands, whatever the auto setting says
    if r.dismissed {
        return Ok(json!({"decision": "dismissed"}));
    }
    if r.auto {
        return Ok(json!({"decision": "register"}));
    }
    if !r.already_pending && r.pending >= PROPOSAL_MAX {
        return Err("proposal_limit");
    }
    Ok(json!({"decision": "pending", "new": !r.already_pending}))
}

/// Answer one presence operation. Errors are fixed codes and never echo caller input.
pub fn call(action: &str, input: Value) -> Result<Value, &'static str> {
    match action {
        "policy" if input == json!({}) => Ok(json!({
            "heartbeat_interval_s": 30, "connected_within_s": CONNECTED_S,
            "delayed_within_s": DELAYED_S, "max_instances_per_application": MAX_INSTANCES,
            "retention_s": 30 * 86400, "max_roster_rows": 500, "max_instance_rows": 5001,
            "max_instances_shown": 50, "max_heartbeats_per_tick": 5, "max_body_bytes": 4096,
            "proxy_recent_within_s": 900, "proxy_day_within_s": 86400
        })),
        "validate" => {
            let r: Validate =
                serde_json::from_value(input).map_err(|_| "invalid_agent_heartbeat")?;
            let b = &r.body;
            if !identifier(&b.instance_id, 16, 64, "_-")
                || !identifier(&b.sdk_version, 1, 80, "_./+:-")
                || b.agent
                    .as_ref()
                    .is_some_and(|a| !identifier(a, 1, 64, "_.-"))
                || [b.config_version, b.workspace_config_version, b.sequence]
                    .iter()
                    .any(|n| *n >= MAX_SAFE)
                || b.health.iter().any(|(k, n)| {
                    *n >= MAX_SAFE
                        || ![
                            "open_calls",
                            "queued_records",
                            "retry_batches",
                            "records_dropped",
                            "records_uploaded",
                            "upload_errors",
                        ]
                        .contains(&k.as_str())
                })
                || b.config_version > r.facts.config_version
                || b.workspace_config_version > r.facts.workspace_config_version
            {
                return Err("invalid_agent_heartbeat");
            }
            if !r.facts.active {
                return Err("application_not_permitted");
            }
            if b.agent
                .as_ref()
                .is_some_and(|agent| !r.facts.registered_agents.contains(agent))
            {
                return Err("agent_not_registered");
            }
            Ok(json!({"body": r.body}))
        }
        "admit" => {
            let r: Admit = serde_json::from_value(input).map_err(|_| "invalid_presence_facts")?;
            if r.previous_sequence.is_none() && r.instances >= MAX_INSTANCES {
                return Err("agent_instance_limit");
            }
            Ok(json!({"write": r.previous_sequence.is_none_or(|previous| r.sequence > previous)}))
        }
        "status" => {
            let r: Status = serde_json::from_value(input).map_err(|_| "invalid_presence_facts")?;
            if r.instances.len() > 5001 || r.instances.iter().any(|i| !i.age_s.is_finite()) {
                return Err("invalid_presence_facts");
            }
            let mut connected = 0;
            let mut current = 0;
            let mut delayed = false;
            let instances: Vec<Value> = r
                .instances
                .iter()
                .map(|i| {
                    let connection = if i.age_s <= CONNECTED_S {
                        "connected"
                    } else if i.age_s <= DELAYED_S {
                        "delayed"
                    } else {
                        "not_seen_recently"
                    };
                    let config_current = i.config_version == r.expected_config_version
                        && i.workspace_config_version == r.expected_workspace_config_version;
                    if connection == "connected" {
                        connected += 1;
                        if config_current {
                            current += 1;
                        }
                    }
                    delayed |= connection == "delayed";
                    json!({"connection": connection, "config_current": config_current})
                })
                .collect();
            let connection = if connected > 0 {
                "connected"
            } else if delayed {
                "delayed"
            } else if instances.is_empty() {
                "unknown"
            } else {
                "not_seen_recently"
            };
            Ok(json!({"instances": instances, "connection": connection,
                "connected_instances": connected, "current_instances": current}))
        }
        "agent_proposal" => agent_proposal(input),
        "proxy_activity" => {
            proxy_activity(serde_json::from_value(input).map_err(|_| "invalid_presence_facts")?)
        }
        "onboarding" => {
            onboarding(serde_json::from_value(input).map_err(|_| "invalid_presence_facts")?)
        }
        _ => Err("invalid_presence_operation"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn binding_conformance_cases() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/conformance/presence.json")).unwrap();
        for case in cases {
            let result: Value =
                serde_json::from_str(&crate::api::handle(&case["request"].to_string())).unwrap();
            assert_eq!(result, case["response"]);
        }
    }

    fn pa(age: Value) -> Result<Value, &'static str> {
        call("proxy_activity", json!({"last_request_age_s": age, "runs_24h": 2, "requests_24h": 5}))
    }

    #[test]
    fn proxy_activity_states_follow_age() {
        let st = |a: Value| pa(a).unwrap();
        for a in [0.0, 900.0] {
            let v = st(json!(a));
            assert_eq!((&v["state"], &v["label"]), (&json!("recent_activity"), &json!("Proxied request in the last 15 min")));
        }
        for a in [901.0, 86400.0] {
            let v = st(json!(a));
            assert_eq!((&v["state"], &v["label"]), (&json!("activity_today"), &json!("Proxied requests in the last 24 h")));
        }
        let v = st(json!(86401.0));
        assert_eq!((&v["state"], &v["label"]), (&json!("no_recent_activity"), &json!("No proxied request in 24 h")));
        let v = st(Value::Null);
        assert_eq!((&v["state"], &v["label"]), (&json!("no_activity"), &json!("No proxied request yet")));
        assert_eq!(v["evidence"], json!({"last_request_age_s": null, "runs_24h": 2, "requests_24h": 5}));
    }

    #[test]
    fn proxy_activity_never_claims_online() {
        for a in [json!(0.0), json!(900.0), json!(901.0), json!(86400.0), json!(86401.0), Value::Null] {
            let v = pa(a).unwrap();
            assert_eq!(v["online_claim"], json!(false));
            assert!(v.get("connection").is_none());
        }
    }

    #[test]
    fn proxy_activity_refuses_bad_facts() {
        let bad = [
            json!({"last_request_age_s": -1.0, "runs_24h": 0, "requests_24h": 0}),
            json!({"last_request_age_s": null, "runs_24h": 0, "requests_24h": 0, "x": 1}),
            json!({"last_request_age_s": 1.0, "runs_24h": 9007199254740992u64, "requests_24h": 0}),
            json!({"last_request_age_s": 1.0, "runs_24h": 0, "requests_24h": 9007199254740992u64}),
            json!({"last_request_age_s": "1", "runs_24h": 0, "requests_24h": 0}),
        ];
        for b in bad {
            assert_eq!(call("proxy_activity", b), Err("invalid_presence_facts"));
        }
        // NaN/inf cannot arrive through JSON; the guard is exercised directly
        for a in [f64::NAN, f64::INFINITY] {
            let r = ProxyActivity { last_request_age_s: Some(a), runs_24h: 0, requests_24h: 0 };
            assert_eq!(proxy_activity(r), Err("invalid_presence_facts"));
        }
    }

    #[test]
    fn policy_names_the_proxy_activity_thresholds() {
        let p = call("policy", json!({})).unwrap();
        assert_eq!((&p["proxy_recent_within_s"], &p["proxy_day_within_s"]), (&json!(900), &json!(86400)));
    }

    fn valid() -> Value {
        json!({"body":{"agent":"researcher","instance_id":"instance_1234567890","sdk_version":"python/test",
            "config_version":1,"workspace_config_version":0,"sequence":1,"health":{"queued_records":2}},
            "facts":{"active":true,"registered_agents":["researcher"],"config_version":2,"workspace_config_version":0}})
    }

    #[test]
    fn refuses_content_unknown_fields_and_invalid_numeric_types() {
        assert!(call("validate", valid()).is_ok());
        for value in [json!(true), json!(-1), json!(1.5), json!(MAX_SAFE)] {
            let mut r = valid();
            r["body"]["sequence"] = value;
            assert_eq!(call("validate", r), Err("invalid_agent_heartbeat"));
        }
        let mut r = valid();
        r["body"]["prompt"] = json!("private");
        assert_eq!(call("validate", r), Err("invalid_agent_heartbeat"));
        let mut r = valid();
        r["body"]["health"]["prompt"] = json!(1);
        assert_eq!(call("validate", r), Err("invalid_agent_heartbeat"));
    }

    #[test]
    fn requires_registered_agent_and_active_application() {
        let mut r = valid();
        r["body"]["agent"] = json!("invented");
        assert_eq!(call("validate", r), Err("agent_not_registered"));
        let mut r = valid();
        r["facts"]["active"] = json!(false);
        assert_eq!(call("validate", r), Err("application_not_permitted"));
    }

    fn proposal(agent: &str, registered: &[&str], pending: u64, already: bool, auto: bool) -> Value {
        json!({"agent":agent,"registered_agents":registered,"pending":pending,"already_pending":already,"auto":auto})
    }

    #[test]
    fn agent_proposal_decisions() {
        // a registered agent needs nothing
        assert_eq!(call("agent_proposal", proposal("researcher", &["researcher"], 0, false, false)),
            Ok(json!({"decision":"registered"})));
        // unknown + auto allowed: register it (the control plane writes it)
        assert_eq!(call("agent_proposal", proposal("writer", &["researcher"], 0, false, true)),
            Ok(json!({"decision":"register"})));
        // unknown, not allowed: a pending proposal (new, then seen again)
        assert_eq!(call("agent_proposal", proposal("writer", &[], 3, false, false)),
            Ok(json!({"decision":"pending","new":true})));
        assert_eq!(call("agent_proposal", proposal("writer", &[], 3, true, false)),
            Ok(json!({"decision":"pending","new":false})));
        // a dismissed agent stays dismissed, even when auto registration is on
        let mut d = proposal("writer", &[], 0, false, true);
        d["dismissed"] = json!(true);
        assert_eq!(call("agent_proposal", d), Ok(json!({"decision":"dismissed"})));
        // a flood of distinct names is refused, a name already pending is not
        assert_eq!(call("agent_proposal", proposal("writer", &[], 50, false, false)), Err("proposal_limit"));
        assert_eq!(call("agent_proposal", proposal("writer", &[], 50, true, false)),
            Ok(json!({"decision":"pending","new":false})));
        // auto never bypasses the id rules: 1..=64 of [A-Za-z0-9_.-], first alphanumeric
        for bad in ["", "-x", "a b", "a/b", "prompt
"] {
            assert_eq!(call("agent_proposal", proposal(bad, &[], 0, false, true)), Err("invalid_agent_proposal"), "{bad:?}");
        }
        let long = "x".repeat(65);
        assert_eq!(call("agent_proposal", proposal(&long, &[], 0, false, true)), Err("invalid_agent_proposal"));
        assert!(call("agent_proposal", proposal(&"x".repeat(64), &[], 0, false, false)).is_ok());
        // unknown fields are refused
        let mut r = proposal("writer", &[], 0, false, false);
        r["prompt"] = json!("private");
        assert_eq!(call("agent_proposal", r), Err("invalid_agent_proposal"));
    }

    #[test]
    fn replay_and_instance_limits_are_core_decisions() {
        assert_eq!(
            call(
                "admit",
                json!({"instances":1000,"previous_sequence":null,"sequence":1})
            ),
            Err("agent_instance_limit")
        );
        assert_eq!(
            call(
                "admit",
                json!({"instances":1000,"previous_sequence":5,"sequence":5})
            )
            .unwrap()["write"],
            false
        );
        assert_eq!(
            call(
                "admit",
                json!({"instances":1000,"previous_sequence":5,"sequence":6})
            )
            .unwrap()["write"],
            true
        );
    }

    #[test]
    fn onboarding_stages_follow_evidence_only() {
        let stage =
            |mode: &str, permitted: bool, connection: &str, runs: u64, tools: u64, evals: u64| {
                call(
                    "onboarding",
                    json!({"integration_mode": mode, "application_active": true,
                "embedded_permitted": permitted, "connection": connection, "runs": runs,
                "tool_events": tools, "evaluations": evals}),
                )
                .unwrap()
            };
        assert_eq!(
            stage("embedded", true, "unknown", 0, 0, 0)["stage"],
            "awaiting_connection"
        );
        assert_eq!(
            stage("embedded", false, "connected", 0, 0, 0)["stage"],
            "embedded_not_permitted"
        );
        assert_eq!(
            stage("embedded", true, "connected", 0, 0, 0)["stage"],
            "connected"
        );
        let first = stage("embedded", true, "connected", 1, 0, 0);
        assert_eq!(first["stage"], "first_run_captured");
        assert_eq!(first["next_step"], "capture_tool_calls");
        assert_eq!(
            stage("embedded", true, "connected", 1, 1, 0)["next_step"],
            "record_evaluation"
        );
        assert_eq!(
            stage("embedded", true, "connected", 1, 1, 1)["next_step"],
            Value::Null
        );
        assert_eq!(
            stage("embedded", true, "delayed", 1, 1, 1)["stage"],
            "delayed"
        );
        assert_eq!(
            stage("embedded", true, "not_seen_recently", 1, 1, 1)["stage"],
            "stale"
        );
        assert_eq!(
            stage("embedded", true, "unknown", 3, 0, 0)["stage"],
            "runs_without_heartbeat"
        );
        let proxy = stage("proxy", false, "unknown", 5, 0, 0);
        assert_eq!(proxy["stage"], "proxy_activity_seen");
        assert_eq!(proxy["online_claim"], false);
        assert_eq!(
            stage("proxy", false, "unknown", 0, 0, 0)["stage"],
            "awaiting_first_request"
        );
        assert_eq!(
            stage("both", false, "unknown", 0, 0, 0)["stage"],
            "awaiting_first_request"
        );
        let mut disabled = json!({"integration_mode":"embedded","application_active":false,"embedded_permitted":true,
            "connection":"connected","runs":1,"tool_events":0,"evaluations":0});
        assert_eq!(
            call("onboarding", disabled.clone()).unwrap()["stage"],
            "disabled"
        );
        disabled["connection"] = json!("online");
        assert_eq!(call("onboarding", disabled), Err("invalid_presence_facts"));
    }

    #[test]
    fn freshness_boundaries_and_configuration_drift() {
        let r = call(
            "status",
            json!({"instances":[
            {"age_s":90,"config_version":2,"workspace_config_version":1},
            {"age_s":90.1,"config_version":2,"workspace_config_version":1},
            {"age_s":300,"config_version":2,"workspace_config_version":1},
            {"age_s":300.1,"config_version":1,"workspace_config_version":1}],
            "expected_config_version":3,"expected_workspace_config_version":1}),
        )
        .unwrap();
        assert_eq!(r["connection"], "connected");
        assert_eq!(r["connected_instances"], 1);
        assert_eq!(r["current_instances"], 0);
        assert_eq!(r["instances"][1]["connection"], "delayed");
        assert_eq!(r["instances"][2]["connection"], "delayed");
        assert_eq!(r["instances"][3]["connection"], "not_seen_recently");
        let r = call("status", json!({"instances":[],"expected_config_version":1,"expected_workspace_config_version":0})).unwrap();
        assert_eq!(r["connection"], "unknown");
    }
}
