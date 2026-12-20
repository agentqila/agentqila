use super::*;
use serde_json::json;

fn run(id: &str, desired: &str, scope: &str, state: Value, env: Value) -> Value {
    let out = plan_json(&json!({"id": id, "desired": desired, "scope": scope, "state": state, "env": env, "kill": false}).to_string());
    serde_json::from_str(&out).unwrap()
}

fn killing(id: &str, state: Value) -> Value {
    serde_json::from_str(&plan_json(&json!({"id": id, "desired": "off", "scope": "instance", "kill": true, "state": state}).to_string())).unwrap()
}

fn codes(p: &Value) -> Vec<String> { p["blocks"].as_array().unwrap().iter().map(|b| b["code"].as_str().unwrap().to_string()).collect() }
fn ids(p: &Value, action: &str) -> Vec<String> {
    p["cascades"].as_array().unwrap().iter().filter(|c| c["action"] == action).map(|c| c["id"].as_str().unwrap().to_string()).collect()
}
fn setting_writes(p: &Value) -> Vec<(String, String)> {
    p["writes"].as_array().unwrap().iter().filter(|w| w["kind"] == "setting")
        .map(|w| (w["name"].as_str().unwrap().to_string(), w["value"].as_str().unwrap().to_string())).collect()
}

#[test]
fn feature_plan_cascade() {
    // turning enforcement on with workspaces off: the prerequisite is turned on with it, and both are written
    let st = json!({"settings": {"CC_LOCAL_WORKSPACES": "off"}});
    let p = run("workspace_token_enforcement", "on", "instance", st, json!({}));
    assert_eq!(p["ok"], true, "{p}");
    assert_eq!(ids(&p, "enable"), ["local_workspaces"]);
    assert_eq!(setting_writes(&p), [("CC_LOCAL_WORKSPACES".to_string(), "on".to_string()), ("CC_LOCAL_TOKEN_ENFORCEMENT".to_string(), "require_token".to_string())]);
    assert_eq!(p["needs_approval"], true, "enforcement changes who may call: risky");
    assert_eq!(p["risky_ids"], json!(["workspace_token_enforcement"]));
    // turning workspaces off while enforcement is on: the dependent is listed as stopping; nothing but the flag is written
    let st = json!({"settings": {"CC_LOCAL_WORKSPACES": "on", "CC_LOCAL_TOKEN_ENFORCEMENT": "require_token"}});
    let p = run("local_workspaces", "off", "instance", st, json!({}));
    assert_eq!(p["ok"], true, "{p}");
    assert_eq!(ids(&p, "stops"), ["workspace_token_enforcement"]);
    assert_eq!(setting_writes(&p), [("CC_LOCAL_WORKSPACES".to_string(), "off".to_string())]);
    assert_eq!(p["needs_approval"], false, "turning something off never needs approval");
    // a dependent that is already off is not listed
    let p = run("local_workspaces", "off", "instance", json!({"settings": {"CC_LOCAL_WORKSPACES": "on"}}), json!({}));
    assert!(ids(&p, "stops").is_empty(), "{p}");
    // already in the wanted state: a no-op with no writes
    let p = run("local_workspaces", "on", "instance", json!({}), json!({}));
    assert_eq!((p["ok"].as_bool(), p["noop"].as_bool()), (Some(true), Some(true)), "{p}");
    assert!(p["writes"].as_array().unwrap().is_empty());
}

#[test]
fn every_row_plans_both_ways_without_panicking_and_never_writes_a_control() {
    for r in fm::rows() {
        for d in ["on", "off"] {
            for sc in ["instance", "org", "workspace"] {
                for shared in [false, true] {
                    let p = run(r.id, d, sc, json!({"shared": shared}), json!({}));
                    assert!(p.get("ok").is_some(), "{} {d} {sc}", r.id);
                    for w in p["writes"].as_array().unwrap() {
                        if let Some(n) = w["name"].as_str() {
                            assert!(r.settings.contains(&n) || fm::rows().iter().any(|o| o.settings.contains(&n)), "{n}");
                            assert!(iset::find(n).is_some(), "writes go through the registry only: {n}");
                        }
                    }
                    if !r.switchable {
                        assert_eq!(p["ok"], false, "{} is not switchable", r.id);
                        assert_eq!(codes(&p), ["not_switchable"]);
                    }
                }
            }
        }
    }
}

