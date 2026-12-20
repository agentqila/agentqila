use cc_ext::community::{self, catalog_value, revoked_match, validate_index, verify_index};
use cc_ext::{integrity, run_op};
use serde_json::{json, Map, Value};

const SEED: &str = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";
const PUB: &str = "acme";

fn pubkey() -> String {
    integrity::public_key_hex(SEED).unwrap()
}

fn catalog(v: Value) -> Value {
    catalog_value(&v)
}

fn items(c: &Value) -> Vec<Value> {
    c["items"].as_array().unwrap().clone()
}

fn pack_item(id: &str, tier: &str, signed: bool) -> Value {
    let mut m = json!({"schema": 1, "id": id, "name": "Starter", "version": "1.0.0", "license": "MIT", "publisher": {"id": PUB, "name": "Acme"},
        "kind": "pack", "compat": {"context_compiler": ">=0.1 <1.0"}, "permissions": ["data.read:cost", "ui.widget"],
        "provides": {"widgets": [{"id": "w1", "spec": {"id": "w1", "kind": "stat", "metric": "spend"}}]}});
    m = integrity::seal_value(&m, &Map::new(), if signed { Some(SEED) } else { None }, "acme-1");
    json!({"id": id, "kind": "widget", "title": "Starter widget", "summary": "A stat.", "tier": tier, "publisher": {"id": PUB, "name": "Acme"},
           "version": "1.0.0", "license": "MIT", "manifest": m})
}

fn index(items: Vec<Value>, verified: bool) -> Value {
    json!({"schema": 1, "generated_at": "2026-11-23T00:00:00Z",
           "publishers": {PUB: {"name": "Acme", "verified": verified, "keys": {"acme-1": pubkey()}}, "contextcompiler": {"name": "AgentQila"}},
           "items": items, "revoked": []})
}

fn codes(v: &Value) -> Vec<String> {
    let mut out: Vec<String> = v["problems"].as_array().unwrap().iter().map(|p| p["code"].as_str().unwrap().to_string()).collect();
    for r in v["rejected"].as_array().unwrap() {
        out.extend(r["problems"].as_array().unwrap().iter().map(|p| p["code"].as_str().unwrap().to_string()));
    }
    out
}

#[test]
fn the_bundled_seed_is_valid_sealed_and_real() {
    let seed = community::seed();
    let v = validate_index(&seed);
    assert!(v["ok"].as_bool().unwrap(), "{v}");
    assert!(v["rejected"].as_array().unwrap().is_empty(), "{v}");
    let n = seed["items"].as_array().unwrap().len();
    assert!((4..=6).contains(&n), "{n} seed items");
    for it in seed["items"].as_array().unwrap() {
        let m = &it["manifest"];
        assert_eq!(it["tier"], "official");
        let claimed = m["integrity"]["content_hash"].as_str().unwrap();
        assert_eq!(claimed, integrity::content_hash(m), "{} is sealed", it["id"]);
    }
    let c = catalog(json!({"index": seed, "source": "bundled"}));
    assert_eq!(c["total"].as_u64().unwrap() as usize, n);
    assert!(c["index_trusted"].as_bool().unwrap());
    for it in items(&c) {
        assert_eq!(it["tier"], "official", "{it}");
        // M2: every card carries publisher, version, license, tier, permissions (a list, possibly empty) and a risk verdict
        for k in ["publisher", "version", "license", "tier", "permissions", "risky", "label", "kind_label"] {
            assert!(!it[k].is_null(), "{} lacks {k}", it["id"]);
        }
        assert_eq!(it["state"], "available");
    }
}

#[test]
fn run_op_reaches_the_catalog_ops() {
    assert!(run_op("community_schema", "{}").unwrap().contains("compliance_pack"));
    let s = run_op("community_seed", "{}").unwrap();
    assert!(s.contains("contextcompiler.splunk-hec-audit"));
    let out: Value = serde_json::from_str(&run_op("community_catalog", &json!({"index": community::seed()}).to_string()).unwrap()).unwrap();
    assert!(out["total"].as_u64().unwrap() >= 4);
}

