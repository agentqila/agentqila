//! Capability coverage matrix: for each agent or tool, which of nine governance angles is covered, a gap, or not
//! supported. Rules follow the Definitions table in `docs/superpowers/specs/2026-12-03-capability-coverage-design.md`.
//!
//! "Covered" is evidence-based: activity in the window, never configuration alone. Unknown facts are a gap with reason
//! `no_evidence`. `pct = covered / (covered + gap)`; `not_supported` and `not_applicable` never enter it, and an empty
//! denominator is `pct: null, status: "no_data"`. Content-free: ids, booleans and counts only.
use serde_json::{json, Map, Value};

/// The nine angles, in display order.
pub const ANGLES: [&str; 9] =
    ["observability", "data_guard", "tool_governance", "compression", "evaluation", "finops", "audit", "identity", "reliability"];

/// Angles that do not apply to a `tool` subject.
const NOT_FOR_TOOLS: [&str; 4] = ["data_guard", "compression", "evaluation", "finops"];

#[derive(Clone, Copy, PartialEq, Eq)]
enum State {
    Covered,
    Gap,
    NotSupported,
    NotApplicable,
}

impl State {
    fn as_str(self) -> &'static str {
        match self {
            State::Covered => "covered",
            State::Gap => "gap",
            State::NotSupported => "not_supported",
            State::NotApplicable => "not_applicable",
        }
    }
}

type Verdict = (State, &'static str);

struct Facts<'a>(Option<&'a Value>);

impl<'a> Facts<'a> {
    fn n(&self, k: &str) -> Option<u64> {
        self.0.and_then(|f| f.get(k)).and_then(|x| x.as_u64())
    }
    fn b(&self, k: &str) -> Option<bool> {
        self.0.and_then(|f| f.get(k)).and_then(|x| x.as_bool())
    }
    fn pos(&self, k: &str) -> bool {
        self.n(k).unwrap_or(0) > 0
    }
    fn yes(&self, k: &str) -> bool {
        self.b(k) == Some(true)
    }
    fn any(&self, keys: &[&str]) -> bool {
        keys.iter().any(|k| self.0.and_then(|f| f.get(*k)).is_some_and(|x| !x.is_null()))
    }
}

const COVERED: Verdict = (State::Covered, "evidence");
const NO_EVIDENCE: Verdict = (State::Gap, "no_evidence");

fn observability(f: &Facts, mode: &str) -> Verdict {
    if !f.any(&["runs", "tool_events", "heartbeat"]) {
        return NO_EVIDENCE;
    }
    if !(f.pos("runs") || f.pos("tool_events")) {
        return (State::Gap, "no_activity");
    }
    if matches!(mode, "embedded" | "hybrid") && !f.yes("heartbeat") {
        return (State::Gap, "incomplete");
    }
    COVERED
}

fn data_guard(f: &Facts) -> Verdict {
    if f.b("guard_visible") == Some(false) {
        return (State::NotSupported, "guard_not_visible");
    }
    if f.pos("bypass_calls") {
        return (State::Gap, "bypass_recorded");
    }
    if f.pos("guarded_calls") {
        return COVERED;
    }
    if f.any(&["guarded_calls", "bypass_calls"]) {
        return (State::Gap, "no_activity");
    }
    NO_EVIDENCE
}

fn tool_governance(f: &Facts) -> Verdict {
    if f.b("loop_visible") == Some(false) {
        return (State::NotSupported, "loop_not_visible");
    }
    if f.yes("unregistered_seen") {
        return (State::Gap, "not_configured");
    }
    if !f.any(&["tools_registered", "on_use_list", "decisions"]) {
        return NO_EVIDENCE;
    }
    if !f.pos("decisions") {
        return (State::Gap, "no_activity");
    }
    if f.yes("tools_registered") && f.yes("on_use_list") {
        return COVERED;
    }
    (State::Gap, "incomplete")
}

fn compression(f: &Facts) -> Verdict {
    if f.b("provider_supported") == Some(false) {
        return (State::NotSupported, "provider_unsupported");
    }
    if f.pos("compressed_calls") {
        return COVERED;
    }
    if f.any(&["eligible_calls", "compressed_calls"]) {
        return (State::Gap, "no_activity");
    }
    NO_EVIDENCE
}

fn evaluation(f: &Facts) -> Verdict {
    match f.b("enabled") {
        Some(false) => (State::Gap, "off"),
        Some(true) if f.pos("results") => COVERED,
        Some(true) => (State::Gap, "no_activity"),
        None => NO_EVIDENCE,
    }
}

