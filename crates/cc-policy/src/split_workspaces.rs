//! Split a workspace by client: the pure plan (spec docs/superpowers/specs/2026-11-23-split-workspaces-by-client.md).
//!
//! Python gathers FACTS (one grouped count query per table, never a row list) and passes them in as JSON; this module
//! decides everything: which client class a run belongs to, which workspaces must be created, what moves (per client and
//! per table), what is left alone and why, whether the plan is refused, and the shape of the undo manifest. No I/O.
//!
//! Input facts: `{"source": "ws_default", "workspaces": [{"id","name","status","privacy_mode"}],
//! "groups": [{"client","path","runs","tables": {"<table>": n}}], "sample_runs": n}`; `groups` are the ROOT runs of the
//! source workspace grouped by raw (client, path), sample runs already left out.
//! Second mode (`move_history: false`, "route new traffic only"): used when the source is pseudonymous and its runs must stay.
//! Extra facts: `"move_history": false`, `"mappings": {"<client profile>": "<workspace id>"}`, and per workspace
//! `{"content_mode","content_row","profile_state","profile_valid","age_s"}`. Moves nothing; every new workspace inherits the
//! source's privacy profile; the plan carries `move_history`, `privacy_inherit`, `history_stays` and per-route `action`.
//! Output: `{"ok","refused": null | {"code","reason"}, "create": [...], "moves": [...], "totals": {...},
//! "left_in_source": [...], "left_in_place": [...], "risks": [...], "routes": [...], "undo": {...}}`.
use serde_json::{json, Value};
use std::collections::BTreeMap;

/// The manifest format version.
pub const MANIFEST_VERSION: u64 = 1;
/// Actor written on audit rows made by the tool when no person is named.
pub const ACTOR: &str = "split-by-client";

/// The privacy modes whose stored identifiers are pseudonyms keyed by workspace: runs of such a workspace are never moved.
pub const PSEUDONYMOUS: [&str; 2] = ["aggregate_only", "pseudonymised_controlled"];

/// One target workspace: stable key, display name, description and the client profile whose traffic is routed to it.
pub struct Target {
    /// Stable class key (`claude_code`, `codex`, `embedded`).
    pub key: &'static str,
    /// Workspace name.
    pub name: &'static str,
    /// Workspace description.
    pub description: &'static str,
    /// Client profile ids routed here for new traffic (empty: follows its credential).
    pub profiles: &'static [&'static str],
}

/// The three targets, in plan order.
pub const TARGETS: [Target; 3] = [
    Target { key: "claude_code", name: "Claude Code", description: "Runs from the Claude Code CLI.", profiles: &["claude_code"] },
    Target { key: "codex", name: "Codex", description: "Runs from the Codex CLI.", profiles: &["codex"] },
    Target { key: "embedded", name: "Embedded agents", description: "Runs recorded through the embedded SDK.", profiles: &[] },
];

/// Tables whose run-keyed rows are re-pointed, with what changes.
pub const MOVED_TABLES: [(&str, &str); 8] = [
    ("cc_run_workspaces", "workspace_id (the run's workspace)"),
    ("cc_run_namespaces", "namespace_id (the workspace's Runs land here namespace)"),
    ("cc_run_agents", "workspace_id"),
    ("cc_guard_event_workspaces", "workspace_id (guard events of the moved runs)"),
    ("cc_tool_access_decisions", "workspace_id"),
    ("cc_embedded_content", "workspace_id"),
    ("cc_context_manifest", "workspace_id"),
    ("cc_response_chain", "workspace_id"),
];

/// What is deliberately not touched, and why.
pub const LEFT_IN_PLACE: [(&str, &str); 6] = [
    ("cc_run_applications", "an application is an identity of the source workspace; its run link stays with it"),
    ("cc_incidents / cc_incident_links", "an incident belongs to the workspace it was raised in; its links keep pairing with it"),
    ("cc_budget_ledger / cc_runtime_charges", "monthly enforcement counters, not history: the new workspaces start at zero"),
    ("cc_workspace_budgets", "a budget is set per workspace by an admin; the new workspaces have none"),
    ("cc_agents (registry)", "copied to the target for each moved agent name; the source rows stay"),
    ("sample rows", "runs of the sample organization (client sample, cc_sample_rows) are never moved"),
];

