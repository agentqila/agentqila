//! The derived scope of the Context catalog pages: which catalogs a level of the organization shows.
//!
//! The built data model has Organization > Catalog > Namespace > Asset, workspaces bound to catalogs (`cc_workspace_bindings`) and
//! workspaces owned by one department (`cc_workspace_departments`); a department owns no catalog or namespace itself and bindings are
//! catalog-level. So the levels are DERIVED (docs/superpowers/decisions/2026-11-26-catalog-scope-derived.md), one rule each:
//!
//! * `org`: every catalog (the organization view; an organization admin always keeps it).
//! * `workspace:<id>`: the catalogs bound to that workspace.
//! * `department:<id>`: the union of the catalogs bound to any workspace the department owns.
//!
//! This only NARROWS what a caller already sees: access decisions (grants, binding caps) stay with the existing Rust access path, and a
//! catalog outside the derived set is simply not part of the tree for that request. When a department or namespace owner exists in the
//! data model this module is where the rule is replaced.

use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::BTreeSet;

/// One workspace-to-catalog binding.
#[derive(Debug, Deserialize)]
pub struct Bind(pub String, pub String);

/// One workspace-to-department row.
#[derive(Debug, Deserialize)]
pub struct WsDept(pub String, pub String);

/// A parsed scope.
#[derive(Debug, PartialEq)]
pub enum Level {
    /// The whole organization.
    Org,
    /// One department.
    Department(String),
    /// One workspace.
    Workspace(String),
}

/// `org`, `department:<id>` or `workspace:<id>` (ids are plain: letters, digits, `_`, `-`, up to 64 characters).
pub fn parse(scope: &str) -> Result<Level, String> {
    let s = scope.trim();
    if s == "org" || s.is_empty() {
        return Ok(Level::Org);
    }
    let (kind, id) = s.split_once(':').ok_or_else(|| format!("unknown scope {s:?}"))?;
    let ok = !id.is_empty() && id.len() <= 64 && id.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
    if !ok {
        return Err(format!("bad scope id in {s:?}"));
    }
    match kind {
        "department" => Ok(Level::Department(id.to_string())),
        "workspace" => Ok(Level::Workspace(id.to_string())),
        _ => Err(format!("unknown scope {s:?}")),
    }
}

/// The derived answer: `{level, id, all, catalogs, workspaces, rule}`. `all` is true only for the organization.
pub fn scope_catalogs(scope: &str, catalogs: &[String], binds: &[Bind], ws_dept: &[WsDept]) -> Result<Value, String> {
    let level = parse(scope)?;
    let known: BTreeSet<&String> = catalogs.iter().collect();
    let pick = |ws: &BTreeSet<&str>| -> Vec<String> {
        let set: BTreeSet<&String> = binds.iter().filter(|b| ws.contains(b.0.as_str()) && known.contains(&b.1)).map(|b| &b.1).collect();
        set.into_iter().cloned().collect()
    };
    Ok(match level {
        Level::Org => json!({"level": "org", "id": null, "all": true, "catalogs": catalogs, "workspaces": [],
            "rule": "The organization shows every catalog."}),
        Level::Workspace(id) => {
            let ws: BTreeSet<&str> = [id.as_str()].into_iter().collect();
            json!({"level": "workspace", "id": id, "all": false, "catalogs": pick(&ws), "workspaces": [id],
                "rule": "A workspace shows the catalogs bound to it."})
        }
        Level::Department(id) => {
            let owned: BTreeSet<&str> = ws_dept.iter().filter(|r| r.1 == id).map(|r| r.0.as_str()).collect();
            let list: Vec<&str> = owned.iter().copied().collect();
            json!({"level": "department", "id": id, "all": false, "catalogs": pick(&owned), "workspaces": list,
                "rule": "A department shows the union of the catalogs bound to the workspaces it owns."})
        }
    })
}

