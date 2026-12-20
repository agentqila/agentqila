//! How the Admin console's pages connect: the recommended order of setup, and for each page what it depends on and what it feeds.
//!
//! One data table, here, so the dashboard draws the guide from it and never keeps its own copy. `page` values are the keys of
//! `ADMIN_PAGES` in `dashboard/src/ds/adminLayout.js` (a test below pins every key against that file). `signal` names a node of the
//! System map (`system_map`), so a step can say done or not done from a read that already exists; None = no cheap signal, no state.

use serde::Serialize;
use serde_json::json;

/// A link to something a page depends on or feeds: an Admin page key, or a page outside the console by path.
#[derive(Debug, Clone, Copy, Serialize)]
pub struct Link {
    /// What it is called.
    pub label: &'static str,
    /// The `ADMIN_PAGES` key, when it is a console page.
    pub page: Option<&'static str>,
    /// The path, when it is a page outside the console (Quality, Incidents ...).
    pub path: Option<&'static str>,
}

const fn p(label: &'static str, page: &'static str) -> Link {
    Link { label, page: Some(page), path: None }
}
const fn o(label: &'static str, path: &'static str) -> Link {
    Link { label, page: None, path: Some(path) }
}

/// One step of the recommended setup order.
#[derive(Debug, Clone, Copy, Serialize)]
pub struct Step {
    /// 1-based position.
    pub n: u32,
    /// Stable id.
    pub id: &'static str,
    /// A label of at most 14 characters, for the stepper chips (the full title never has to fit a chip).
    pub short: &'static str,
    /// The icon: a key of `PATHS` in `dashboard/src/components/NavIcon.jsx` (a test below pins it).
    pub icon: &'static str,
    /// Full title.
    pub title: &'static str,
    /// What finishing the step unlocks.
    pub unlocks: &'static str,
    /// The Admin pages of the step (keys of `ADMIN_PAGES`).
    pub pages: &'static [&'static str],
    /// The System map node whose status says whether the step is done (on = done), or None.
    pub signal: Option<&'static str>,
}

/// One Admin page in the flow.
#[derive(Debug, Clone, Copy, Serialize)]
pub struct PageFlow {
    /// The `ADMIN_PAGES` key.
    pub page: &'static str,
    /// The step it belongs to.
    pub step: &'static str,
    /// What it needs first.
    pub depends_on: &'static [Link],
    /// What it feeds.
    pub feeds: &'static [Link],
    /// One line: why this page matters.
    pub why: &'static str,
}

/// The recommended order.
pub static STEPS: &[Step] = &[
    Step { n: 1, id: "people", short: "People", icon: "US", title: "People", unlocks: "Someone can sign in, and access can be given to a person or a group.", pages: &["users", "groups"], signal: None },
    Step { n: 2, id: "access", short: "Access", icon: "SE", title: "Roles and tokens", unlocks: "What each person may do is set, and applications can call in with a token.", pages: &["roles", "tokens"], signal: None },
    Step { n: 3, id: "shape", short: "Structure", icon: "CT", title: "Departments, workspaces and catalogs", unlocks: "Teams have their own area, budget and data tree.", pages: &["departments", "workspaces", "collections"], signal: None },
    Step { n: 4, id: "models", short: "Models", icon: "DB", title: "Model connections", unlocks: "Judging, compression and classification have a model to use.", pages: &["model-connections"], signal: Some("models") },
    Step { n: 5, id: "connect", short: "Connectors", icon: "LN", title: "Connectors and alert destinations", unlocks: "Alerts, telemetry and audit records reach the tools you already use.", pages: &["connectors", "integrations"], signal: Some("sinks") },
    Step { n: 6, id: "review", short: "Review", icon: "TD", title: "Evaluation and the incident detector", unlocks: "Judges can score runs, and unusual behaviour opens an incident.", pages: &["evaluation-settings", "incident-detector"], signal: Some("incidents") },
    Step { n: 7, id: "extend", short: "Extensions", icon: "EX", title: "Features and extensions", unlocks: "Optional abilities are switched on, and packs built by others can be added.", pages: &["features", "extensions"], signal: Some("features") },
    Step { n: 8, id: "export", short: "Data out", icon: "TE", title: "Privacy, telemetry and reconciliation", unlocks: "Run data leaves only where you allow, and spend is checked against the provider's bill.", pages: &["privacy", "telemetry", "reconciliation", "compliance-frameworks", "agentic-posture"], signal: Some("export") },
];

