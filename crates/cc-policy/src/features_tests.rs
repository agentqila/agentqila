use super::*;
use crate::capabilities::{levels_from_json, Levels};
use serde_json::json;

fn community() -> StateInput { StateInput { edition: Some(Edition::Community), ..Default::default() } }

fn levels(v: Value) -> Levels { levels_from_json(&v).expect("levels") }

#[test]
fn map_unique_ownership() {
    let problems = validate(rows());
    assert!(problems.is_empty(), "{problems:?}");
    // every registry setting belongs to exactly one row
    for d in iset::registry() {
        let owners: Vec<_> = rows().iter().filter(|r| r.settings.contains(&d.name)).map(|r| r.id).collect();
        assert_eq!(owners.len(), 1, "{} owned by {owners:?}", d.name);
    }
    // every catalog row is a row of the map and its setting is the row's flag or setting
    assert!(uncovered_catalog_ids().is_empty(), "{:?}", uncovered_catalog_ids());
    for c in catalog::catalog() {
        if let Some(s) = c.setting {
            assert!(find(c.id).unwrap().settings.contains(&s), "{}", c.id);
        }
        assert_eq!(find(c.id).unwrap().shared_only, c.shared_only, "{}", c.id);
    }
    // capability ids exist
    let known: BTreeSet<String> = capabilities::builtin_entries().into_iter().map(|e| e.id).collect();
    for r in rows() {
        if let Some(c) = r.capability {
            assert!(known.contains(c), "{} names unknown capability {c}", r.id);
        }
    }
    // an ownership collision is caught
    let mut bad = rows().to_vec();
    bad.push(FeatureRow { settings: &["CC_ANOMALY"], nav: &["guard"], ..row("dup", "Dup", "Platform") });
    let p = validate(&bad);
    assert!(p.iter().any(|m| m.contains("setting CC_ANOMALY owned by")) && p.iter().any(|m| m.contains("nav key guard owned by")), "{p:?}");
}

#[test]
fn no_row_is_a_safety_control() {
    for r in rows() {
        assert!(!capabilities::is_control_name(r.id), "{}", r.id);
    }
    let bad = vec![row("guard", "Guard", "SecOps")];
    assert!(validate(&bad).iter().any(|m| m.contains("safety control")));
}

#[test]
fn requires_acyclic() {
    assert!(validate(rows()).iter().all(|m| !m.contains("requires")));
    let a = FeatureRow { requires: &["b"], ..row("a", "A", "Platform") };
    let b = FeatureRow { requires: &["a"], ..row("b", "B", "Platform") };
    assert!(validate(&[a.clone(), b]).iter().any(|m| m.contains("requires cycle")));
    let c = FeatureRow { requires: &["nope"], ..row("c", "C", "Platform") };
    assert!(validate(&[a, c]).iter().any(|m| m.contains("unknown nope")));
}

#[test]
fn defaults_mirror_the_registry() {
    for r in rows() {
        if let Some(d) = registry_default_on(r) {
            assert_eq!(r.default_on, d, "{}", r.id);
        }
    }
}

