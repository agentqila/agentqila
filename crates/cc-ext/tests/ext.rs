use cc_ext::conformance::{run_suite, Reply};
use cc_ext::{integrity, lifecycle, manifest, perm, remote, run_op};
use serde_json::{json, Map, Value};

const SEED: &str = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";

fn pack() -> Value {
    json!({"schema": 1, "id": "acme.starter", "name": "Starter pack", "version": "1.0.0", "license": "MIT",
           "publisher": {"id": "acme", "name": "Acme"}, "kind": "pack", "compat": {"context_compiler": ">=0.1 <1.0"},
           "permissions": ["data.read:cost", "ui.widget"],
           "provides": {"connector_presets": [{"id": "local-collector", "label": "Local collector", "kind": "alert_webhook", "config": {"url": "http://127.0.0.1:4318/hook"}}]}})
}

fn remote_manifest() -> Value {
    json!({"schema": 1, "id": "acme.hec", "name": "HEC sink", "version": "1.0.0", "license": "MIT",
           "publisher": {"id": "acme", "name": "Acme"}, "kind": "connector", "compat": {"context_compiler": ">=0.1 <1.0", "contract": 1},
           "permissions": ["connector.sink", "data.read:runs_metadata", "egress:hooks.example.com", "secret.ref:ACME_HEC_SECRET"],
           "remote": {"endpoint": "https://hooks.example.com/cc", "secret_ref": "env:ACME_HEC_SECRET", "timeout_ms": 1500}})
}

fn problems(v: &Value) -> Vec<String> {
    v["problems"].as_array().unwrap().iter().map(|p| p["code"].as_str().unwrap().to_string()).collect()
}