/// The per-page table.
pub static PAGES: &[PageFlow] = &[
    PageFlow { page: "users", step: "people", depends_on: &[], feeds: &[p("Groups", "groups"), p("Roles", "roles"), p("Tokens", "tokens")], why: "Every other access setting is about people." },
    PageFlow { page: "groups", step: "people", depends_on: &[p("Users", "users")], feeds: &[p("Roles", "roles"), p("Grants", "grants")], why: "Give access once to a set of people instead of one by one." },
    PageFlow { page: "roles", step: "access", depends_on: &[p("Users", "users"), p("Groups", "groups")], feeds: &[o("What each person sees", "/")], why: "A role applies at a level: the organization, a department or a workspace." },
    PageFlow { page: "tokens", step: "access", depends_on: &[p("Roles", "roles")], feeds: &[o("Connect an agent", "/connect")], why: "An application needs a token before it can send runs." },
    PageFlow { page: "departments", step: "shape", depends_on: &[p("Users", "users")], feeds: &[p("Workspaces", "workspaces"), p("Organization cost and budgets", "cost")], why: "A department owns workspaces and a spend limit." },
    PageFlow { page: "workspaces", step: "shape", depends_on: &[p("Departments", "departments")], feeds: &[p("Tokens", "tokens"), o("Runs", "/runs")], why: "Runs, tokens and settings belong to a workspace." },
    PageFlow { page: "collections", step: "shape", depends_on: &[p("Workspaces", "workspaces")], feeds: &[o("Explore", "/explore")], why: "The catalog tree decides what data teams can reach." },
    PageFlow { page: "model-connections", step: "models", depends_on: &[], feeds: &[p("Evaluation settings", "evaluation-settings"), o("Judges", "/quality/judges")], why: "Judging, compression and classification each use a model role; without a connection they do nothing." },
    PageFlow { page: "connectors", step: "connect", depends_on: &[], feeds: &[o("Runs", "/runs")], why: "Data sources the platform reads from." },
    PageFlow { page: "integrations", step: "connect", depends_on: &[], feeds: &[p("Incident detector", "incident-detector"), o("Audit", "/settings/audit")], why: "Where alerts, telemetry and the audit export are sent." },
    PageFlow { page: "evaluation-settings", step: "review", depends_on: &[p("Model connections", "model-connections")], feeds: &[o("Quality", "/quality"), o("Incidents", "/incidents")], why: "Sets the judging ceiling; no judge can run above it." },
    PageFlow { page: "incident-detector", step: "review", depends_on: &[p("Integrations", "integrations")], feeds: &[o("Incidents", "/incidents"), o("Anomalies", "/anomalies")], why: "Turns unusual behaviour into incidents, and says where an alert goes." },
    PageFlow { page: "features", step: "extend", depends_on: &[], feeds: &[o("The pages each feature adds", "/")], why: "An optional page or check exists only when its feature is on." },
    PageFlow { page: "extensions", step: "extend", depends_on: &[p("Features", "features")], feeds: &[p("Data connectors", "connectors")], why: "Packs and connectors built by others, reviewed before they run." },
    PageFlow { page: "telemetry", step: "export", depends_on: &[p("Content privacy", "privacy")], feeds: &[o("Your observability tool", "/")], why: "Nothing leaves this install until you choose where and which fields." },
    PageFlow { page: "reconciliation", step: "export", depends_on: &[], feeds: &[p("Organization cost and budgets", "cost")], why: "Shows where recorded spend and the provider's bill differ." },
    PageFlow { page: "compliance-frameworks", step: "export", depends_on: &[p("Content privacy", "privacy"), p("Access reviews", "access-reviews")], feeds: &[p("Organization audit", "org-audit")], why: "Checks this install against GDPR, SOC 2, HIPAA, ISO 27001 or the EU AI Act and says what to fix: readiness, not certification." },
    PageFlow { page: "agentic-posture", step: "export", depends_on: &[p("Tools", "tools"), p("Agents", "agents")], feeds: &[p("Compliance frameworks", "compliance-frameworks")], why: "Checks the controls that limit agent risks (tools, identity, agent traffic, spend) against the OWASP agentic risk list: a posture check, not a compliance claim." },
    PageFlow { page: "privacy", step: "export", depends_on: &[], feeds: &[p("Telemetry export", "telemetry")], why: "Decides what content is stored at all, which limits every later export." },
];