#[test]
fn feature_state_matrix() {
    let none = Levels::default();
    let st = |id: &str, i: &StateInput, l: &Levels| feature_state(id, i, l).unwrap();
    // fresh community install: setting-backed rows follow the registry default
    let i = community();
    assert_eq!(st("judges_rules", &i, &none).reason, "flag_off");
    assert!(!st("judges_rules", &i, &none).enabled && st("judges_rules", &i, &none).available);
    assert!(st("local_workspaces", &i, &none).enabled);
    assert!(st("evaluation_judging", &i, &none).enabled);
    assert!(st("runs_traces", &i, &none).allowed);
    // on by setting
    let mut on = community();
    on.settings.insert("CC_JUDGES_RULES".into(), "on".into());
    assert!(st("judges_rules", &on, &none).enabled);
    // kill switch beats the flag
    on.settings.insert("CC_JUDGES_KILL".into(), "on".into());
    let k = st("judges_rules", &on, &none);
    assert!(k.available && !k.enabled && k.reason == "killed", "{k:?}");
    // shared only
    let rv = st("role_views", &community(), &none);
    assert!(!rv.available && rv.reason == "shared_only");
    let mut shared = community();
    shared.shared = true;
    shared.settings.insert("CC_ROLE_VIEWS".into(), "on".into());
    assert!(st("role_views", &shared, &none).enabled);
    // dependency: token enforcement needs workspaces
    let mut d = community();
    d.settings.insert("CC_LOCAL_TOKEN_ENFORCEMENT".into(), "require_token".into());
    assert!(st("workspace_token_enforcement", &d, &none).enabled);
    d.settings.insert("CC_LOCAL_WORKSPACES".into(), "off".into());
    let n = st("workspace_token_enforcement", &d, &none);
    assert!(!n.enabled && n.reason == "needs:local_workspaces", "{n:?}");
    // dependency off (async coverage needs the judging ceiling)
    let mut c = community();
    c.settings.insert("CC_EVAL_JUDGING_CEILING".into(), "off".into());
    c.linked.insert("async_eval_coverage".into(), "on".into());
    assert_eq!(st("async_eval_coverage", &c, &none).reason, "needs:evaluation_judging");
    c.settings.remove("CC_EVAL_JUDGING_CEILING");
    assert!(st("async_eval_coverage", &c, &none).enabled);
    // capability policy: install, scope and preset
    let inst = levels(json!({"install": {"exclude": ["feature:anomaly-detector"]}}));
    assert_eq!(st("incident_detector", &community(), &inst).reason, "disabled_by_install");
    let org = levels(json!({"org": {"exclude": ["feature:anomaly-detector"]}}));
    assert_eq!(st("incident_detector", &community(), &org).reason, "disabled_by_scope");
    let preset = levels(json!({"install": {"preset": "minimal"}}));
    assert_eq!(st("quality_monitor", &community(), &preset).reason, "excluded_by_policy");
    // a policy exclusion wins even when the flag is on
    let mut f = community();
    f.settings.insert("CC_ANOMALY".into(), "on".into());
    assert!(st("incident_detector", &f, &none).enabled);
    assert!(!st("incident_detector", &f, &inst).enabled);
    // edition: reported, enforced only when asked
    let ent = st("capmesh_registry", &StateInput { shared: true, ..community() }, &none);
    assert_eq!(ent.edition, "enterprise");
    assert!(ent.available, "not enforced: community equals today");
    let enforced = StateInput { enforce_edition: true, shared: true, ..community() };
    let e = st("capmesh_registry", &enforced, &none);
    assert!(!e.available && e.reason == "not_in_edition", "{e:?}");
    let up = StateInput { edition: Some(Edition::Enterprise), ..enforced };
    assert!(st("capmesh_registry", &up, &none).available);
    // role permission
    let mut p = StateInput { shared: true, ..community() };
    p.linked.insert("a2a_gateway".into(), "on".into());
    p.permissions = Some(["read".to_string()].into());
    let r = st("a2a_gateway", &p, &none);
    assert!(r.enabled && !r.allowed && r.reason == "role_lacks:config", "{r:?}");
    p.permissions = Some(["config".to_string()].into());
    assert!(st("a2a_gateway", &p, &none).allowed);
    // unknown id
    assert!(feature_state("nope", &i, &none).is_none());
}

fn snapshot() -> String {
    let none = Levels::default();
    let i = community();
    let mut out = String::new();
    for r in rows() {
        let s = feature_state(r.id, &i, &none).unwrap();
        out.push_str(&format!("{} available={} enabled={} reason={}\n", s.id, s.available, s.enabled, s.reason));
    }
    out
}

/// Community equals today: the state of every row for a fresh install is pinned. A change here is a behaviour change.
#[test]
fn community_snapshot_unchanged() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/features_community.snapshot");
    if std::env::var("CC_UPDATE_SNAPSHOT").is_ok() {
        std::fs::write(path, snapshot()).unwrap();
    }
    let want = std::fs::read_to_string(path).expect("snapshot file");
    assert_eq!(snapshot().replace("\r\n", "\n"), want.replace("\r\n", "\n"));
    // community with the edition enforced equals community unenforced for community rows
    let none = Levels::default();
    let enforced = StateInput { enforce_edition: true, shared: false, ..community() };
    for r in rows().iter().filter(|r| r.edition == Edition::Community) {
        assert_eq!(feature_state(r.id, &enforced, &none), feature_state(r.id, &community(), &none), "{}", r.id);
    }
    // every setting-backed row is on exactly when the registry default says so
    for r in rows() {
        if let Some(d) = registry_default_on(r) {
            assert_eq!(feature_state(r.id, &community(), &none).unwrap().enabled, d, "{}", r.id);
        }
    }
}

#[test]
fn json_round_trip() {
    let m: Value = serde_json::from_str(&map_json()).unwrap();
    assert_eq!(m["features"].as_array().unwrap().len(), rows().len());
    let s: Value = serde_json::from_str(&state_json(r#"{"settings":{"CC_JUDGES_RULES":"on"},"levels":{}}"#, None)).unwrap();
    let j = s["states"].as_array().unwrap().iter().find(|x| x["id"] == "judges_rules").unwrap().clone();
    assert_eq!(j["enabled"], true);
    let e: Value = serde_json::from_str(&explain_json("requires_none_here", "{}")).unwrap();
    assert_eq!(e["ok"], false);
    let e: Value = serde_json::from_str(&explain_json("local_workspaces", "{}")).unwrap();
    assert_eq!(e["dependents"], json!(["workspace_token_enforcement"]));
}