#[test]
fn risky_needs_second_approver() {
    let a = |v: Value| -> Value { serde_json::from_str(&approval_json(&v.to_string())).unwrap() };
    // nothing risky: nothing asked
    assert_eq!(a(json!({"needs_approval": false, "shared": true, "requester": "ana"}))["code"], "not_required");
    // a local single-user install: the confirmation dialog is the approval
    let l = a(json!({"needs_approval": true, "shared": false, "requester": "ana"}));
    assert_eq!((l["allowed"].as_bool(), l["code"].as_str()), (Some(true), Some("confirmation")));
    // shared: no approver yet is pending (nothing changes), a different approver allows, the same person never does
    let p = a(json!({"needs_approval": true, "shared": true, "requester": "ana"}));
    assert_eq!((p["allowed"].as_bool(), p["code"].as_str()), (Some(false), Some("pending")));
    let ok = a(json!({"needs_approval": true, "shared": true, "requester": "ana", "approver": "bob"}));
    assert_eq!((ok["allowed"].as_bool(), ok["code"].as_str()), (Some(true), Some("approved")));
    let own = a(json!({"needs_approval": true, "shared": true, "requester": "ana", "approver": "ana"}));
    assert_eq!((own["allowed"].as_bool(), own["code"].as_str()), (Some(false), Some("self_approval")));
    // the opt-in escape hatch needs BOTH the opt-in and exactly one admin, and leaves a loud marker
    let two = a(json!({"needs_approval": true, "shared": true, "requester": "ana", "approver": "ana", "solo_optin": true, "active_admins": 2}));
    assert_eq!(two["code"], "self_approval");
    let off = a(json!({"needs_approval": true, "shared": true, "requester": "ana", "approver": "ana", "solo_optin": false, "active_admins": 1}));
    assert_eq!(off["code"], "self_approval");
    let solo = a(json!({"needs_approval": true, "shared": true, "requester": "ana", "approver": "ana", "solo_optin": true, "active_admins": 1}));
    assert_eq!((solo["allowed"].as_bool(), solo["code"].as_str()), (Some(true), Some("solo_override")));
    assert!(solo["marker"].as_str().unwrap().starts_with("SELF-APPROVED"));
    // an unnamed requester is never allowed
    assert_eq!(a(json!({"needs_approval": true, "shared": true}))["allowed"], false);
    // the plan flags enabling a risky row and not disabling it
    let on = run("judges_rules", "on", "instance", json!({"shared": true}), json!({}));
    assert_eq!((on["ok"].as_bool(), on["needs_approval"].as_bool()), (Some(true), Some(true)), "{on}");
    assert!(on["consequences"][0]["cost"].as_str().unwrap().len() > 3, "plain-words consequence travels with the plan");
    let off = run("judges_rules", "off", "instance", json!({"shared": true, "settings": {"CC_JUDGES_RULES": "on"}}), json!({}));
    assert_eq!(off["needs_approval"], false);
}

#[test]
fn env_locked_not_switchable() {
    // CC_LOCAL_WORKSPACES is a Lock setting: an environment variable fixes it
    let p = run("local_workspaces", "off", "instance", json!({"settings": {"CC_LOCAL_WORKSPACES": "on"}}), json!({"CC_LOCAL_WORKSPACES": "on"}));
    assert_eq!(p["ok"], false, "{p}");
    assert_eq!(codes(&p), ["env_locked"]);
    assert!(p["writes"].as_array().unwrap().is_empty());
    // wanting the value it already has is fine (nothing to write)
    let p = run("local_workspaces", "on", "instance", json!({"settings": {"CC_LOCAL_WORKSPACES": "on"}}), json!({"CC_LOCAL_WORKSPACES": "on"}));
    assert_eq!((p["ok"].as_bool(), p["noop"].as_bool()), (Some(true), Some(true)));
    // a ceiling (CC_ANOMALY=off in the environment) forbids on but allows off
    let p = run("incident_detector", "on", "instance", json!({"settings": {"CC_ANOMALY": "off"}}), json!({"CC_ANOMALY": "off"}));
    assert_eq!(codes(&p), ["env_ceiling"]);
    // a locked prerequisite blocks the whole plan
    let p = run("workspace_token_enforcement", "on", "instance", json!({"settings": {"CC_LOCAL_WORKSPACES": "off"}}), json!({"CC_LOCAL_WORKSPACES": "off"}));
    assert_eq!(p["ok"], false);
    assert!(codes(&p).contains(&"env_locked".to_string()), "{p}");
    // the controls say which setting locks the row
    let c: Value = serde_json::from_str(&controls_json(&json!({"state": {}, "env": {"CC_LOCAL_WORKSPACES": "on"}}).to_string())).unwrap();
    let row = c["controls"].as_array().unwrap().iter().find(|r| r["id"] == "local_workspaces").unwrap();
    assert_eq!((row["locked"].as_bool(), row["locked_by"].as_str()), (Some(true), Some("CC_LOCAL_WORKSPACES")));
}

