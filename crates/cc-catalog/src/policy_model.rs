//! The policy model behind the Context catalog Policy tab: the plain-words "Rule" of each setting, the lock model
//! (mandatory, or overridable down to one level) and policy exceptions (request, approve, deny, revoke, expire).
//!
//! No I/O: the host reads locks, exceptions and the clock and passes them in; every decision is returned as JSON
//! with a stable reason code and a sentence for people. A lock is set on a node (`org_`, `cat_` or `ns_`) for one
//! setting key. The most restrictive lock on the path from an asset up to the organization applies.
use serde::Deserialize;
use serde_json::{json, Value};

/// The settings a lock or an exception can name (the governance fields of an asset).
pub const KEYS: [&str; 5] = [
    "governance_status",
    "environment",
    "risk_class",
    "visibility",
    "owner",
];

/// The longest reason text of an exception request.
pub const MAX_REASON: usize = 500;
/// The longest time an exception may run (days).
pub const MAX_EXCEPTION_DAYS: i64 = 365;
const DAY_S: i64 = 86_400;

/// Levels from the top; a lower number is a higher level.
const LEVELS: [&str; 4] = ["org", "catalog", "namespace", "asset"];

fn rank(level: &str) -> Option<usize> {
    LEVELS.iter().position(|l| *l == level)
}

/// The level word of a node id prefix (`org_`, `cat_`, `ns_`).
pub fn node_level(id: &str) -> Option<&'static str> {
    crate::scope::kind_of(id).map(|k| match k {
        crate::scope::Kind::Org => "org",
        crate::scope::Kind::Catalog => "catalog",
        crate::scope::Kind::Namespace => "namespace",
    })
}

/// The label of a setting key.
pub fn key_label(key: &str) -> &'static str {
    match key {
        "governance_status" => "Approval",
        "environment" => "Environment",
        "risk_class" => "Classification (risk class)",
        "visibility" => "Visibility",
        "owner" => "Owner",
        "access" => "Your access",
        _ => "Setting",
    }
}

/// The values a setting may be set to when it is a fixed set (a dropdown in a client); `None` for free text (the owner).
/// The approval can be set to `approved` or `quarantined` only (the other two states are not settable).
pub fn key_options(key: &str) -> Option<&'static [&'static str]> {
    match key {
        "governance_status" => Some(&["approved", "quarantined"]),
        "environment" => Some(&["dev", "staging", "prod", "*"]),
        "risk_class" => Some(&["low", "medium", "high"]),
        "visibility" => Some(&["listed", "hidden"]),
        _ => None,
    }
}

/// The "Rule" sentence of one setting and its value: what the value means for the asset, in plain words. `value` is
/// `None` when it is not set (or not readable).
pub fn rule_text(key: &str, value: Option<&str>) -> String {
    let v = value.map(str::trim).filter(|s| !s.is_empty());
    match (key, v) {
        ("governance_status", Some("approved")) => "Approved: agents may call it.".into(),
        ("governance_status", Some("pending")) => {
            "Pending review: calls are refused until a reviewer approves it.".into()
        }
        ("governance_status", Some("quarantined")) => {
            "Quarantined: the gate withholds it, so agents cannot call it.".into()
        }
        ("governance_status", Some("legacy_allowed")) => {
            "Allowed as legacy: it was in use before governance existed, so calls pass until it is reviewed."
                .into()
        }
        ("governance_status", Some(o)) => format!("Approval state \"{o}\"."),
        ("governance_status", None) => "No approval state is recorded for this asset.".into(),
        ("environment", Some("*")) => "Callable from every environment.".into(),
        ("environment", Some(e)) => format!("Callable only from the {e} environment."),
        ("environment", None) => "No environment is set, so no environment restriction applies.".into(),
        ("risk_class", Some("low")) => "Low risk: no extra review is required.".into(),
        ("risk_class", Some("medium")) => "Medium risk: review its use before widening access.".into(),
        ("risk_class", Some("high")) => "High risk: treat every use as needing a reviewer.".into(),
        ("risk_class", Some(o)) => format!("Risk class \"{o}\"."),
        ("risk_class", None) => {
            "Not classified: it is treated as high risk until someone classifies it.".into()
        }
        ("visibility", Some("listed")) => "Listed: shown in catalog search and browse.".into(),
        ("visibility", Some("hidden")) => {
            "Hidden: left out of search and browse for readers who do not manage its schema. Calls are unaffected."
                .into()
        }
        ("visibility", Some(o)) => format!("Visibility \"{o}\"."),
        ("visibility", None) => "No visibility is recorded for this asset.".into(),
        ("owner", Some(o)) => format!("{o} is accountable for it."),
        ("owner", None) => "Nobody is accountable for it yet: name an owner.".into(),
        ("access", Some("browse")) => "You can see that it exists and its name, nothing more.".into(),
        ("access", Some("read")) => "You can read it and its usage.".into(),
        ("access", Some("content")) => "You can read it, its usage and its stored content.".into(),
        ("access", Some("manage")) => "You can change its settings and who else can use it.".into(),
        ("access", Some(o)) => format!("Your access is \"{o}\"."),
        ("access", None) => "Your access to it could not be read.".into(),
        _ => String::new(),
    }
}

