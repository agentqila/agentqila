//! First-run onboarding: the "Get started" checklist. The steps, their order, who sees which, how each is detected from facts that
//! already exist, and how a person's own progress (marked done, skipped, dismissed) is validated and applied. Python only gathers the
//! facts and stores the small progress string per user; the dashboard only draws what `evaluate_json` returns.
//!
//! A fact that could not be read is `unknown`: the step stays "to do" and says it could not be checked, it is never shown as done.

use serde::Serialize;
use serde_json::{json, Map, Value};

/// One step of the checklist.
#[derive(Debug, Clone, Copy, Serialize)]
pub struct Step {
    /// Stable id.
    pub id: &'static str,
    /// Label of at most 14 characters for the compact stepper.
    pub short: &'static str,
    /// Icon key of `PATHS` in `dashboard/src/components/NavIcon.jsx`.
    pub icon: &'static str,
    /// Full title.
    pub title: &'static str,
    /// Why it matters, one sentence.
    pub why: &'static str,
    /// `all` (every signed-in person) or `admin` (administrators only).
    pub audience: &'static str,
    /// The page that does it: a key of `ADMIN_PAGES` (admins), or None.
    pub page: Option<&'static str>,
    /// The page that does it outside the Admin console, or None.
    pub path: Option<&'static str>,
    /// Button text.
    pub cta: &'static str,
    /// Shown only on a shared install (the fact `shared` is true): the step has no meaning on a single-user install.
    pub shared_only: bool,
}

/// The checklist in order.
pub static STEPS: &[Step] = &[
    Step { id: "account", short: "Sign in", icon: "SE", title: "Secure your sign-in", why: "Use a strong password of your own, so the account that sets everything up is protected.", audience: "all", page: None, path: Some("/profile"), cta: "Open your profile", shared_only: false },
    Step { id: "agent", short: "First agent", icon: "LN", title: "Connect your first agent", why: "Point an agent at the proxy, or add the embedded SDK. This page waits for the first request to arrive.", audience: "all", page: None, path: Some("/connect"), cta: "Connect an agent", shared_only: false },
    Step { id: "org_name", short: "Org name", icon: "ST", title: "Name your organization", why: "Optional. The name replaces \"Your organization\" in the tree, the breadcrumbs and the View as chooser.", audience: "admin", page: Some("org-settings"), path: None, cta: "Name it", shared_only: true },
    Step { id: "model", short: "Model", icon: "DB", title: "Add a model connection", why: "Judging, compression and classification each need a model to use.", audience: "admin", page: Some("model-connections"), path: None, cta: "Add a model", shared_only: false },
    Step { id: "channel", short: "Alerts", icon: "TE", title: "Add a connector or alert channel", why: "Send alerts and telemetry to the tools you already use.", audience: "admin", page: Some("integrations"), path: None, cta: "Add a channel", shared_only: false },
    Step { id: "people", short: "People", icon: "US", title: "Invite people or create a workspace", why: "Give each person their own sign-in, and each team its own area.", audience: "admin", page: Some("users"), path: None, cta: "Invite people", shared_only: false },
    Step { id: "run", short: "First run", icon: "TD", title: "See your first run and its cost", why: "Once an agent has run, its trace, quality and cost appear here.", audience: "all", page: None, path: Some("/runs"), cta: "Open runs", shared_only: false },
];

fn visible(s: &Step, admin: bool, facts: &Value) -> bool {
    (s.audience == "all" || admin) && (!s.shared_only || facts.get("shared").and_then(|v| v.as_bool()) == Some(true))
}

/// Some(true/false) from a fact that may be absent or null (unknown).
fn flag(v: &Value) -> Option<bool> {
    v.as_bool()
}

fn nonempty(v: Option<&Value>) -> Option<bool> {
    match v {
        Some(Value::Array(a)) => Some(!a.is_empty()),
        Some(Value::Object(o)) => o.get("items").and_then(|i| i.as_array()).map(|a| !a.is_empty()),
        _ => None,
    }
}

