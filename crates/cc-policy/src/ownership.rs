//! Accountable owners of service accounts and agents (Admin scope audit, change 2).
//!
//! A service principal, an agent principal and a registry agent each name one accountable person: an active user. Hosts
//! store the id (`cc_principals.owner_principal_id`, `cc_agents.owner_principal_id`); this module decides who may be
//! named, what the page says about an owner, how a free-text owner of an older agent maps to a person, and how many
//! agents have no owner. Pure; no I/O; refusals are fixed codes and never echo input.
//!
//! - [`assign_decide`] `{subject_kind, owner_id, owner: {exists, kind, status}}` -> `{ok, owner_principal_id}` or
//!   `{ok: false, error}` (`invalid_owner_subject`, `invalid_owner_unknown`, `invalid_owner_not_user`,
//!   `invalid_owner_inactive`). An empty `owner_id` clears the owner.
//! - [`chip`] `{subject_kind, owner_id, owner_name, free_text}` -> `{role, state, label, owner_principal_id}`: the
//!   "Role / owner" chip. `role` is `service` for service principals, agents and registry agents and `user` for a person;
//!   `state` is `owned`, `legacy` (only the old free-text name) or `unowned`; `label` is the text shown.
//! - [`backfill_plan`] `{rows: [{key, owner}], principals: [{id, display_name}]}` -> `{assignments, left}`: a free-text
//!   owner that equals exactly one active user's id or display name (case-insensitive) is assigned; any other stays.
//! - [`summary`] `{agents: [{owner_principal_id}]}` -> `{total, unowned}`.
use serde_json::{json, Value};

/// Subjects that carry an owner.
const SUBJECTS: [&str; 3] = ["service_principal", "agent", "registry_agent"];
/// Longest principal id (cc_principals.principal_id).
const ID_MAX: usize = 255;

fn text<'a>(v: &'a Value, k: &str) -> &'a str { v.get(k).and_then(Value::as_str).unwrap_or("").trim() }

/// Whether `owner_id` may be recorded as the owner of a `subject_kind`.
pub fn assign_decide(input: &Value) -> Value {
    let refuse = |e: &str| json!({"ok": false, "error": e});
    if !SUBJECTS.contains(&text(input, "subject_kind")) { return refuse("invalid_owner_subject"); }
    let id = text(input, "owner_id");
    if id.is_empty() { return json!({"ok": true, "owner_principal_id": Value::Null}); }
    if id.chars().count() > ID_MAX || id.chars().any(char::is_control) { return refuse("invalid_owner_unknown"); }
    let o = input.get("owner").cloned().unwrap_or(Value::Null);
    if !o.get("exists").and_then(Value::as_bool).unwrap_or(false) { return refuse("invalid_owner_unknown"); }
    if text(&o, "kind") != "user" { return refuse("invalid_owner_not_user"); }
    if text(&o, "status") != "active" { return refuse("invalid_owner_inactive"); }
    json!({"ok": true, "owner_principal_id": id})
}

/// The "Role / owner" chip of one account or agent.
pub fn chip(input: &Value) -> Value {
    let kind = text(input, "subject_kind");
    let (id, name, free) = (text(input, "owner_id"), text(input, "owner_name"), text(input, "free_text"));
    let role = if SUBJECTS.contains(&kind) { "service" } else { "user" };
    let (state, label) = if role == "user" { ("owned", "User".to_string()) }
        else if !id.is_empty() { ("owned", if name.is_empty() { id.to_string() } else { name.to_string() }) }
        else if !free.is_empty() { ("legacy", free.to_string()) }
        else { ("unowned", "Unowned".to_string()) };
    json!({"role": role, "state": state, "label": label,
           "owner_principal_id": if id.is_empty() { Value::Null } else { json!(id) }})
}

/// Which free-text owners map to a person (the migration's decision).
pub fn backfill_plan(input: &Value) -> Value {
    let list = input.get("principals").and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]);
    let people: Vec<(&str, String, String)> = list.iter()
        .map(|p| (text(p, "id"), text(p, "id").to_lowercase(), text(p, "display_name").to_lowercase())).collect();
    let (mut out, mut left) = (Vec::new(), 0usize);
    for r in input.get("rows").and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]) {
        let want = text(r, "owner").to_lowercase();
        let hits: Vec<&str> = if want.is_empty() { vec![] } else {
            people.iter().filter(|(_, i, n)| *i == want || *n == want).map(|(id, _, _)| *id).collect() };
        if hits.len() == 1 { out.push(json!({"key": r.get("key").cloned().unwrap_or(Value::Null), "owner_principal_id": hits[0]})); }
        else { left += 1; }
    }
    json!({"assignments": out, "left": left})
}