/// Seconds a new workspace's privacy profile must have been committed before a client is routed to it: the proxy reads the profiles
/// of all workspaces from a snapshot polled every 15 s, and a workspace missing from it reads as Standard. Routing earlier would
/// store new traffic under a looser mode than the source for a moment.
pub const ROUTE_SETTLE_S: i64 = 30;

/// Content privacy modes, loosest first.
const CONTENT_MODES: [&str; 3] = ["standard", "encrypted", "sealed"];

fn content_rank(m: &str) -> Option<usize> {
    let m = if m.is_empty() { "standard" } else { m };
    CONTENT_MODES.iter().position(|x| *x == m)
}

fn norm(s: &str) -> String {
    s.trim().to_ascii_lowercase().replace(['-', ' '], "_")
}

/// The class key of a run: `embedded` by path, else by client. `None`: not one of the three (left in the source).
pub fn classify(client: &str, path: &str) -> Option<&'static str> {
    if norm(path) == "embedded" {
        return Some("embedded");
    }
    match norm(client).as_str() {
        "claude_code" | "claude" | "claudecode" => Some("claude_code"),
        "codex" | "codex_cli" => Some("codex"),
        _ => None,
    }
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(|x| x.as_str()).unwrap_or("")
}
fn n(v: &Value, k: &str) -> i64 {
    v.get(k).and_then(|x| x.as_i64()).unwrap_or(0)
}

fn refuse(code: &str, reason: String) -> Value {
    json!({"ok": false, "refused": {"code": code, "reason": reason}, "create": [], "moves": [], "totals": {"runs": 0, "tables": {}},
           "left_in_source": [], "left_in_place": left_in_place(), "risks": [], "routes": [], "undo": null})
}

fn left_in_place() -> Vec<Value> {
    LEFT_IN_PLACE.iter().map(|(t, why)| json!({"table": t, "why": why})).collect()
}