#[test]
fn index_validation_table() {
    let ok = index(vec![pack_item("acme.starter", "community", false)], false);
    assert!(validate_index(&ok)["ok"].as_bool().unwrap(), "{}", validate_index(&ok));
    let cases: Vec<(&str, Box<dyn Fn(&mut Value)>, &str)> = vec![
        ("unknown top field", Box::new(|i| i["extra"] = json!(1)), "unknown_field"),
        ("bad schema", Box::new(|i| i["schema"] = json!(2)), "bad_schema"),
        ("unknown item field", Box::new(|i| i["items"][0]["rating"] = json!(5)), "unknown_field"),
        ("id differs from the manifest", Box::new(|i| i["items"][0]["id"] = json!("acme.other")), "manifest_mismatch"),
        ("version differs", Box::new(|i| i["items"][0]["version"] = json!("9.9.9")), "manifest_mismatch"),
        ("license differs", Box::new(|i| i["items"][0]["license"] = json!("GPL-3.0")), "manifest_mismatch"),
        ("publisher differs", Box::new(|i| i["items"][0]["publisher"]["id"] = json!("evil")), "manifest_mismatch"),
        ("kind differs from what is provided", Box::new(|i| i["items"][0]["kind"] = json!("dashboard_pack")), "kind_mismatch"),
        ("unknown kind", Box::new(|i| i["items"][0]["kind"] = json!("app")), "bad_kind"),
        ("bad tier", Box::new(|i| i["items"][0]["tier"] = json!("gold")), "bad_tier"),
        ("http screenshot", Box::new(|i| i["items"][0]["screenshots"] = json!([{"url": "http://x.example/a.png", "alt": "a"}])), "bad_screenshots"),
        ("screenshot without alt", Box::new(|i| i["items"][0]["screenshots"] = json!([{"url": "https://x.example/a.png"}])), "bad_screenshots"),
        ("bad tag", Box::new(|i| i["items"][0]["tags"] = json!(["Has Space"])), "bad_tags"),
        ("bad changelog", Box::new(|i| i["items"][0]["changelog"] = json!([{"version": "x", "notes": "n"}])), "bad_changelog"),
        ("homepage with credentials", Box::new(|i| i["items"][0]["homepage"] = json!("https://u:p@x.example/")), "bad_url"),
        ("manifest invalid", Box::new(|i| i["items"][0]["manifest"]["kind"] = json!("magic")), "bad_kind"),
        ("bad revocation range", Box::new(|i| i["revoked"] = json!([{"id": "a.b", "versions": "oops", "reason": "r"}])), "bad_range"),
        ("revocation without reason", Box::new(|i| i["revoked"] = json!([{"id": "a.b"}])), "required"),
        ("bad signature object", Box::new(|i| i["signature"] = json!({"key_id": "k"})), "bad_signature"),
        ("publisher keys not hex", Box::new(|i| i["publishers"][PUB]["keys"] = json!({"k": "zz"})), "bad_keys"),
    ];
    for (name, mutate, code) in cases {
        let mut i = ok.clone();
        mutate(&mut i);
        let v = validate_index(&i);
        assert!(codes(&v).iter().any(|c| c == code), "{name}: wanted {code}, got {:?}", codes(&v));
    }
}

#[test]
fn a_bad_item_is_rejected_alone_and_duplicates_fail_the_index() {
    let mut bad = pack_item("acme.bad", "community", false);
    bad["kind"] = json!("app");
    let i = index(vec![pack_item("acme.starter", "community", false), bad], false);
    let v = validate_index(&i);
    assert!(v["ok"].as_bool().unwrap());
    assert_eq!(v["accepted"].as_array().unwrap().len(), 1);
    assert_eq!(v["rejected"].as_array().unwrap().len(), 1);
    let c = catalog(json!({"index": i}));
    assert_eq!(c["total"], 1);
    assert_eq!(c["rejected"].as_array().unwrap().len(), 1);
    let dup = index(vec![pack_item("acme.starter", "community", false), pack_item("acme.starter", "community", false)], false);
    assert!(codes(&validate_index(&dup)).contains(&"duplicate_id".to_string()));
}

