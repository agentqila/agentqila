//! The install lifecycle as a pure state machine: installed -> reviewed -> enabled (per scope) -> disabled -> removed, plus
//! `update` (permission diff) and the instance-wide kill switch. One function, [`decide`], gives the verdict for an action;
//! the host stores the row it names. Risky permissions need a second approver on a shared install (the same
//! separation-of-duties rule as the feature switches: `cc_policy::feature_control::approval_json`). Disabling, killing and
//! removing never need approval and never depend on a flag: an emergency can only turn things OFF.
use crate::manifest::semver;
use crate::perm;
use serde_json::{json, Value};

/// Statuses a record can hold.
pub const STATUSES: &[&str] = &["installed", "reviewed", "enabled", "disabled", "killed", "removed"];

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(Value::as_str).unwrap_or("")
}
fn b(v: &Value, k: &str) -> bool {
    v.get(k).and_then(Value::as_bool).unwrap_or(false)
}

fn refuse(code: &str, words: &str) -> Value {
    json!({"allowed": false, "code": code, "words": words, "needs_approval": false})
}

fn ok(status: &str, scopes: Vec<String>, extra: Value) -> Value {
    let mut v = json!({"allowed": true, "code": "ok", "new_status": status, "enabled_scopes": scopes, "needs_approval": false});
    if let (Some(o), Some(e)) = (v.as_object_mut(), extra.as_object()) {
        for (k, x) in e {
            o.insert(k.clone(), x.clone());
        }
    }
    v
}

/// The integrity and trust gate shared by install, review and enable.
fn gate(v: &Value) -> Option<Value> {
    if !b(v, "hash_ok") || s(v, "signature") == "invalid" {
        return Some(refuse("integrity_failed", "The files or signature do not match the manifest. Nothing is installed or enabled."));
    }
    // `seed_trusted`: the host found the manifest to be a member of the bundled community seed AND the instance setting
    // "trust bundled community seed" is on; that is the one unsigned source a shared install may take without the blanket allow.
    if s(v, "signature") == "unsigned" && b(v, "shared") && !b(v, "allow_unsigned") && !b(v, "seed_trusted") {
        return Some(refuse("unsigned_refused_shared", "Unsigned extensions are refused on a shared install unless an administrator allows them or trusts the bundled community seed."));
    }
    None
}