/// Build the plan from facts. Never refuses for an empty source: it then returns `ok` with no moves (an idempotent no-op).
pub fn plan(f: &Value) -> Value {
    let source = s(f, "source");
    let wss: Vec<&Value> = f.get("workspaces").and_then(|w| w.as_array()).map(|a| a.iter().collect()).unwrap_or_default();
    let Some(src) = wss.iter().find(|w| s(w, "id") == source) else {
        return refuse("source_missing", format!("The source workspace {source} does not exist."));
    };
    if s(src, "status") == "archived" {
        return refuse("source_archived", format!("The source workspace {source} is archived."));
    }
    let pseudo = |w: &Value| PSEUDONYMOUS.contains(&s(w, "privacy_mode"));
    if f.get("move_history").and_then(|v| v.as_bool()) == Some(false) {
        return plan_no_move(f, src, &wss);
    }
    if pseudo(src) {
        return refuse("privacy_mode", format!(
            "{} is in the {} privacy mode: its stored identifiers are pseudonyms keyed by workspace, so its runs are not rewritten. Nothing was changed.",
            s(src, "name"), s(src, "privacy_mode")));
    }
    // existing targets, matched by name; an archived or pseudonymous one refuses the whole plan
    let mut existing: BTreeMap<&str, &Value> = BTreeMap::new();
    for t in TARGETS.iter() {
        if let Some(w) = wss.iter().find(|w| s(w, "name") == t.name && s(w, "id") != source) {
            if s(w, "status") == "archived" {
                return refuse("target_archived", format!("A workspace named {} exists but is archived; restore or rename it first.", t.name));
            }
            if pseudo(w) {
                return refuse("privacy_mode", format!("{} is in the {} privacy mode; runs are not moved into it.", t.name, s(w, "privacy_mode")));
            }
            existing.insert(t.key, w);
        }
    }
    // counts per class and table
    let mut runs: BTreeMap<&str, i64> = BTreeMap::new();
    let mut tables: BTreeMap<&str, BTreeMap<String, i64>> = BTreeMap::new();
    let mut matches: BTreeMap<&str, Vec<Value>> = BTreeMap::new();
    let mut left: Vec<Value> = Vec::new();
    for g in f.get("groups").and_then(|g| g.as_array()).map(|a| a.iter()).into_iter().flatten() {
        let (client, path, cnt) = (s(g, "client"), s(g, "path"), n(g, "runs"));
        if cnt <= 0 {
            continue;
        }
        match classify(client, path) {
            Some(k) if client != "sample" => {
                *runs.entry(k).or_default() += cnt;
                matches.entry(k).or_default().push(json!({"client": client, "path": path}));
                if let Some(t) = g.get("tables").and_then(|t| t.as_object()) {
                    for (name, v) in t {
                        *tables.entry(k).or_default().entry(name.clone()).or_default() += v.as_i64().unwrap_or(0);
                    }
                }
            }
            _ => left.push(json!({"client": client, "path": path, "runs": cnt})),
        }
    }
    let mut create = Vec::new();
    let mut moves = Vec::new();
    let mut routes = Vec::new();
    let mut total_tables: BTreeMap<String, i64> = BTreeMap::new();
    let mut total_runs = 0;
    for t in TARGETS.iter() {
        let ex = existing.get(t.key);
        if ex.is_none() {
            create.push(json!({"key": t.key, "name": t.name, "description": t.description}));
        }
        let cnt = runs.get(t.key).copied().unwrap_or(0);
        for p in t.profiles {
            let mapped = f.get("mappings").and_then(|m| m.get(*p)).and_then(|v| v.as_str()).filter(|v| !v.is_empty());
            routes.push(json!({"client_profile": p, "target_key": t.key, "target_name": t.name,
                               "action": if mapped.is_some() { "keep" } else { "write" }, "wait_s": 0, "existing_workspace": mapped}));
        }
        if cnt > 0 {
            total_runs += cnt;
            let tt = tables.get(t.key).cloned().unwrap_or_default();
            for (k, v) in &tt {
                *total_tables.entry(k.clone()).or_default() += v;
            }
            moves.push(json!({"key": t.key, "name": t.name, "workspace_id": ex.map(|w| s(w, "id")), "runs": cnt,
                              "match": matches.get(t.key).cloned().unwrap_or_default(), "tables": tt}));
        }
    }
    let mut risks = vec![
        "The new workspaces start with the source's members (same roles) and no budget: set a budget after the split.".to_string(),
        "Spend already counted this month stays in the source workspace's budget counters.".to_string(),
        "Incidents raised before the split stay in the source workspace.".to_string(),
    ];
    if moves.iter().any(|m| m["key"] == "embedded") {
        risks.push("New embedded runs follow their credential's workspace: issue the embedded credential in Embedded agents to land them there.".to_string());
    }
    let sample = n(f, "sample_runs");
    if sample > 0 {
        risks.push(format!("{sample} sample run(s) are left untouched."));
    }
    let touched: Vec<&str> = MOVED_TABLES.iter().map(|(t, _)| *t).filter(|t| total_tables.get(*t).copied().unwrap_or(0) > 0 || *t == "cc_run_workspaces").collect();
    let undo = json!({"version": MANIFEST_VERSION, "kind": "split-by-client", "source": source,
                      "moves": moves.iter().map(|m| json!({"key": m["key"], "name": m["name"]})).collect::<Vec<_>>(),
                      "created_workspaces": create.iter().map(|c| c["name"].clone()).collect::<Vec<_>>(), "ids": {}, "note": "ids per table are added when the plan is applied"});
    json!({"ok": true, "refused": null, "source": source, "source_name": s(src, "name"), "create": create, "moves": moves,
           "totals": {"runs": total_runs, "tables": total_tables}, "tables_touched": touched,
           "tables": MOVED_TABLES.iter().map(|(t, c)| json!({"table": t, "changes": c})).collect::<Vec<_>>(),
           "left_in_source": left, "left_in_place": left_in_place(), "risks": risks, "routes": routes, "undo": undo, "move_history": true,
           "noop": total_runs == 0 && create.is_empty()})
}