/// JSON entry point for Python: `catalogs_json` = `["cat_a", ...]`, `binds_json` = `[["ws","cat"], ...]`, `ws_dept_json` = `[["ws","dep"], ...]`.
pub fn scope_catalogs_json(scope: &str, catalogs_json: &str, binds_json: &str, ws_dept_json: &str) -> Result<String, String> {
    let c: Vec<String> = serde_json::from_str(catalogs_json).map_err(|e| format!("catalogs: {e}"))?;
    let b: Vec<Bind> = serde_json::from_str(binds_json).map_err(|e| format!("bindings: {e}"))?;
    let d: Vec<WsDept> = serde_json::from_str(ws_dept_json).map_err(|e| format!("departments: {e}"))?;
    scope_catalogs(scope, &c, &b, &d).map(|v| v.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> { v.iter().map(|x| x.to_string()).collect() }
    fn binds() -> Vec<Bind> {
        vec![Bind("ws_cc".into(), "cat_a".into()), Bind("ws_cc".into(), "cat_b".into()), Bind("ws_fin".into(), "cat_b".into()),
             Bind("ws_fin".into(), "cat_c".into()), Bind("ws_x".into(), "cat_gone".into())]
    }
    fn depts() -> Vec<WsDept> {
        vec![WsDept("ws_cc".into(), "dep_gen".into()), WsDept("ws_fin".into(), "dep_fin".into()), WsDept("ws_x".into(), "dep_gen".into())]
    }
    fn cats(v: &Value) -> Vec<String> { v["catalogs"].as_array().unwrap().iter().map(|c| c.as_str().unwrap().to_string()).collect() }

    #[test]
    fn organization_shows_everything() {
        let v = scope_catalogs("org", &s(&["cat_a", "cat_b", "cat_c", "cat_d"]), &binds(), &depts()).unwrap();
        assert_eq!(v["all"], true);
        assert_eq!(cats(&v), s(&["cat_a", "cat_b", "cat_c", "cat_d"]));
        assert_eq!(scope_catalogs("", &s(&["cat_a"]), &[], &[]).unwrap()["level"], "org");
    }

    #[test]
    fn a_workspace_shows_only_its_bound_catalogs_and_never_an_unbound_one() {
        let all = s(&["cat_a", "cat_b", "cat_c", "cat_d"]);
        assert_eq!(cats(&scope_catalogs("workspace:ws_cc", &all, &binds(), &depts()).unwrap()), s(&["cat_a", "cat_b"]));
        assert_eq!(cats(&scope_catalogs("workspace:ws_fin", &all, &binds(), &depts()).unwrap()), s(&["cat_b", "cat_c"]));
        // no binding at all: the honest empty answer, not everything
        let none = scope_catalogs("workspace:ws_new", &all, &binds(), &depts()).unwrap();
        assert!(cats(&none).is_empty() && none["all"] == false);
        // a binding to a catalog that no longer exists is ignored
        assert!(cats(&scope_catalogs("workspace:ws_x", &all, &binds(), &depts()).unwrap()).is_empty());
    }

    #[test]
    fn a_department_is_the_union_of_its_workspaces_bindings() {
        let all = s(&["cat_a", "cat_b", "cat_c", "cat_d"]);
        let g = scope_catalogs("department:dep_gen", &all, &binds(), &depts()).unwrap();
        assert_eq!(cats(&g), s(&["cat_a", "cat_b"]));
        assert_eq!(g["workspaces"], json!(["ws_cc", "ws_x"]));
        assert_eq!(cats(&scope_catalogs("department:dep_fin", &all, &binds(), &depts()).unwrap()), s(&["cat_b", "cat_c"]));
        assert!(cats(&scope_catalogs("department:dep_empty", &all, &binds(), &depts()).unwrap()).is_empty());
    }

    #[test]
    fn bad_scopes_are_errors_and_the_json_entry_round_trips() {
        for bad in ["team:x", "workspace:", "workspace:a b", "department:../x", "nonsense"] {
            assert!(scope_catalogs(bad, &[], &[], &[]).is_err(), "{bad}");
        }
        let out = scope_catalogs_json("workspace:ws_cc", "[\"cat_a\",\"cat_b\"]", "[[\"ws_cc\",\"cat_a\"]]", "[]").unwrap();
        let v: Value = serde_json::from_str(&out).unwrap();
        assert_eq!(cats(&v), s(&["cat_a"]));
        assert!(scope_catalogs_json("org", "nope", "[]", "[]").is_err());
    }
}
