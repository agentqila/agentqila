//! Access review campaigns (access plan, phase E): "who has access that nobody has reviewed?". The host reads rows and
//! sends the facts; every decision is here. JSON in, JSON out through [`handle`] (reached by
//! `effective_access::handle` for the `review_*` ops):
//!
//! - `review_visible`: `{actor, reviews: [{id, scope_kind, scope_id, department_id}]}` -> `{visible: [id]}`: the
//!   campaigns whose owner scope the actor administers.
//! - `review_create`: `{actor, scope: {kind, id, department_id}, name, rows}` -> `{allowed, reason?, items}`: the actor
//!   must administer the scope; `rows` are the per-person, per-node rows of `effective_access` (`principal`,
//!   `node_kind`, `node_id`, `parent`, `role`, `source`, `granted_on`); the answer is the snapshot to store: the rows
//!   inside the scope that are assignments, not derived (see [`snapshot_item`]).
//! - `review_decide`: `{actor, review: {scope_kind, scope_id, department_id, status}, item: {principal}, decision}`:
//!   `keep` or `remove`, by the scope's admin, never on the actor's own access, never after close.
//! - `review_close`: `{actor, review, items: [{id, decision}]}` -> `{allowed, reason?, counts, pending}`: pending items
//!   stay pending and are reported.
//! - `review_apply`: `{actor, review, items}` -> `{allowed, reason?, revocations, needs_idp_change, not_removable,
//!   skipped}`: for a closed review's `remove` items that are not applied yet, what the host may revoke (hand-made
//!   assignments only), what must change in the identity provider (the group is named) and what cannot be removed here.
//!
//! The owner scope's admin: an org admin for any scope, the department admin (a delegation) for the department and its
//! workspaces, the workspace admin for the workspace.
use serde::Deserialize;
use serde_json::{json, Value};