fn runs_seen(f: &Value) -> Option<bool> {
    f.get("paths").and_then(|p| p.as_array()).map(|a| a.iter().any(|p| p.get("runs").and_then(|r| r.as_i64()).unwrap_or(0) > 0))
}

/// Whether the step's signal says it is done: Some(true) done, Some(false) not yet, None could not be checked.
pub fn detect(id: &str, f: &Value) -> Option<bool> {
    match id {
        "account" => f.get("account_weak").and_then(flag).map(|w| !w),
        "agent" => {
            let parts = [runs_seen(f), nonempty(f.get("clients")), f.get("applications").and_then(|a| a.get("total")).and_then(|t| t.as_i64()).map(|t| t > 0)];
            if parts.iter().all(|p| p.is_none()) { None } else { Some(parts.iter().any(|p| *p == Some(true))) }
        }
        "org_name" => f.get("org_name").and_then(|n| n.as_str()).map(crate::org_tree::org_named),
        "model" => nonempty(f.get("models")),
        "channel" => nonempty(f.get("connectors")),
        "people" => {
            let users = f.get("users").and_then(|u| u.as_i64()).map(|u| u > 1);
            let ws = f.get("workspaces").and_then(|u| u.as_i64()).map(|u| u > 1);
            if users.is_none() && ws.is_none() { None } else { Some(users == Some(true) || ws == Some(true)) }
        }
        "run" => runs_seen(f),
        _ => None,
    }
}

fn marks(progress: &Value) -> Map<String, Value> {
    progress.get("s").and_then(|s| s.as_object()).cloned().unwrap_or_default()
}

/// The checklist for a viewer: `role_admin`, the facts, and the person's saved progress (`{"s": {id: "done"|"skip"}, "dismissed": bool}`).
pub fn evaluate(role_admin: bool, facts: &Value, progress: &Value, can_save: bool) -> Value {
    let m = marks(progress);
    let dismissed = progress.get("dismissed").and_then(|d| d.as_bool()).unwrap_or(false);
    let mut out = Vec::new();
    let (mut done, mut skipped) = (0u32, 0u32);
    let mut next: Option<&str> = None;
    for s in STEPS.iter().filter(|s| visible(s, role_admin, facts)) {
        let det = detect(s.id, facts);
        let mark = m.get(s.id).and_then(|v| v.as_str());
        let (state, source) = match (det, mark) {
            (Some(true), _) => ("done", Some("detected")),
            (_, Some("done")) => ("done", Some("marked")),
            (_, Some("skip")) => ("skipped", Some("marked")),
            _ => ("todo", None),
        };
        match state { "done" => done += 1, "skipped" => skipped += 1, _ => { if next.is_none() { next = Some(s.id); } } }
        let mut v = serde_json::to_value(s).unwrap_or(Value::Null);
        let o = v.as_object_mut().expect("step is an object");
        o.insert("n".into(), json!(out.len() + 1));
        o.insert("state".into(), json!(state));
        o.insert("source".into(), json!(source));
        o.insert("checked".into(), json!(det.is_some()));
        out.push(v);
    }
    let total = out.len() as u32;
    let complete = done + skipped == total;
    let percent = if total == 0 { 0 } else { (done * 100) / total };
    json!({"ok": true, "role": if role_admin { "admin" } else { "user" }, "steps": out, "done": done, "skipped": skipped, "total": total, "percent": percent,
           "complete": complete, "dismissed": dismissed, "show_banner": !dismissed && !complete, "next": next, "can_save": can_save})
}