/// One lock as the host stores it: set on `node_id` for setting `key`.
#[derive(Debug, Clone, Deserialize)]
pub struct Lock {
    /// The setting.
    pub key: String,
    /// The node the lock is set on.
    pub node_id: String,
    /// `true`: no level below may change the setting.
    #[serde(default)]
    pub mandatory: bool,
    /// The lowest level that may override it (`catalog`, `namespace` or `asset`); `None` when mandatory.
    #[serde(default)]
    pub overridable_to: Option<String>,
    /// The node's name, for the sentence (optional).
    #[serde(default)]
    pub node_name: Option<String>,
}

/// Validate a lock to set: a known key, a node id, and exactly one of `mandatory` or an `overridable_to` level that
/// is strictly below the node's own level.
pub fn lock_validate(
    key: &str,
    node_id: &str,
    mandatory: bool,
    overridable_to: Option<&str>,
) -> Result<(), &'static str> {
    if !KEYS.contains(&key) {
        return Err("invalid_key");
    }
    let Some(level) = node_level(node_id) else {
        return Err("invalid_node");
    };
    match (mandatory, overridable_to) {
        (true, None) => Ok(()),
        (true, Some(_)) => Err("mandatory_has_no_override_level"),
        (false, None) => Err("lock_needs_mode"),
        (false, Some(o)) => match (rank(o), rank(level)) {
            (Some(ro), Some(rn)) if ro > rn => Ok(()),
            (Some(_), Some(_)) => Err("override_level_not_below_node"),
            _ => Err("invalid_override_level"),
        },
    }
}

fn level_word(level: &str) -> &'static str {
    match level {
        "org" => "organization",
        "catalog" => "catalog",
        "namespace" => "namespace",
        _ => "asset",
    }
}

/// The sentence of an applied lock.
fn lock_sentence(l: &Lock) -> String {
    let at = match (&l.node_name, node_level(&l.node_id)) {
        (Some(n), Some(lv)) => format!("the {} {}", level_word(lv), n),
        (None, Some(lv)) => format!("the {}", level_word(lv)),
        _ => "a higher level".to_string(),
    };
    if l.mandatory {
        format!("Locked by {at}: it cannot be changed below.")
    } else {
        let to = l.overridable_to.as_deref().unwrap_or("asset");
        format!(
            "Set by {at}: it may be overridden down to the {}.",
            level_word(to)
        )
    }
}

/// The lock that applies to `key` from the locks on an asset's path (any order): the most restrictive one. A mandatory
/// lock beats an overridable one (the topmost mandatory is named); among overridable locks the one that stops
/// overriding earliest (the shallowest `overridable_to`) wins. `{"state": "none"}` when nothing locks it.
pub fn resolve_lock(key: &str, locks: &[Lock]) -> Value {
    let mine: Vec<&Lock> = locks.iter().filter(|l| l.key == key).collect();
    let height = |l: &&Lock| node_level(&l.node_id).and_then(rank).unwrap_or(9);
    let pick = mine
        .iter()
        .filter(|l| l.mandatory)
        .min_by_key(|l| height(l))
        .or_else(|| {
            mine.iter().min_by_key(|l| {
                l.overridable_to
                    .as_deref()
                    .and_then(rank)
                    .unwrap_or(9)
            })
        });
    match pick {
        None => json!({"state": "none", "mandatory": false, "overridable_to": null,
                       "text": "No lock: it may be changed on the asset itself."}),
        Some(l) => json!({"state": "set", "mandatory": l.mandatory, "overridable_to": l.overridable_to,
                          "node": l.node_id, "node_name": l.node_name,
                          "level": node_level(&l.node_id), "text": lock_sentence(l)}),
    }
}