/// The guide as JSON: `{"ok": true, "steps": [...], "pages": [...]}`.
pub fn guide_json() -> String {
    json!({"ok": true, "steps": STEPS, "pages": PAGES}).to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::{BTreeMap, BTreeSet};

    /// The keys of ADMIN_PAGES in the dashboard (`  key: {` or `  'key': {` lines after `export const ADMIN_PAGES = {`).
    fn admin_keys() -> BTreeSet<String> {
        let js = std::fs::read_to_string(concat!(env!("CARGO_MANIFEST_DIR"), "/../../dashboard/src/ds/adminLayout.js")).expect("adminLayout.js").replace("\r\n", "\n");
        let start = js.find("export const ADMIN_PAGES = {").expect("ADMIN_PAGES");
        let body = &js[start..start + js[start..].find("\n}\n").expect("end")];
        body.lines().skip(1).filter_map(|l| {
            let t = l.trim_start();
            let k = t.split(':').next()?;
            let k = k.trim_matches('\'');
            (l.starts_with("  ") && !l.starts_with("   ") && t.contains(": {") && !k.is_empty()).then(|| k.to_string())
        }).collect()
    }

    #[test]
    fn every_page_key_is_a_real_admin_page() {
        let keys = admin_keys();
        assert!(keys.contains("users") && keys.contains("incident-detector"), "parsed {} keys", keys.len());
        for s in STEPS {
            for pg in s.pages {
                assert!(keys.contains(*pg), "step {} names {pg}, which is not an Admin page", s.id);
            }
        }
        for f in PAGES {
            assert!(keys.contains(f.page), "{} is not an Admin page", f.page);
            for l in f.depends_on.iter().chain(f.feeds.iter()) {
                assert!(l.page.is_some() != l.path.is_some(), "{}: a link names a page or a path, not both", l.label);
                if let Some(k) = l.page {
                    assert!(keys.contains(k), "{} links to {k}, which is not an Admin page", f.page);
                }
            }
        }
    }

    #[test]
    fn short_labels_fit_and_icons_exist() {
        let js = std::fs::read_to_string(concat!(env!("CARGO_MANIFEST_DIR"), "/../../dashboard/src/components/NavIcon.jsx")).expect("NavIcon.jsx").replace("\r\n", "\n");
        for s in STEPS {
            assert!(!s.short.is_empty() && s.short.chars().count() <= 14, "{}: short label {:?} must be 1..=14 chars", s.id, s.short);
            assert!(js.contains(&format!("\n  {}: '", s.icon)), "{}: icon {} is not in NavIcon PATHS", s.id, s.icon);
        }
    }

    #[test]
    fn the_order_is_consistent() {
        for (i, s) in STEPS.iter().enumerate() {
            assert_eq!(s.n as usize, i + 1, "steps are numbered 1.. in order");
            assert!(!s.pages.is_empty() && !s.unlocks.is_empty());
        }
        let step_of: BTreeMap<&str, u32> = STEPS.iter().flat_map(|s| s.pages.iter().map(move |p| (*p, s.n))).collect();
        assert_eq!(step_of.len(), STEPS.iter().map(|s| s.pages.len()).sum::<usize>(), "a page is in one step");
        for f in PAGES {
            let own = STEPS.iter().find(|s| s.id == f.step).unwrap_or_else(|| panic!("{}: unknown step {}", f.page, f.step));
            assert!(own.pages.contains(&f.page), "{} is not listed in step {}", f.page, f.step);
            assert!(!f.why.is_empty());
            // something is set up before what depends on it: a dependency is in the same step or an earlier one
            for l in f.depends_on {
                if let Some(k) = l.page {
                    if let (Some(d), Some(m)) = (step_of.get(k), step_of.get(f.page)) {
                        assert!(d <= m, "{} (step {m}) depends on {k} (step {d}), which comes later", f.page);
                    }
                }
            }
        }
        let seen: BTreeSet<&str> = PAGES.iter().map(|f| f.page).collect();
        assert_eq!(seen.len(), PAGES.len(), "a page has one row");
        for s in STEPS {
            for pg in s.pages {
                assert!(seen.contains(pg), "{pg} has no depends-on or feeds row");
            }
        }
    }

    /// `dashboard/src/ds/adminFlow.fixture.json` is a checked-in copy of `guide_json()` that the dashboard's sidebar-order test
    /// (`ds/adminOrder.test.js`) reads, so the sidebar cannot drift from this table. This fails when the copy is stale; rewrite it with
    /// `CC_WRITE_ADMIN_FLOW_FIXTURE=1 cargo test -p cc-policy admin_flow`.
    #[test]
    fn the_dashboard_fixture_matches_guide_json() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../dashboard/src/ds/adminFlow.fixture.json");
        let want: serde_json::Value = serde_json::from_str(&guide_json()).unwrap();
        if std::env::var("CC_WRITE_ADMIN_FLOW_FIXTURE").as_deref() == Ok("1") {
            std::fs::write(path, serde_json::to_string_pretty(&want).unwrap() + "\n").expect("write fixture");
        }
        let got: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path).expect("adminFlow.fixture.json")).expect("fixture is JSON");
        assert_eq!(got, want, "dashboard/src/ds/adminFlow.fixture.json differs from guide_json(): rewrite it with CC_WRITE_ADMIN_FLOW_FIXTURE=1 cargo test -p cc-policy admin_flow");
    }

    #[test]
    fn the_json_carries_both_tables() {
        let v: serde_json::Value = serde_json::from_str(&guide_json()).unwrap();
        assert_eq!(v["ok"], true);
        assert_eq!(v["steps"].as_array().unwrap().len(), STEPS.len());
        assert_eq!(v["pages"][0]["page"], "users");
        assert_eq!(v["steps"][3]["signal"], "models");
        assert!(v["steps"][0]["signal"].is_null());
    }
}
