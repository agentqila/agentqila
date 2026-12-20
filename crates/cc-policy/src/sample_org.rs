//! The sample organization: the fixed dataset (a made-up company with three departments, four workspaces, six people, runs, costs, guard
//! warnings and a budget per workspace) and the rule for whether an install is empty enough to load it. Pure: Python gathers counts and
//! names, writes the rows through the existing stores in one transaction, and asks this module what to write and whether it may.
//!
//! Rules (decided here, never in Python):
//! - A sample row never replaces or merges with a real one: a department or workspace name that is already taken by a row that is not the
//!   sample's refuses the load, `--force` or not (`name_taken`).
//! - Real runs attributed to a workspace with a sample name refuse it unless forced (`real_runs_in_targets`).
//! - On a shared install any real run or any extra real workspace or department refuses it unless forced (`looks_real`): a shared install with
//!   real work in it is production. On a single-user install real traffic is normal, so it does not refuse; the answer carries a `blend` note
//!   because the sample runs are shown next to the real ones (they are labelled, and removable).
//! - Loading twice changes nothing (`present`).

use serde_json::{json, Value};

/// The made-up company every sample row belongs to.
pub const ORG_LABEL: &str = "Acme Corp (sample)";
/// Actor name written on every audit row and row of the sample.
pub const ACTOR: &str = "sample-org";

/// A department of the sample.
pub struct Dept { /** name */ pub name: &'static str, /** description */ pub description: &'static str }
/// A person of the sample: a catalog principal that cannot sign in.
pub struct Person { /** principal id */ pub id: &'static str, /** display name */ pub display: &'static str,
    /** `department_admin`, `workspace_admin` or `member` */ pub role: &'static str, /** department or workspace name it applies to */ pub target: &'static str }
/// One run of a workspace.
pub struct RunSpec { /** what the run was about */ pub title: &'static str, /** guard warning text, if the run tripped one */ pub warning: Option<&'static str> }
/// A workspace of the sample.
pub struct Ws {
    /** name */ pub name: &'static str,
    /** owning department */ pub department: &'static str,
    /** description */ pub description: &'static str,
    /** model the runs used */ pub model: &'static str,
    /** cost of the first run in USD (later runs vary) */ pub base_cost: f64,
    /** monthly budget limit in USD */ pub budget_usd: f64,
    /** warn at this percent of the limit */ pub warn_pct: i32,
    /** the runs */ pub runs: &'static [RunSpec],
}

/// The three departments.
pub static DEPARTMENTS: &[Dept] = &[
    Dept { name: "Engineering", description: "Sample: builds and runs Acme Corp's products and data platform." },
    Dept { name: "Finance", description: "Sample: Acme Corp's reporting, planning and close." },
    Dept { name: "Customer Support", description: "Sample: Acme Corp's helpdesk and customer success." },
];

/// The six people. Department admins act on a department, the workspace admin on one workspace, members belong to one workspace.
pub static PEOPLE: &[Person] = &[
    Person { id: "sample-priya-nair", display: "Priya Nair", role: "department_admin", target: "Engineering" },
    Person { id: "sample-tomas-berg", display: "Tomas Berg", role: "department_admin", target: "Finance" },
    Person { id: "sample-aisha-khan", display: "Aisha Khan", role: "department_admin", target: "Customer Support" },
    Person { id: "sample-leo-martin", display: "Leo Martin", role: "workspace_admin", target: "Engineering Platform" },
    Person { id: "sample-mei-chen", display: "Mei Chen", role: "member", target: "Engineering Data Science" },
    Person { id: "sample-sam-ortiz", display: "Sam Ortiz", role: "member", target: "Finance Reporting" },
];