/// Apply one action to the saved progress: `{"action": "done"|"skip"|"reset"|"dismiss"|"resume"|"restart", "step": id}` (`step` for the first three).
/// Ok = the new progress; Err = a plain-words reason. A step the person does not see (an admin step for a plain user) is refused.
pub fn apply(role_admin: bool, progress: &Value, req: &Value) -> Result<Value, String> {
    let action = req.get("action").and_then(|a| a.as_str()).ok_or("expected {\"action\": ...}")?;
    let mut m = marks(progress);
    let mut dismissed = progress.get("dismissed").and_then(|d| d.as_bool()).unwrap_or(false);
    match action {
        "done" | "skip" | "reset" => {
            let id = req.get("step").and_then(|s| s.as_str()).ok_or("expected a step")?;
            let s = STEPS.iter().find(|s| s.id == id).ok_or("unknown step")?;
            if !visible(s, role_admin, &json!({"shared": true})) { return Err("that step is for administrators".into()); }
            if action == "reset" { m.remove(id); } else { m.insert(id.to_string(), json!(if action == "done" { "done" } else { "skip" })); }
        }
        "dismiss" => dismissed = true,
        "resume" => dismissed = false,
        "restart" => { m.clear(); dismissed = false; }
        _ => return Err("unknown action".into()),
    }
    Ok(json!({"s": m, "dismissed": dismissed}))
}

/// The checklist as JSON. `input` = `{"admin": bool, "facts": {...}, "progress": {...}, "can_save": bool}`.
pub fn evaluate_json(input: &str) -> String {
    match serde_json::from_str::<Value>(input) {
        Ok(v) => evaluate(v.get("admin").and_then(|a| a.as_bool()).unwrap_or(false), v.get("facts").unwrap_or(&Value::Null), v.get("progress").unwrap_or(&Value::Null),
            v.get("can_save").and_then(|a| a.as_bool()).unwrap_or(false)).to_string(),
        Err(_) => json!({"ok": false, "error": "bad input"}).to_string(),
    }
}

