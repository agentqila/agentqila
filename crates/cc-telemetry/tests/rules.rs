use cc_telemetry::catalog::{Catalog, Facts, CATALOG_VERSION};
use cc_telemetry::rules::{
    compile, options, preset, stricter_or_equal, validate, Action, Epoch, Floor, Params, Profile, Rule, RuleError,
};
use serde_json::json;

fn cat() -> Catalog {
    Catalog::new(&Facts { components: vec!["compress".into()], actions: vec!["kept".into()] })
}

fn profile(v: serde_json::Value) -> Profile {
    let mut base = json!({"version": 1, "catalog_version": CATALOG_VERSION.to_string()});
    for (k, val) in v.as_object().unwrap() {
        base[k] = val.clone();
    }
    serde_json::from_value(base).expect("profile parses")
}

fn errs(p: &Profile) -> Vec<RuleError> {
    validate(p, &cat()).err().unwrap_or_default()
}

fn has(errors: &[RuleError], code: &str, field: &str) -> bool {
    errors.iter().any(|e| e.code == code && e.field.as_deref() == Some(field))
}

fn floor() -> Floor {
    Floor { level: "debug".into(), works_council: false, disabled: false }
}

fn rule(action: Action) -> Rule {
    Rule { action, params: Params::default() }
}

fn pseudo(epoch: Epoch) -> Rule {
    Rule { action: Action::Pseudonymize, params: Params { epoch: Some(epoch), ..Params::default() } }
}

#[test]
fn empty_profile_is_valid() {
    assert!(validate(&profile(json!({})), &cat()).is_ok());
}

#[test]
fn unknown_json_keys_are_refused() {
    let r: Result<Profile, _> =
        serde_json::from_value(json!({"version": 1, "catalog_version": "3", "surprise": true}));
    assert!(r.is_err());
    let r: Result<Rule, _> = serde_json::from_value(json!({"action": "pass", "params": {"bogus": 1}}));
    assert!(r.is_err());
}

#[test]
fn extra_attribute_cannot_shadow_a_catalogued_field() {
    let p = profile(json!({"extra_attributes": {"host.name": "x", "service.name": "y", "team": "core"}}));
    let e = errs(&p);
    assert!(has(&e, "extra_attribute_shadows_field", "host.name"));
    assert!(has(&e, "extra_attribute_shadows_field", "service.name"));
    assert!(!e.iter().any(|x| x.field.as_deref() == Some("team")));
}

#[test]
fn extra_attribute_value_must_be_a_short_slug() {
    let long = "a".repeat(65);
    let p = profile(json!({"extra_attributes": {"team": "has space", "site": long, "ok": "berlin-1"}}));
    let e = errs(&p);
    assert!(has(&e, "extra_attribute_value", "team"));
    assert!(has(&e, "extra_attribute_value", "site"));
    assert!(!e.iter().any(|x| x.field.as_deref() == Some("ok")));
    let p = profile(json!({"extra_attributes": {"Bad Key": "x"}}));
    assert!(has(&errs(&p), "extra_attribute_key", "Bad Key"));
}

#[test]
fn more_than_16_extra_attributes_is_invalid() {
    let mut m = serde_json::Map::new();
    for i in 0..16 {
        m.insert(format!("k{i}"), json!("v"));
    }
    assert!(validate(&profile(json!({"extra_attributes": m.clone()})), &cat()).is_ok());
    m.insert("k16".into(), json!("v"));
    let e = errs(&profile(json!({"extra_attributes": m})));
    assert!(e.iter().any(|x| x.code == "too_many_extra_attributes"));
}