/// The privacy the new workspaces inherit from the source, or the refusal when it cannot be reproduced. Pure.
pub fn privacy_inherit(src: &Value) -> Result<Value, Value> {
    let mode = s(src, "privacy_mode");
    let state = if s(src, "profile_state").is_empty() { "absent" } else { s(src, "profile_state") };
    let name = s(src, "name");
    let no = |why: String| Err(json!({"code": "privacy_unreproducible", "reason": format!(
        "{name}'s privacy profile cannot be reproduced for new workspaces ({why}), so none were created. Nothing was changed.")}));
    if !matches!(state, "absent" | "ok") {
        return no(format!("its stored profile is {state}"));
    }
    if state == "ok" && src.get("profile_valid").and_then(|v| v.as_bool()) != Some(true) {
        return no("its stored profile fails validation".to_string());
    }
    if PSEUDONYMOUS.contains(&mode) && state != "ok" {
        return no(format!("it is in {mode} but no profile can be read"));
    }
    let cm = s(src, "content_mode");
    if content_rank(cm).is_none() {
        return no(format!("its content privacy mode {cm:?} is not one this version knows"));
    }
    Ok(json!({
        "telemetry_mode": mode,
        "copy_telemetry_profile": state == "ok",
        "content_mode": if cm.is_empty() { "standard" } else { cm },
        "copy_content_settings": src.get("content_row").and_then(|v| v.as_bool()).unwrap_or(false),
        "pseudonym_key": if PSEUDONYMOUS.contains(&mode) {
            "own: derived from the installation secret and the new workspace's id; nothing of the source's key material is copied or shared"
        } else { "none: this mode stores no pseudonyms" },
    }))
}

/// Whether an existing workspace may take new traffic under the source's privacy: the same telemetry mode and a content mode at
/// least as strict. `None` when it may, else the reason.
pub fn target_privacy_problem(src: &Value, target: &Value) -> Option<String> {
    if s(target, "privacy_mode") != s(src, "privacy_mode") {
        return Some(format!("{} is in the {} privacy mode but {} is in {}; new traffic is not routed to a workspace with a different mode.",
            s(target, "name"), s(target, "privacy_mode"), s(src, "name"), s(src, "privacy_mode")));
    }
    let (a, b) = (content_rank(s(target, "content_mode")), content_rank(s(src, "content_mode")));
    match (a, b) {
        (Some(a), Some(b)) if a >= b => None,
        _ => Some(format!("{} stores content under a looser mode than {}; new traffic is not routed to it.", s(target, "name"), s(src, "name"))),
    }
}