#[test]
fn scopes_only_narrow_and_a_local_install_has_one() {
    let shared = json!({"shared": true, "override_at": {"quality_monitor": "workspace"}});
    // org off writes a narrowing record, nothing in the registry
    let p = run("quality_monitor", "off", "org", shared.clone(), json!({}));
    assert_eq!(p["writes"], json!([{"kind": "scope", "feature_id": "quality_monitor", "scope_kind": "org", "enabled": false}]), "{p}");
    // a workspace cannot turn on what its org switched off
    let st = json!({"shared": true, "override_at": {"quality_monitor": "workspace"}, "scope_off": {"quality_monitor": "org"}});
    let p = run("quality_monitor", "on", "workspace", st.clone(), json!({}));
    assert_eq!(codes(&p), ["not_narrowing"], "{p}");
    // the org can lift its own narrowing
    let p = run("quality_monitor", "on", "org", st, json!({}));
    assert_eq!(p["ok"], true);
    assert_eq!(p["writes"][0]["enabled"], true);
    // turning off twice writes once
    let p = run("quality_monitor", "off", "workspace", json!({"shared": true, "override_at": {"quality_monitor": "workspace"}, "scope_off": {"quality_monitor": "org"}}), json!({}));
    assert!(p["writes"].as_array().unwrap().is_empty() && p["noop"] == true, "{p}");
    // org scope on a local install is not available
    assert_eq!(codes(&run("quality_monitor", "off", "org", json!({}), json!({}))), ["scope_unavailable"]);
    // a registry row narrowed at the org: the state reads disabled_by_scope
    let s: Value = serde_json::from_str(&fm::state_json(&json!({"shared": true, "scope_off": {"quality_monitor": "workspace"}}).to_string(), Some("quality_monitor"))).unwrap();
    assert_eq!(s["states"][0]["reason"], "disabled_by_scope");
    let s: Value = serde_json::from_str(&fm::state_json(&json!({"shared": true, "scope_off": {"quality_monitor": "install"}}).to_string(), Some("quality_monitor"))).unwrap();
    assert_eq!(s["states"][0]["reason"], "disabled_by_install");
    // narrowing a prerequisite stops its dependents' state (needs:)
    let s: Value = serde_json::from_str(&fm::state_json(&json!({"scope_off": {"local_workspaces": "install"}, "settings": {"CC_LOCAL_TOKEN_ENFORCEMENT": "require_token"}}).to_string(), Some("workspace_token_enforcement"))).unwrap();
    assert_eq!(s["states"][0]["reason"], "needs:local_workspaces");
}

#[test]
fn shared_only_linked_value_and_core_rows_are_refused_with_a_reason() {
    assert_eq!(codes(&run("role_views", "on", "instance", json!({}), json!({}))), ["shared_only"]);
    assert_eq!(codes(&run("mcp_gateway", "on", "instance", json!({}), json!({}))), ["managed_elsewhere"]);
    assert_eq!(codes(&run("token_lifetime", "off", "instance", json!({}), json!({}))), ["managed_elsewhere"]);
    assert_eq!(codes(&run("audit_viewer", "off", "instance", json!({}), json!({}))), ["not_switchable"]);
    assert_eq!(codes(&run("nope", "off", "instance", json!({}), json!({}))), ["unknown_feature"]);
    let bad: Value = serde_json::from_str(&plan_json("{\"id\":\"x\",\"desired\":\"maybe\"}")).unwrap();
    assert_eq!(bad["ok"], false);
}

#[test]
fn kill_switch_writes_the_kill_setting_and_unkilling_is_a_risky_enable() {
    let p = killing("judges_rules", json!({"settings": {"CC_JUDGES_RULES": "on"}}));
    assert_eq!(setting_writes(&p), [("CC_JUDGES_KILL".to_string(), "on".to_string())], "{p}");
    assert_eq!((p["kill"].as_bool(), p["needs_approval"].as_bool()), (Some(true), Some(false)));
    // a row whose kill switch is its flag: kill is off
    let p = killing("incident_detector", json!({"settings": {"CC_ANOMALY": "on"}}));
    assert_eq!(setting_writes(&p), [("CC_ANOMALY".to_string(), "off".to_string())]);
    // a kill is refused below the install level
    let k: Value = serde_json::from_str(&plan_json(&json!({"id": "judges_rules", "desired": "off", "scope": "org", "kill": true, "state": {"shared": true}}).to_string())).unwrap();
    assert!(codes(&k).contains(&"kill_is_instance".to_string()));
    // bringing a killed row back lifts the kill and needs approval (judges are risky)
    let p = run("judges_rules", "on", "instance", json!({"settings": {"CC_JUDGES_RULES": "on", "CC_JUDGES_KILL": "on"}}), json!({}));
    assert_eq!(setting_writes(&p), [("CC_JUDGES_KILL".to_string(), "off".to_string())], "{p}");
    assert_eq!(p["needs_approval"], true);
    // killing is not blocked by an environment-set flag that is not the kill setting
    let p = killing("judges_rules", json!({"settings": {"CC_JUDGES_RULES": "on"}}));
    assert_eq!(p["ok"], true);
}