/// May the asset's own `key` be changed? Not when a mandatory lock applies, nor when an overridable lock stops short
/// of the asset, unless an approved exception covers the key (`exception_active`).
pub fn edit_check(key: &str, locks: &[Lock], exception_active: bool) -> Value {
    if !KEYS.contains(&key) {
        return json!({"allowed": false, "reason": "invalid_key"});
    }
    let l = resolve_lock(key, locks);
    let blocked = match l["state"].as_str() {
        Some("set") => {
            l["mandatory"] == json!(true) || l["overridable_to"].as_str() != Some("asset")
        }
        _ => false,
    };
    if blocked && !exception_active {
        return json!({"allowed": false, "reason": "policy_locked", "lock": l,
                      "text": format!("{} Ask for an exception to change it here.", l["text"].as_str().unwrap_or(""))});
    }
    json!({"allowed": true, "reason": if blocked { "exception" } else { "no_lock" }, "lock": l})
}

/// One exception request to validate.
#[derive(Debug, Clone, Deserialize)]
pub struct ExceptionRequest {
    /// The setting the exception is for.
    pub key: String,
    /// Why (required, at most [`MAX_REASON`] characters).
    #[serde(default)]
    pub reason: String,
    /// When it ends (epoch seconds); required.
    #[serde(default)]
    pub expires_s: Option<i64>,
    /// The current time (epoch seconds).
    #[serde(default)]
    pub now_s: i64,
}

/// Validate a new exception request. Returns the trimmed reason on success.
pub fn exception_validate(r: &ExceptionRequest) -> Result<String, &'static str> {
    if !KEYS.contains(&r.key.as_str()) {
        return Err("invalid_key");
    }
    let reason = r.reason.trim();
    if reason.is_empty() {
        return Err("reason_required");
    }
    if reason.chars().count() > MAX_REASON {
        return Err("reason_too_long");
    }
    let Some(exp) = r.expires_s else {
        return Err("expires_required");
    };
    if exp <= r.now_s {
        return Err("expires_in_past");
    }
    if exp - r.now_s > MAX_EXCEPTION_DAYS * DAY_S {
        return Err("expires_too_far");
    }
    Ok(reason.to_string())
}

/// The effective state of a stored exception: an approved one past its end is `expired`.
pub fn exception_state(status: &str, expires_s: i64, now_s: i64) -> &'static str {
    match status {
        "pending" if expires_s <= now_s => "expired",
        "pending" => "pending",
        "approved" if expires_s <= now_s => "expired",
        "approved" => "approved",
        "denied" => "denied",
        "revoked" => "revoked",
        _ => "unknown",
    }
}

/// The sentence of a refusal code (people-readable).
pub fn refusal_text(code: &str) -> &'static str {
    match code {
        "invalid_key" => "That is not a setting an exception can name.",
        "invalid_node" => "That is not a node of the catalog.",
        "reason_required" => "Say why the exception is needed.",
        "reason_too_long" => "The reason is too long (500 characters at most).",
        "expires_required" => "Say when the exception ends.",
        "expires_in_past" => "The end of the exception must be in the future.",
        "expires_too_far" => "An exception can run for 365 days at most.",
        "not_pending" => "Only a pending request can be approved or denied.",
        "not_approved" => "Only an approved exception can be revoked.",
        "expired" => "This request has already expired.",
        "self_approval" => "You cannot decide your own request.",
        "invalid_action" => "The action must be approve, deny or revoke.",
        "mandatory_has_no_override_level" => "A mandatory lock has no override level.",
        "lock_needs_mode" => "Choose mandatory, or the level it may be overridden to.",
        "override_level_not_below_node" => "The override level must be below the node the lock is on.",
        "invalid_override_level" => "The override level must be catalog, namespace or asset.",
        _ => "Refused.",
    }
}