/// Decide one lifecycle action. Input: `{action, status, enabled_scopes[], kind, risky, shared, flags{extensions, extensions_remote},
/// hash_ok, signature, allow_unsigned, seed_trusted, scope, requester, approver, solo_optin, active_admins, old_permissions[], new_permissions[],
/// old_version, new_version, new_kind}`.
/// Output: `{allowed, code, words, new_status, enabled_scopes, needs_approval, approval?, marker?, diff?}`.
pub fn decide(v: &Value) -> Value {
    let action = s(v, "action");
    let status = s(v, "status");
    let scopes: Vec<String> = v.get("enabled_scopes").and_then(Value::as_array).map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect()).unwrap_or_default();
    let flags = v.get("flags").cloned().unwrap_or(json!({}));
    let ext_on = b(&flags, "extensions");
    let remote_kind = ["connector", "judge", "enrichment"].contains(&s(v, "kind"));
    let turning_on = ["install", "review", "enable", "update"].contains(&action);
    // emergency exits first: never gated
    match action {
        "kill" => {
            return if status == "removed" || status.is_empty() { refuse("not_installed", "Nothing to stop.") } else { ok("killed", vec![], json!({"words": "Stopped everywhere, at once."})) };
        }
        "disable" | "remove" if status.is_empty() || status == "removed" => return refuse("not_installed", "That extension is not installed."),
        "remove" => return ok("removed", vec![], json!({"words": "Removed. Any data it stored is listed for you to delete or export."})),
        "disable" => {
            let scope = s(v, "scope");
            if scopes.is_empty() {
                return refuse("not_enabled", "It is not enabled anywhere.");
            }
            let left: Vec<String> = if scope.is_empty() || scope == "all" { vec![] } else { scopes.iter().filter(|x| x.as_str() != scope).cloned().collect() };
            if left.len() == scopes.len() {
                return refuse("not_enabled_here", "It is not enabled at that scope.");
            }
            return ok(if left.is_empty() { "disabled" } else { "enabled" }, left, json!({}));
        }
        _ => {}
    }
    if turning_on && !ext_on {
        return refuse("feature_off", "Extensions are switched off for this install (feature `extensions`).");
    }
    if remote_kind && matches!(action, "install" | "enable" | "update") && !b(&flags, "extensions_remote") {
        return refuse("remote_feature_off", "Out-of-process extensions are switched off for this install (feature `extensions_remote`).");
    }
    if s(v, "kind") == "wasm" {
        return refuse("tier_not_available", "Sandboxed code extensions are not available in this build.");
    }
    match action {
        "install" => {
            if !status.is_empty() && status != "removed" {
                return refuse("already_installed", "That extension is already installed; update it instead.");
            }
            gate(v).unwrap_or_else(|| ok("installed", vec![], json!({"words": "Installed, not enabled. Review its permissions next."})))
        }
        "review" => match status {
            "installed" | "disabled" | "reviewed" => gate(v).unwrap_or_else(|| ok("reviewed", scopes, json!({"words": "Reviewed. It can now be enabled."}))),
            "killed" => refuse("killed", "It was stopped with the kill switch; lift that first."),
            _ => refuse("bad_state", "Only an installed extension can be reviewed."),
        },
        "unkill" => if status == "killed" { ok("disabled", vec![], json!({"words": "Kill lifted. It stays disabled until you enable it again."})) } else { refuse("not_killed", "It is not stopped.") },
        "enable" => {
            match status {
                "reviewed" | "disabled" | "enabled" => {}
                "installed" => return refuse("not_reviewed", "Review its permissions before enabling it."),
                "killed" => return refuse("killed", "It was stopped with the kill switch; lift that first."),
                _ => return refuse("bad_state", "That extension is not installed."),
            }
            let scope = s(v, "scope");
            if !["instance", "org", "department", "workspace"].contains(&scope) {
                return refuse("bad_scope", "Enable at instance, org, department or workspace.");
            }
            if scope != "instance" && !b(v, "shared") {
                return refuse("scope_unavailable", "Org, department and workspace scopes exist only on a shared install.");
            }
            if let Some(r) = gate(v) {
                return r;
            }
            let ap: Value = serde_json::from_str(&cc_policy::feature_control::approval_json(
                &json!({"needs_approval": b(v, "risky"), "shared": b(v, "shared"), "requester": s(v, "requester"), "approver": s(v, "approver"),
                        "solo_optin": b(v, "solo_optin"), "active_admins": v.get("active_admins").and_then(Value::as_u64).unwrap_or(0)}).to_string())).unwrap_or(Value::Null);
            if !ap.get("allowed").and_then(Value::as_bool).unwrap_or(false) {
                let code = ap.get("code").and_then(Value::as_str).unwrap_or("approval_failed");
                let mut r = refuse(code, match code {
                    "pending" => "This extension asks for risky permissions: a second administrator must approve before it is enabled.",
                    "self_approval" => "You cannot approve your own request; ask another administrator.",
                    _ => "Approval is required.",
                });
                r["needs_approval"] = json!(true);
                r["approval"] = ap;
                return r;
            }
            let mut sc = scopes;
            if !sc.iter().any(|x| x == scope) {
                sc.push(scope.to_string());
            }
            ok("enabled", sc, json!({"approval": ap, "marker": ap.get("marker").cloned().unwrap_or(json!("")), "needs_approval": b(v, "risky")}))
        }
        "update" => {
            if status.is_empty() || status == "removed" {
                return refuse("not_installed", "That extension is not installed.");
            }
            if !s(v, "new_kind").is_empty() && s(v, "new_kind") != s(v, "kind") {
                return refuse("kind_changed", "An update cannot change the kind of extension.");
            }
            match (semver(s(v, "old_version")), semver(s(v, "new_version"))) {
                (Some(o), Some(n)) if n > o => {}
                _ => return refuse("version_not_newer", "An update must have a higher version."),
            }
            if let Some(r) = gate(v) {
                return r;
            }
            let strs = |k: &str| v.get(k).and_then(Value::as_array).map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect::<Vec<_>>()).unwrap_or_default();
            let diff = perm::diff_value(&strs("old_permissions"), &strs("new_permissions"));
            if diff["widened"].as_bool().unwrap_or(false) {
                ok("installed", vec![], json!({"diff": diff, "needs_approval": diff["needs_approval"], "words": "The update asks for more permissions. It is switched off until you review the difference."}))
            } else {
                ok(if status == "killed" { "killed" } else { status }, scopes, json!({"diff": diff, "words": "No new permissions: it keeps its state."}))
            }
        }
        _ => refuse("unknown_action", "Unknown action."),
    }
}