#[test]
fn controls_schema_lists_every_row_with_scopes_per_mode() {
    for shared in [false, true] {
        let c: Value = serde_json::from_str(&controls_json(&json!({"state": {"shared": shared}}).to_string())).unwrap();
        let rows = c["controls"].as_array().unwrap();
        assert_eq!(rows.len(), fm::rows().len());
        let get = |id: &str| rows.iter().find(|r| r["id"] == id).unwrap().clone();
        assert_eq!(get("audit_viewer")["scopes"], json!([]));
        assert_eq!(get("mcp_gateway")["kind"], "linked");
        assert_eq!(get("quality_monitor")["scopes"], if shared { json!(["instance", "org"]) } else { json!(["instance"]) });
        assert_eq!(get("role_views")["scopes"], if shared { json!(["instance", "org"]) } else { json!([]) });
    }
}

#[test]
fn why_words_cover_every_reason_the_state_can_give() {
    for r in ["not_in_edition", "shared_only", "disabled_by_install", "disabled_by_scope", "excluded_by_policy", "killed", "flag_off", "needs:local_workspaces", "role_lacks:config"] {
        assert!(why_words(r).len() > 10, "{r}");
    }
    assert_eq!(why_words("needs:local_workspaces"), "Needs Workspaces in local mode, which is off.");
    assert_eq!(why_words(""), "");
    let c: Value = serde_json::from_str(&controls_json(&json!({"state": {"settings": {"CC_LOCAL_TOKEN_ENFORCEMENT": "require_token", "CC_LOCAL_WORKSPACES": "off"}}}).to_string())).unwrap();
    let row = c["controls"].as_array().unwrap().iter().find(|r| r["id"] == "workspace_token_enforcement").unwrap();
    assert_eq!(row["why"], "Needs Workspaces in local mode, which is off.");
}

// ---- enforcement: the precedence matrix, the gate, the hidden nav ----

fn resolve(rows: Value) -> Value {
    serde_json::from_str::<Value>(&narrowing_resolve_json(&json!({"rows": rows, "override_at": {"quality_monitor": "workspace"}}).to_string())).unwrap()["scope_off"].clone()
}
fn gate(path: &str, off: Value) -> Value {
    serde_json::from_str(&scope_gate_json(&json!({"path": path, "scope_off": off, "shared": true}).to_string())).unwrap()
}
fn row(f: &str, kind: &str, state: &str) -> Value { json!({"feature_id": f, "scope_kind": kind, "state": state}) }

#[test]
fn precedence_matrix_system_org_workspace_narrow_lift() {
    let f = "quality_monitor";
    // each level alone, narrowed: that level; lifted: nothing
    for (kind, level) in [("system", "install"), ("org", "org"), ("workspace", "workspace")] {
        assert_eq!(resolve(json!([row(f, kind, "active")])), json!({f: level}), "{kind} narrowed");
        assert_eq!(resolve(json!([row(f, kind, "lifted")])), json!({}), "{kind} lifted");
    }
    // the highest level wins whatever the order
    assert_eq!(resolve(json!([row(f, "workspace", "active"), row(f, "org", "active")])), json!({f: "org"}));
    assert_eq!(resolve(json!([row(f, "workspace", "active"), row(f, "org", "active"), row(f, "system", "active")])), json!({f: "install"}));
    // lifting the higher level leaves the lower one in force; lifting both leaves nothing
    assert_eq!(resolve(json!([row(f, "org", "lifted"), row(f, "workspace", "active")])), json!({f: "workspace"}));
    assert_eq!(resolve(json!([row(f, "org", "lifted"), row(f, "workspace", "lifted")])), json!({}));
    // requests and unknown ids or kinds narrow nothing
    assert_eq!(resolve(json!([row(f, "org", "pending"), row(f, "org", "rejected"), row("nope", "org", "active"), row(f, "planet", "active")])), json!({}));
}

