//! The shared use-list fixtures (`fixtures/use_list/cases.json`): every case through `use_list::call`.
use cc_catalog::use_list::call;
use serde_json::{json, Value};
use std::path::Path;

#[test]
fn use_list_fixtures() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../fixtures/use_list/cases.json");
    let doc: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let cases = doc["cases"].as_array().unwrap();
    assert!(cases.len() >= 10);
    for c in cases {
        let mut list = doc["list"].clone();
        if let Some(m) = c.get("mode") {
            list["mode"] = m.clone();
        }
        if c.get("empty") == Some(&json!(true)) {
            list["grants"] = json!([]);
        }
        if c.get("unavailable") == Some(&json!(true)) {
            list["facts_unavailable"] = json!(true);
        }
        if c.get("require_agent") == Some(&json!(true)) {
            list["require_agent"] = json!(true);
        }
        if let Some(caps) = c.get("capabilities") {
            list["capabilities"] = caps.clone();
        }
        let input = json!({"list": list, "workspace": c.get("workspace").cloned().unwrap_or(json!("ws_a")),
                           "org": c.get("org").cloned().unwrap_or(json!("org_a")), "agent": c.get("agent"),
                           "kind": c.get("kind"), "key": c["key"]});
        let out = call("use_list_decide", input).unwrap();
        let got = json!([out["verdict"], out["reason"]]);
        assert_eq!(got, c["expect"], "{}", c["name"]);
        if let Some(flag) = c.get("flag") {
            assert_eq!(&out["flag"], flag, "{}", c["name"]);
        } else {
            assert!(out.get("flag").is_none(), "{}", c["name"]);
        }
        assert_eq!(out["versions"]["use_list"], 4);
    }
}