#[test]
fn an_incompatible_item_still_lists_but_cannot_be_installed() {
    let mut it = pack_item("acme.starter", "community", false);
    it["manifest"]["compat"]["context_compiler"] = json!(">=9.0");
    it["manifest"] = integrity::seal_value(&it["manifest"], &Map::new(), None, "");
    let c = catalog(json!({"index": index(vec![it], false)}));
    assert_eq!(items(&c)[0]["state"], "incompatible");
}

#[test]
fn tier_is_computed_from_evidence_never_declared() {
    let reg_keys = Map::new();
    let _ = reg_keys;
    // a community item that claims official is shown as community, with the reason
    let c = catalog(json!({"index": index(vec![pack_item("acme.starter", "official", false)], true), "source": "bundled"}));
    let it = &items(&c)[0];
    assert_eq!(it["tier"], "community");
    assert!(it["tier_note"].as_str().unwrap().contains("official"), "{it}");
    // verified: marked publisher + a signature that verifies against that publisher's key
    let c = catalog(json!({"index": index(vec![pack_item("acme.starter", "verified", true)], true), "source": "bundled"}));
    assert_eq!(items(&c)[0]["tier"], "verified");
    // marked publisher but unsigned manifest
    let c = catalog(json!({"index": index(vec![pack_item("acme.starter", "verified", false)], true), "source": "bundled"}));
    assert_eq!(items(&c)[0]["tier"], "community");
    // signed but the publisher is not marked verified
    let c = catalog(json!({"index": index(vec![pack_item("acme.starter", "verified", true)], false), "source": "bundled"}));
    assert_eq!(items(&c)[0]["tier"], "community");
    // a signature by some other key does not verify against the publisher's key
    let mut it = pack_item("acme.starter", "verified", true);
    it["manifest"]["integrity"]["signature"]["public_key"] = json!(integrity::public_key_hex(&"11".repeat(32)).unwrap());
    let c = catalog(json!({"index": index(vec![it], true), "source": "bundled"}));
    assert_eq!(items(&c)[0]["tier"], "community");
}

#[test]
fn a_remote_index_needs_a_trusted_signature_to_grant_any_tier() {
    let mut i = index(vec![pack_item("acme.starter", "verified", true)], true);
    let reg = json!({"reg-1": pubkey()});
    // unsigned remote index: everything is community
    let c = catalog(json!({"index": i, "source": "remote", "registry_keys": reg}));
    assert!(!c["index_trusted"].as_bool().unwrap());
    assert_eq!(items(&c)[0]["tier"], "community");
    assert!(items(&c)[0]["tier_note"].as_str().unwrap().contains("not signed"));
    // signed by a trusted registry key: tiers apply
    i = community::seal_index(&i, SEED, "reg-1");
    let c = catalog(json!({"index": i, "source": "remote", "registry_keys": reg}));
    assert!(c["index_trusted"].as_bool().unwrap());
    assert_eq!(c["index_signature"], "trusted");
    assert_eq!(items(&c)[0]["tier"], "verified");
    // signed by a key id this install does not hold
    let c = catalog(json!({"index": i, "source": "remote", "registry_keys": {}}));
    assert_eq!(c["index_signature"], "untrusted_key");
    assert_eq!(items(&c)[0]["tier"], "community");
    // tampered after signing: refused outright, no items
    let mut t = i.clone();
    t["items"][0]["title"] = json!("Free money");
    let c = catalog(json!({"index": t, "source": "remote", "registry_keys": reg}));
    assert_eq!(c["index_signature"], "invalid");
    assert_eq!(c["total"], 0);
    assert!(!c["problems"].as_array().unwrap().is_empty());
}