#[test]
fn kill_and_narrowing_never_enable_and_a_lift_does_not_override_a_kill() {
    let state = |settings: Value, off: Value| -> Value {
        serde_json::from_str::<Value>(&fm::state_json(&json!({"shared": true, "settings": settings, "scope_off": off}).to_string(), Some("incident_detector"))).unwrap()["states"][0].clone()
    };
    // incident_detector: its flag IS its kill switch (CC_ANOMALY): off reads as off whatever the records say (lifted = no record)
    assert_eq!(state(json!({"CC_ANOMALY": "off"}), json!({}))["enabled"], false);
    assert_eq!(state(json!({"CC_ANOMALY": "on"}), json!({}))["enabled"], true);
    // narrowed at any level: never enabled, even with the flag on; the level names the reason
    for (level, reason) in [("org", "disabled_by_scope"), ("workspace", "disabled_by_scope"), ("install", "disabled_by_install")] {
        let s = state(json!({"CC_ANOMALY": "on"}), json!({"incident_detector": level}));
        assert_eq!((s["enabled"].clone(), s["reason"].clone()), (json!(false), json!(reason)), "{level}");
    }
    // narrowed and killed: still off (a lift of the narrowing cannot turn a killed row on: the flag decides)
    assert_eq!(state(json!({"CC_ANOMALY": "off"}), json!({"incident_detector": "org"}))["enabled"], false);
    // a core row ignores a record naming it
    let s: Value = serde_json::from_str::<Value>(&fm::state_json(&json!({"scope_off": {"audit_viewer": "install"}}).to_string(), Some("audit_viewer"))).unwrap()["states"][0].clone();
    assert_eq!(s["enabled"], true);
}

#[test]
fn gate_refuses_an_owned_route_only_when_narrowed_and_says_why() {
    let g = gate("/api/quality-monitor/status", json!({"quality_monitor": "workspace"}));
    assert_eq!((g["refuse"].clone(), g["status"].clone(), g["code"].clone()), (json!(true), json!(403), json!("feature_disabled_for_scope")), "{g}");
    assert_eq!((g["feature_id"].clone(), g["level"].clone(), g["reason"].clone()), (json!("quality_monitor"), json!("workspace"), json!("disabled_by_scope")));
    assert!(g["why"].as_str().unwrap().contains("this workspace") && g["see"] == "GET /api/features/state", "{g}");
    assert_eq!(gate("/api/quality-monitor", json!({"quality_monitor": "org"}))["level"], "org");
    assert_eq!(gate("/api/quality-monitor", json!({"quality_monitor": "install"}))["reason"], "disabled_by_install");
    // not narrowed: not refused, but owned (so the caller knows to look)
    let g = gate("/api/quality-monitor", json!({}));
    assert_eq!((g["owned"].clone(), g["refuse"].clone()), (json!(true), json!(false)));
    // a path no row owns, a prefix that is only a string prefix, and a narrowing of another row
    assert_eq!(gate("/api/unknown-thing", json!({"quality_monitor": "org"}))["owned"], false);
    assert_eq!(gate("/api/quality-monitorx", json!({"quality_monitor": "org"}))["owned"], false);
    assert_eq!(gate("/api/quality-monitor", json!({"widget_dashboards": "org"}))["refuse"], false);
}

#[test]
fn gate_never_blocks_core_rows_or_the_features_page_even_if_a_record_names_them() {
    for path in ["/api/features/control", "/api/features/switch", "/api/features/state", "/api/runs", "/api/guard/rules", "/api/audit", "/api/settings/instance"] {
        let rid = fm::rows().iter().find(|r| r.routes.iter().any(|p| path == *p || path.starts_with(&format!("{p}/")))).map(|r| r.id).unwrap();
        let g = gate(path, json!({rid: "install"}));
        assert_eq!(g["refuse"], false, "{path}: {g}");
    }
}

#[test]
fn gate_follows_a_narrowed_prerequisite() {
    // enforcement needs workspaces: narrowing workspaces refuses the enforcement routes too, naming the prerequisite
    let g = gate("/api/account/tokens", json!({"local_workspaces": "org"}));
    assert_eq!(g["refuse"], true, "{g}");
    assert_eq!((g["reason"].clone(), g["via"].clone()), (json!("needs:local_workspaces"), json!("local_workspaces")));
}

#[test]
fn hidden_nav_lists_only_narrowed_rows_and_shared_keys_stay_until_every_owner_is_off() {
    let h: Value = serde_json::from_str(&scope_hidden_json(&json!({"scope_off": {"quality_monitor": "org"}}).to_string())).unwrap();
    assert!(h["features"].as_array().unwrap().iter().any(|f| f["id"] == "quality_monitor" && f["level"] == "org"), "{h}");
    assert!(h["nav_hidden"].as_array().unwrap().iter().any(|k| k == "quality"), "{h}");
    let none: Value = serde_json::from_str(&scope_hidden_json(&json!({"scope_off": {}}).to_string())).unwrap();
    assert_eq!(none, json!({"features": [], "nav_hidden": []}));
    // a core row named in the record hides nothing
    let core: Value = serde_json::from_str(&scope_hidden_json(&json!({"scope_off": {"audit_log": "install", "runs_traces": "install"}}).to_string())).unwrap();
    assert_eq!(core["nav_hidden"], json!([]));
}