/// The count of agents with no recorded owner person.
pub fn summary(input: &Value) -> Value {
    let agents = input.get("agents").and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[]);
    let unowned = agents.iter().filter(|a| text(a, "owner_principal_id").is_empty()).count();
    json!({"total": agents.len(), "unowned": unowned})
}

/// One of the four functions over a JSON string; a bad input is `{"ok": false, "error": "bad_input"}`.
pub fn call_json(which: &str, input_json: &str) -> String {
    let Ok(v) = serde_json::from_str::<Value>(input_json) else { return json!({"ok": false, "error": "bad_input"}).to_string() };
    match which {
        "assign" => assign_decide(&v), "chip" => chip(&v), "backfill" => backfill_plan(&v), "summary" => summary(&v),
        _ => json!({"ok": false, "error": "bad_input"}),
    }.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn owner(kind: &str, status: &str) -> Value { json!({"exists": true, "kind": kind, "status": status}) }

    #[test]
    fn only_an_active_user_may_own_a_service_account_or_agent() {
        let ok = assign_decide(&json!({"subject_kind": "agent", "owner_id": "ann", "owner": owner("user", "active")}));
        assert_eq!(ok, json!({"ok": true, "owner_principal_id": "ann"}));
        let err = |s: &str, o: Value| assign_decide(&json!({"subject_kind": s, "owner_id": "x", "owner": o}))["error"].clone();
        assert_eq!(err("agent", owner("group", "active")), json!("invalid_owner_not_user"));
        assert_eq!(err("agent", owner("service_principal", "active")), json!("invalid_owner_not_user"));
        assert_eq!(err("service_principal", owner("user", "disabled")), json!("invalid_owner_inactive"));
        assert_eq!(err("registry_agent", json!({"exists": false})), json!("invalid_owner_unknown"));
        assert_eq!(err("user", owner("user", "active")), json!("invalid_owner_subject"));
        // clearing is always allowed for a subject that carries an owner
        assert_eq!(assign_decide(&json!({"subject_kind": "agent", "owner_id": ""}))["owner_principal_id"], Value::Null);
    }

    #[test]
    fn the_chip_names_the_owner_the_old_text_or_unowned() {
        let c = |v: Value| chip(&v);
        assert_eq!(c(json!({"subject_kind": "service_principal", "owner_id": "ann", "owner_name": "Ann Lee"}))["label"], "Ann Lee");
        assert_eq!(c(json!({"subject_kind": "agent", "owner_id": "ann"}))["label"], "ann");
        let legacy = c(json!({"subject_kind": "registry_agent", "free_text": "team-a"}));
        assert_eq!((legacy["state"].as_str(), legacy["label"].as_str()), (Some("legacy"), Some("team-a")));
        let none = c(json!({"subject_kind": "agent"}));
        assert_eq!((none["role"].as_str(), none["state"].as_str(), none["label"].as_str()), (Some("service"), Some("unowned"), Some("Unowned")));
        assert_eq!(c(json!({"subject_kind": "user"}))["role"], "user");
    }

    #[test]
    fn backfill_assigns_only_an_unambiguous_match() {
        let out = backfill_plan(&json!({
            "rows": [{"key": "a", "owner": "Ann Lee"}, {"key": "b", "owner": "ann"}, {"key": "c", "owner": "team-a"},
                     {"key": "d", "owner": "Sam"}, {"key": "e", "owner": null}],
            "principals": [{"id": "ann", "display_name": "Ann Lee"}, {"id": "sam1", "display_name": "Sam"}, {"id": "sam2", "display_name": "Sam"}]}));
        assert_eq!(out["assignments"], json!([{"key": "a", "owner_principal_id": "ann"}, {"key": "b", "owner_principal_id": "ann"}]));
        assert_eq!(out["left"], 3);
    }

    #[test]
    fn the_summary_counts_agents_without_an_owner_person() {
        assert_eq!(summary(&json!({"agents": [{"owner_principal_id": "ann"}, {"owner_principal_id": null}, {}]})), json!({"total": 3, "unowned": 2}));
    }
}