#[test]
fn user_override_can_tighten_never_loosen() {
    let p = profile(json!({
        "fields": {"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "monthly"}}},
        "users": {"alice": {"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "daily"}},
                            "span:cc.cost.usd": {"action": "redact"}}}
    }));
    assert!(validate(&p, &cat()).is_ok(), "{:?}", errs(&p));
    let p = profile(json!({
        "fields": {"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "daily"}}},
        "users": {"bob": {"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "quarterly"}}}}
    }));
    assert!(has(&errs(&p), "loosens", "span:cc.run.id"));
    // Users never enable: a field the workspace switched off stays off.
    let p = profile(json!({
        "fields": {"span:cc.cost.usd": {"action": "redact"}},
        "users": {"bob": {"span:cc.cost.usd": {"action": "pass"}}}
    }));
    assert!(has(&errs(&p), "loosens", "span:cc.cost.usd"));
    // And at export the loosening rule is ignored.
    let rs = compile(&p, &cat(), &floor());
    assert_eq!(rs.resolve("span:cc.cost.usd", Some("claude_code"), Some("bob")).unwrap().action, Action::Redact);
    let p = profile(json!({
        "fields": {"span:cc.run.id": {"action": "pseudonymize", "params": {"epoch": "monthly"}}},
        "users": {"alice": {"span:cc.run.id": {"action": "redact"}}}
    }));
    let rs = compile(&p, &cat(), &floor());
    assert_eq!(rs.resolve("span:cc.run.id", None, Some("alice")).unwrap().action, Action::Redact);
    assert_eq!(rs.resolve("span:cc.run.id", None, Some("carol")).unwrap().action, Action::Pseudonymize);
}

#[test]
fn user_override_cannot_enable_a_floor_forbidden_field() {
    let p = profile(json!({"users": {"bob": {
        "span:gen_ai.prompt": {"action": "pass"},
        "span:enduser.id": {"action": "pseudonymize", "params": {"epoch": "daily"}}
    }}}));
    let e = errs(&p);
    assert!(has(&e, "local_only", "span:gen_ai.prompt"));
    // restricted is off unless the workspace enabled it: a user cannot switch it on.
    assert!(has(&e, "loosens", "span:enduser.id"));
    let rs = compile(&p, &cat(), &floor());
    assert_eq!(rs.resolve("span:gen_ai.prompt", None, Some("bob")).unwrap().action, Action::Redact);
    assert_eq!(rs.resolve("span:enduser.id", None, Some("bob")).unwrap().action, Action::Redact);
}

#[test]
fn local_only_content_cannot_be_enabled() {
    for a in ["pass", "mask", "pseudonymize", "encrypt"] {
        let p = profile(json!({"fields": {"log_attr:file.path": {"action": a, "params": {"keep_first": 2, "recipient": "dpo"}}},
                               "recipients": [{"key_id": "dpo", "public_key": "A".repeat(43)}]}));
        assert!(has(&errs(&p), "local_only", "log_attr:file.path"), "{a}");
    }
    let p = profile(json!({"fields": {"log_attr:file.path": {"action": "redact"}}}));
    assert!(validate(&p, &cat()).is_ok());
    let p = profile(json!({"fields": {"log_attr:file.path": {"action": "pass"}}}));
    let rs = compile(&p, &cat(), &floor());
    assert_eq!(rs.resolve("log_attr:file.path", None, None).unwrap().action, Action::Redact);
}

#[test]
fn restricted_field_needs_pseudonymize_mask_generalize_or_encrypt() {
    let p = profile(json!({"fields": {"span:user.email": {"action": "pass"}}}));
    assert!(has(&errs(&p), "restricted", "span:user.email"));
    for r in [
        json!({"action": "pseudonymize", "params": {"epoch": "weekly"}}),
        json!({"action": "mask", "params": {"keep_last": 4}}),
        json!({"action": "encrypt", "params": {"recipient": "dpo"}}),
        json!({"action": "redact"}),
    ] {
        let p = profile(json!({"fields": {"span:user.email": r},
                               "recipients": [{"key_id": "dpo", "public_key": "A".repeat(43)}]}));
        assert!(validate(&p, &cat()).is_ok(), "{:?}", errs(&p));
    }
}

#[test]
fn client_override_cannot_loosen_workspace_rule() {
    let p = profile(json!({
        "fields": {"span:cc.cost.usd": {"action": "redact"}},
        "clients": {"codex": {"span:cc.cost.usd": {"action": "pass"}}}
    }));
    assert!(has(&errs(&p), "loosens", "span:cc.cost.usd"));
    let rs = compile(&p, &cat(), &floor());
    assert_eq!(rs.resolve("span:cc.cost.usd", Some("codex"), None).unwrap().action, Action::Redact);
    // Tightening is fine; unknown client key is refused.
    let p = profile(json!({"clients": {"codex": {"span:cc.cost.usd": {"action": "redact"}}}}));
    assert!(validate(&p, &cat()).is_ok());
    let rs = compile(&p, &cat(), &floor());
    assert_eq!(rs.resolve("span:cc.cost.usd", Some("codex"), None).unwrap().action, Action::Redact);
    assert!(rs.resolve("span:cc.cost.usd", Some("cursor"), None).is_none());
    let p = profile(json!({"clients": {"emacs": {}}}));
    assert!(has(&errs(&p), "unknown_client", "emacs"));
    // A client may enable a restricted field the workspace left at its default.
    let p = profile(json!({"clients": {"codex": {"span:enduser.id": {"action": "pseudonymize", "params": {"epoch": "daily"}}}}}));
    assert!(validate(&p, &cat()).is_ok(), "{:?}", errs(&p));
}

#[test]
fn installation_floor_wins() {
    let p = profile(json!({"fields": {"span:enduser.id": {"action": "pseudonymize", "params": {"epoch": "daily"}},
                                      "span:cc.cost.usd": {"action": "pass"}}}));
    let wc = Floor { level: "debug".into(), works_council: true, disabled: false };
    let rs = compile(&p, &cat(), &wc);
    assert_eq!(rs.resolve("span:cc.cost.usd", None, None).unwrap().action, Action::Redact);
    assert_eq!(rs.resolve("span:enduser.id", None, None).unwrap().action, Action::Redact);
    let off = Floor { level: "debug".into(), works_council: false, disabled: true };
    assert_eq!(compile(&p, &cat(), &off).resolve("span:cc.cost.usd", None, None).unwrap().action, Action::Redact);
    // Level: enduser.id is a debug field; at warn it never leaves whatever the rule says.
    let warn = Floor { level: "warn".into(), works_council: false, disabled: false };
    let rs = compile(&p, &cat(), &warn);
    assert_eq!(rs.resolve("span:enduser.id", None, None).unwrap().action, Action::Redact);
    assert_eq!(rs.resolve("span:cc.cost.usd", None, None).unwrap().action, Action::Pass);
    // An unknown floor level fails closed.
    let bad = Floor { level: "loud".into(), works_council: false, disabled: false };
    assert_eq!(compile(&p, &cat(), &bad).resolve("span:cc.cost.usd", None, None).unwrap().action, Action::Redact);
    // record_nothing mode is its own floor.
    let p = profile(json!({"mode": "record_nothing", "fields": {"span:cc.cost.usd": {"action": "pass"}}}));
    assert_eq!(compile(&p, &cat(), &floor()).resolve("span:cc.cost.usd", None, None).unwrap().action, Action::Redact);
}

#[test]
fn metric_attribute_refuses_pseudonymize_and_encrypt() {
    let p = profile(json!({"fields": {
        "metric_attr:cc.tool": {"action": "pseudonymize", "params": {"epoch": "daily"}},
        "metric_attr:gen_ai.request.model": {"action": "encrypt", "params": {"recipient": "dpo"}}
    }, "recipients": [{"key_id": "dpo", "public_key": "A".repeat(43)}]}));
    let e = errs(&p);
    let m = e.iter().find(|x| x.code == "metric_attr").expect("metric error");
    assert!(m.message.contains("metric_attr:") , "{}", m.message);
    assert!(has(&e, "metric_attr", "metric_attr:cc.tool"));
    assert!(has(&e, "metric_attr", "metric_attr:gen_ai.request.model"));
}

#[test]
fn mask_on_number_is_invalid() {
    let p = profile(json!({"fields": {"span:cc.cost.usd": {"action": "mask", "params": {"keep_first": 1}}}}));
    assert!(has(&errs(&p), "kind", "span:cc.cost.usd"));
    let p = profile(json!({"fields": {"span:cc.cost.usd": {"action": "generalize", "params": {"number_bucket": 0.5}}}}));
    assert!(validate(&p, &cat()).is_ok());
    let p = profile(json!({"fields": {"span:gen_ai.request.model": {"action": "mask"}}}));
    assert!(has(&errs(&p), "params", "span:gen_ai.request.model"));
    let p = profile(json!({"fields": {"span:cc.cost.usd": {"action": "generalize", "params": {"number_bucket": -1.0}}}}));
    assert!(has(&errs(&p), "params", "span:cc.cost.usd"));
    let p = profile(json!({"fields": {"span:gen_ai.request.model": {"action": "encrypt", "params": {"recipient": "nobody"}}}}));
    assert!(has(&errs(&p), "unknown_recipient", "span:gen_ai.request.model"));
}

#[test]
fn unknown_field_key_is_invalid() {
    let p = profile(json!({"fields": {"span:no.such": {"action": "redact"}, "cc.cost.usd": {"action": "redact"}}}));
    let e = errs(&p);
    assert!(has(&e, "unknown_field", "span:no.such"));
    assert!(has(&e, "unknown_field", "cc.cost.usd"));
}

#[test]
fn catalog_version_mismatch_is_reported() {
    let mut p = profile(json!({}));
    p.catalog_version = "1".into();
    assert!(errs(&p).iter().any(|e| e.code == "catalog_version"));
    p.catalog_version = CATALOG_VERSION.to_string();
    p.version = 99;
    assert!(errs(&p).iter().any(|e| e.code == "version"));
}

#[test]
fn presets_validate() {
    let c = cat();
    for name in ["standard", "pseudonymised", "strict"] {
        let p = preset(name, &c).expect(name);
        assert!(validate(&p, &c).is_ok(), "{name}: {:?}", validate(&p, &c));
        assert_eq!(p.preset.as_deref(), Some(name));
    }
    assert!(preset("bogus", &c).is_none());
    // Standard is today's behaviour: no rules at all.
    let s = preset("standard", &c).unwrap();
    assert!(s.fields.is_empty() && s.clients.is_empty() && s.users.is_empty());
    let rs = compile(&s, &c, &floor());
    assert!(rs.resolve("span:cc.run.id", None, None).is_none());
    // Pseudonymised: ids pseudonymised monthly, host and client dropped.
    let w = preset("pseudonymised", &c).unwrap();
    assert_eq!(w.fields["span:cc.run.id"], pseudo(Epoch::Monthly));
    assert_eq!(w.fields["span:enduser.id"], pseudo(Epoch::Monthly));
    assert_eq!(w.fields["resource:host.name"].action, Action::Redact);
    assert_eq!(w.fields["metric_attr:cc.client"].action, Action::Redact);
    // Strict: every identifier redacted.
    let st = preset("strict", &c).unwrap();
    for k in ["span:cc.run.id", "log_attr:cc.request.id", "span:gen_ai.conversation.id", "span:user.email", "span:cc.client"] {
        assert_eq!(st.fields[k].action, Action::Redact, "{k}");
    }
}

#[test]
fn strictness_order() {
    let order = [
        rule(Action::Redact),
        Rule { action: Action::Encrypt, params: Params { recipient: Some("dpo".into()), ..Params::default() } },
        pseudo(Epoch::Daily),
        pseudo(Epoch::Weekly),
        pseudo(Epoch::Monthly),
        pseudo(Epoch::Quarterly),
        pseudo(Epoch::None),
        Rule { action: Action::Mask, params: Params { keep_first: Some(2), ..Params::default() } },
        Rule { action: Action::Generalize, params: Params { number_bucket: Some(10.0), ..Params::default() } },
        rule(Action::Pass),
    ];
    for (i, a) in order.iter().enumerate() {
        for (j, b) in order.iter().enumerate() {
            assert_eq!(stricter_or_equal(a, b), i <= j, "{i} vs {j}");
        }
    }
    let m = |f, l| Rule { action: Action::Mask, params: Params { keep_first: f, keep_last: l, ..Params::default() } };
    assert!(stricter_or_equal(&m(Some(1), None), &m(Some(3), None)));
    assert!(!stricter_or_equal(&m(Some(3), None), &m(Some(1), None)));
    let g = |b| Rule { action: Action::Generalize, params: Params { number_bucket: Some(b), ..Params::default() } };
    assert!(stricter_or_equal(&g(100.0), &g(10.0)));
    assert!(!stricter_or_equal(&g(10.0), &g(100.0)));
}

#[test]
fn options_come_from_the_catalog() {
    let o = options(&cat());
    assert_eq!(o["presets"].as_array().unwrap().len(), 3);
    assert_eq!(o["epochs"], json!(["none", "daily", "weekly", "monthly", "quarterly"]));
    let fields = o["fields"].as_array().unwrap();
    let f = |k: &str| fields.iter().find(|x| x["key"] == k).unwrap()["allowed"].clone();
    assert_eq!(f("span:gen_ai.prompt"), json!(["redact"]));
    assert_eq!(f("span:user.email"), json!(["redact", "encrypt", "pseudonymize", "mask"]));
    assert_eq!(f("metric_attr:cc.tool"), json!(["redact", "mask", "pass"]));
    assert_eq!(f("span:cc.cost.usd"), json!(["redact", "generalize", "pass"]));
    assert_eq!(f("span:cc.run.id"), json!(["redact", "encrypt", "pseudonymize"]));
    assert_eq!(o["max_extra_attributes"], json!(16));
}

#[test]
fn storage_epoch_defaults_to_monthly_and_validates() {
    let p = profile(json!({}));
    assert_eq!(p.storage_epoch, Epoch::Monthly);
    assert_eq!(p.retention_days, 90);
    assert!(errs(&p).is_empty());
    let p = profile(json!({"storage_epoch": "weekly"}));
    assert_eq!(p.storage_epoch, Epoch::Weekly);
    assert!(errs(&p).is_empty());
    assert!(serde_json::from_value::<Profile>(json!({"version": 1, "catalog_version": CATALOG_VERSION.to_string(), "storage_epoch": "hourly"})).is_err());
}

#[test]
fn retention_days_bounds() {
    for (d, ok) in [(6, false), (7, true), (90, true), (3650, true), (3651, false), (0, false)] {
        let e = errs(&profile(json!({"retention_days": d})));
        assert_eq!(e.iter().any(|x| x.code == "retention_days"), !ok, "retention_days {d}");
    }
}

#[test]
fn old_profile_json_without_new_fields_still_loads() {
    let p: Profile = serde_json::from_str(&format!(
        r#"{{"version":1,"catalog_version":"{}","mode":"aggregate_only","min_group_size":10,"fields":{{}}}}"#,
        CATALOG_VERSION
    ))
    .unwrap();
    assert_eq!((p.storage_epoch, p.retention_days), (Epoch::Monthly, 90));
    assert!(errs(&p).is_empty());
    for name in ["standard", "pseudonymised", "strict"] {
        let pr = preset(name, &cat()).unwrap();
        assert_eq!((pr.storage_epoch, pr.retention_days), (Epoch::Monthly, 90));
    }
}

#[test]
fn options_list_storage_epochs_and_retention() {
    let o = options(&cat());
    assert_eq!(o["storage_epochs"], json!(["none", "daily", "weekly", "monthly", "quarterly"]));
    assert_eq!(o["retention_days"], json!({"min": 7, "max": 3650, "default": 90}));
}