/// The `--no-move` plan: create the workspaces (inheriting the source's privacy), route new traffic, move nothing.
fn plan_no_move(f: &Value, src: &Value, wss: &[&Value]) -> Value {
    let source = s(f, "source");
    let inherit = match privacy_inherit(src) {
        Ok(i) => i,
        Err(r) => return refuse(s(&r, "code"), s(&r, "reason").to_string()),
    };
    let mut existing: BTreeMap<&str, &Value> = BTreeMap::new();
    for t in TARGETS.iter() {
        if let Some(w) = wss.iter().find(|w| s(w, "name") == t.name && s(w, "id") != source) {
            if s(w, "status") == "archived" {
                return refuse("target_archived", format!("A workspace named {} exists but is archived; restore or rename it first.", t.name));
            }
            if let Some(why) = target_privacy_problem(src, w) {
                return refuse("target_privacy", why);
            }
            existing.insert(t.key, w);
        }
    }
    // history that would have moved, per class: it stays where it is
    let mut runs: BTreeMap<&str, i64> = BTreeMap::new();
    let mut other = 0;
    for g in f.get("groups").and_then(|g| g.as_array()).map(|a| a.iter()).into_iter().flatten() {
        let (client, path, cnt) = (s(g, "client"), s(g, "path"), n(g, "runs"));
        if cnt <= 0 {
            continue;
        }
        match classify(client, path) {
            Some(k) if client != "sample" => *runs.entry(k).or_default() += cnt,
            _ => other += cnt,
        }
    }
    let mappings = f.get("mappings").and_then(|m| m.as_object());
    let mut create = Vec::new();
    let mut routes = Vec::new();
    let mut stays = Vec::new();
    let mut stay_total = 0;
    for t in TARGETS.iter() {
        let ex = existing.get(t.key);
        if ex.is_none() {
            create.push(json!({"key": t.key, "name": t.name, "description": t.description, "privacy": inherit.clone()}));
        }
        for p in t.profiles {
            let mapped = mappings.and_then(|m| m.get(*p)).and_then(|v| v.as_str()).filter(|v| !v.is_empty());
            let (action, wait) = match (mapped, ex) {
                (Some(_), _) => ("keep", 0),
                (None, Some(w)) => {
                    let wait = (ROUTE_SETTLE_S - n(w, "age_s")).max(0);
                    (if wait == 0 { "write" } else { "write_later" }, wait)
                }
                (None, None) => ("write_later", ROUTE_SETTLE_S),
            };
            routes.push(json!({"client_profile": p, "target_key": t.key, "target_name": t.name, "action": action,
                               "wait_s": wait, "existing_workspace": mapped}));
        }
        let c = runs.get(t.key).copied().unwrap_or(0);
        stay_total += c;
        stays.push(json!({"key": t.key, "name": t.name, "runs": c}));
    }
    let pending = routes.iter().any(|r| r["action"] != "keep");
    let wait_s = routes.iter().map(|r| n(r, "wait_s")).max().unwrap_or(0);
    let mut risks = vec![
        format!("History stays in {}: its {} privacy mode ties identifiers to the workspace, so no run is moved or rewritten.", s(src, "name"), s(src, "privacy_mode")),
        "The new workspaces start with the source's members (same roles) and no budget: set a budget after the split.".to_string(),
        "A person gets a different pseudonym in each workspace (the key is per workspace), so people cannot be matched across Default and the new workspaces.".to_string(),
        format!("Client routing is switched on {ROUTE_SETTLE_S} seconds after the workspaces exist, so the proxy has read their privacy settings before any traffic arrives."),
    ];
    if !create.is_empty() || existing.contains_key("embedded") {
        risks.push("New embedded runs follow their credential's workspace: issue the embedded credential in Embedded agents to land them there.".to_string());
    }
    let undo = json!({"version": MANIFEST_VERSION, "kind": "split-by-client", "source": source, "move_history": false, "moves": [],
                      "created_workspaces": create.iter().map(|c| c["name"].clone()).collect::<Vec<_>>(), "ids": {},
                      "note": "ids are added when the plan is applied"});
    json!({"ok": true, "refused": null, "source": source, "source_name": s(src, "name"), "move_history": false,
           "create": create, "moves": [], "totals": {"runs": 0, "tables": {}}, "tables_touched": [], "tables": [],
           "privacy_inherit": inherit,
           "history_stays": {"runs": stay_total, "by_client": stays, "other_runs_in_source": other, "source_name": s(src, "name")},
           "left_in_source": [], "left_in_place": left_in_place(), "risks": risks, "routes": routes, "routes_wait_s": wait_s,
           "agents": "not copied: no run moved, so no agent ran in the new workspaces; the registry rows stay in the source",
           "undo": undo, "noop": create.is_empty() && !pending})
}