#[test]
fn state_carries_the_why_words() {
    let s: Value = serde_json::from_str(&fm::state_json(&json!({"shared": true, "scope_off": {"quality_monitor": "org"}}).to_string(), Some("quality_monitor"))).unwrap();
    assert_eq!(s["states"][0]["why"], "Switched off for this organization or workspace.");
}


#[test]
fn department_is_a_rung_between_org_and_workspace() {
    let shared = json!({"shared": true, "override_at": {"quality_monitor": "workspace"}});
    // a department switch off is a narrowing record of kind "department"
    let p = run("quality_monitor", "off", "department", shared.clone(), json!({}));
    assert_eq!(p["ok"], true, "{p}");
    assert_eq!(p["writes"][0]["scope_kind"], "department");
    // it cannot widen what the org narrowed
    let blocked = run("quality_monitor", "on", "department", json!({"shared": true, "override_at": {"quality_monitor": "workspace"}, "scope_off": {"quality_monitor": "org"}}), json!({}));
    assert_eq!(codes(&blocked), ["not_narrowing"], "{blocked}");
    // a workspace under an off department cannot switch back on
    let ws = run("quality_monitor", "on", "workspace", json!({"shared": true, "override_at": {"quality_monitor": "workspace"}, "scope_off": {"quality_monitor": "department"}}), json!({}));
    assert_eq!(codes(&ws), ["not_narrowing"], "{ws}");
    // the highest level wins: department over workspace
    let r: Value = serde_json::from_str(&narrowing_resolve_json(&json!({"rows": [
        {"feature_id": "quality_monitor", "scope_kind": "workspace", "state": "active"},
        {"feature_id": "quality_monitor", "scope_kind": "department", "state": "active"}], "override_at": {"quality_monitor": "workspace"}}).to_string())).unwrap();
    assert_eq!(r["scope_off"]["quality_monitor"], "department");
    // the control schema offers the rung on a shared install only
    let c: Value = serde_json::from_str(&controls_json(&json!({"state": {"shared": true, "override_at": {"quality_monitor": "workspace"}}}).to_string())).unwrap();
    assert!(c["controls"].as_array().unwrap().iter().any(|x| x["scopes"].as_array().unwrap().iter().any(|s| s == "department")));
    let local = run("quality_monitor", "off", "department", json!({"shared": false}), json!({}));
    assert_eq!(codes(&local), ["scope_unavailable"], "{local}");
}

#[test]
fn every_switchable_row_is_set_at_the_organization_and_install_rows_are_locked() {
    let install = ["compression_pipeline", "runs_traces", "system_map", "control_tower", "debug_replay", "token_lifetime", "dashboard_cors",
        "proxy_debug", "modern_ui", "widget_dashboards", "telemetry_export", "connect_apps", "catalog_explorer"];
    for r in fm::rows() {
        assert_eq!(r.set_at, if install.contains(&r.id) { "install" } else { "organization" }, "{}", r.id);
        assert!(["none", "department", "workspace"].contains(&r.suggested_override), "{}", r.id);
    }
    for id in install { assert!(fm::find(id).is_some(), "{id}"); }
    // suggestions are a hint: the department-ish and workspace-ish rows as the owner listed them
    for id in ["judge_governance", "evaluation_judging", "cost_finops", "enforcement_coverage", "safety_overview"] { assert_eq!(fm::find(id).unwrap().suggested_override, "department", "{id}"); }
    for id in ["quality_monitor", "judges_rules", "prompt_clarity_judge", "async_eval_coverage", "shadow_runs", "comparison", "incident_detector", "workspace_settings"] {
        assert_eq!(fm::find(id).unwrap().suggested_override, "workspace", "{id}");
    }
    assert_eq!(fm::find("role_views").unwrap().suggested_override, "none");
    let m: Value = serde_json::from_str(&fm::map_json()).unwrap();
    assert!(m["features"].as_array().unwrap().iter().all(|f| f["set_at"].is_string() && f["suggested_override"].is_string()));
    assert_eq!(m["override_options"].as_array().unwrap().iter().map(|o| o["value"].as_str().unwrap()).collect::<Vec<_>>(), ["none", "department", "workspace"]);
}