#[test]
fn an_official_item_from_a_remote_index_must_carry_its_own_valid_signature() {
    let mut it = pack_item("contextcompiler.thing", "official", true);
    it["publisher"] = json!({"id": "contextcompiler", "name": "AgentQila"});
    it["manifest"]["publisher"] = json!({"id": "contextcompiler", "name": "AgentQila"});
    it["manifest"] = integrity::seal_value(&it["manifest"], &Map::new(), Some(SEED), "cc-1");
    let mut i = index(vec![it], true);
    i["publishers"]["contextcompiler"] = json!({"name": "AgentQila", "verified": true, "keys": {"cc-1": pubkey()}});
    let i = community::seal_index(&i, SEED, "reg-1");
    let reg = json!({"reg-1": pubkey()});
    let c = catalog(json!({"index": i, "source": "remote", "registry_keys": reg}));
    assert_eq!(items(&c)[0]["tier"], "official");
    // the same item unsigned is not official from a remote index
    let mut u = pack_item("contextcompiler.thing", "official", false);
    u["publisher"] = json!({"id": "contextcompiler", "name": "AgentQila"});
    u["manifest"]["publisher"] = json!({"id": "contextcompiler", "name": "AgentQila"});
    u["manifest"] = integrity::seal_value(&u["manifest"], &Map::new(), None, "");
    let i = community::seal_index(&index(vec![u], true), SEED, "reg-1");
    let c = catalog(json!({"index": i, "source": "remote", "registry_keys": reg}));
    assert_eq!(items(&c)[0]["tier"], "community");
}

#[test]
fn index_signature_verify_states() {
    let i = index(vec![], false);
    let keys: Map<String, Value> = json!({"reg-1": pubkey()}).as_object().unwrap().clone();
    assert_eq!(verify_index(&i, &keys), "unsigned");
    let s = community::seal_index(&i, SEED, "reg-1");
    assert_eq!(verify_index(&s, &keys), "trusted");
    assert_eq!(verify_index(&s, &Map::new()), "untrusted_key");
    let mut t = s.clone();
    t["generated_at"] = json!("2030-01-01T00:00:00Z");
    assert_eq!(verify_index(&t, &keys), "invalid");
    assert_eq!(community::seal_index(&i, "xyz", "k")["error"], "bad_seed");
    let other: Map<String, Value> = json!({"reg-1": integrity::public_key_hex(&"22".repeat(32)).unwrap()}).as_object().unwrap().clone();
    assert_eq!(verify_index(&s, &other), "invalid");
}

#[test]
fn revocation_matches_by_id_range_and_hash() {
    let list = vec![
        json!({"id": "acme.a", "versions": ">=1.0.0 <1.2.0", "reason": "range"}),
        json!({"id": "acme.b", "reason": "all versions"}),
        json!({"id": "acme.c", "content_hash": "ab".repeat(32), "reason": "one build"}),
    ];
    assert!(revoked_match(&list, "acme.a", "1.1.0", "").is_some());
    assert!(revoked_match(&list, "acme.a", "1.2.0", "").is_none());
    assert!(revoked_match(&list, "acme.b", "9.0.0", "").is_some());
    assert!(revoked_match(&list, "acme.c", "1.0.0", &"ab".repeat(32)).is_some());
    assert!(revoked_match(&list, "acme.c", "1.0.0", &"cd".repeat(32)).is_none());
    assert!(revoked_match(&list, "acme.c", "1.0.0", "").is_none());
    assert!(revoked_match(&list, "acme.z", "1.0.0", "").is_none());
    let r: Value = serde_json::from_str(&run_op("community_revoked", &json!({"revoked": list, "id": "acme.b", "version": "1.0.0"}).to_string()).unwrap()).unwrap();
    assert_eq!(r["revoked"], true);
    assert_eq!(r["reason"], "all versions");
}