/// `plan` over JSON text.
pub fn plan_json(input: &str) -> String {
    match serde_json::from_str::<Value>(input) {
        Ok(v) => plan(&v).to_string(),
        Err(_) => refuse("bad_input", "bad input".to_string()).to_string(),
    }
}

/// Check a manifest before an undo: `{"ok": bool, "reason": ...}`. The shape, version and kind must be ours; ids per table
/// must be arrays of strings; the source must be named.
pub fn manifest_check(m: &Value) -> Value {
    let bad = |r: &str| json!({"ok": false, "reason": r});
    if m.get("kind").and_then(|k| k.as_str()) != Some("split-by-client") {
        return bad("not a split-by-client manifest");
    }
    if m.get("version").and_then(|v| v.as_u64()) != Some(MANIFEST_VERSION) {
        return bad("unsupported manifest version");
    }
    if s(m, "source").is_empty() {
        return bad("the manifest names no source workspace");
    }
    let Some(moves) = m.get("moved").and_then(|x| x.as_array()) else { return bad("the manifest has no moved list") };
    for mv in moves {
        if s(mv, "key").is_empty() || s(mv, "target").is_empty() || !mv.get("runs").map(|r| r.is_array()).unwrap_or(false) {
            return bad("a moved entry lacks key, target or runs");
        }
        if let Some(t) = mv.get("rows").and_then(|r| r.as_object()) {
            if t.values().any(|v| !v.is_array()) {
                return bad("a rows entry is not a list");
            }
        }
    }
    json!({"ok": true, "reason": ""})
}