#[test]
fn manifest_validation_table() {
    assert!(manifest::validate(&remote_manifest())["ok"].as_bool().unwrap(), "{:?}", manifest::validate(&remote_manifest()));
    let cases: Vec<(&str, Box<dyn Fn(&mut Value)>, &str)> = vec![
        ("unknown top field", Box::new(|m| m["extra"] = json!(1)), "unknown_field"),
        ("bad id", Box::new(|m| m["id"] = json!("Acme_Hec")), "bad_id"),
        ("publisher mismatch", Box::new(|m| m["publisher"]["id"] = json!("other")), "publisher_id_mismatch"),
        ("bad version", Box::new(|m| m["version"] = json!("1.0")), "bad_version"),
        ("wasm refused", Box::new(|m| m["kind"] = json!("wasm")), "tier_not_available"),
        ("unknown kind", Box::new(|m| m["kind"] = json!("magic")), "bad_kind"),
        ("incompatible", Box::new(|m| m["compat"]["context_compiler"] = json!(">=9.0")), "incompatible"),
        ("contract mismatch", Box::new(|m| m["compat"]["contract"] = json!(7)), "contract_mismatch"),
        ("unknown permission", Box::new(|m| m["permissions"] = json!(["root"])), "unknown_permission"),
        ("egress undeclared endpoint", Box::new(|m| m["remote"]["endpoint"] = json!("https://evil.example.org/x")), "egress_undeclared"),
        ("endpoint credentials", Box::new(|m| m["remote"]["endpoint"] = json!("https://u:p@hooks.example.com/")), "bad_url"),
        ("secret value not ref", Box::new(|m| m["remote"]["secret_ref"] = json!("sk-live-abc123")), "bad_secret_ref"),
        ("secret permission missing", Box::new(|m| m["permissions"] = json!(["connector.sink", "egress:hooks.example.com"])), "secret_permission_missing"),
        ("family missing", Box::new(|m| m["permissions"] = json!(["egress:hooks.example.com", "secret.ref:ACME_HEC_SECRET"])), "family_permission_missing"),
        ("timeout range", Box::new(|m| m["remote"]["timeout_ms"] = json!(5)), "out_of_range"),
        ("fail closed on non audit", Box::new(|m| m["remote"]["failure_mode"] = json!("closed")), "fail_closed_not_allowed"),
        ("remote missing", Box::new(|m| { m.as_object_mut().unwrap().remove("remote"); }), "required"),
        ("bad hash", Box::new(|m| m["integrity"] = json!({"content_hash": "xyz"})), "bad_hash"),
        ("bad file path", Box::new(|m| m["integrity"] = json!({"files": [{"path": "../x", "sha256": "a".repeat(64)}]})), "bad_file_entry"),
    ];
    for (name, f, code) in cases {
        let mut m = remote_manifest();
        f(&mut m);
        let r = manifest::validate(&m);
        assert!(!r["ok"].as_bool().unwrap(), "{name}");
        assert!(problems(&r).iter().any(|c| c == code), "{name}: wanted {code}, got {:?}", problems(&r));
    }
    // packs
    assert!(manifest::validate(&pack())["ok"].as_bool().unwrap(), "{:?}", manifest::validate(&pack()));
    let mut p = pack();
    p["permissions"] = json!(["egress:x.example.com"]);
    assert!(problems(&manifest::validate(&p)).contains(&"pack_permission_not_allowed".to_string()));
    let mut p = pack();
    p["remote"] = json!({});
    assert!(problems(&manifest::validate(&p)).contains(&"pack_has_no_remote".to_string()));
    let mut p = pack();
    p["provides"] = json!({"bogus": []});
    assert!(problems(&manifest::validate(&p)).contains(&"unknown_section".to_string()));
    let mut p = pack();
    p["provides"]["connector_presets"][0]["kind"] = json!("nope");
    assert!(problems(&manifest::validate(&p)).contains(&"unknown_kind".to_string()));
    // optional judge and rule sections are accepted and reported as not applied
    let mut p = pack();
    p["provides"]["judges"] = json!([{"id": "j1"}]);
    assert!(manifest::validate(&p)["ok"].as_bool().unwrap());
    let a = cc_ext::pack::applies(&p);
    assert_eq!(a["not_applied"]["judges"], json!(1));
    // not an object, and yaml
    assert!(!manifest::validate(&json!([]))["ok"].as_bool().unwrap());
    assert!(manifest::validate_text("schema: 1\nid: acme.x").get("manifest").is_some());
    assert_eq!(problems(&manifest::validate_text("a: [unclosed
  - : :")), vec!["unparseable"]);
    // compat ranges
    assert_eq!(manifest::compat_check(">=0.5 <0.7", "0.6.1"), Ok(true));
    assert_eq!(manifest::compat_check(">=0.5 <0.7", "0.7.0"), Ok(false));
    assert!(manifest::compat_check("wat", "0.6.0").is_err());
}

#[test]
fn permission_risk_table() {
    let risky = ["content.read", "egress:hooks.example.com", "action.write:rotate_key", "code.sandbox"];
    let safe = ["data.read:cost", "data.read:runs_metadata", "ui.widget", "ui.nav", "secret.ref:MY_SECRET", "connector.sink", "connector.judge"];
    for p in risky {
        assert!(perm::parse(p).unwrap().risky(), "{p}");
    }
    for p in safe {
        assert!(!perm::parse(p).unwrap().risky(), "{p}");
    }
    for (p, code) in [("data.read:prompts", "unknown_data_group"), ("egress:*.example.com", "bad_egress_host"), ("egress:https://a.com/x", "bad_egress_host"),
                      ("egress:a.com:443", "bad_egress_host"), ("secret.ref:lower", "bad_secret_name"), ("action.write:guard_off", "non_addressable"),
                      ("action.write:audit.delete", "non_addressable"), ("action.write:feature-switch", "non_addressable"), ("action.write:extension_kill", "non_addressable"),
                      ("connector.wat", "unknown_connector_family"), ("root", "unknown_permission"), ("", "unknown_permission")] {
        assert_eq!(perm::parse(p).unwrap_err(), code, "{p}");
    }
    let c = perm::classify_value(&["data.read:cost".into(), "egress:a.example.com".into()]);
    assert_eq!(c["risky"], json!(true));
    assert!(c["items"][1]["words"].as_str().unwrap().contains("a.example.com"));
    assert_eq!(perm::classify_value(&["ui.nav".into(), "ui.nav".into()])["error"], json!("duplicate_permission"));
    // diff: widening needs review, risky widening needs approval, narrowing needs nothing
    let d = perm::diff_value(&["data.read:cost".into()], &["data.read:cost".into(), "data.read:quality".into()]);
    assert_eq!((d["widened"].as_bool(), d["needs_approval"].as_bool()), (Some(true), Some(false)));
    let d = perm::diff_value(&["data.read:cost".into()], &["data.read:cost".into(), "egress:x.example.com".into()]);
    assert_eq!(d["needs_approval"], json!(true));
    let d = perm::diff_value(&["data.read:cost".into(), "egress:x.example.com".into()], &["data.read:cost".into()]);
    assert_eq!((d["widened"].as_bool(), d["needs_approval"].as_bool()), (Some(false), Some(false)));
}

fn sealed(seed: Option<&str>) -> Value {
    let mut files = Map::new();
    files.insert("pack.json".into(), json!(integrity::sha256_hex(b"hello")));
    integrity::seal_value(&pack(), &files, seed, "acme-2026")
}

#[test]
fn hash_and_signature_verify() {
    // sha256 known vector and hmac RFC 4231 case 1
    assert_eq!(integrity::sha256_hex(b"abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    let mac = remote::hmac_sha256(&[0x0b; 20], b"Hi There");
    assert_eq!(integrity::hex(&mac), "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7");
    // canonical form ignores key order
    assert_eq!(integrity::canonical(&json!({"b": 1, "a": {"d": 2, "c": 3}})), r#"{"a":{"c":3,"d":2},"b":1}"#);
    let pk = integrity::public_key_hex(SEED).unwrap();
    let mut trusted = Map::new();
    trusted.insert("acme-2026".into(), json!(pk));
    // unsigned
    let u = sealed(None);
    let r = integrity::verify_value(&u, None, &trusted);
    assert_eq!((r["ok"].as_bool(), r["signature"].as_str()), (Some(true), Some("unsigned")));
    assert!(r["label"].as_str().unwrap().contains("Unsigned"));
    // signed and trusted
    let s = sealed(Some(SEED));
    let r = integrity::verify_value(&s, None, &trusted);
    assert_eq!(r["signature"], json!("trusted"), "{r}");
    // signed, key not trusted
    let r = integrity::verify_value(&s, None, &Map::new());
    assert_eq!((r["ok"].as_bool(), r["signature"].as_str()), (Some(true), Some("untrusted_key")));
    // file bytes
    let mut act = Map::new();
    act.insert("pack.json".into(), json!(integrity::sha256_hex(b"hello")));
    assert_eq!(integrity::verify_value(&s, Some(&act), &trusted)["ok"], json!(true));
    act.insert("pack.json".into(), json!(integrity::sha256_hex(b"HELLO")));
    assert_eq!(integrity::verify_value(&s, Some(&act), &trusted)["problems"][0]["code"], json!("file_hash_mismatch"));
    let mut extra = Map::new();
    extra.insert("pack.json".into(), json!(integrity::sha256_hex(b"hello")));
    extra.insert("evil.sh".into(), json!("00"));
    assert_eq!(integrity::verify_value(&s, Some(&extra), &trusted)["problems"][0]["code"], json!("file_unlisted"));
    // a manifest sealed twice is stable
    assert_eq!(integrity::content_hash(&s), integrity::content_hash(&sealed(Some(SEED))));
}

#[test]
fn tampered_manifest_refused() {
    let pk = integrity::public_key_hex(SEED).unwrap();
    let mut trusted = Map::new();
    trusted.insert("acme-2026".into(), json!(pk));
    for field_edit in [|m: &mut Value| m["permissions"] = json!(["data.read:cost", "ui.widget", "egress:evil.example.com"]),
                       |m: &mut Value| m["version"] = json!("9.9.9"),
                       |m: &mut Value| m["integrity"]["files"][0]["sha256"] = json!("f".repeat(64))] {
        let mut m = sealed(Some(SEED));
        field_edit(&mut m);
        let r = integrity::verify_value(&m, None, &trusted);
        assert_eq!(r["ok"], json!(false), "{r}");
        assert_eq!(r["hash_ok"], json!(false));
        assert_eq!(r["signature"], json!("invalid"));
    }
    // a swapped signature by another key is invalid, not merely untrusted
    let mut m = sealed(Some(SEED));
    let other = integrity::sign_value("ff".repeat(32).as_str(), &integrity::content_hash(&m));
    m["integrity"]["signature"]["public_key"] = other["public_key"].clone();
    m["integrity"]["signature"]["value"] = json!("00".repeat(64));
    assert_eq!(integrity::verify_value(&m, None, &trusted)["signature"], json!("invalid"));
    // a signature with the hash stripped is invalid
    let mut m = sealed(Some(SEED));
    m["integrity"].as_object_mut().unwrap().remove("content_hash");
    assert_eq!(integrity::verify_value(&m, None, &trusted)["signature"], json!("invalid"));
    // and the lifecycle refuses it everywhere, even locally
    let d = lifecycle::decide(&json!({"action": "install", "status": "", "kind": "pack", "hash_ok": false, "signature": "invalid", "shared": false, "flags": {"extensions": true}}));
    assert_eq!(d["code"], json!("integrity_failed"));
}

fn lc(extra: Value) -> Value {
    let mut base = json!({"status": "", "enabled_scopes": [], "kind": "pack", "risky": false, "shared": false, "hash_ok": true, "signature": "trusted",
                          "allow_unsigned": false, "flags": {"extensions": true, "extensions_remote": true}, "requester": "alice", "active_admins": 2});
    for (k, v) in extra.as_object().unwrap() {
        base[k] = v.clone();
    }
    lifecycle::decide(&base)
}

#[test]
fn lifecycle_state_machine() {
    // happy path
    let d = lc(json!({"action": "install"}));
    assert_eq!(d["new_status"], json!("installed"));
    assert_eq!(lc(json!({"action": "enable", "status": "installed", "scope": "instance"}))["code"], json!("not_reviewed"));
    assert_eq!(lc(json!({"action": "review", "status": "installed"}))["new_status"], json!("reviewed"));
    let e = lc(json!({"action": "enable", "status": "reviewed", "scope": "instance"}));
    assert_eq!((e["new_status"].as_str(), e["enabled_scopes"].clone()), (Some("enabled"), json!(["instance"])));
    // per scope: org and workspace exist only when shared
    assert_eq!(lc(json!({"action": "enable", "status": "reviewed", "scope": "org"}))["code"], json!("scope_unavailable"));
    let e = lc(json!({"action": "enable", "status": "enabled", "enabled_scopes": ["instance"], "scope": "workspace", "shared": true}));
    assert_eq!(e["enabled_scopes"], json!(["instance", "workspace"]));
    // the department rung (2026-11-24): a department scope is enabled like the others, only on a shared install
    assert_eq!(lc(json!({"action": "enable", "status": "reviewed", "scope": "department"}))["code"], json!("scope_unavailable"));
    let e = lc(json!({"action": "enable", "status": "enabled", "enabled_scopes": ["instance"], "scope": "department", "shared": true}));
    assert_eq!(e["enabled_scopes"], json!(["instance", "department"]));
    // disable one scope keeps it enabled; the last one disables
    let dd = lc(json!({"action": "disable", "status": "enabled", "enabled_scopes": ["instance", "workspace"], "scope": "workspace"}));
    assert_eq!((dd["new_status"].as_str(), dd["enabled_scopes"].clone()), (Some("enabled"), json!(["instance"])));
    assert_eq!(lc(json!({"action": "disable", "status": "enabled", "enabled_scopes": ["instance"], "scope": "all"}))["new_status"], json!("disabled"));
    assert_eq!(lc(json!({"action": "disable", "status": "reviewed"}))["code"], json!("not_enabled"));
    assert_eq!(lc(json!({"action": "remove", "status": "enabled", "enabled_scopes": ["instance"]}))["new_status"], json!("removed"));
    assert_eq!(lc(json!({"action": "install", "status": "enabled"}))["code"], json!("already_installed"));
    // unsigned: allowed locally, refused on shared unless allowed
    assert_eq!(lc(json!({"action": "install", "signature": "unsigned"}))["allowed"], json!(true));
    assert_eq!(lc(json!({"action": "install", "signature": "unsigned", "shared": true}))["code"], json!("unsigned_refused_shared"));
    assert_eq!(lc(json!({"action": "install", "signature": "unsigned", "shared": true, "allow_unsigned": true}))["allowed"], json!(true));
    // flags: off refuses turning on, never refuses turning off
    assert_eq!(lc(json!({"action": "install", "flags": {"extensions": false}}))["code"], json!("feature_off"));
    assert_eq!(lc(json!({"action": "disable", "status": "enabled", "enabled_scopes": ["instance"], "flags": {"extensions": false}}))["allowed"], json!(true));
    assert_eq!(lc(json!({"action": "install", "kind": "connector", "flags": {"extensions": true, "extensions_remote": false}}))["code"], json!("remote_feature_off"));
    assert_eq!(lc(json!({"action": "install", "kind": "wasm"}))["code"], json!("tier_not_available"));
    // tamper after install: enable re-checks
    assert_eq!(lc(json!({"action": "enable", "status": "reviewed", "scope": "instance", "hash_ok": false}))["code"], json!("integrity_failed"));
    // update: no new permission keeps state; a new one resets to installed
    let u = lc(json!({"action": "update", "status": "enabled", "enabled_scopes": ["instance"], "old_version": "1.0.0", "new_version": "1.1.0",
                      "old_permissions": ["data.read:cost"], "new_permissions": ["data.read:cost"]}));
    assert_eq!(u["new_status"], json!("enabled"));
    let u = lc(json!({"action": "update", "status": "enabled", "enabled_scopes": ["instance"], "old_version": "1.0.0", "new_version": "1.1.0",
                      "old_permissions": ["data.read:cost"], "new_permissions": ["data.read:cost", "egress:x.example.com"]}));
    assert_eq!((u["new_status"].as_str(), u["needs_approval"].as_bool()), (Some("installed"), Some(true)));
    assert_eq!(lc(json!({"action": "update", "status": "enabled", "old_version": "1.1.0", "new_version": "1.0.0"}))["code"], json!("version_not_newer"));
    assert_eq!(lc(json!({"action": "update", "status": "enabled", "old_version": "1.0.0", "new_version": "1.1.0", "kind": "pack", "new_kind": "connector"}))["code"], json!("kind_changed"));
}

#[test]
fn risky_needs_second_approver() {
    let base = json!({"action": "enable", "status": "reviewed", "scope": "org", "kind": "connector", "risky": true, "shared": true, "requester": "alice"});
    let go = |x: Value| { let mut b = base.clone(); for (k, v) in x.as_object().unwrap() { b[k] = v.clone(); } lc(b) };
    let p = go(json!({}));
    assert_eq!((p["allowed"].as_bool(), p["code"].as_str(), p["needs_approval"].as_bool()), (Some(false), Some("pending"), Some(true)));
    let s = go(json!({"approver": "alice"}));
    assert_eq!((s["allowed"].as_bool(), s["code"].as_str()), (Some(false), Some("self_approval")));
    let a = go(json!({"approver": "bob"}));
    assert_eq!((a["allowed"].as_bool(), a["new_status"].as_str()), (Some(true), Some("enabled")));
    assert_eq!(a["approval"]["code"], json!("approved"));
    // a solo admin may opt in, audited with a marker
    let solo = go(json!({"approver": "alice", "solo_optin": true, "active_admins": 1}));
    assert_eq!(solo["allowed"], json!(true));
    assert!(solo["marker"].as_str().unwrap().contains("SELF-APPROVED"));
    // a local single-user install: the confirmation is the approval
    assert_eq!(go(json!({"shared": false, "scope": "instance"}))["allowed"], json!(true));
    // a non-risky one never needs it
    assert_eq!(go(json!({"risky": false}))["allowed"], json!(true));
    // kill and disable never need approval and never depend on flags
    let k = lc(json!({"action": "kill", "status": "enabled", "enabled_scopes": ["org"], "shared": true, "flags": {"extensions": false}}));
    assert_eq!((k["allowed"].as_bool(), k["new_status"].as_str()), (Some(true), Some("killed")));
    assert_eq!(lc(json!({"action": "enable", "status": "killed", "scope": "instance"}))["code"], json!("killed"));
    assert_eq!(lc(json!({"action": "unkill", "status": "killed"}))["new_status"], json!("disabled"));
}

#[test]
fn egress_undeclared_refused() {
    let hosts = vec!["hooks.example.com".to_string()];
    assert_eq!(remote::egress_value(&hosts, "https://evil.example.org/x", true)["reason"], json!("egress_undeclared"));
    // a redirect hop to another host is the same check
    assert_eq!(remote::egress_value(&hosts, "https://other.example.com/next", true)["reason"], json!("egress_undeclared"));
    assert_eq!(remote::egress_value(&hosts, "https://hooks.example.com/cc/v1/event", true)["ok"], json!(true));
    // declared, but the connector egress rules still apply
    for u in ["http://169.254.169.254/", "https://127.0.0.1/", "https://10.0.0.5/"] {
        let h = vec![u.split('/').nth(2).unwrap().to_string()];
        assert_eq!(remote::egress_value(&h, u, true)["ok"], json!(false), "{u}");
    }
    assert_eq!(remote::egress_value(&["localhost".into()], "http://localhost:9000/x", false)["ok"], json!(true));
    assert_eq!(remote::egress_value(&["localhost".into()], "http://localhost:9000/x", true)["ok"], json!(false));
    assert_eq!(remote::egress_value(&hosts, "not a url", true)["reason"], json!("bad_url"));
}

#[test]
fn timeout_failopen() {
    let f = |kind: &str, mode: &str, outcome: &str, attempt: u64| remote::failure_value(&json!({"kind": kind, "failure_mode": mode, "outcome": outcome,
        "attempt": attempt, "first_at_ms": 0, "now_ms": 1000, "jitter_seed": 1}));
    // judge and enrichment: a timeout never blocks, never retries inline
    for k in ["judge", "enrichment"] {
        for o in ["timeout", "network", "http:500", "bad_response", "refused"] {
            assert_eq!(f(k, "open", o, 1)["action"], json!("skip"), "{k} {o}");
        }
        // fail-closed is not a thing for them even if asked
        assert_eq!(f(k, "closed", "timeout", 1)["action"], json!("skip"));
    }
    // a sink retries, then dead-letters; the request path is never blocked when open
    assert_eq!(f("connector", "open", "timeout", 1)["action"], json!("retry"));
    assert_eq!(f("connector", "open", "timeout", 4)["action"], json!("dead_letter"));
    assert_eq!(f("connector", "open", "refused", 1)["action"], json!("dead_letter"));
    assert_eq!(f("connector", "open", "http:400", 1)["action"], json!("dead_letter"));
    assert_eq!(f("connector", "open", "ok", 1)["action"], json!("proceed"));
    // an audit sink may be fail-closed: it blocks only after the budget is spent
    assert_eq!(f("connector", "closed", "timeout", 1)["action"], json!("retry"));
    assert_eq!(f("connector", "closed", "timeout", 4)["action"], json!("block"));
    assert_eq!(f("connector", "closed", "timeout", 4)["error_class"], json!("timeout"));
}

#[test]
fn data_minimisation_and_signing() {
    let req = |perms: Value, data: Value| remote::prepare_value(&json!({"kind": "connector", "extension": "acme.hec", "call_id": "c1", "ts": 5, "group": "cost",
        "permissions": perms, "data": data, "content_allowed": true}));
    // group must be granted
    assert_eq!(req(json!(["data.read:quality"]), json!({})).unwrap_err(), "group_not_granted");
    // content keys are removed, even nested, without content.read
    let b = req(json!(["data.read:cost"]), json!({"cost_usd": 1, "prompt": "secret", "nested": {"Content": "x", "ok": 2}, "list": [{"messages": []}]})).unwrap();
    assert_eq!(b["data"], json!({"cost_usd": 1, "nested": {"ok": 2}, "list": [{}]}));
    // content.read plus the host's content_allowed keeps them
    let b = req(json!(["data.read:cost", "content.read"]), json!({"prompt": "p"})).unwrap();
    assert_eq!(b["data"]["prompt"], json!("p"));
    // signature round trip, wrong secret, tamper, stale
    let body = b.to_string();
    let h = remote::headers_value("s3cret", 1000, "c1", &body);
    let sig = h["X-CC-Signature"].as_str().unwrap();
    assert_eq!(remote::verify_call("s3cret", "1000", "c1", sig, &body, 1100), Ok(()));
    assert_eq!(remote::verify_call("other", "1000", "c1", sig, &body, 1100), Err("bad_signature"));
    assert_eq!(remote::verify_call("s3cret", "1000", "c1", sig, &format!("{body} "), 1100), Err("bad_signature"));
    assert_eq!(remote::verify_call("s3cret", "1000", "c1", sig, &body, 5000), Err("stale_timestamp"));
    assert_eq!(remote::verify_call("s3cret", "", "c1", sig, &body, 1100), Err("missing_header"));
}

#[test]
fn response_schemas() {
    let r = |kind: &str, status: u64, body: &str| remote::response_value(kind, status, body, "acme.x");
    assert_eq!(r("connector", 200, r#"{"ok": true}"#)["ok"], json!(true));
    assert_eq!(r("connector", 200, r#"{"ok": false, "retry": true, "error": "busy"}"#)["retry"], json!(true));
    assert_eq!(r("connector", 503, "")["retry"], json!(true));
    assert_eq!(r("connector", 400, "")["retry"], json!(false));
    assert_eq!(r("connector", 200, "[]")["errors"][0]["code"], json!("not_json_object"));
    assert_eq!(r("connector", 200, "{}")["errors"][0]["code"], json!("missing_ok"));
    assert_eq!(r("judge", 200, r#"{"ok": true, "score": 0.75, "label": "good"}"#)["result"]["score"], json!(0.75));
    assert_eq!(r("judge", 200, r#"{"ok": true, "score": 1.5}"#)["errors"][0]["code"], json!("bad_score"));
    assert_eq!(r("judge", 200, r#"{"ok": true}"#)["ok"], json!(false));
    let e = r("enrichment", 200, r#"{"ok": true, "fields": {"team": "red", "n": 3}}"#);
    assert_eq!(e["result"]["ext.acme.x.team"], json!("red"));
    assert_eq!(r("enrichment", 200, r#"{"ok": true, "fields": {"Bad Key": "x"}}"#)["ok"], json!(false));
    assert_eq!(r("enrichment", 200, r#"{"ok": true, "fields": {"k": {"nested": 1}}}"#)["ok"], json!(false));
    assert_eq!(r("health", 200, r#"{"ok": true, "contract": 1}"#)["ok"], json!(true));
    assert_eq!(r("health", 200, r#"{"ok": true, "contract": 2}"#)["ok"], json!(false));
    assert_eq!(r("connector", 200, &format!(r#"{{"ok": true, "pad": "{}"}}"#, "x".repeat(70_000)))["errors"][0]["code"], json!("too_large"));
}

/// A correct stub extension, in-process: verifies signatures, answers per kind.
fn stub(kind: &'static str, secret: &'static str, now: u64, healthy: bool) -> impl FnMut(&cc_ext::conformance::Call) -> Reply {
    move |c| {
        let hv = |n: &str| c.headers.iter().find(|h| h.0 == n).map(|h| h.1.clone()).unwrap_or_default();
        let ok_sig = remote::verify_call(secret, &hv("X-CC-Timestamp"), &hv("X-CC-Call-Id"), &hv("X-CC-Signature"), &c.body, now);
        if ok_sig.is_err() {
            return Reply { status: 401, body: "{}".into(), elapsed_ms: 3 };
        }
        if c.path == "/v1/health" {
            return Reply { status: 200, body: json!({"ok": true, "contract": 1}).to_string(), elapsed_ms: 2 };
        }
        let Ok(b) = serde_json::from_str::<Value>(&c.body) else { return Reply { status: 400, body: "{}".into(), elapsed_ms: 2 } };
        if b["contract"] != json!(1) {
            return Reply { status: 400, body: "{}".into(), elapsed_ms: 2 };
        }
        let body = match kind {
            "judge" => json!({"ok": true, "score": 0.5}),
            "enrichment" => json!({"ok": true, "fields": {"team": "x"}}),
            _ => json!({"ok": true}),
        };
        Reply { status: if healthy { 200 } else { 500 }, body: body.to_string(), elapsed_ms: 10 }
    }
}

#[test]
fn conformance_suite() {
    for kind in ["connector", "judge", "enrichment"] {
        let rep = run_suite(kind, "s3cret", "acme.x", 1_000_000, 2000, &mut stub(kind, "s3cret", 1_000_000, true));
        assert_eq!(rep["ok"], json!(true), "{kind}: {rep}");
        assert_eq!(rep["passed"], json!(7));
    }
    // a server that does not check signatures fails exactly the rejection cases
    let mut lax = |c: &cc_ext::conformance::Call| {
        if c.path == "/v1/health" { Reply { status: 200, body: r#"{"ok":true,"contract":1}"#.into(), elapsed_ms: 1 } }
        else { Reply { status: 200, body: r#"{"ok":true}"#.into(), elapsed_ms: 1 } }
    };
    let rep = run_suite("connector", "s3cret", "acme.x", 1_000_000, 2000, &mut lax);
    assert_eq!(rep["ok"], json!(false));
    let failed: Vec<&str> = rep["results"].as_array().unwrap().iter().filter(|r| r["ok"] == json!(false)).map(|r| r["name"].as_str().unwrap()).collect();
    assert_eq!(failed, vec!["bad_signature", "missing_signature", "stale_timestamp", "malformed_json", "wrong_contract"]);
    // a server that errors, a slow one, and a dead one
    let rep = run_suite("connector", "s3cret", "acme.x", 1_000_000, 2000, &mut stub("connector", "s3cret", 1_000_000, false));
    assert_eq!(rep["ok"], json!(false));
    let mut slow = |c: &cc_ext::conformance::Call| { let mut r = stub("connector", "s3cret", 1_000_000, true)(c); r.elapsed_ms = 9000; r };
    assert!(run_suite("connector", "s3cret", "acme.x", 1_000_000, 2000, &mut slow)["results"][1]["detail"].as_str().unwrap().contains("timeout"));
    let mut dead = |_: &cc_ext::conformance::Call| Reply { status: 0, body: String::new(), elapsed_ms: 0 };
    assert_eq!(run_suite("judge", "s", "a.b", 1, 2000, &mut dead)["passed"], json!(0));
}

#[test]
fn run_op_surface() {
    assert_eq!(run_op("contract", "{}").unwrap(), "1");
    let schema: Value = serde_json::from_str(&run_op("schema", "{}").unwrap()).unwrap();
    assert!(schema["permissions"].as_array().unwrap().len() >= 8);
    assert!(run_op("nope", "{}").is_err());
    let e = run_op("validate", "not json secret-xyz").unwrap_err();
    assert!(!e.contains("secret-xyz"));
    // a bad manifest never echoes a secret-looking value
    let mut m = remote_manifest();
    m["remote"]["secret_ref"] = json!("sk-live-DO-NOT-ECHO");
    let out = run_op("validate", &json!({"manifest": m}).to_string()).unwrap();
    assert!(!out.contains("DO-NOT-ECHO"));
    let s: Value = serde_json::from_str(&run_op("pubkey", &json!({"seed": SEED}).to_string()).unwrap()).unwrap();
    assert_eq!(s.as_str().unwrap().len(), 64);
}

#[test]
fn schema_golden() {
    // the closed vocabulary is part of the public contract: changing it is a deliberate act
    let s = cc_ext::schema_json();
    assert_eq!(s["contract"], json!(1));
    assert_eq!(s["kinds"].as_array().unwrap().iter().map(|k| k["id"].as_str().unwrap()).collect::<Vec<_>>(), ["pack", "connector", "judge", "enrichment"]);
    assert_eq!(s["reserved_kinds"], json!(["wasm"]));
    assert_eq!(s["endpoints"]["connector"], json!("POST /v1/event"));
}