/// The four workspaces.
pub static WORKSPACES: &[Ws] = &[
    Ws { name: "Engineering Platform", department: "Engineering", description: "Sample: services, CI and on-call tooling.", model: "claude-sonnet-4-5", base_cost: 2.1, budget_usd: 400.0, warn_pct: 80,
        runs: &[RunSpec { title: "Refactor the billing service", warning: Some("session spend passed the warning line") }, RunSpec { title: "Fix a flaky integration test", warning: None },
                RunSpec { title: "Write a migration for the orders table", warning: None }, RunSpec { title: "Triage last night's alerts", warning: Some("the same tool was called 9 times in a row") },
                RunSpec { title: "Review a pull request", warning: None }, RunSpec { title: "Update the deploy runbook", warning: None }] },
    Ws { name: "Engineering Data Science", department: "Engineering", description: "Sample: models, notebooks and experiments.", model: "claude-opus-4-1", base_cost: 3.4, budget_usd: 600.0, warn_pct: 75,
        runs: &[RunSpec { title: "Explain a drop in model accuracy", warning: Some("session spend passed the warning line") }, RunSpec { title: "Clean a customer-churn dataset", warning: None },
                RunSpec { title: "Compare two prompt variants", warning: None }, RunSpec { title: "Draft an experiment report", warning: None },
                RunSpec { title: "Profile a slow feature pipeline", warning: None }] },
    Ws { name: "Finance Reporting", department: "Finance", description: "Sample: month-end close and board reporting.", model: "claude-sonnet-4-5", base_cost: 0.85, budget_usd: 150.0, warn_pct: 80,
        runs: &[RunSpec { title: "Reconcile the October ledger", warning: None }, RunSpec { title: "Summarise vendor invoices", warning: Some("a secret-shaped string was masked") },
                RunSpec { title: "Draft the quarterly variance note", warning: None }, RunSpec { title: "Explain a forecast change", warning: None }] },
    Ws { name: "Support Helpdesk", department: "Customer Support", description: "Sample: first-line answers and ticket triage.", model: "claude-haiku-4-5", base_cost: 0.4, budget_usd: 120.0, warn_pct: 90,
        runs: &[RunSpec { title: "Answer a refund question", warning: None }, RunSpec { title: "Triage ten new tickets", warning: None },
                RunSpec { title: "Summarise a long customer thread", warning: Some("session spend passed the warning line") }, RunSpec { title: "Write a help-centre article", warning: None },
                RunSpec { title: "Suggest replies for a shipping delay", warning: None }] },
];

/// Every department and workspace name of the sample (what a real row must not already use).
pub fn target_names() -> Vec<&'static str> {
    DEPARTMENTS.iter().map(|d| d.name).chain(WORKSPACES.iter().map(|w| w.name)).collect()
}

/// The dataset as JSON: what Python writes. Runs carry a stable `key` (Python derives the run id from it, so a removal finds exactly them),
/// a cost, token counts and an optional guard warning; costs vary run by run in a fixed way.
pub fn dataset() -> Value {
    let workspaces: Vec<Value> = WORKSPACES.iter().map(|w| {
        let runs: Vec<Value> = w.runs.iter().enumerate().map(|(i, r)| {
            let i64_ = i as i64;
            json!({"key": format!("{}/{}", w.name, i), "title": format!("Sample: {}", r.title),
                   "cost_usd": ((w.base_cost * (1.0 + (i % 3) as f64 / 2.0)) * 10000.0).round() / 10000.0,
                   "input_tokens": 1200 + 300 * i64_, "output_tokens": 150 + 40 * i64_, "days_ago": i64_ % 7, "warning": r.warning})
        }).collect();
        json!({"name": w.name, "department": w.department, "description": w.description, "model": w.model,
               "budget": {"limit_usd": w.budget_usd, "warn_pct": w.warn_pct, "enforce": "warn"}, "runs": runs})
    }).collect();
    json!({"org_label": ORG_LABEL, "actor": ACTOR,
           "departments": DEPARTMENTS.iter().map(|d| json!({"name": d.name, "description": d.description})).collect::<Vec<_>>(),
           "people": PEOPLE.iter().map(|p| json!({"id": p.id, "display": p.display, "role": p.role, "target": p.target})).collect::<Vec<_>>(),
           "workspaces": workspaces,
           "totals": {"departments": DEPARTMENTS.len(), "workspaces": WORKSPACES.len(), "people": PEOPLE.len(),
                      "runs": WORKSPACES.iter().map(|w| w.runs.len()).sum::<usize>()}})
}