fn finops(f: &Facts) -> Verdict {
    if !f.any(&["cost_rows", "owner", "budget"]) {
        return NO_EVIDENCE;
    }
    let parts = [f.pos("cost_rows"), f.yes("owner"), f.yes("budget")];
    match parts.iter().filter(|p| **p).count() {
        3 => COVERED,
        0 => (State::Gap, "not_configured"),
        _ => (State::Gap, "incomplete"),
    }
}

fn audit(f: &Facts) -> Verdict {
    if !f.any(&["audit_events", "retention_set"]) {
        return NO_EVIDENCE;
    }
    match (f.pos("audit_events"), f.yes("retention_set")) {
        (true, true) => COVERED,
        (false, false) => (State::Gap, "no_activity"),
        _ => (State::Gap, "incomplete"),
    }
}

fn identity(f: &Facts) -> Verdict {
    if !f.any(&["acting_calls", "calls", "role_policy"]) {
        return NO_EVIDENCE;
    }
    match (f.pos("acting_calls"), f.yes("role_policy")) {
        (true, true) => COVERED,
        (true, false) => (State::Gap, "incomplete"),
        _ if f.pos("calls") => (State::Gap, "not_configured"),
        _ => (State::Gap, "no_activity"),
    }
}

fn reliability(f: &Facts) -> Verdict {
    if !f.any(&["detection_on", "alert_route"]) {
        return NO_EVIDENCE;
    }
    match (f.yes("detection_on"), f.yes("alert_route")) {
        (true, true) => COVERED,
        (false, false) => (State::Gap, "off"),
        _ => (State::Gap, "incomplete"),
    }
}

fn verdict(angle: &str, f: &Facts, mode: &str) -> Verdict {
    match angle {
        "observability" => observability(f, mode),
        "data_guard" => data_guard(f),
        "tool_governance" => tool_governance(f),
        "compression" => compression(f),
        "evaluation" => evaluation(f),
        "finops" => finops(f),
        "audit" => audit(f),
        "identity" => identity(f),
        _ => reliability(f),
    }
}