/// `{"ok": true, "progress": {...}}` or `{"ok": false, "error": ...}`. `input` = `{"admin": bool, "progress": {...}, "request": {...}}`.
pub fn apply_json(input: &str) -> String {
    let Ok(v) = serde_json::from_str::<Value>(input) else { return json!({"ok": false, "error": "bad input"}).to_string() };
    match apply(v.get("admin").and_then(|a| a.as_bool()).unwrap_or(false), v.get("progress").unwrap_or(&Value::Null), v.get("request").unwrap_or(&Value::Null)) {
        Ok(p) => json!({"ok": true, "progress": p}).to_string(),
        Err(e) => json!({"ok": false, "error": e}).to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn keys(file: &str, marker: &str) -> String {
        std::fs::read_to_string(format!("{}/../../dashboard/src/{}", env!("CARGO_MANIFEST_DIR"), file)).expect(marker).replace("\r\n", "\n")
    }

    #[test]
    fn ids_labels_icons_and_pages_are_real() {
        let icons = keys("components/NavIcon.jsx", "icons");
        let admin = keys("ds/adminLayout.js", "admin pages");
        let mut seen = std::collections::BTreeSet::new();
        for s in STEPS {
            assert!(seen.insert(s.id), "duplicate id {}", s.id);
            assert!(s.short.chars().count() <= 14 && !s.short.is_empty());
            assert!(icons.contains(&format!("\n  {}: '", s.icon)), "{}: icon {}", s.id, s.icon);
            assert!(s.page.is_some() != s.path.is_some(), "{}: a page or a path", s.id);
            if let Some(p) = s.page {
                assert_eq!(s.audience, "admin", "{}: an Admin page is for administrators", s.id);
                assert!(admin.contains(&format!("\n  {}: {{", if p.contains('-') { format!("'{p}'") } else { p.to_string() })), "{}: page {p}", s.id);
            }
        }
    }

    #[test]
    fn a_plain_user_has_a_shorter_list() {
        let a = evaluate(true, &Value::Null, &Value::Null, true);
        let u = evaluate(false, &Value::Null, &Value::Null, true);
        assert_eq!(a["total"], 6, "the org name step is shared-only, so it is not counted without the fact");
        assert_eq!(u["total"], 3);
        assert!(u["steps"].as_array().unwrap().iter().all(|s| s["audience"] == "all"));
    }

    #[test]
    fn org_name_step_is_for_admins_on_shared_installs_and_done_when_named() {
        let ids = |v: &Value| v["steps"].as_array().unwrap().iter().map(|s| s["id"].as_str().unwrap().to_string()).collect::<Vec<_>>();
        let shared = |name: Value| json!({"shared": true, "org_name": name});
        let a = evaluate(true, &shared(json!("Organization")), &Value::Null, true);
        assert_eq!(a["total"], 7);
        assert!(ids(&a).contains(&"org_name".to_string()));
        let st = |v: &Value| v["steps"].as_array().unwrap().iter().find(|s| s["id"] == "org_name").unwrap().clone();
        assert_eq!(st(&a)["state"], "todo", "the seed placeholder is not a name");
        assert_eq!(st(&evaluate(true, &shared(json!("Acme")), &Value::Null, true))["state"], "done");
        assert_eq!(st(&evaluate(true, &shared(json!("  ")), &Value::Null, true))["state"], "todo");
        assert_eq!(st(&evaluate(true, &shared(Value::Null), &Value::Null, true))["checked"], false, "an unreadable name is unknown, never done");
        assert!(!ids(&evaluate(true, &json!({"shared": false, "org_name": "Acme"}), &Value::Null, true)).contains(&"org_name".to_string()), "local install");
        assert!(!ids(&evaluate(false, &shared(json!("Acme")), &Value::Null, true)).contains(&"org_name".to_string()), "plain user");
    }

    #[test]
    fn detection_marks_and_unknowns() {
        let f = json!({"account_weak": false, "models": [{"role": "judge"}], "paths": [{"path": "proxy", "runs": 3}], "connectors": {"items": []}, "users": 1});
        let v = evaluate(true, &f, &json!({"s": {"channel": "skip", "people": "done"}}), true);
        let st = |id: &str| v["steps"].as_array().unwrap().iter().find(|s| s["id"] == id).unwrap().clone();
        assert_eq!(st("account")["state"], "done");
        assert_eq!(st("agent")["source"], "detected");
        assert_eq!(st("model")["state"], "done");
        assert_eq!(st("channel")["state"], "skipped");
        assert_eq!(st("people")["source"], "marked");
        assert_eq!(st("run")["state"], "done");
        assert_eq!(v["complete"], true);
        assert_eq!(v["show_banner"], false);
        // nothing known: nothing is done, and it says it could not check
        let u = evaluate(true, &json!({}), &Value::Null, true);
        assert_eq!(u["done"], 0);
        assert!(u["steps"].as_array().unwrap().iter().all(|s| s["checked"] == false && s["state"] == "todo"));
        assert_eq!(u["next"], "account");
        assert_eq!(u["show_banner"], true);
        // a detected-done step wins over a skip; dismissal hides the banner only
        let w = evaluate(false, &json!({"account_weak": false}), &json!({"s": {"account": "skip"}, "dismissed": true}), true);
        assert_eq!(w["steps"][0]["state"], "done");
        assert_eq!(w["show_banner"], false);
        assert_eq!(w["complete"], false);
    }

    #[test]
    fn apply_validates() {
        let p = apply(true, &Value::Null, &json!({"action": "skip", "step": "model"})).unwrap();
        assert_eq!(p["s"]["model"], "skip");
        let p = apply(true, &p, &json!({"action": "dismiss"})).unwrap();
        assert_eq!(p["dismissed"], true);
        let p = apply(true, &p, &json!({"action": "reset", "step": "model"})).unwrap();
        assert!(p["s"].get("model").is_none());
        assert_eq!(apply(true, &p, &json!({"action": "restart"})).unwrap()["dismissed"], false);
        assert!(apply(false, &Value::Null, &json!({"action": "done", "step": "model"})).is_err(), "admin step for a plain user");
        assert!(apply(true, &Value::Null, &json!({"action": "done", "step": "nope"})).is_err());
        assert!(apply(true, &Value::Null, &json!({"action": "explode"})).is_err());
        assert!(apply(true, &Value::Null, &json!({"action": "done"})).is_err());
        assert_eq!(serde_json::from_str::<Value>(&evaluate_json("{")).unwrap()["ok"], false);
    }
}