fn n(f: &Value, k: &str) -> i64 {
    f.get(k).and_then(|v| v.as_i64()).unwrap_or(0)
}

fn strings(f: &Value, k: &str) -> Vec<String> {
    f.get(k).and_then(|v| v.as_array()).map(|a| a.iter().filter_map(|s| s.as_str().map(String::from)).collect()).unwrap_or_default()
}

/// May the sample be loaded? `facts`: `mode` ("shared" or "local"), `force`, `sample_rows` (rows already registered as the sample's),
/// `name_collisions` (sample names used by rows that are NOT the sample's), `real_runs_in_targets`, `real_runs` (all runs that are not
/// the sample's), `extra_workspaces` and `extra_departments` (real, non-default ones). Returns `{"action": "create"|"present"|"refuse", "code", "reason", "blend", ...}`.
pub fn plan(f: &Value) -> Value {
    let shared = f.get("mode").and_then(|m| m.as_str()) == Some("shared");
    let force = f.get("force").and_then(|m| m.as_bool()).unwrap_or(false);
    let collisions = strings(f, "name_collisions");
    if !collisions.is_empty() {
        return json!({"action": "refuse", "code": "name_taken", "forceable": false,
            "reason": format!("These names are already used by your own rows: {}. The sample never replaces or merges with real data; rename yours or skip the sample.", collisions.join(", "))});
    }
    if n(f, "sample_rows") > 0 {
        return json!({"action": "present", "code": "present", "reason": "The sample organization is already loaded; nothing changed."});
    }
    let in_targets = n(f, "real_runs_in_targets");
    if in_targets > 0 && !force {
        return json!({"action": "refuse", "code": "real_runs_in_targets", "forceable": true,
            "reason": format!("{in_targets} real runs are already attributed to workspaces that have a sample name. Use force to load the sample next to them.")});
    }
    let (runs, wss, deps) = (n(f, "real_runs"), n(f, "extra_workspaces"), n(f, "extra_departments"));
    let looks_real = runs > 0 || wss > 0 || deps > 0;
    if shared && looks_real && !force {
        let mut what = Vec::new();
        if runs > 0 { what.push(format!("{runs} runs")); }
        if wss > 0 { what.push(format!("{wss} workspaces")); }
        if deps > 0 { what.push(format!("{deps} departments")); }
        return json!({"action": "refuse", "code": "looks_real", "forceable": true,
            "reason": format!("This shared install already holds {} that are not sample data, so it looks like a real install. Use force to add the sample next to them.", what.join(", "))});
    }
    let blend = !shared && runs > 0;
    json!({"action": "create", "code": "ok", "blend": blend, "forced": force && (looks_real || in_targets > 0),
           "note": if blend { "Your own runs stay as they are. The sample runs sit in their own workspaces and are labelled Sample; install-wide totals include them until you remove the sample." } else { "" }})
}

/// `plan` over JSON text.
pub fn plan_json(input: &str) -> String {
    match serde_json::from_str::<Value>(input) {
        Ok(v) => plan(&v).to_string(),
        Err(_) => json!({"action": "refuse", "code": "bad_input", "reason": "bad input", "forceable": false}).to_string(),
    }
}

/// The dataset as JSON text.
pub fn dataset_json() -> String {
    dataset().to_string()
}