/// `manifest_check` over JSON text.
pub fn manifest_check_json(input: &str) -> String {
    match serde_json::from_str::<Value>(input) {
        Ok(v) => manifest_check(&v).to_string(),
        Err(_) => json!({"ok": false, "reason": "not JSON"}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts(mode: &str) -> Value {
        json!({"source": "ws_default",
               "workspaces": [{"id": "ws_default", "name": "Default", "status": "active", "privacy_mode": mode}],
               "groups": [
                 {"client": "claude_code", "path": "proxy", "runs": 10, "tables": {"cc_run_workspaces": 10, "cc_run_namespaces": 10}},
                 {"client": "claude-code", "path": "hybrid", "runs": 2, "tables": {"cc_run_workspaces": 2}},
                 {"client": "codex", "path": "proxy", "runs": 4, "tables": {"cc_run_workspaces": 4}},
                 {"client": "langgraph", "path": "embedded", "runs": 3, "tables": {"cc_run_workspaces": 3, "cc_run_agents": 5}},
                 {"client": "sample", "path": "proxy", "runs": 9, "tables": {}},
                 {"client": "cursor", "path": "proxy", "runs": 7, "tables": {}}],
               "sample_runs": 9})
    }

    #[test]
    fn classes() {
        assert_eq!(classify("claude_code", "proxy"), Some("claude_code"));
        assert_eq!(classify("Claude-Code", ""), Some("claude_code"));
        assert_eq!(classify("anything", "embedded"), Some("embedded"));
        assert_eq!(classify("codex", "gateway"), Some("codex"));
        assert_eq!(classify("sample", "proxy"), None);
        assert_eq!(classify("", ""), None);
    }

    #[test]
    fn plans_three_workspaces_and_counts() {
        let p = plan(&facts("standard"));
        assert_eq!(p["ok"], true);
        assert_eq!(p["create"].as_array().unwrap().len(), 3);
        assert_eq!(p["totals"]["runs"], 19);
        assert_eq!(p["moves"][0]["runs"], 12);
        assert_eq!(p["totals"]["tables"]["cc_run_agents"], 5);
        // sample and cursor are never moved
        let left = p["left_in_source"].as_array().unwrap();
        assert_eq!(left.len(), 2);
        assert!(p["routes"].as_array().unwrap().iter().any(|r| r["client_profile"] == "codex"));
    }

    #[test]
    fn pseudonymous_source_is_refused() {
        for m in PSEUDONYMOUS {
            let p = plan(&facts(m));
            assert_eq!(p["ok"], false);
            assert_eq!(p["refused"]["code"], "privacy_mode");
            assert_eq!(p["moves"].as_array().unwrap().len(), 0);
        }
        assert_eq!(plan(&facts("record_nothing"))["ok"], true);
    }

    #[test]
    fn existing_targets_are_reused_and_a_second_run_is_a_noop() {
        let mut f = facts("standard");
        f["workspaces"].as_array_mut().unwrap().extend([
            json!({"id": "ws_a", "name": "Claude Code", "status": "active", "privacy_mode": "standard"}),
            json!({"id": "ws_b", "name": "Codex", "status": "active", "privacy_mode": "standard"}),
            json!({"id": "ws_c", "name": "Embedded agents", "status": "active", "privacy_mode": "standard"})]);
        f["groups"] = json!([{"client": "cursor", "path": "proxy", "runs": 7, "tables": {}}]);
        let p = plan(&f);
        assert_eq!(p["noop"], true);
        assert_eq!(p["create"].as_array().unwrap().len(), 0);
        f["groups"] = json!([{"client": "codex", "path": "proxy", "runs": 1, "tables": {}}]);
        assert_eq!(plan(&f)["moves"][0]["workspace_id"], "ws_b");
        f["workspaces"][2]["privacy_mode"] = json!("aggregate_only");
        assert_eq!(plan(&f)["refused"]["code"], "privacy_mode");
    }

    #[test]
    fn missing_or_archived_source() {
        assert_eq!(plan(&json!({"source": "x", "workspaces": []}))["refused"]["code"], "source_missing");
        let mut f = facts("standard");
        f["workspaces"][0]["status"] = json!("archived");
        assert_eq!(plan(&f)["refused"]["code"], "source_archived");
    }

    fn nm_facts(mode: &str) -> Value {
        let mut f = facts(mode);
        f["move_history"] = json!(false);
        f["mappings"] = json!({});
        f["workspaces"][0]["content_mode"] = json!("standard");
        f["workspaces"][0]["content_row"] = json!(false);
        f["workspaces"][0]["profile_state"] = json!(if mode == "standard" { "absent" } else { "ok" });
        f["workspaces"][0]["profile_valid"] = json!(true);
        f
    }

    #[test]
    fn no_move_plans_workspaces_with_inherited_privacy_and_moves_nothing() {
        let p = plan(&nm_facts("pseudonymised_controlled"));
        assert_eq!(p["ok"], true, "{p}");
        assert_eq!(p["move_history"], false);
        assert_eq!(p["moves"].as_array().unwrap().len(), 0);
        assert_eq!(p["totals"]["runs"], 0);
        let c = p["create"].as_array().unwrap();
        assert_eq!(c.len(), 3);
        for w in c {
            assert_eq!(w["privacy"]["telemetry_mode"], "pseudonymised_controlled");
            assert_eq!(w["privacy"]["copy_telemetry_profile"], true);
            assert!(w["privacy"]["pseudonym_key"].as_str().unwrap().starts_with("own"));
        }
        // history that would have moved stays: 12 claude_code + 4 codex + 3 embedded
        assert_eq!(p["history_stays"]["runs"], 19);
        let r = p["routes"].as_array().unwrap();
        assert!(r.iter().all(|x| x["action"] == "write_later" && x["wait_s"] == ROUTE_SETTLE_S));
        assert_eq!(p["noop"], false);
    }

    #[test]
    fn no_move_standard_source_has_nothing_to_copy() {
        let p = plan(&nm_facts("standard"));
        assert_eq!(p["ok"], true);
        assert_eq!(p["create"][0]["privacy"]["copy_telemetry_profile"], false);
        assert!(p["create"][0]["privacy"]["pseudonym_key"].as_str().unwrap().starts_with("none"));
    }

    #[test]
    fn no_move_refuses_when_privacy_cannot_be_reproduced() {
        for st in ["malformed", "unreadable"] {
            let mut f = nm_facts("pseudonymised_controlled");
            f["workspaces"][0]["profile_state"] = json!(st);
            let p = plan(&f);
            assert_eq!(p["refused"]["code"], "privacy_unreproducible", "{st}");
            assert_eq!(p["create"].as_array().unwrap().len(), 0);
        }
        let mut f = nm_facts("pseudonymised_controlled");
        f["workspaces"][0]["profile_valid"] = json!(false);
        assert_eq!(plan(&f)["refused"]["code"], "privacy_unreproducible");
        let mut f = nm_facts("aggregate_only");
        f["workspaces"][0]["profile_state"] = json!("absent");
        assert_eq!(plan(&f)["refused"]["code"], "privacy_unreproducible");
        let mut f = nm_facts("standard");
        f["workspaces"][0]["content_mode"] = json!("mystery");
        assert_eq!(plan(&f)["refused"]["code"], "privacy_unreproducible");
    }

    #[test]
    fn no_move_existing_targets_must_match_and_mappings_are_kept() {
        let mut f = nm_facts("pseudonymised_controlled");
        f["workspaces"].as_array_mut().unwrap().extend([
            json!({"id": "ws_a", "name": "Claude Code", "status": "active", "privacy_mode": "pseudonymised_controlled", "content_mode": "standard", "age_s": 100}),
            json!({"id": "ws_b", "name": "Codex", "status": "active", "privacy_mode": "pseudonymised_controlled", "content_mode": "standard", "age_s": 5}),
            json!({"id": "ws_c", "name": "Embedded agents", "status": "active", "privacy_mode": "pseudonymised_controlled", "content_mode": "standard", "age_s": 100})]);
        f["mappings"] = json!({"codex": "ws_other"});
        let p = plan(&f);
        assert_eq!(p["create"].as_array().unwrap().len(), 0);
        let r = p["routes"].as_array().unwrap();
        let act = |c: &str| r.iter().find(|x| x["client_profile"] == c).unwrap()["action"].clone();
        assert_eq!(act("claude_code"), "write");
        assert_eq!(act("codex"), "keep");
        assert_eq!(p["noop"], false);
        f["mappings"] = json!({"codex": "ws_other", "claude_code": "ws_a"});
        assert_eq!(plan(&f)["noop"], true);
        // a target in a looser mode, or looser content storage, refuses the plan
        f["workspaces"][3]["privacy_mode"] = json!("standard");
        assert_eq!(plan(&f)["refused"]["code"], "target_privacy");
        f["workspaces"][3]["privacy_mode"] = json!("pseudonymised_controlled");
        f["workspaces"][0]["content_mode"] = json!("sealed");
        assert_eq!(plan(&f)["refused"]["code"], "target_privacy");
    }

    #[test]
    fn move_mode_routes_carry_an_action() {
        let mut f = facts("standard");
        f["mappings"] = json!({"claude_code": "ws_x"});
        let p = plan(&f);
        let r = p["routes"].as_array().unwrap();
        assert_eq!(r.iter().find(|x| x["client_profile"] == "claude_code").unwrap()["action"], "keep");
        assert_eq!(r.iter().find(|x| x["client_profile"] == "codex").unwrap()["action"], "write");
    }

    #[test]
    fn manifest_shape() {
        let ok = json!({"kind": "split-by-client", "version": 1, "source": "ws_default",
                        "moved": [{"key": "codex", "target": "ws_b", "runs": ["a"], "rows": {"cc_run_agents": ["x"]}}]});
        assert_eq!(manifest_check(&ok)["ok"], true);
        let mut bad = ok.clone();
        bad["version"] = json!(2);
        assert_eq!(manifest_check(&bad)["ok"], false);
        assert_eq!(manifest_check(&json!({"kind": "other"}))["ok"], false);
    }
}