#[test]
fn a_lower_level_switch_needs_the_organization_to_allow_overriding() {
    let st = |over: Value| json!({"shared": true, "override_at": over});
    // default none: department and workspace are refused, the organization is not
    assert_eq!(codes(&run("role_views", "off", "workspace", st(json!({})), json!({}))), ["override_not_allowed"]);
    assert_eq!(codes(&run("role_views", "off", "department", st(json!({})), json!({}))), ["override_not_allowed"]);
    assert_eq!(run("role_views", "off", "org", st(json!({})), json!({}))["ok"], true);
    // departments only: department yes, workspace no
    let d = st(json!({"role_views": "department"}));
    let p = run("role_views", "off", "department", d.clone(), json!({}));
    assert_eq!(p["ok"], true, "{p}");
    assert_eq!(p["writes"], json!([{"kind": "scope", "feature_id": "role_views", "scope_kind": "department", "enabled": false}]));
    assert_eq!(codes(&run("role_views", "off", "workspace", d, json!({}))), ["override_not_allowed"]);
    // workspace implies department
    let w = st(json!({"role_views": "workspace"}));
    assert_eq!(run("role_views", "off", "workspace", w.clone(), json!({}))["ok"], true);
    assert_eq!(run("role_views", "off", "department", w, json!({}))["ok"], true);
    // install-locked rows: nothing below the install, whatever override_at says
    let all = st(json!({"modern_ui": "workspace"}));
    for sc in ["org", "department", "workspace"] {
        assert_eq!(codes(&run("modern_ui", "on", sc, all.clone(), json!({}))), ["locked_by_install"], "{sc}");
    }
    assert_eq!(run("modern_ui", "on", "instance", all, json!({}))["ok"], true);
    // a lower level never enables what a higher one switched off
    let p = run("role_views", "on", "workspace", json!({"shared": true, "override_at": {"role_views": "workspace"}, "scope_off": {"role_views": "org"}}), json!({}));
    assert_eq!(codes(&p), ["not_narrowing"], "{p}");
    // controls: scopes follow override_at; set_at and the delegation ride along
    let c: Value = serde_json::from_str(&controls_json(&json!({"state": {"shared": true, "override_at": {"judge_governance": "department"}}}).to_string())).unwrap();
    let get = |id: &str| c["controls"].as_array().unwrap().iter().find(|x| x["id"] == id).unwrap().clone();
    assert_eq!(get("judge_governance")["scopes"], json!(["instance", "org", "department"]));
    assert_eq!(get("judge_governance")["override_at"], "department");
    assert_eq!(get("role_views")["scopes"], json!(["instance", "org"]));
    assert_eq!(get("modern_ui")["scopes"], json!(["instance"]));
    assert_eq!(get("modern_ui")["set_at"], "install");
}

#[test]
fn an_override_row_counts_only_where_the_organization_allows_it() {
    let f = "judge_governance";
    let resolve2 = |rows: Value, over: Value| -> Value { serde_json::from_str(&narrowing_resolve_json(&json!({"rows": rows, "override_at": over}).to_string())).unwrap() };
    // allowed
    assert_eq!(resolve2(json!([row(f, "department", "active")]), json!({f: "department"}))["scope_off"], json!({f: "department"}));
    assert_eq!(resolve2(json!([row(f, "workspace", "active")]), json!({f: "workspace"}))["scope_off"], json!({f: "workspace"}));
    // not allowed: ignored and reported, never narrowing
    let r = resolve2(json!([row(f, "department", "active"), row(f, "workspace", "active")]), json!({}));
    assert_eq!(r["scope_off"], json!({}));
    assert_eq!(r["ignored"].as_array().unwrap().len(), 2);
    let r = resolve2(json!([row(f, "workspace", "active")]), json!({f: "department"}));
    assert_eq!((r["scope_off"].clone(), r["ignored"].as_array().unwrap().len()), (json!({}), 1));
    // an install-locked feature's org and department rows are ignored; its system row counts
    let r = resolve2(json!([row("modern_ui", "org", "active"), row("modern_ui", "department", "active")]), json!({"modern_ui": "workspace"}));
    assert_eq!((r["scope_off"].clone(), r["ignored"].as_array().unwrap().len()), (json!({}), 2));
    assert_eq!(resolve2(json!([row("modern_ui", "system", "active")]), json!({}))["scope_off"], json!({"modern_ui": "install"}));
    // the organization's own row always counts and the highest level still wins
    assert_eq!(resolve2(json!([row(f, "department", "active"), row(f, "org", "active")]), json!({f: "workspace"}))["scope_off"], json!({f: "org"}));
    // a department narrowing switches the state off for the workspaces below it
    let s: Value = serde_json::from_str(&fm::state_json(&json!({"shared": true, "scope_off": {f: "department"}}).to_string(), Some(f))).unwrap();
    assert_eq!((s["states"][0]["enabled"].clone(), s["states"][0]["reason"].clone()), (json!(false), json!("disabled_by_scope")));
}