/// What a status answer says: `facts` = `{"sample_rows": n, "present": {departments, workspaces, people, runs}}`.
pub fn status(f: &Value) -> Value {
    let present = n(f, "sample_rows") > 0;
    let total = dataset()["totals"].clone();
    json!({"present": present, "org_label": ORG_LABEL, "creates": total, "counts": f.get("counts").cloned().unwrap_or(Value::Null),
           "summary": format!("{} (made up): {} departments, {} workspaces, {} people who cannot sign in, {} runs with costs, guard warnings and a budget per workspace.",
               ORG_LABEL, total["departments"], total["workspaces"], total["people"], total["runs"])})
}

/// `status` over JSON text.
pub fn status_json(input: &str) -> String {
    status(&serde_json::from_str::<Value>(input).unwrap_or(Value::Null)).to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dataset_is_consistent() {
        let d = dataset();
        assert_eq!(d["totals"]["runs"], 20);
        let deps: Vec<&str> = DEPARTMENTS.iter().map(|d| d.name).collect();
        for w in WORKSPACES { assert!(deps.contains(&w.department), "{} has a department", w.name); assert!(w.budget_usd > 0.0 && (1..=100).contains(&w.warn_pct)); }
        let targets: Vec<&str> = WORKSPACES.iter().map(|w| w.name).chain(deps.iter().copied()).collect();
        for p in PEOPLE { assert!(targets.contains(&p.target), "{} targets a real node", p.id); assert!(p.id.starts_with("sample-")); }
        let mut keys = std::collections::BTreeSet::new();
        for w in d["workspaces"].as_array().unwrap() { for r in w["runs"].as_array().unwrap() { assert!(keys.insert(r["key"].as_str().unwrap().to_string())); } }
        assert!(WORKSPACES.iter().filter(|w| w.runs.iter().any(|r| r.warning.is_some())).count() >= 3, "guard warnings appear in most workspaces");
        assert_eq!(target_names().len(), 7);
    }

    #[test]
    fn empty_install_creates_and_a_second_load_changes_nothing() {
        assert_eq!(plan(&json!({"mode": "shared"}))["action"], "create");
        assert_eq!(plan(&json!({"mode": "local", "real_runs": 5000}))["action"], "create");
        assert_eq!(plan(&json!({"mode": "local", "real_runs": 5000}))["blend"], true);
        assert_eq!(plan(&json!({"mode": "shared", "sample_rows": 40}))["action"], "present");
    }

    #[test]
    fn real_data_is_never_overwritten() {
        let p = plan(&json!({"mode": "local", "name_collisions": ["Finance"], "force": true}));
        assert_eq!((p["action"].as_str(), p["code"].as_str(), p["forceable"].as_bool()), (Some("refuse"), Some("name_taken"), Some(false)), "force does not override a name clash");
        let p = plan(&json!({"mode": "local", "real_runs_in_targets": 3}));
        assert_eq!(p["code"], "real_runs_in_targets");
        assert_eq!(plan(&json!({"mode": "local", "real_runs_in_targets": 3, "force": true}))["action"], "create");
    }

    #[test]
    fn a_shared_install_with_real_work_is_refused_unless_forced() {
        let p = plan(&json!({"mode": "shared", "real_runs": 2, "extra_workspaces": 1}));
        assert_eq!((p["action"].as_str(), p["code"].as_str()), (Some("refuse"), Some("looks_real")));
        assert!(p["reason"].as_str().unwrap().contains("2 runs") && p["reason"].as_str().unwrap().contains("1 workspaces"));
        let f = plan(&json!({"mode": "shared", "real_runs": 2, "force": true}));
        assert_eq!((f["action"].as_str(), f["forced"].as_bool()), (Some("create"), Some(true)));
    }

    #[test]
    fn status_and_bad_input() {
        let s = status(&json!({"sample_rows": 3}));
        assert_eq!(s["present"], true);
        assert!(s["summary"].as_str().unwrap().contains("Acme Corp (sample)"));
        assert_eq!(status(&Value::Null)["present"], false);
        assert_eq!(serde_json::from_str::<Value>(&plan_json("{")).unwrap()["action"], "refuse");
    }
}