#[test]
fn state_installed_update_available_revoked_and_the_installed_revocation_list() {
    let it = pack_item("acme.starter", "community", false);
    let hash = integrity::content_hash(&it["manifest"]);
    let idx = index(vec![it], false);
    let state = |installed: Value, extra: Value| items(&catalog(json!({"index": idx, "installed": installed, "extra_revoked": extra})))[0]["state"].clone();
    assert_eq!(state(json!([]), json!([])), "available");
    assert_eq!(state(json!([{"id": "acme.starter", "version": "1.0.0", "content_hash": hash, "status": "enabled"}]), json!([])), "installed");
    assert_eq!(state(json!([{"id": "acme.starter", "version": "0.9.0", "content_hash": "x", "status": "reviewed"}]), json!([])), "update_available");
    assert_eq!(state(json!([{"id": "acme.starter", "version": "1.0.0", "status": "removed"}]), json!([])), "available");
    assert_eq!(state(json!([]), json!([{"id": "acme.starter", "versions": "<2.0.0", "reason": "malware", "at": "2026-11-24"}])), "revoked");
    // an installed revoked item is reported even when the catalog no longer lists it
    let c = catalog(json!({"index": idx, "installed": [{"id": "gone.thing", "version": "1.0.0", "content_hash": "", "status": "enabled"}],
                           "extra_revoked": [{"id": "gone.thing", "reason": "stolen key"}]}));
    assert_eq!(c["revoked_installed"][0]["id"], "gone.thing");
    assert_eq!(c["revoked_installed"][0]["reason"], "stolen key");
    // revoked by the index's own list
    let mut r = idx.clone();
    r["revoked"] = json!([{"id": "acme.starter", "reason": "bad"}]);
    assert_eq!(items(&catalog(json!({"index": r})))[0]["state"], "revoked");
}

#[test]
fn filters_by_kind_tier_and_text_and_counts_are_unfiltered() {
    let c = catalog(json!({"index": community::seed(), "filter": {"kind": "connector_preset"}}));
    assert!(items(&c).iter().all(|i| i["kind"] == "connector_preset"));
    assert!(c["shown"].as_u64().unwrap() < c["total"].as_u64().unwrap());
    assert!(c["counts"]["kind"]["widget"].as_u64().unwrap() >= 1, "counts cover the whole catalog");
    let c = catalog(json!({"index": community::seed(), "filter": {"q": "SPLUNK"}}));
    assert_eq!(c["shown"], 1);
    let c = catalog(json!({"index": community::seed(), "filter": {"tier": "verified"}}));
    assert_eq!(c["shown"], 0);
    let c = catalog(json!({"index": community::seed(), "filter": {"kind": "widget", "q": "no-such"}}));
    assert_eq!(c["shown"], 0);
    assert!(c["total"].as_u64().unwrap() > 0);
}

#[test]
fn a_card_shows_computed_risk_and_what_applies() {
    let c = catalog(json!({"index": community::seed()}));
    let sink = items(&c).into_iter().find(|i| i["id"] == "contextcompiler.example-http-sink").unwrap();
    assert_eq!(sink["risky"], true);
    assert_eq!(sink["egress_hosts"][0], "127.0.0.1");
    assert!(sink["applies"].is_null());
    let w = items(&c).into_iter().find(|i| i["kind"] == "widget").unwrap();
    assert_eq!(w["risky"], false);
    assert_eq!(w["applies"]["applied"]["widgets"], 1);
    // risk is computed from the permissions: tampering with the manifest changes the integrity verdict, not the claim
    let mut idx = community::seed();
    idx["items"][0]["manifest"]["description"] = json!("changed after sealing");
    let c = catalog(json!({"index": idx}));
    assert_eq!(items(&c).iter().find(|i| i["id"] == idx["items"][0]["id"]).unwrap()["integrity"]["hash_ok"], false);
}

#[test]
fn a_judge_pack_and_a_rule_pack_list_as_stored_not_applied() {
    let mut m = json!({"schema": 1, "id": "acme.judges", "name": "Judges", "version": "1.0.0", "license": "MIT", "publisher": {"id": PUB, "name": "Acme"},
        "kind": "pack", "compat": {"context_compiler": ">=0.1 <1.0"}, "provides": {"judges": [{"id": "tone", "label": "Tone"}]}});
    m = integrity::seal_value(&m, &Map::new(), None, "");
    let it = json!({"id": "acme.judges", "kind": "judge_pack", "title": "Judges", "summary": "s", "tier": "community", "publisher": {"id": PUB, "name": "Acme"},
                    "version": "1.0.0", "license": "MIT", "manifest": m});
    let c = catalog(json!({"index": index(vec![it], false)}));
    assert_eq!(items(&c)[0]["applies"]["not_applied"]["judges"], 1);
}