#[test]
fn overrides_are_listed_with_their_stale_ones_and_the_delegation_has_a_plan() {
    let f = "quality_monitor";
    let rows = json!([{"feature_id": f, "scope_kind": "department", "scope_id": "d1", "state": "active", "decided_by": "ann"},
                      {"feature_id": f, "scope_kind": "workspace", "scope_id": "w1", "state": "active"},
                      {"feature_id": f, "scope_kind": "workspace", "scope_id": "w2", "state": "lifted"}]);
    let o: Value = serde_json::from_str(&overrides_json(&json!({"rows": rows, "override_at": {f: "department"}}).to_string())).unwrap();
    assert_eq!(o["features"][f]["active"].as_array().unwrap().len(), 1);
    assert_eq!(o["features"][f]["active"][0]["decided_by"], "ann");
    assert_eq!(o["features"][f]["stale"][0]["scope_id"], "w1");
    assert_eq!(o["stale_total"], 1);
    // widening restores the stale row (it was never deleted)
    let o: Value = serde_json::from_str(&overrides_json(&json!({"rows": rows, "override_at": {f: "workspace"}}).to_string())).unwrap();
    assert_eq!((o["features"][f]["active"].as_array().unwrap().len(), o["stale_total"].clone()), (2, json!(0)));
    // the delegation plan
    let plan = |id: &str, to: &str, shared: bool, cur: Value| -> Value {
        serde_json::from_str(&override_plan_json(&json!({"id": id, "override_at": to, "state": {"shared": shared, "override_at": cur}}).to_string())).unwrap()
    };
    let p = plan("role_views", "department", true, json!({}));
    assert_eq!((p["ok"].clone(), p["needs_approval"].clone()), (json!(true), json!(false)), "{p}");
    assert_eq!(p["writes"], json!([{"kind": "override", "feature_id": "role_views", "override_at": "department"}]));
    assert_eq!(plan("role_views", "department", true, json!({"role_views": "department"}))["noop"], true);
    assert_eq!(plan("judges_rules", "workspace", true, json!({}))["needs_approval"], true, "a risky feature keeps the second approver for this change too");
    assert_eq!(plan("modern_ui", "department", true, json!({}))["blocks"][0]["code"], "locked_by_install");
    assert_eq!(plan("role_views", "everyone", true, json!({}))["blocks"][0]["code"], "bad_override");
    assert_eq!(plan("role_views", "department", false, json!({}))["blocks"][0]["code"], "scope_unavailable");
    assert_eq!(plan("compression_pipeline", "department", true, json!({}))["ok"], false);
    assert_eq!(plan("nope", "department", true, json!({}))["blocks"][0]["code"], "unknown_feature");
}

#[test]
fn detector_pass_runs_per_workspace_and_skips_where_the_feature_is_off() {
    let pass = |v: Value| -> Value { serde_json::from_str(&detector_pass_json(&v.to_string())).unwrap() };
    // a local install: no workspace rows, the implicit Default one runs
    assert_eq!(pass(json!({"workspaces": []}))["run"], json!(["ws_default"]));
    // two workspaces, one has it switched off at workspace level: only the other runs (a repeated id counts once)
    let p = pass(json!({"workspaces": [{"id": "w1", "scope_off": {}}, {"id": "w2", "scope_off": {"incident_detector": "workspace"}},
                                       {"id": "w1", "scope_off": {}}]}));
    assert_eq!(p["run"], json!(["w1"]), "{p}");
    assert_eq!(p["skipped"][0]["id"], "w2");
    assert_eq!((p["skipped"][0]["level"].clone(), p["skipped"][0]["reason"].clone()), (json!("workspace"), json!("feature_off")));
    // an org-level narrowing skips that workspace; an unrelated narrowing does not
    let p = pass(json!({"workspaces": [{"id": "a", "scope_off": {"incident_detector": "org"}}, {"id": "b", "scope_off": {"quality_monitor": "workspace"}}]}));
    assert_eq!((p["run"].clone(), p["skipped"][0]["level"].clone()), (json!(["b"]), json!("org")));
    // every workspace off: nothing runs and the default is not smuggled in
    let p = pass(json!({"workspaces": [{"id": "a", "scope_off": {"incident_detector": "install"}}]}));
    assert_eq!(p["run"], json!([]));
}

#[test]
fn detector_pass_honours_an_override_only_where_the_org_allows_it() {
    let rows = json!([{"feature_id": "incident_detector", "scope_kind": "workspace", "scope_id": "w2", "state": "active"}]);
    let resolve = |over: Value| -> Value {
        serde_json::from_str::<Value>(&narrowing_resolve_json(&json!({"rows": rows, "override_at": over}).to_string())).unwrap()["scope_off"].clone()
    };
    let pass = |off: Value| -> Value {
        serde_json::from_str(&detector_pass_json(&json!({"workspaces": [{"id": "w1", "scope_off": {}}, {"id": "w2", "scope_off": off}]}).to_string())).unwrap()
    };
    assert_eq!(pass(resolve(json!({"incident_detector": "workspace"})))["run"], json!(["w1"]));
    assert_eq!(pass(resolve(json!({})))["run"], json!(["w1", "w2"]), "not delegated: the workspace row is ignored");
}