/// Build the matrix from `{"subjects": [...]}`. See the task brief for the input and output shapes.
pub fn matrix(v: &Value) -> Result<Value, String> {
    let subjects = v.get("subjects").and_then(|s| s.as_array()).ok_or("capability_matrix needs subjects")?;
    let mut cells: Vec<Value> = Vec::new();
    // per angle: covered, gap, not_supported, not_applicable
    let mut counts = [[0u64; 4]; 9];
    for s in subjects {
        let id = s.get("id").and_then(|x| x.as_str()).ok_or("subject needs id")?;
        let kind = s.get("kind").and_then(|x| x.as_str()).unwrap_or("agent");
        let mode = s.get("mode").and_then(|x| x.as_str()).unwrap_or("proxy");
        let facts = s.get("facts");
        // An observe-only agent (every run in the window came from OTLP or a Bedrock trace import) sits behind AWS or another
        // emitter: AgentQila never saw its model calls, so it cannot guard or compress them, and it governs tools
        // only where a Bedrock action-group Lambda asked (`managed_tool_check` > 0). A mixed agent is not observe-only.
        let observe_only = kind == "agent"
            && (mode == "observe_only" || Facts(facts.and_then(|f| f.get("observability"))).yes("observe_only"));
        let mode = if observe_only { "observe_only" } else { mode };
        let managed_checks = Facts(facts.and_then(|f| f.get("tool_governance"))).pos("managed_tool_check");
        for (i, angle) in ANGLES.iter().enumerate() {
            let (state, reason) = if kind == "tool" && NOT_FOR_TOOLS.contains(angle) {
                (State::NotApplicable, "not_applicable")
            } else if observe_only && (matches!(*angle, "data_guard" | "compression") || (*angle == "tool_governance" && !managed_checks)) {
                (State::NotSupported, "observe_only")
            } else {
                verdict(angle, &Facts(facts.and_then(|f| f.get(*angle))), mode)
            };
            counts[i][match state {
                State::Covered => 0,
                State::Gap => 1,
                State::NotSupported => 2,
                State::NotApplicable => 3,
            }] += 1;
            cells.push(json!({"id": id, "kind": kind, "angle": angle, "state": state.as_str(), "reason": reason}));
        }
    }
    let mut totals = Map::new();
    for (i, angle) in ANGLES.iter().enumerate() {
        let [c, g, ns, na] = counts[i];
        let den = c + g;
        let (pct, status) = if den == 0 { (Value::Null, "no_data") } else { (json!(c as f64 * 100.0 / den as f64), "ok") };
        totals.insert(angle.to_string(), json!({"covered": c, "gap": g, "not_supported": ns, "not_applicable": na, "pct": pct, "status": status}));
    }
    Ok(json!({"cells": cells, "totals": Value::Object(totals), "subjects": subjects.len()}))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn one(angle: &str, facts: Value) -> (String, String) {
        let out = matrix(&json!({"subjects": [{"id": "a", "kind": "agent", "application_id": "x", "mode": "proxy", "facts": {angle: facts}}]})).unwrap();
        let c = out["cells"].as_array().unwrap().iter().find(|c| c["angle"] == angle).unwrap().clone();
        (c["state"].as_str().unwrap().into(), c["reason"].as_str().unwrap().into())
    }

    #[test]
    fn covered_needs_activity_not_config() {
        assert_eq!(one("evaluation", json!({"enabled": true, "results": 0})), ("gap".into(), "no_activity".into()));
        assert_eq!(one("evaluation", json!({"enabled": true, "results": 3})), ("covered".into(), "evidence".into()));
    }

    #[test]
    fn unsupported_is_excluded_from_pct() {
        let out = matrix(&json!({"subjects": [
            {"id": "a", "kind": "agent", "mode": "proxy", "facts": {"compression": {"eligible_calls": 4, "compressed_calls": 2}}},
            {"id": "b", "kind": "agent", "mode": "proxy", "facts": {"compression": {"provider_supported": false}}}]}))
        .unwrap();
        let t = &out["totals"]["compression"];
        assert_eq!(t["covered"], 1);
        assert_eq!(t["gap"], 0);
        assert_eq!(t["not_supported"], 1);
        assert_eq!(t["pct"], json!(100.0));
        assert_eq!(t["status"], "ok");
    }

    #[test]
    fn no_subjects_is_no_data() {
        let out = matrix(&json!({"subjects": []})).unwrap();
        for a in ANGLES {
            assert!(out["totals"][a]["pct"].is_null(), "{a}");
            assert_eq!(out["totals"][a]["status"], "no_data");
        }
        assert_eq!(out["subjects"], 0);
    }

    #[test]
    fn tool_rows_apply_five_angles() {
        let out = matrix(&json!({"subjects": [{"id": "t", "kind": "tool", "mode": "proxy", "facts": {}}]})).unwrap();
        for c in out["cells"].as_array().unwrap() {
            let na = ["compression", "evaluation", "finops", "data_guard"].contains(&c["angle"].as_str().unwrap());
            assert_eq!(c["state"] == "not_applicable", na, "{c}");
        }
        for a in ["compression", "evaluation", "finops", "data_guard"] {
            assert_eq!(out["totals"][a]["not_applicable"], 1);
            assert_eq!(out["totals"][a]["covered"], 0);
            assert_eq!(out["totals"][a]["gap"], 0);
            assert_eq!(out["totals"][a]["status"], "no_data");
        }
        assert_eq!(out["totals"]["audit"]["gap"], 1);
    }

    #[test]
    fn bypass_blocks_guard_coverage() {
        assert_eq!(one("data_guard", json!({"guarded_calls": 5, "bypass_calls": 1})), ("gap".into(), "bypass_recorded".into()));
        assert_eq!(one("data_guard", json!({"guarded_calls": 5})), ("covered".into(), "evidence".into()));
    }

    #[test]
    fn finops_needs_all_three() {
        assert_eq!(one("finops", json!({"cost_rows": 9, "owner": true})), ("gap".into(), "incomplete".into()));
        assert_eq!(one("finops", json!({"cost_rows": 9, "owner": true, "budget": true})), ("covered".into(), "evidence".into()));
    }

    #[test]
    fn unknown_facts_are_gap_not_covered() {
        let out = matrix(&json!({"subjects": [{"id": "a", "kind": "agent", "mode": "proxy", "facts": {}}]})).unwrap();
        for c in out["cells"].as_array().unwrap() {
            assert_eq!((c["state"].as_str().unwrap(), c["reason"].as_str().unwrap()), ("gap", "no_evidence"), "{c}");
        }
    }

    #[test]
    fn embedded_needs_heartbeat_and_loop_invisible_unsupported() {
        let out = matrix(&json!({"subjects": [{"id": "a", "kind": "agent", "mode": "embedded", "facts": {"observability": {"runs": 3}, "tool_governance": {"loop_visible": false}}}]})).unwrap();
        let get = |ang: &str| out["cells"].as_array().unwrap().iter().find(|c| c["angle"] == ang).unwrap().clone();
        assert_eq!(get("observability")["reason"], "incomplete");
        assert_eq!(get("tool_governance")["state"], "not_supported");
    }

    fn cell(out: &Value, angle: &str) -> (String, String) {
        let c = out["cells"].as_array().unwrap().iter().find(|c| c["angle"] == angle).unwrap();
        (c["state"].as_str().unwrap().into(), c["reason"].as_str().unwrap().into())
    }

    fn observed(facts: Value) -> Value {
        matrix(&json!({"subjects": [{"id": "a", "kind": "agent", "mode": "proxy", "facts": facts}]})).unwrap()
    }

    fn ns() -> (String, String) {
        ("not_supported".into(), "observe_only".into())
    }

    #[test]
    fn observe_only_agent_guard_and_compression_not_supported() {
        let out = observed(json!({"observability": {"runs": 2, "observe_only": true},
            "data_guard": {"guarded_calls": 9}, "compression": {"eligible_calls": 3, "compressed_calls": 3}}));
        assert_eq!(cell(&out, "data_guard"), ns());
        assert_eq!(cell(&out, "compression"), ns());
    }

    #[test]
    fn observe_only_agent_observability_covered_without_heartbeat() {
        let out = matrix(&json!({"subjects": [{"id": "a", "kind": "agent", "mode": "embedded",
            "facts": {"observability": {"runs": 2, "heartbeat": false, "observe_only": true}}}]})).unwrap();
        assert_eq!(cell(&out, "observability"), ("covered".into(), "evidence".into()));
        let out = matrix(&json!({"subjects": [{"id": "a", "kind": "agent", "mode": "observe_only", "facts": {"observability": {"runs": 2}}}]})).unwrap();
        assert_eq!(cell(&out, "observability"), ("covered".into(), "evidence".into()));
    }

    #[test]
    fn observe_only_tool_governance_not_supported_without_managed_checks() {
        for tg in [json!({}), json!({"managed_tool_check": 0, "decisions": 4, "tools_registered": true, "on_use_list": true})] {
            let out = observed(json!({"observability": {"runs": 2, "observe_only": true}, "tool_governance": tg}));
            assert_eq!(cell(&out, "tool_governance"), ns());
        }
    }

    #[test]
    fn bedrock_with_managed_checks_uses_normal_tool_rules() {
        let f = |tg: Value| observed(json!({"observability": {"runs": 2, "observe_only": true}, "tool_governance": tg}));
        let tg = json!({"managed_tool_check": 3, "decisions": 3, "tools_registered": true, "on_use_list": true});
        assert_eq!(cell(&f(tg), "tool_governance"), ("covered".into(), "evidence".into()));
        assert_eq!(cell(&f(json!({"managed_tool_check": 3, "decisions": 3})), "tool_governance"), ("gap".into(), "incomplete".into()));
    }

    #[test]
    fn mixed_agent_is_not_observe_only() {
        let out = observed(json!({"observability": {"runs": 2, "observe_only": false}, "data_guard": {"guarded_calls": 9},
            "compression": {"eligible_calls": 3, "compressed_calls": 3}}));
        assert_eq!(cell(&out, "data_guard"), ("covered".into(), "evidence".into()));
        assert_eq!(cell(&out, "compression"), ("covered".into(), "evidence".into()));
        assert_eq!(cell(&out, "tool_governance").0, "gap");
    }

    #[test]
    fn not_supported_never_enters_pct() {
        let out = matrix(&json!({"subjects": [
            {"id": "a", "kind": "agent", "mode": "proxy", "facts": {"observability": {"runs": 1, "observe_only": true}}},
            {"id": "b", "kind": "agent", "mode": "observe_only", "facts": {}}]})).unwrap();
        for angle in ["data_guard", "compression", "tool_governance"] {
            let t = &out["totals"][angle];
            assert_eq!(t["not_supported"], 2, "{angle}");
            assert_eq!((t["covered"].as_u64(), t["gap"].as_u64()), (Some(0), Some(0)), "{angle}");
            assert!(t["pct"].is_null() && t["status"] == "no_data", "{angle}");
        }
    }

    #[test]
    fn call_json_dispatches_capability_matrix() {
        let s = crate::coverage::call_json("capability_matrix", r#"{"subjects":[]}"#).unwrap();
        let v: Value = serde_json::from_str(&s).unwrap();
        assert_eq!(v["subjects"], 0);
        assert_eq!(v["totals"]["finops"]["status"], "no_data");
    }
}