/// Most items one review may hold; a larger scope must be split (a partial review would mislead).
pub const MAX_ITEMS: usize = 20000;
/// Longest campaign name.
pub const MAX_NAME: usize = 120;

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Actor {
    #[serde(default)]
    sub: String,
    #[serde(default)]
    org_admin: bool,
    #[serde(default)]
    department_admin: Vec<String>,
    #[serde(default)]
    workspace_admin: Vec<String>,
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Scope {
    kind: String,
    #[serde(default)]
    id: String,
    #[serde(default)]
    department_id: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct ReviewRef {
    #[serde(default)]
    id: String,
    scope_kind: String,
    #[serde(default)]
    scope_id: String,
    #[serde(default)]
    department_id: String,
    #[serde(default)]
    status: String,
}

impl ReviewRef {
    fn scope(&self) -> Scope {
        Scope { kind: self.scope_kind.clone(), id: self.scope_id.clone(), department_id: self.department_id.clone() }
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Row {
    principal: String,
    node_kind: String,
    node_id: String,
    #[serde(default)]
    parent: String,
    #[serde(default)]
    role: String,
    #[serde(default)]
    source: String,
    #[serde(default)]
    granted_on: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct ItemIn {
    #[serde(default)]
    id: String,
    #[serde(default)]
    principal: String,
    #[serde(default)]
    node_kind: String,
    #[serde(default)]
    node_id: String,
    #[serde(default)]
    role: String,
    #[serde(default)]
    source: String,
    #[serde(default)]
    decision: String,
    #[serde(default)]
    applied: bool,
}

/// Whether `actor` administers `scope`: the reason when not.
fn authority(actor: &Actor, scope: &Scope) -> Result<(), &'static str> {
    if actor.org_admin {
        return Ok(());
    }
    let ok = match scope.kind.as_str() {
        "department" => actor.department_admin.iter().any(|d| d == &scope.id),
        "workspace" => {
            actor.workspace_admin.iter().any(|w| w == &scope.id)
                || (!scope.department_id.is_empty() && actor.department_admin.iter().any(|d| d == &scope.department_id))
        }
        _ => false,
    };
    if ok { Ok(()) } else { Err("not_scope_admin") }
}

fn scope_valid(s: &Scope) -> bool {
    matches!(s.kind.as_str(), "org" | "department" | "workspace") && !s.id.is_empty()
}

/// The stored assignment behind a row, or `None` when the row only follows from another (an org admin reaches every
/// node, a department admin its workspaces, a role on the org reaches the namespaces): reviewing the source row
/// reviews them all.
fn snapshot_item(r: &Row, scope: &Scope) -> Option<Value> {
    let inside = match (scope.kind.as_str(), r.node_kind.as_str()) {
        ("org", "org" | "department" | "workspace") => true,
        ("org", "namespace") => r.granted_on.is_some() || r.source.starts_with("custom:"),
        ("department", "department") => r.node_id == scope.id,
        ("department", "workspace") => r.parent == scope.id,
        ("workspace", "workspace") => r.node_id == scope.id,
        _ => false,
    };
    if !inside || r.role.is_empty() {
        return None;
    }
    let derived = r.source == "org-admin" || r.source == "local-mode" || (r.node_kind == "workspace" && r.role == "department_admin");
    if derived {
        return None;
    }
    Some(json!({"principal": r.principal, "node_kind": r.node_kind, "node_id": r.node_id, "role": r.role, "source": r.source}))
}

fn create(v: Value) -> Value {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct In {
        actor: Actor,
        scope: Scope,
        #[serde(default)]
        name: String,
        #[serde(default)]
        rows: Vec<Row>,
    }
    let Ok(x) = serde_json::from_value::<In>(v) else { return json!({"ok": false, "error": "invalid_request"}) };
    if !scope_valid(&x.scope) {
        return json!({"ok": true, "allowed": false, "reason": "invalid_scope"});
    }
    let name = x.name.trim();
    if name.is_empty() || name.chars().count() > MAX_NAME || name.chars().any(char::is_control) {
        return json!({"ok": true, "allowed": false, "reason": "invalid_name"});
    }
    if let Err(why) = authority(&x.actor, &x.scope) {
        return json!({"ok": true, "allowed": false, "reason": why});
    }
    let mut items: Vec<Value> = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for r in &x.rows {
        if let Some(it) = snapshot_item(r, &x.scope) {
            if seen.insert((r.principal.clone(), r.node_kind.clone(), r.node_id.clone())) {
                items.push(it);
            }
        }
    }
    json!({"ok": true, "allowed": true, "name": name, "items": items})
}

fn visible(v: Value) -> Value {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct In {
        actor: Actor,
        reviews: Vec<ReviewRef>,
    }
    let Ok(x) = serde_json::from_value::<In>(v) else { return json!({"ok": false, "error": "invalid_request"}) };
    let ids: Vec<&str> = x.reviews.iter().filter(|r| authority(&x.actor, &r.scope()).is_ok()).map(|r| r.id.as_str()).collect();
    json!({"ok": true, "visible": ids})
}

fn decide(v: Value) -> Value {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Item {
        principal: String,
    }
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct In {
        actor: Actor,
        review: ReviewRef,
        item: Item,
        decision: String,
    }
    let Ok(x) = serde_json::from_value::<In>(v) else { return json!({"ok": false, "error": "invalid_request"}) };
    let refuse = |why: &str| json!({"ok": true, "allowed": false, "reason": why});
    if let Err(why) = authority(&x.actor, &x.review.scope()) {
        return refuse(why);
    }
    if x.review.status != "open" {
        return refuse("review_closed");
    }
    if !matches!(x.decision.as_str(), "keep" | "remove") {
        return refuse("invalid_decision");
    }
    if !x.actor.sub.is_empty() && x.item.principal == x.actor.sub {
        return refuse("own_access");
    }
    json!({"ok": true, "allowed": true})
}

fn counts(items: &[ItemIn]) -> (Value, Vec<String>) {
    let (mut p, mut k, mut r) = (0, 0, 0);
    let mut pending = Vec::new();
    for i in items {
        match i.decision.as_str() {
            "keep" => k += 1,
            "remove" => r += 1,
            _ => {
                p += 1;
                pending.push(i.id.clone());
            }
        }
    }
    (json!({"pending": p, "keep": k, "remove": r, "total": items.len()}), pending)
}

fn close(v: Value) -> Value {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct In {
        actor: Actor,
        review: ReviewRef,
        #[serde(default)]
        items: Vec<ItemIn>,
    }
    let Ok(x) = serde_json::from_value::<In>(v) else { return json!({"ok": false, "error": "invalid_request"}) };
    if let Err(why) = authority(&x.actor, &x.review.scope()) {
        return json!({"ok": true, "allowed": false, "reason": why});
    }
    if x.review.status != "open" {
        return json!({"ok": true, "allowed": false, "reason": "review_closed"});
    }
    let (c, pending) = counts(&x.items);
    json!({"ok": true, "allowed": true, "counts": c, "pending": pending})
}

/// What removing one item means: a revocation the host may perform, a change the identity provider owns, or nothing
/// the host may do here.
enum Plan {
    Revoke(&'static str),
    Idp(String),
    No(&'static str),
}

fn classify(i: &ItemIn) -> Plan {
    let s = i.source.as_str();
    if let Some(group) = s.strip_prefix("group:") {
        return Plan::Idp(group.to_string());
    }
    if s == "org-admin" {
        return Plan::Idp(String::new());
    }
    if s.starts_with("custom:") {
        return Plan::Revoke("custom_role");
    }
    match (s, i.node_kind.as_str()) {
        ("delegation", "department" | "org") => Plan::Revoke("delegation"),
        ("manual", "workspace") => Plan::Revoke("ws_member"),
        ("manual", "org") => Plan::No("org_role_is_an_account_role"),
        ("manual", "namespace") => Plan::No("catalog_grant_not_removed_here"),
        _ => Plan::No("not_removable_here"),
    }
}

fn apply(v: Value) -> Value {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct In {
        actor: Actor,
        review: ReviewRef,
        #[serde(default)]
        items: Vec<ItemIn>,
    }
    let Ok(x) = serde_json::from_value::<In>(v) else { return json!({"ok": false, "error": "invalid_request"}) };
    let refuse = |why: &str| json!({"ok": true, "allowed": false, "reason": why});
    if let Err(why) = authority(&x.actor, &x.review.scope()) {
        return refuse(why);
    }
    if x.review.status != "closed" {
        return refuse("review_open");
    }
    let (mut rev, mut idp, mut no) = (Vec::new(), Vec::new(), Vec::new());
    let mut skipped = 0;
    for i in &x.items {
        if i.decision != "remove" || i.applied {
            skipped += 1;
            continue;
        }
        let base = json!({"item_id": i.id, "principal": i.principal, "node_kind": i.node_kind, "node_id": i.node_id, "role": i.role, "source": i.source});
        let with = |extra: Value| {
            let mut b = base.clone();
            if let (Some(m), Some(e)) = (b.as_object_mut(), extra.as_object()) {
                m.extend(e.clone());
            }
            b
        };
        match classify(i) {
            Plan::Revoke(via) => rev.push(with(json!({"via": via}))),
            Plan::Idp(group) => idp.push(with(json!({"group": group}))),
            Plan::No(why) => no.push(with(json!({"reason": why}))),
        }
    }
    json!({"ok": true, "allowed": true, "revocations": rev, "needs_idp_change": idp, "not_removable": no, "skipped": skipped})
}

/// JSON in (the request object, `op` included), JSON out.
pub fn handle(v: Value) -> Value {
    let op = v.get("op").and_then(Value::as_str).unwrap_or("").to_string();
    let mut v = v;
    if let Some(m) = v.as_object_mut() {
        m.remove("op");
    }
    match op.as_str() {
        "review_visible" => visible(v),
        "review_create" => create(v),
        "review_decide" => decide(v),
        "review_close" => close(v),
        "review_apply" => apply(v),
        "review_limits" => json!({"ok": true, "max_items": MAX_ITEMS, "max_name": MAX_NAME}),
        _ => json!({"ok": false, "error": "unknown_op"}),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn actor(admin: bool, dept: &[&str], ws: &[&str]) -> Value {
        json!({"sub": "boss", "org_admin": admin, "department_admin": dept, "workspace_admin": ws})
    }

    fn row(p: &str, kind: &str, id: &str, parent: &str, role: &str, source: &str) -> Value {
        json!({"principal": p, "node_kind": kind, "node_id": id, "parent": parent, "role": role, "source": source})
    }

    fn granted(mut r: Value) -> Value {
        r["granted_on"] = json!("ns_1");
        r
    }

    fn applied(mut r: Value) -> Value {
        r["applied"] = json!(true);
        r
    }

    fn rows() -> Value {
        json!([
            row("ann", "org", "org_default", "", "operator", "manual"),
            row("ann", "workspace", "ws_1", "dep_a", "admin", "manual"),
            row("ann", "workspace", "ws_2", "dep_b", "viewer", "group:eng"),
            row("cy", "org", "org_default", "", "admin", "manual"),
            row("cy", "workspace", "ws_1", "dep_a", "admin", "org-admin"),
            row("cy", "department", "dep_a", "org_default", "admin", "org-admin"),
            row("dee", "department", "dep_a", "org_default", "department_admin", "delegation"),
            row("dee", "workspace", "ws_1", "dep_a", "department_admin", "delegation"),
            granted(row("ann", "namespace", "ns_1", "cat", "read", "manual")),
            row("ann", "namespace", "ns_2", "cat", "read", "manual"),
        ])
    }

    fn create_as(a: Value, scope: Value) -> Value {
        handle(json!({"op": "review_create", "actor": a, "scope": scope, "name": "Q4", "rows": rows()}))
    }

    #[test]
    fn org_scope_snapshots_assignments_not_derived_rows() {
        let out = create_as(actor(true, &[], &[]), json!({"kind": "org", "id": "org_default"}));
        assert_eq!(out["allowed"], json!(true), "{out}");
        let items = out["items"].as_array().unwrap();
        let has = |p: &str, k: &str, n: &str| items.iter().any(|i| i["principal"] == p && i["node_kind"] == k && i["node_id"] == n);
        assert!(has("ann", "org", "org_default") && has("ann", "workspace", "ws_1") && has("ann", "workspace", "ws_2"));
        assert!(has("cy", "org", "org_default") && has("dee", "department", "dep_a") && has("ann", "namespace", "ns_1"));
        assert!(!has("cy", "workspace", "ws_1") && !has("cy", "department", "dep_a"), "org-admin reach is derived");
        assert!(!has("dee", "workspace", "ws_1"), "a department admin's workspace row is derived");
        assert!(!has("ann", "namespace", "ns_2"), "a namespace reached by the org role is derived");
    }

    #[test]
    fn department_and_workspace_scopes_hold_only_their_nodes() {
        let out = create_as(actor(false, &["dep_a"], &[]), json!({"kind": "department", "id": "dep_a"}));
        let nodes: Vec<(String, String)> = out["items"].as_array().unwrap().iter()
            .map(|i| (i["node_kind"].as_str().unwrap().into(), i["node_id"].as_str().unwrap().into())).collect();
        assert!(nodes.contains(&("department".into(), "dep_a".into())) && nodes.contains(&("workspace".into(), "ws_1".into())));
        assert!(!nodes.iter().any(|(_, n)| n == "ws_2" || n == "org_default"), "{nodes:?}");
        let w = create_as(actor(false, &[], &["ws_1"]), json!({"kind": "workspace", "id": "ws_1", "department_id": "dep_a"}));
        assert!(w["items"].as_array().unwrap().iter().all(|i| i["node_id"] == "ws_1"));
    }

    #[test]
    fn only_the_owner_scopes_admin_may_create() {
        let org = json!({"kind": "org", "id": "org_default"});
        assert_eq!(create_as(actor(false, &["dep_a"], &["ws_1"]), org)["reason"], json!("not_scope_admin"));
        let dep_b = json!({"kind": "department", "id": "dep_b"});
        assert_eq!(create_as(actor(false, &["dep_a"], &[]), dep_b)["reason"], json!("not_scope_admin"));
        let ws2 = json!({"kind": "workspace", "id": "ws_2", "department_id": "dep_b"});
        assert_eq!(create_as(actor(false, &["dep_a"], &["ws_1"]), ws2)["reason"], json!("not_scope_admin"));
        // a department admin reaches a workspace of its department; a workspace admin only its own
        let ws1 = json!({"kind": "workspace", "id": "ws_1", "department_id": "dep_a"});
        assert_eq!(create_as(actor(false, &["dep_a"], &[]), ws1.clone())["allowed"], json!(true));
        assert_eq!(create_as(actor(false, &[], &["ws_1"]), ws1)["allowed"], json!(true));
        assert_eq!(create_as(actor(true, &[], &[]), json!({"kind": "org", "id": "x"}))["allowed"], json!(true));
        assert_eq!(create_as(actor(true, &[], &[]), json!({"kind": "planet", "id": "x"}))["reason"], json!("invalid_scope"));
        let bad = handle(json!({"op": "review_create", "actor": actor(true, &[], &[]), "scope": {"kind": "org", "id": "o"}, "name": "  ", "rows": []}));
        assert_eq!(bad["reason"], json!("invalid_name"));
    }

    fn decide_as(a: Value, status: &str, who: &str, d: &str) -> Value {
        handle(json!({"op": "review_decide", "actor": a, "review": {"scope_kind": "workspace", "scope_id": "ws_1", "department_id": "dep_a", "status": status},
                      "item": {"principal": who}, "decision": d}))
    }

    #[test]
    fn decide_rules() {
        assert_eq!(decide_as(actor(false, &[], &["ws_1"]), "open", "ann", "remove")["allowed"], json!(true));
        assert_eq!(decide_as(actor(false, &[], &["ws_9"]), "open", "ann", "keep")["reason"], json!("not_scope_admin"));
        assert_eq!(decide_as(actor(true, &[], &[]), "closed", "ann", "keep")["reason"], json!("review_closed"));
        assert_eq!(decide_as(actor(true, &[], &[]), "open", "boss", "keep")["reason"], json!("own_access"));
        assert_eq!(decide_as(actor(true, &[], &[]), "open", "ann", "pending")["reason"], json!("invalid_decision"));
    }

    fn review(status: &str) -> Value {
        json!({"scope_kind": "org", "scope_id": "org_default", "status": status})
    }

    #[test]
    fn close_reports_pending_and_refuses_twice() {
        let items = json!([{"id": "a", "decision": "keep"}, {"id": "b", "decision": "pending"}, {"id": "c", "decision": "remove"}]);
        let out = handle(json!({"op": "review_close", "actor": actor(true, &[], &[]), "review": review("open"), "items": items}));
        assert_eq!(out["counts"], json!({"pending": 1, "keep": 1, "remove": 1, "total": 3}));
        assert_eq!(out["pending"], json!(["b"]));
        let again = handle(json!({"op": "review_close", "actor": actor(true, &[], &[]), "review": review("closed"), "items": items}));
        assert_eq!(again["reason"], json!("review_closed"));
    }

    fn it(id: &str, kind: &str, node: &str, role: &str, source: &str, decision: &str) -> Value {
        json!({"id": id, "principal": "ann", "node_kind": kind, "node_id": node, "role": role, "source": source, "decision": decision, "applied": false})
    }

    #[test]
    fn apply_splits_revocations_idp_changes_and_the_rest() {
        let items = json!([
            it("1", "workspace", "ws_1", "admin", "manual", "remove"),
            it("2", "workspace", "ws_2", "viewer", "group:eng", "remove"),
            it("3", "department", "dep_a", "department_admin", "delegation", "remove"),
            it("4", "namespace", "ns_1", "Security reviewer", "custom:Security reviewer", "remove"),
            it("5", "org", "org_default", "admin", "manual", "remove"),
            it("6", "workspace", "ws_3", "viewer", "manual", "keep"),
            it("7", "workspace", "ws_4", "viewer", "manual", "pending"),
            applied(it("8", "workspace", "ws_5", "viewer", "manual", "remove")),
            it("9", "workspace", "ws_6", "admin", "org-admin", "remove"),
        ]);
        let out = handle(json!({"op": "review_apply", "actor": actor(true, &[], &[]), "review": review("closed"), "items": items}));
        assert_eq!(out["allowed"], json!(true), "{out}");
        let vias: Vec<(&str, &str)> = out["revocations"].as_array().unwrap().iter()
            .map(|r| (r["item_id"].as_str().unwrap(), r["via"].as_str().unwrap())).collect();
        assert_eq!(vias, vec![("1", "ws_member"), ("3", "delegation"), ("4", "custom_role")]);
        let idp = out["needs_idp_change"].as_array().unwrap();
        assert_eq!((idp[0]["item_id"].as_str(), idp[0]["group"].as_str()), (Some("2"), Some("eng")));
        assert_eq!(idp[1]["item_id"], json!("9"));
        assert_eq!(out["not_removable"][0]["item_id"], json!("5"));
        assert_eq!(out["skipped"], json!(3));
    }

    #[test]
    fn apply_needs_a_closed_review_and_the_owners_admin() {
        let items = json!([it("1", "workspace", "ws_1", "admin", "manual", "remove")]);
        let open = handle(json!({"op": "review_apply", "actor": actor(true, &[], &[]), "review": review("open"), "items": items}));
        assert_eq!(open["reason"], json!("review_open"));
        let other = handle(json!({"op": "review_apply", "actor": actor(false, &["dep_a"], &[]), "review": review("closed"), "items": items}));
        assert_eq!(other["reason"], json!("not_scope_admin"));
    }

    #[test]
    fn visible_lists_the_reviews_an_actor_administers() {
        let reviews = json!([
            {"id": "r1", "scope_kind": "org", "scope_id": "org_default"},
            {"id": "r2", "scope_kind": "department", "scope_id": "dep_a"},
            {"id": "r3", "scope_kind": "workspace", "scope_id": "ws_1", "department_id": "dep_a"},
            {"id": "r4", "scope_kind": "workspace", "scope_id": "ws_2", "department_id": "dep_b"}]);
        let ask = |a: Value| handle(json!({"op": "review_visible", "actor": a, "reviews": reviews}))["visible"].clone();
        assert_eq!(ask(actor(true, &[], &[])), json!(["r1", "r2", "r3", "r4"]));
        assert_eq!(ask(actor(false, &["dep_a"], &[])), json!(["r2", "r3"]));
        assert_eq!(ask(actor(false, &[], &["ws_2"])), json!(["r4"]));
        assert_eq!(ask(actor(false, &[], &[])), json!([]));
    }

    #[test]
    fn unknown_ops_and_bad_shapes_fail_closed() {
        assert_eq!(handle(json!({"op": "review_nope"}))["ok"], json!(false));
        assert_eq!(handle(json!({"op": "review_decide", "bogus": 1}))["ok"], json!(false));
    }
}
