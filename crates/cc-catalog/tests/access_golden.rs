//! Golden parity for `access::decide` / `effective` / `visible_namespaces`: the matrix below was recorded from the
//! code as it was BEFORE the four-argument `decide` (A0) and must never change (`tests/access_golden.json`).
//! Re-record only with `CC_RECORD_GOLDEN=1` on code whose behaviour is meant to be the reference.
use cc_catalog::{
    decide, effective, visible_namespaces, Grant, Hierarchy, InstallMode, Node, Principal,
    Privilege,
};
use serde_json::{json, Value};

fn h() -> Hierarchy {
    let n = |id: &str, p: Option<&str>| Node {
        id: id.into(),
        parent: p.map(Into::into),
        name: id[id.find('_').unwrap() + 1..].into(),
    };
    Hierarchy::build(vec![
        n("org_default", None),
        n("cat_fin", Some("org_default")),
        n("ns_payroll", Some("cat_fin")),
        n("ns_ap", Some("cat_fin")),
        n("cat_sup", Some("org_default")),
        n("ns_tier1", Some("cat_sup")),
    ])
    .unwrap()
}

const PRIVS: [Privilege; 4] = [
    Privilege::Browse,
    Privilege::Read,
    Privilege::Content,
    Privilege::Manage,
];

fn matrix() -> Value {
    let hh = h();
    let grant_sets: Vec<Vec<Grant>> = {
        let g = |s: &str, p: Privilege| Grant {
            scope: s.into(),
            privilege: p,
        };
        let mut v = vec![vec![]];
        for p in PRIVS {
            for s in ["org_default", "cat_fin", "ns_ap", "ns_tier1", "ns_gone"] {
                v.push(vec![g(s, p)]);
            }
        }
        v.push(vec![
            g("org_default", Privilege::Browse),
            g("cat_fin", Privilege::Content),
        ]);
        v.push(vec![
            g("cat_fin", Privilege::Read),
            g("ns_payroll", Privilege::Read),
        ]);
        v.push(vec![
            g("cat_fin", Privilege::Manage),
            g("ns_payroll", Privilege::Browse),
        ]);
        v
    };
    let mut rows = vec![];
    for mode in [InstallMode::Local, InstallMode::Shared] {
        for role in ["admin", "operator", "viewer", "pusher", ""] {
            for grants in &grant_sets {
                let who = Principal {
                    sub: "u".into(),
                    role: role.into(),
                    grants: grants.clone(),
                };
                for scope in [
                    "org_default",
                    "cat_fin",
                    "ns_payroll",
                    "ns_ap",
                    "cat_sup",
                    "ns_tier1",
                    "ns_gone",
                ] {
                    for need in PRIVS {
                        let d = decide(mode, &hh, &who, scope, need);
                        rows.push(json!({"mode": mode, "role": role, "grants": grants, "scope": scope,
                            "need": need, "allowed": d.allowed, "reason": d.reason,
                            "effective": effective(mode, &hh, &who, scope)}));
                    }
                }
                for within in ["org_default", "cat_fin", "ns_ap", "ns_gone"] {
                    for need in PRIVS {
                        rows.push(json!({"visible": true, "mode": mode, "role": role, "grants": grants,
                            "within": within, "need": need,
                            "answer": visible_namespaces(mode, &hh, &who, within, need)}));
                    }
                }
            }
        }
    }
    Value::Array(rows)
}

#[test]
fn the_access_matrix_is_what_it_was_before_the_refactor() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/access_golden.json");
    let now = matrix();
    if std::env::var("CC_RECORD_GOLDEN").is_ok() {
        std::fs::write(&path, serde_json::to_string(&now).unwrap()).unwrap();
        return;
    }
    let want: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
    let (a, b) = (now.as_array().unwrap(), want.as_array().unwrap());
    assert_eq!(a.len(), b.len());
    let diffs: Vec<_> = a.iter().zip(b).filter(|(x, y)| x != y).take(5).collect();
    assert!(diffs.is_empty(), "first diffs: {diffs:?}");
}