/// Decide a state change of a stored exception. `action` is `approve`, `deny` or `revoke`; `allow_self` lets the
/// requester decide their own request (a single-user install has nobody else). Returns the new status.
pub fn exception_decide(
    status: &str,
    expires_s: i64,
    now_s: i64,
    action: &str,
    requester: &str,
    actor: &str,
    allow_self: bool,
) -> Result<&'static str, &'static str> {
    match action {
        "approve" | "deny" => {
            let state = exception_state(status, expires_s, now_s);
            if state == "expired" {
                return Err("expired");
            }
            if state != "pending" {
                return Err("not_pending");
            }
            if !allow_self && requester == actor {
                return Err("self_approval");
            }
            Ok(if action == "approve" {
                "approved"
            } else {
                "denied"
            })
        }
        "revoke" => {
            if exception_state(status, expires_s, now_s) == "approved" {
                Ok("revoked")
            } else {
                Err("not_approved")
            }
        }
        _ => Err("invalid_action"),
    }
}

/// JSON ops: `lock_validate`, `lock_check`, `exception_validate`, `exception_decide`, `exceptions_view`.
pub fn handle(v: &Value) -> Value {
    let s = |k: &str| v.get(k).and_then(Value::as_str).unwrap_or("");
    let n = |k: &str| v.get(k).and_then(Value::as_i64).unwrap_or(0);
    let refuse = |code: &str| json!({"ok": true, "allowed": false, "reason": code, "text": refusal_text(code)});
    match s("op") {
        "lock_validate" => match lock_validate(
            s("key"),
            s("node_id"),
            v.get("mandatory").and_then(Value::as_bool).unwrap_or(false),
            v.get("overridable_to").and_then(Value::as_str),
        ) {
            Ok(()) => json!({"ok": true, "allowed": true}),
            Err(c) => refuse(c),
        },
        "lock_check" => {
            let locks: Vec<Lock> = serde_json::from_value(v.get("locks").cloned().unwrap_or(json!([])))
                .unwrap_or_default();
            let mut out = edit_check(
                s("key"),
                &locks,
                v.get("exception_active").and_then(Value::as_bool).unwrap_or(false),
            );
            out["ok"] = json!(true);
            out
        }
        "exception_validate" => {
            let r = ExceptionRequest {
                key: s("key").to_string(),
                reason: s("reason").to_string(),
                expires_s: v.get("expires_s").and_then(Value::as_i64),
                now_s: n("now_s"),
            };
            match exception_validate(&r) {
                Ok(reason) => json!({"ok": true, "allowed": true, "reason_text": reason}),
                Err(c) => refuse(c),
            }
        }
        "exception_decide" => match exception_decide(
            s("status"),
            n("expires_s"),
            n("now_s"),
            s("action"),
            s("requester"),
            s("actor"),
            v.get("allow_self").and_then(Value::as_bool).unwrap_or(false),
        ) {
            Ok(st) => json!({"ok": true, "allowed": true, "status": st}),
            Err(c) => refuse(c),
        },
        "keys" => json!({"ok": true,
            "keys": KEYS.iter().map(|k| json!({"key": k, "label": key_label(k), "options": key_options(k)})).collect::<Vec<_>>(),
            "levels": [{"level": "catalog", "label": "Catalog"}, {"level": "namespace", "label": "Namespace"}, {"level": "asset", "label": "Asset"}]}),
        "exceptions_view" => {
            let now = n("now_s");
            let rows: Vec<Value> = v
                .get("rows")
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .map(|r| {
                            let exp = r.get("expires_s").and_then(Value::as_i64).unwrap_or(0);
                            let st = r.get("status").and_then(Value::as_str).unwrap_or("");
                            let state = exception_state(st, exp, now);
                            let mut o = r.clone();
                            o["state"] = json!(state);
                            o["label"] = json!(key_label(
                                r.get("key").and_then(Value::as_str).unwrap_or("")
                            ));
                            o["days_left"] = if state == "approved" || state == "pending" {
                                json!(((exp - now) + DAY_S - 1) / DAY_S)
                            } else {
                                Value::Null
                            };
                            o
                        })
                        .collect()
                })
                .unwrap_or_default();
            json!({"ok": true, "rows": rows})
        }
        _ => json!({"ok": false, "error": "unknown_op"}),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lock(key: &str, node: &str, mandatory: bool, to: Option<&str>) -> Lock {
        Lock {
            key: key.into(),
            node_id: node.into(),
            mandatory,
            overridable_to: to.map(String::from),
            node_name: None,
        }
    }

    #[test]
    fn rule_text_words_each_known_value_and_the_unset_case() {
        assert!(rule_text("governance_status", Some("quarantined")).contains("withholds"));
        assert!(rule_text("governance_status", Some("pending")).contains("refused"));
        assert_eq!(
            rule_text("owner", Some("ana")),
            "ana is accountable for it."
        );
        assert!(rule_text("owner", None).contains("Nobody"));
        assert!(rule_text("risk_class", None).contains("high risk"));
        assert!(rule_text("environment", Some("prod")).contains("prod"));
        assert!(rule_text("environment", Some("*")).contains("every"));
        assert!(rule_text("visibility", Some("hidden")).contains("Calls are unaffected"));
        assert!(rule_text("access", Some("manage")).contains("change its settings"));
        assert_eq!(rule_text("owner", Some("  ")), rule_text("owner", None));
    }

    #[test]
    fn lock_validate_needs_one_mode_and_a_level_below_the_node() {
        assert_eq!(lock_validate("owner", "org_default", true, None), Ok(()));
        assert_eq!(
            lock_validate("owner", "cat_a", false, Some("namespace")),
            Ok(())
        );
        assert_eq!(
            lock_validate("owner", "cat_a", false, Some("catalog")),
            Err("override_level_not_below_node")
        );
        assert_eq!(
            lock_validate("owner", "ns_a", false, Some("asset")),
            Ok(())
        );
        assert_eq!(
            lock_validate("owner", "ns_a", true, Some("asset")),
            Err("mandatory_has_no_override_level")
        );
        assert_eq!(
            lock_validate("owner", "ns_a", false, None),
            Err("lock_needs_mode")
        );
        assert_eq!(
            lock_validate("nope", "ns_a", true, None),
            Err("invalid_key")
        );
        assert_eq!(
            lock_validate("owner", "zzz", true, None),
            Err("invalid_node")
        );
        assert_eq!(
            lock_validate("owner", "org_default", false, Some("org")),
            Err("override_level_not_below_node")
        );
        assert_eq!(
            lock_validate("owner", "org_default", false, Some("galaxy")),
            Err("invalid_override_level")
        );
    }

    #[test]
    fn resolve_lock_picks_the_most_restrictive() {
        assert_eq!(resolve_lock("owner", &[])["state"], "none");
        let locks = vec![
            lock("owner", "org_default", false, Some("asset")),
            lock("owner", "cat_a", false, Some("namespace")),
            lock("risk_class", "ns_a", true, None),
        ];
        let r = resolve_lock("owner", &locks);
        assert_eq!(r["overridable_to"], "namespace");
        assert_eq!(r["node"], "cat_a");
        let m = resolve_lock(
            "owner",
            &[
                lock("owner", "cat_a", false, Some("namespace")),
                lock("owner", "ns_a", true, None),
            ],
        );
        assert_eq!(m["mandatory"], true);
        assert_eq!(m["node"], "ns_a");
        assert_eq!(resolve_lock("environment", &locks)["state"], "none");
    }

    #[test]
    fn edit_check_refuses_locked_settings_unless_an_exception_covers_them() {
        let mand = [lock("owner", "org_default", true, None)];
        let out = edit_check("owner", &mand, false);
        assert_eq!(out["allowed"], false);
        assert_eq!(out["reason"], "policy_locked");
        assert_eq!(edit_check("owner", &mand, true)["reason"], "exception");
        let to_ns = [lock("owner", "cat_a", false, Some("namespace"))];
        assert_eq!(edit_check("owner", &to_ns, false)["allowed"], false);
        let to_asset = [lock("owner", "cat_a", false, Some("asset"))];
        assert_eq!(edit_check("owner", &to_asset, false)["allowed"], true);
        assert_eq!(edit_check("owner", &[], false)["reason"], "no_lock");
        assert_eq!(edit_check("bogus", &[], false)["reason"], "invalid_key");
    }

    #[test]
    fn exception_validate_checks_key_reason_and_end() {
        let ok = ExceptionRequest {
            key: "owner".into(),
            reason: " need it ".into(),
            expires_s: Some(1000 + 86_400),
            now_s: 1000,
        };
        assert_eq!(exception_validate(&ok).unwrap(), "need it");
        let with = |f: &dyn Fn(&mut ExceptionRequest)| {
            let mut r = ok.clone();
            f(&mut r);
            exception_validate(&r)
        };
        assert_eq!(with(&|r| r.key = "x".into()), Err("invalid_key"));
        assert_eq!(with(&|r| r.reason = "  ".into()), Err("reason_required"));
        assert_eq!(
            with(&|r| r.reason = "x".repeat(501)),
            Err("reason_too_long")
        );
        assert_eq!(with(&|r| r.expires_s = None), Err("expires_required"));
        assert_eq!(with(&|r| r.expires_s = Some(1000)), Err("expires_in_past"));
        assert_eq!(
            with(&|r| r.expires_s = Some(1000 + 366 * 86_400)),
            Err("expires_too_far")
        );
    }

    #[test]
    fn exception_decide_walks_the_state_machine() {
        let d = |st, exp, act, who| exception_decide(st, exp, 100, act, "ana", who, false);
        assert_eq!(d("pending", 200, "approve", "bob"), Ok("approved"));
        assert_eq!(d("pending", 200, "deny", "bob"), Ok("denied"));
        assert_eq!(d("pending", 200, "approve", "ana"), Err("self_approval"));
        assert_eq!(
            exception_decide("pending", 200, 100, "approve", "ana", "ana", true),
            Ok("approved")
        );
        assert_eq!(d("pending", 100, "approve", "bob"), Err("expired"));
        assert_eq!(d("approved", 200, "approve", "bob"), Err("not_pending"));
        assert_eq!(d("denied", 200, "deny", "bob"), Err("not_pending"));
        assert_eq!(d("approved", 200, "revoke", "bob"), Ok("revoked"));
        assert_eq!(d("approved", 50, "revoke", "bob"), Err("not_approved"));
        assert_eq!(d("pending", 200, "revoke", "bob"), Err("not_approved"));
        assert_eq!(d("pending", 200, "x", "bob"), Err("invalid_action"));
    }

    #[test]
    fn exceptions_view_adds_state_and_days_left() {
        let out = handle(&json!({"op": "exceptions_view", "now_s": 0, "rows": [
            {"id": "a", "key": "owner", "status": "approved", "expires_s": 86_400 * 3 - 1},
            {"id": "b", "key": "owner", "status": "approved", "expires_s": 0},
            {"id": "c", "key": "owner", "status": "denied", "expires_s": 500}]}));
        let rows = out["rows"].as_array().unwrap();
        assert_eq!(rows[0]["state"], "approved");
        assert_eq!(rows[0]["days_left"], 3);
        assert_eq!(rows[1]["state"], "expired");
        assert!(rows[1]["days_left"].is_null());
        assert_eq!(rows[2]["state"], "denied");
        assert_eq!(rows[0]["label"], "Owner");
    }

    #[test]
    fn fixed_sets_have_options_and_the_owner_is_free_text() {
        assert_eq!(key_options("risk_class"), Some(&["low", "medium", "high"][..]));
        assert_eq!(key_options("governance_status"), Some(&["approved", "quarantined"][..]));
        assert!(key_options("owner").is_none());
        assert!(key_options("access").is_none());
        assert!(handle(&json!({"op": "keys"}))["keys"][4]["options"].is_null());
    }

    #[test]
    fn keys_lists_each_lockable_setting_with_its_label() {
        let out = handle(&json!({"op": "keys"}));
        assert_eq!(out["keys"].as_array().unwrap().len(), 5);
        assert_eq!(out["keys"][0]["label"], "Approval");
        assert_eq!(out["levels"][2]["level"], "asset");
    }

    #[test]
    fn handle_answers_refusals_with_a_sentence() {
        let out = handle(
            &json!({"op": "lock_validate", "key": "owner", "node_id": "ns_a", "mandatory": false}),
        );
        assert_eq!(out["allowed"], false);
        assert_eq!(out["reason"], "lock_needs_mode");
        assert!(out["text"].as_str().unwrap().contains("mandatory"));
        assert_eq!(handle(&json!({"op": "zzz"}))["ok"], false);
    }
}