#[test]
fn a_malformed_index_gives_problems_and_no_items() {
    let c = catalog(json!({"index": {"schema": 7}}));
    assert_eq!(c["total"], 0);
    assert!(!c["problems"].as_array().unwrap().is_empty());
    let c = catalog(json!({"index": Value::Null}));
    assert_eq!(c["total"], 0);
}

#[test]
fn seed_membership_needs_the_setting_and_an_unchanged_manifest() {
    let seed = community::seed();
    let items = seed["items"].as_array().unwrap();
    assert_eq!(items.len(), 6);
    let op = |name: &str, v: Value| -> Value { serde_json::from_str(&run_op(name, &v.to_string()).unwrap()).unwrap() };
    for it in items {
        let m = it["manifest"].clone();
        let on = op("community_seed_member", json!({"manifest": m, "setting": "on"}));
        assert_eq!((on["member"].clone(), on["trusted"].clone(), on["id"].clone()), (json!(true), json!(true), it["id"].clone()));
        let off = op("community_seed_member", json!({"manifest": m}));
        assert_eq!((off["member"].clone(), off["trusted"].clone()), (json!(true), json!(false)), "default is off");
        let mut edited = m.clone();
        edited["description"] = json!("changed after the seed was cut");
        let e = op("community_seed_member", json!({"manifest": edited, "setting": "on"}));
        assert_eq!((e["member"].clone(), e["trusted"].clone()), (json!(false), json!(false)), "an edited copy is not the seed");
        // the seed item is unsigned, so the shared gate needs the flag
        let v = integrity::verify_value(&m, None, &Map::new());
        assert_eq!(v["signature"], "unsigned");
        let base = json!({"action": "install", "signature": "unsigned", "shared": true, "kind": "pack", "hash_ok": true, "flags": {"extensions": true}});
        assert_eq!(cc_ext::lifecycle::decide(&base)["code"], "unsigned_refused_shared");
        let mut with = base.clone();
        with["seed_trusted"] = json!(true);
        assert_ne!(cc_ext::lifecycle::decide(&with)["code"], "unsigned_refused_shared");
    }
    assert_eq!(op("community_seed_member", json!({"setting": "on"}))["member"], false);
}

#[test]
fn sign_seed_makes_a_trusted_index_with_verifiable_items_and_no_private_key() {
    let seed = community::seed();
    let op = |name: &str, v: Value| -> Value { serde_json::from_str(&run_op(name, &v.to_string()).unwrap()).unwrap() };
    let r = op("community_sign_seed", json!({"index": seed, "seed": SEED, "key_id": "release-1"}));
    assert!(r.get("error").is_none(), "{r}");
    let idx = r["index"].clone();
    assert_eq!(r["public_key"], json!(pubkey()));
    assert!(!idx.to_string().contains(SEED), "the private seed is never in the output");
    let mut reg = Map::new();
    reg.insert("release-1".into(), json!(pubkey()));
    assert_eq!(verify_index(&idx, &reg), "trusted");
    assert_eq!(validate_index(&idx)["ok"], true, "{}", validate_index(&idx));
    for it in idx["items"].as_array().unwrap() {
        let v = integrity::verify_value(&it["manifest"], None, &reg);
        assert_eq!((v["signature"].clone(), v["hash_ok"].clone()), (json!("trusted"), json!(true)), "{}", it["id"]);
        // signing does not change the content hash, so a signed item is still the seed item
        assert_eq!(op("community_seed_member", json!({"manifest": it["manifest"], "setting": "on"}))["member"], true);
    }
    // a tampered signed index no longer verifies
    let mut bad = idx.clone();
    bad["generated_at"] = json!("2030-01-01T00:00:00Z");
    assert_eq!(verify_index(&bad, &reg), "invalid");
    assert_eq!(op("community_sign_seed", json!({"index": seed, "seed": "zz", "key_id": "k"}))["error"], "bad_seed");
    assert_eq!(op("community_sign_seed", json!({"index": seed, "seed": SEED, "key_id": ""}))["error"], "bad_key_id");
}
